"""
Потокобезопасное чтение и атомарная запись конфигурации лаунчера (app_config.json).

Единый слой хранения секций:
- `window`  — геометрия окна (width, height, x, y, maximized, fullscreen);
- `ui`      — настройки интерфейса (sidebar_width, lib_filters, lib_sort, lib_sort_dir, ach_sort, ach_sort_dir);
- `network` — сетевая политика (offline_mode, enabled_sources, ra_api_key с защитой DPAPI);
- `app`     — системные настройки приложения (close_to_tray, start_minimized_to_tray, autostart).
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Tuple

from launcher.runtime import APP_CONFIG_PATH, boot_log
from library.auto_backup import normalize_auto_backup_config
from library.backup_merge import (
    APP_CONFIG_JSON_MAX_BYTES,
    APP_SETTINGS_DEFAULTS,
    extract_portable_app_config_updates,
    normalize_app_settings,
    sanitize_ui_pref,
)
from library.network import ALL_ONLINE_SOURCES, get_network_policy, set_network_policy
from library.secrets import (
    CONFIG_SECRET_KEYS,
    SecretProtectError,
    is_dpapi_available,
    is_protected_secret,
    protect_config_secrets,
    secret_store_transaction,
    secret_transaction_set_disk,
    unprotect_config_secrets,
)
from tracker.io_utils import atomic_write_json, loads_json_bounded, read_text_bounded

__all__ = [
    "APP_SETTINGS_DEFAULTS",
    "APP_SETTINGS_FORMAT",
    "APP_SETTINGS_VERSION",
    "CONFIG_MAX_BYTES",
    "_CONFIG_LOCK",
    "_load_network_policy",
    "_load_ui_prefs",
    "_load_window_state",
    "_save_network_policy",
    "_save_ui_pref",
    "_save_ui_prefs",
    "_save_window_state",
    "_write_config_atomic",
    "get_public_network_policy",
    "load_network_policy",
    "load_ui_prefs",
    "load_app_settings",
    "load_auto_backup_config",
    "load_window_state",
    "normalize_app_settings",
    "sanitize_ui_pref",
    "save_app_settings",
    "save_network_policy",
    "save_ui_pref",
    "save_ui_prefs",
    "save_auto_backup_config",
    "save_window_state",
    "build_portable_app_settings",
    "apply_portable_app_settings",
    "write_config_atomic",
]

APP_SETTINGS_FORMAT: str = "gtt-app-settings"
APP_SETTINGS_VERSION: int = 1
CONFIG_MAX_BYTES: int = APP_CONFIG_JSON_MAX_BYTES  # 2 МиБ, тот же потолок, что у разбора бэкапа

_CONFIG_LOCK = threading.Lock()
_SECRET_STATUS_LOCK = threading.Lock()
_SECRET_STATUS: Dict[str, bool] = {
    "ra_api_key_protected": False,
    "ra_api_key_unreadable": False,
}


def _set_secret_status(*, protected: bool, unreadable: bool) -> None:
    with _SECRET_STATUS_LOCK:
        _SECRET_STATUS["ra_api_key_protected"] = bool(protected)
        _SECRET_STATUS["ra_api_key_unreadable"] = bool(unreadable)


def write_config_atomic(config_path: Path, data: Dict[str, Any]) -> None:
    """Атомарно записывает app_config.json через tracker.io_utils.atomic_write_json (с fsync)."""
    atomic_write_json(config_path, data, indent=2)


def _read_config_dict_unlocked(config_path: Path) -> Dict[str, Any]:
    """Читает app_config.json как dict с лимитами размера и глубины (вызывать под _CONFIG_LOCK)."""
    if not config_path.exists():
        return {}
    try:
        text = read_text_bounded(config_path, CONFIG_MAX_BYTES)
        raw = loads_json_bounded(text, max_bytes=CONFIG_MAX_BYTES, max_depth=16)
        if isinstance(raw, dict):
            return raw
    except (OSError, json.JSONDecodeError, ValueError) as e:
        boot_log(f"[CONFIG] Не удалось прочитать {config_path.name}: {e}")
    return {}


def _update_config_section(
    config_path: Path,
    section: str,
    updater: Callable[[Any], Any],
    err_label: str,
    *,
    strict: bool = False,
) -> None:
    """Атомарно обновляет одну секцию app_config.json под _CONFIG_LOCK.

    ``strict=True`` пробрасывает сбой записи: сетевые настройки нельзя подтвердить,
    если файл остался прежним. Геометрия окна и прочие фоновые секции по-прежнему
    только пишут ошибку в boot-лог.
    """
    with _CONFIG_LOCK:
        try:
            data = _read_config_dict_unlocked(config_path)
            data[section] = updater(data.get(section))
            write_config_atomic(config_path, data)
        except SecretProtectError:
            raise
        except (OSError, TypeError, ValueError) as e:
            boot_log(f"[CONFIG] Failed to save {err_label}: {e}")
            if strict:
                raise


def load_window_state(config_path: Path = APP_CONFIG_PATH) -> Dict[str, Any]:
    """Загружает и валидирует геометрию окна из app_config.json."""
    defaults: Dict[str, Any] = {
        "width": 1340,
        "height": 840,
        "x": None,
        "y": None,
        "maximized": False,
        "fullscreen": False,
    }
    with _CONFIG_LOCK:
        raw = _read_config_dict_unlocked(config_path)
    win = raw.get("window")
    if not isinstance(win, dict):
        return defaults
    try:
        w = int(win.get("width") or defaults["width"])
        h = int(win.get("height") or defaults["height"])
        defaults["width"] = max(1024, min(3840, w))
        defaults["height"] = max(680, min(2160, h))
        if isinstance(win.get("x"), int) and isinstance(win.get("y"), int):
            if -200 <= win["x"] <= 4000 and -100 <= win["y"] <= 2200:
                defaults["x"] = win["x"]
                defaults["y"] = win["y"]
        defaults["maximized"] = bool(win.get("maximized", False))
        defaults["fullscreen"] = bool(win.get("fullscreen", False))
    except (TypeError, ValueError) as e:
        boot_log(f"[CONFIG] Invalid window state in {config_path.name}: {e}")
    return defaults


def save_window_state(state: Dict[str, Any], config_path: Path = APP_CONFIG_PATH) -> None:
    """Сохраняет геометрию окна в секцию `window` файла app_config.json."""
    payload = {
        "width": max(1024, int(state.get("width") or 1340)),
        "height": max(680, int(state.get("height") or 840)),
        "x": state.get("x"),
        "y": state.get("y"),
        "maximized": bool(state.get("maximized", False)),
        "fullscreen": bool(state.get("fullscreen", False)),
    }
    _update_config_section(config_path, "window", lambda _prev: payload, "window state")


def load_ui_prefs(config_path: Path = APP_CONFIG_PATH) -> Dict[str, Any]:
    """Читает секцию `ui` из app_config.json."""
    with _CONFIG_LOCK:
        data = _read_config_dict_unlocked(config_path)
    ui = data.get("ui")
    return dict(ui) if isinstance(ui, dict) else {}


def save_ui_prefs(updates: Dict[str, Any], config_path: Path = APP_CONFIG_PATH) -> None:
    """Мержит обновления в секцию `ui` файла app_config.json."""
    if not updates:
        return

    def _merge(prev: Any) -> Dict[str, Any]:
        ui = dict(prev) if isinstance(prev, dict) else {}
        ui.update(updates)
        return ui

    _update_config_section(config_path, "ui", _merge, "UI prefs")


def save_ui_pref(key: str, value: Any, config_path: Path = APP_CONFIG_PATH) -> None:
    """Сохраняет одну настройку UI."""
    save_ui_prefs({key: value}, config_path=config_path)


def get_public_network_policy() -> Dict[str, Any]:
    """
    Возвращает безопасный для UI снимок сетевой политики (write-only для секретов):
    сырой `ra_api_key` никогда не передаётся во фронтенд.
    """
    pol = get_network_policy()
    has_key = bool(str(pol.get("ra_api_key") or "").strip())
    with _SECRET_STATUS_LOCK:
        protected = bool(_SECRET_STATUS["ra_api_key_protected"])
        unreadable = bool(_SECRET_STATUS["ra_api_key_unreadable"])
    return {
        "offline_mode": bool(pol.get("offline_mode", False)),
        "enabled_sources": dict(pol.get("enabled_sources") or {}),
        "has_ra_api_key": has_key,
        "ra_api_key_protected": bool(has_key and protected),
        "ra_api_key_unreadable": bool(unreadable and not has_key),
        "dpapi_available": is_dpapi_available(),
    }


def _restore_network_memory(previous: Dict[str, Any]) -> None:
    """Возвращает сетевую политику в памяти к снимку до неудачной записи."""
    set_network_policy(
        offline_mode=previous.get("offline_mode"),
        enabled_sources=previous.get("enabled_sources") if isinstance(previous.get("enabled_sources"), dict) else None,
        ra_api_key=previous.get("ra_api_key") if isinstance(previous.get("ra_api_key"), str) else "",
    )


def load_network_policy(config_path: Path = APP_CONFIG_PATH) -> Dict[str, Any]:
    """
    Загружает секцию `network` из app_config.json, расшифровывает DPAPI-секреты
    в память (`library.network`) и прозрачно мигрирует открытые ключи в `dpapi:...`.
    """
    with _CONFIG_LOCK:
        data = _read_config_dict_unlocked(config_path)
        raw = data.get("network")
        if not isinstance(raw, dict):
            _set_secret_status(protected=False, unreadable=False)
            return get_network_policy()

        decrypted, needs_migration, unreadable_keys = unprotect_config_secrets(raw)
        raw_ra = raw.get("ra_api_key")
        ra_unreadable = "ra_api_key" in unreadable_keys
        ra_protected = is_protected_secret(raw_ra)

        if unreadable_keys:
            boot_log(
                f"[CONFIG] Не удалось расшифровать секреты системного хранилища ключей "
                f"({', '.join(unreadable_keys)}); "
                f"исходный файл {config_path.name} оставлен без изменений."
            )
        elif needs_migration:
            try:
                with secret_store_transaction():
                    secret_transaction_set_disk(
                        {key: is_protected_secret(raw.get(key)) for key in CONFIG_SECRET_KEYS},
                        {
                            key: raw.get(key) if isinstance(raw.get(key), str) else ""
                            for key in CONFIG_SECRET_KEYS
                        },
                    )
                    migrated_net, any_enc = protect_config_secrets(raw)
                    if any_enc:
                        data["network"] = migrated_net
                        write_config_atomic(config_path, data)
                        ra_protected = is_protected_secret(migrated_net.get("ra_api_key"))
                        boot_log(
                            f"[CONFIG] Секреты в {config_path.name} мигрированы в системное хранилище ключей."
                        )
            except SecretProtectError as e:
                boot_log(
                    f"[CONFIG] Не удалось защитить секреты при чтении {config_path.name}: {e}. "
                    "Файл оставлен без изменений."
                )
            except (OSError, TypeError, ValueError) as e:
                boot_log(f"[CONFIG] Не удалось мигрировать секреты в системное хранилище ключей: {e}")

    _set_secret_status(protected=ra_protected, unreadable=ra_unreadable)
    return set_network_policy(
        offline_mode=decrypted.get("offline_mode"),
        enabled_sources=decrypted.get("enabled_sources") if isinstance(decrypted.get("enabled_sources"), dict) else None,
        ra_api_key=decrypted.get("ra_api_key") if isinstance(decrypted.get("ra_api_key"), str) else None,
    )


def save_network_policy(policy: Dict[str, Any], config_path: Path = APP_CONFIG_PATH) -> Dict[str, Any]:
    """
    Применяет сетевую политику в памяти и атомарно сохраняет её в app_config.json,
    шифруя секреты через Windows DPAPI (`dpapi:...`).

    Поддерживает write-only контракт UI:
    - `clear_ra_api_key=True` явно очищает ключ;
    - отсутствие `ra_api_key` сохраняет текущий ключ (в памяти и на диске);
    - передача `ra_api_key` обновляет ключ (включая `""` для совместимости с Python-вызовами).

    Если активный бэкенд не смог защитить новый ключ, файл не переписывается,
    память откатывается и бросается `SecretProtectError`.

    Если ссылка ``keychain:`` уже есть в файле, новое значение пишется в отдельную
    запись, а ссылка в JSON переключается только вместе с атомарной записью.
    Сбой записи удаляет эту новую запись и не трогает прежнюю — даже когда
    открытый текст в память не попал. Исключение уходит вызывающему: API не
    отвечает успехом.

    Очистка не шифрует пустую строку и не удаляет логическое имя поля.
    Учётная запись из текущей ссылки ``keychain:`` снимается только после
    успешной записи JSON и только через ``delete`` активного бэкенда.
    Выключенная связка и DPAPI модуль Security не импортируют. Сбой записи
    оставляет и файл, и эту запись.
    """
    clear_ra = bool(policy.get("clear_ra_api_key", False))
    has_ra_param = "ra_api_key" in policy
    ra_arg: Any = None
    if clear_ra:
        ra_arg = ""
    elif has_ra_param:
        ra_arg = policy.get("ra_api_key")

    previous = get_network_policy()
    updated = set_network_policy(
        offline_mode=policy.get("offline_mode") if "offline_mode" in policy else None,
        enabled_sources=policy.get("enabled_sources") if isinstance(policy.get("enabled_sources"), dict) else None,
        ra_api_key=ra_arg,
    )

    disk_protected = False
    preserve_unreadable_disk_blob = (not clear_ra) and (not has_ra_param)

    def _build_disk_network(prev: Any) -> Dict[str, Any]:
        nonlocal disk_protected
        disk_net = dict(updated)
        if preserve_unreadable_disk_blob and isinstance(prev, dict):
            # Если ключ не менялся, сохраняем существующие защищённые ключи (включая нечитаемый блоб с другого ПК)
            for sk in CONFIG_SECRET_KEYS:
                if sk == "ra_api_key" and not disk_net.get("ra_api_key") and is_protected_secret(prev.get(sk)):
                    disk_net[sk] = prev[sk]
        disk_flags: Dict[str, bool] = {}
        prev_section = prev if isinstance(prev, dict) else {}
        for sk in CONFIG_SECRET_KEYS:
            stored = prev_section.get(sk)
            disk_flags[sk] = is_protected_secret(stored)
            new_plain = str(disk_net.get(sk) or "").strip()
            old_plain = str(previous.get(sk) or "").strip()
            if new_plain and new_plain == old_plain and is_protected_secret(stored):
                disk_net[sk] = str(stored).strip()
        secret_transaction_set_disk(
            disk_flags,
            {
                sk: prev_section.get(sk) if isinstance(prev_section.get(sk), str) else ""
                for sk in CONFIG_SECRET_KEYS
            },
        )
        protected_net, _ = protect_config_secrets(disk_net)
        disk_protected = is_protected_secret(protected_net.get("ra_api_key"))
        return protected_net

    try:
        with secret_store_transaction():
            _update_config_section(
                config_path,
                "network",
                _build_disk_network,
                "network policy",
                strict=True,
            )
    except SecretProtectError:
        _restore_network_memory(previous)
        raise
    except (OSError, TypeError, ValueError):
        _restore_network_memory(previous)
        raise

    if clear_ra or has_ra_param:
        _set_secret_status(protected=disk_protected, unreadable=False)
    else:
        with _SECRET_STATUS_LOCK:
            prev_unreadable = bool(_SECRET_STATUS["ra_api_key_unreadable"])
        _set_secret_status(protected=disk_protected, unreadable=prev_unreadable)
    return updated


# Алиасы обратной совместимости
_write_config_atomic = write_config_atomic
_load_window_state = load_window_state
_save_window_state = save_window_state
_load_ui_prefs = load_ui_prefs
_save_ui_prefs = save_ui_prefs
_save_ui_pref = save_ui_pref
_load_network_policy = load_network_policy
_save_network_policy = save_network_policy


def load_auto_backup_config(config_path: Path = APP_CONFIG_PATH) -> Dict[str, Any]:
    """Загружает и нормализует настройки периодического авто-бэкапа из app_config.json."""
    with _CONFIG_LOCK:
        raw = _read_config_dict_unlocked(config_path)
    return normalize_auto_backup_config(raw.get("auto_backup"))


def save_auto_backup_config(cfg: Dict[str, Any], config_path: Path = APP_CONFIG_PATH) -> Dict[str, Any]:
    """Нормализует и атомарно сохраняет секцию auto_backup в app_config.json."""
    normalized = normalize_auto_backup_config(cfg)
    _update_config_section(config_path, "auto_backup", lambda _old: normalized, "auto_backup")
    return normalized


def load_app_settings(config_path: Path = APP_CONFIG_PATH) -> Dict[str, bool]:
    """Загружает и нормализует системные настройки приложения из секции `app` файла app_config.json."""
    with _CONFIG_LOCK:
        raw = _read_config_dict_unlocked(config_path)
    return normalize_app_settings(raw.get("app"))


def save_app_settings(settings: Dict[str, Any], config_path: Path = APP_CONFIG_PATH) -> Dict[str, bool]:
    """Мержит обновления, нормализует и атомарно сохраняет секцию `app` в app_config.json."""
    updates = settings if isinstance(settings, dict) else {}
    result_box: Dict[str, bool] = {}

    def _merge(prev: Any) -> Dict[str, bool]:
        merged = normalize_app_settings(prev)
        for k in APP_SETTINGS_DEFAULTS:
            if k in updates:
                merged[k] = bool(updates[k])
        result_box.clear()
        result_box.update(merged)
        return merged

    _update_config_section(config_path, "app", _merge, "app settings")
    return dict(result_box) if result_box else load_app_settings(config_path=config_path)


def build_portable_app_settings(config_path: Path = APP_CONFIG_PATH) -> Dict[str, Any]:
    """
    Формирует переносимый снимок настроек приложения для экспорта в JSON.
    Никогда не включает секреты (`ra_api_key` / DPAPI-блобы), локальные пути (`target_dir`, `last_*`),
    геометрию окна (`window`) и флаг автозапуска Windows (`app.autostart`).
    """
    with _CONFIG_LOCK:
        raw = _read_config_dict_unlocked(config_path)

    raw_ui = raw.get("ui")
    clean_ui: Dict[str, Any] = {}
    if isinstance(raw_ui, dict):
        for k, v in raw_ui.items():
            ok, val = sanitize_ui_pref(str(k or "").strip(), v)
            if ok:
                clean_ui[str(k).strip()] = val

    pol = get_network_policy()
    raw_net = raw.get("network") if isinstance(raw.get("network"), dict) else {}
    raw_sources = raw_net.get("enabled_sources") if isinstance(raw_net.get("enabled_sources"), dict) else pol.get("enabled_sources", {})
    clean_sources = {src: bool(raw_sources.get(src, True)) for src in ALL_ONLINE_SOURCES}
    offline_mode = bool(raw_net.get("offline_mode", pol.get("offline_mode", False)))

    norm_app = normalize_app_settings(raw.get("app"))
    clean_app = {
        "close_to_tray": norm_app["close_to_tray"],
        "start_minimized_to_tray": norm_app["start_minimized_to_tray"],
    }

    norm_ab = normalize_auto_backup_config(raw.get("auto_backup"))
    clean_ab = {
        "enabled": bool(norm_ab.get("enabled", False)),
        "interval_hours": int(norm_ab.get("interval_hours", 24)),
        "keep_count": int(norm_ab.get("keep_count", 5)),
        "include_all_covers": bool(norm_ab.get("include_all_covers", False)),
    }

    return {
        "format": APP_SETTINGS_FORMAT,
        "version": APP_SETTINGS_VERSION,
        "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "ui": clean_ui,
        "network": {
            "offline_mode": offline_mode,
            "enabled_sources": clean_sources,
        },
        "app": clean_app,
        "auto_backup": clean_ab,
    }


def apply_portable_app_settings(
    raw_doc: Dict[str, Any],
    config_path: Path = APP_CONFIG_PATH,
) -> Tuple[List[str], List[str]]:
    """
    Валидирует и применяет переносимые настройки приложения поверх локального `app_config.json`.
    Строго сохраняет локальные секреты (`ra_api_key` / DPAPI-блобы), `window`,
    локальные пути авто-бэкапа (`target_dir`, `last_*`) и `app.autostart`.
    Возвращает `(applied_sections, warnings)`.
    """
    if not isinstance(raw_doc, dict):
        raise ValueError("Корневой элемент JSON настроек должен быть объектом {...}.")

    if "format" in raw_doc:
        if raw_doc.get("format") != APP_SETTINGS_FORMAT:
            raise ValueError("Неподдерживаемый формат файла настроек приложения.")
        try:
            ver = int(raw_doc.get("version") or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError("Некорректная версия файла настроек приложения.") from exc
        if ver != APP_SETTINGS_VERSION:
            raise ValueError(f"Неподдерживаемая версия файла настроек: {ver}.")

    portable_keys = ("ui", "network", "app", "auto_backup")
    if not any(isinstance(raw_doc.get(k), dict) for k in portable_keys):
        raise ValueError("Файл не содержит ни одной секции настроек приложения (ui, network, app, auto_backup).")

    updates, applied_sections, warnings = extract_portable_app_config_updates(raw_doc)
    if not applied_sections:
        raise ValueError("В файле не найдено допустимых параметров для импорта.")

    ui_updates = updates.get("ui")
    app_updates = updates.get("app")
    ab_updates = updates.get("auto_backup")
    net_payload: Dict[str, Any] = updates.get("network") or {}

    if ui_updates is not None or app_updates or ab_updates:
        with _CONFIG_LOCK:
            data = _read_config_dict_unlocked(config_path)
            if ui_updates is not None:
                data["ui"] = ui_updates
            if app_updates:
                cur_app = normalize_app_settings(data.get("app"))
                cur_app.update(app_updates)
                data["app"] = cur_app
            if ab_updates:
                cur_ab = normalize_auto_backup_config(data.get("auto_backup"))
                cur_ab.update(ab_updates)
                data["auto_backup"] = normalize_auto_backup_config(cur_ab)
            write_config_atomic(config_path, data)

    if net_payload:
        save_network_policy(net_payload, config_path=config_path)

    return applied_sections, warnings

"""Санитизация и умное слияние данных при импорте/экспорте .zip-бэкапов (слой library)."""

from __future__ import annotations

import json
import shutil
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from tracker.io_utils import (
    atomic_write_json,
    atomic_write_bytes,
    has_symlink_in_path,
    invalidate_timeline_cache,
    iter_jsonl_records,
    read_jsonl_records_strict,
    loads_json_bounded,
    read_bytes_bounded,
    read_json_file_bounded,
)
from tracker.models import PROFILE_JSON_MAX_BYTES, PROFILE_JSON_MAX_DEPTH, sanitize_profile_dict

from .auto_backup import normalize_auto_backup_config
from .models import (
    is_safe_launch_uri,
    is_safe_local_dir_path,
    is_safe_local_executable_path,
)
from .network import ALL_ONLINE_SOURCES
from .secrets import CONFIG_SECRET_KEYS as _CONFIG_SECRET_KEYS

__all__ = [
    "APP_SETTINGS_DEFAULTS",
    "BACKUP_MAX_ENTRY_BYTES",
    "normalize_app_settings",
    "extract_portable_app_config_updates",
    "sanitize_ui_pref",
    "APP_CONFIG_JSON_MAX_BYTES",
    "META_JSON_MAX_BYTES",
    "META_JSON_MAX_DEPTH",
    "GAME_JSON_MAX_BYTES",
    "GAME_JSON_MAX_DEPTH",
    "sanitize_app_config_bytes_for_backup",
    "merge_preserved_secrets_into_config_bytes",
    "merge_portable_app_config_bytes",
    "merge_timeline_bytes",
    "merge_annotations_bytes",
    "merge_achievements_bytes",
    "merge_game_directories",
    "_sanitize_imported_meta_bytes",
    "_sanitize_imported_profile_bytes",
    "_sanitize_imported_achievements_bytes",
    "_sanitize_imported_game_file_bytes",
]

BACKUP_MAX_ENTRY_BYTES = 64 * 1024 * 1024  # 64 МиБ на один файл
# Тот же потолок, что у чтения лаунчера (launcher.config.CONFIG_MAX_BYTES).
# Документ больше этого размера лаунчер видит как пустой и следующей записью затирает ключ.
APP_CONFIG_JSON_MAX_BYTES = 2 * 1024 * 1024
_APP_CONFIG_JSON_MAX_DEPTH = 16
# Те же потолки, что у чтения библиотеки. Документ, который она не откроет, в каталог не пишется.
META_JSON_MAX_BYTES = 4 * 1024 * 1024
META_JSON_MAX_DEPTH = 24
# annotations.json и achievements.json: GameLibraryManager._read_json_file_safe.
# Больше или глубже читатель не открывает и увозит файл в .json.bak.
GAME_JSON_MAX_BYTES = 16 * 1024 * 1024
GAME_JSON_MAX_DEPTH = 32
_CONFIG_PARSE_REFUSAL = (
    "app_config.json не разобран: секреты не очищаются и файл не записывается"
)
APP_SETTINGS_DEFAULTS: Dict[str, bool] = {
    "close_to_tray": False,
    "start_minimized_to_tray": False,
    "autostart": False,
    "manual_tracking_enabled": False,
}


def normalize_app_settings(raw: Any) -> Dict[str, bool]:
    """Нормализует секцию `app` конфигурации приложения (единая реализация для backup_merge.py и config.py)."""
    src = raw if isinstance(raw, dict) else {}
    return {
        "close_to_tray": bool(src.get("close_to_tray", APP_SETTINGS_DEFAULTS["close_to_tray"])),
        "start_minimized_to_tray": bool(
            src.get("start_minimized_to_tray", APP_SETTINGS_DEFAULTS["start_minimized_to_tray"])
        ),
        "autostart": bool(src.get("autostart", APP_SETTINGS_DEFAULTS["autostart"])),
        "manual_tracking_enabled": bool(
            src.get("manual_tracking_enabled", APP_SETTINGS_DEFAULTS["manual_tracking_enabled"])
        ),
    }


def extract_portable_app_config_updates(
    raw_doc: Dict[str, Any],
) -> Tuple[Dict[str, Any], List[str], List[str]]:
    """
    Извлекает и валидирует переносимые обновления секций `ui`, `network`, `app`, `auto_backup`
    (без секретов, `window`, локальных путей `target_dir`/`last_*` и `app.autostart`).
    Возвращает `(updates, applied_sections, warnings)`.
    """
    updates: Dict[str, Any] = {}
    applied_sections: List[str] = []
    warnings: List[str] = []

    if isinstance(raw_doc.get("ui"), dict):
        clean_ui: Dict[str, Any] = {}
        for k, v in raw_doc["ui"].items():
            ks = str(k or "").strip()
            ok, val = sanitize_ui_pref(ks, v)
            if ok:
                clean_ui[ks] = val
            elif ks:
                warnings.append(f"Некорректная настройка UI '{ks}' пропущена.")
        updates["ui"] = clean_ui
        applied_sections.append("ui")

    if isinstance(raw_doc.get("app"), dict):
        raw_app = raw_doc["app"]
        app_updates: Dict[str, bool] = {}
        for k in ("close_to_tray", "start_minimized_to_tray"):
            if k in raw_app:
                app_updates[k] = bool(raw_app[k])
        if raw_app.get("autostart"):
            warnings.append("Автозапуск при входе в систему не переносится из файла настроек.")
        if app_updates:
            updates["app"] = app_updates
            applied_sections.append("app")

    if isinstance(raw_doc.get("auto_backup"), dict):
        raw_ab = raw_doc["auto_backup"]
        ab_updates: Dict[str, Any] = {}
        for k in ("enabled", "interval_hours", "keep_count", "include_all_covers"):
            if k in raw_ab:
                ab_updates[k] = raw_ab[k]
        if str(raw_ab.get("target_dir") or "").strip():
            warnings.append("Локальный путь папки авто-бэкапа не переносится между ПК.")
        if ab_updates:
            updates["auto_backup"] = ab_updates
            applied_sections.append("auto_backup")

    if isinstance(raw_doc.get("network"), dict):
        raw_net = raw_doc["network"]
        net_updates: Dict[str, Any] = {}
        if "offline_mode" in raw_net:
            net_updates["offline_mode"] = bool(raw_net["offline_mode"])
        if isinstance(raw_net.get("enabled_sources"), dict):
            net_updates["enabled_sources"] = {
                src: bool(raw_net["enabled_sources"][src])
                for src in ALL_ONLINE_SOURCES
                if src in raw_net["enabled_sources"]
            }
        for sk in _CONFIG_SECRET_KEYS:
            if str(raw_net.get(sk) or "").strip():
                warnings.append(f"Секретный ключ '{sk}' из импорта проигнорирован в целях безопасности.")
        if net_updates:
            updates["network"] = net_updates
            applied_sections.append("network")

    return updates, applied_sections, warnings


def sanitize_ui_pref(key: str, value: Any) -> Tuple[bool, Any]:
    """Валидирует и нормализует отдельную настройку UI (единая реализация для config.py и backup_merge.py)."""
    k = str(key or "").strip()
    if k == "sidebar_width":
        try:
            return True, max(220, min(460, int(round(float(value)))))
        except (TypeError, ValueError):
            return False, None
    if k == "lib_filters":
        if not isinstance(value, dict):
            return False, None
        return True, {
            "stores": [str(x) for x in (value.get("stores") or []) if isinstance(x, str)],
            "states": [str(x) for x in (value.get("states") or []) if isinstance(x, str)],
            "genres": [str(x) for x in (value.get("genres") or []) if isinstance(x, str)],
            "statuses": [str(x) for x in (value.get("statuses") or []) if isinstance(x, str)],
            "tags": [str(x) for x in (value.get("tags") or []) if isinstance(x, str)],
        }
    if k == "lib_sort":
        allowed = {"title", "recent", "playtime", "store_time", "size", "rating", "deaths", "added"}
        sv = str(value or "title").strip()
        return (True, sv) if sv in allowed else (False, None)
    if k == "lib_sort_dir":
        dv = str(value or "asc").strip().lower()
        return (True, dv) if dv in ("asc", "desc") else (False, None)
    if k == "ach_sort":
        allowed = {"default", "name", "rarity", "unlocked_at", "status", "progress"}
        sv = str(value or "default").strip()
        return (True, sv) if sv in allowed else (False, None)
    if k == "ach_sort_dir":
        dv = str(value or "asc").strip().lower()
        return (True, dv) if dv in ("asc", "desc") else (False, None)
    return False, None


def _load_app_config_bytes(raw: bytes) -> Any:
    """Разбирает app_config.json до лимита чтения лаунчера. Ошибка не подменяется исходными байтами."""
    try:
        return loads_json_bounded(
            raw.decode("utf-8"),
            max_bytes=APP_CONFIG_JSON_MAX_BYTES,
            max_depth=_APP_CONFIG_JSON_MAX_DEPTH,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError(_CONFIG_PARSE_REFUSAL) from exc


def _dump_app_config(doc: Dict[str, Any]) -> bytes:
    """Сериализует конфиг так, чтобы лаунчер смог прочитать его тем же лимитом."""
    pretty = json.dumps(doc, ensure_ascii=False, indent=2).encode("utf-8")
    if len(pretty) <= APP_CONFIG_JSON_MAX_BYTES:
        return pretty
    compact = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(compact) <= APP_CONFIG_JSON_MAX_BYTES:
        return compact
    raise ValueError(_CONFIG_PARSE_REFUSAL)


def sanitize_app_config_bytes_for_backup(raw: bytes) -> bytes:
    """Очищает чувствительные API-ключи и токены из app_config.json перед упаковкой в .zip.

    Непустые CONFIG_SECRET_KEYS становятся "". Если документ не разбирается
    (глубина больше 16, битый JSON, не объект), исходные байты не возвращаются.
    """
    doc = _load_app_config_bytes(raw)
    if not isinstance(doc, dict):
        raise ValueError(_CONFIG_PARSE_REFUSAL)
    changed = False
    out = dict(doc)
    net = doc.get("network")
    if isinstance(net, dict):
        net_copy = dict(net)
        for secret_key in _CONFIG_SECRET_KEYS:
            if secret_key in net_copy and net_copy[secret_key]:
                net_copy[secret_key] = ""
                changed = True
        if changed:
            out["network"] = net_copy
    ab = doc.get("auto_backup")
    if isinstance(ab, dict):
        ab_copy = dict(ab)
        ab_changed = False
        for k, reset_val in (("target_dir", ""), ("last_archive_path", ""), ("last_run_at", ""), ("last_run_ts", 0.0)):
            if k in ab_copy and ab_copy[k] != reset_val:
                ab_copy[k] = reset_val
                ab_changed = True
        if ab_changed:
            out["auto_backup"] = ab_copy
            changed = True
    app_sec = doc.get("app")
    if isinstance(app_sec, dict) and app_sec.get("autostart"):
        app_copy = dict(app_sec)
        app_copy["autostart"] = False
        out["app"] = app_copy
        changed = True
    if not changed:
        return raw
    return _dump_app_config(out)


def merge_preserved_secrets_into_config_bytes(existing_config_path: Path, incoming_bytes: bytes) -> bytes:
    """Сохраняет локальные API-ключи при восстановлении app_config.json, если в бэкапе они пусты.

    Локальный keychain: или dpapi: возвращается только когда во входящем значении пусто.
    Если входящий документ не разбирается, исходные байты не возвращаются.
    """
    if not existing_config_path.is_file():
        loaded = _load_app_config_bytes(incoming_bytes)
        if not isinstance(loaded, dict):
            raise ValueError(_CONFIG_PARSE_REFUSAL)
        return incoming_bytes
    try:
        ex_raw = read_bytes_bounded(existing_config_path, APP_CONFIG_JSON_MAX_BYTES).decode("utf-8")
        existing = _load_app_config_bytes(ex_raw.encode("utf-8"))
        incoming = _load_app_config_bytes(incoming_bytes)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError(_CONFIG_PARSE_REFUSAL) from exc
    if not isinstance(existing, dict) or not isinstance(incoming, dict):
        raise ValueError(_CONFIG_PARSE_REFUSAL)
    changed = False
    out = dict(incoming)
    ex_net = existing.get("network")
    if isinstance(ex_net, dict):
        inc_net = dict(incoming.get("network") or {}) if isinstance(incoming.get("network"), dict) else {}
        net_changed = False
        for secret_key in _CONFIG_SECRET_KEYS:
            ex_val = str(ex_net.get(secret_key) or "").strip()
            inc_val = str(inc_net.get(secret_key) or "").strip()
            if ex_val and not inc_val:
                inc_net[secret_key] = ex_val
                net_changed = True
        if net_changed:
            out["network"] = inc_net
            changed = True
    ex_ab = existing.get("auto_backup")
    if isinstance(ex_ab, dict):
        inc_ab = dict(incoming.get("auto_backup") or {}) if isinstance(incoming.get("auto_backup"), dict) else {}
        if str(ex_ab.get("target_dir") or "").strip() and not str(inc_ab.get("target_dir") or "").strip():
            for k in ("target_dir", "last_archive_path", "last_run_at", "last_run_ts"):
                if k in ex_ab:
                    inc_ab[k] = ex_ab[k]
            out["auto_backup"] = inc_ab
            changed = True
    ex_app = existing.get("app")
    if isinstance(ex_app, dict) and ex_app.get("autostart"):
        inc_app = dict(incoming.get("app") or {}) if isinstance(incoming.get("app"), dict) else {}
        if not inc_app.get("autostart"):
            inc_app["autostart"] = True
            out["app"] = inc_app
            changed = True
    if not changed:
        return incoming_bytes
    return _dump_app_config(out)


def merge_portable_app_config_bytes(existing_config_path: Path, incoming_bytes: bytes) -> bytes:
    """
    Применяет переносимые секции app_config.json (ui, network без секретов,
    app без autostart, auto_backup без путей и истории запусков) поверх локального конфига,
    сохраняя window, секреты (включая DPAPI-блобы), target_dir и autostart получателя.
    """
    safe_incoming = sanitize_app_config_bytes_for_backup(incoming_bytes)
    incoming = _load_app_config_bytes(safe_incoming)
    if not isinstance(incoming, dict):
        raise ValueError(_CONFIG_PARSE_REFUSAL)

    existing: Dict[str, Any] = {}
    if existing_config_path.is_file():
        try:
            ex_raw = read_bytes_bounded(existing_config_path, APP_CONFIG_JSON_MAX_BYTES)
            parsed_ex = _load_app_config_bytes(ex_raw)
            if isinstance(parsed_ex, dict):
                existing = parsed_ex
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            existing = {}

    out = dict(existing)
    updates, _applied, _warnings = extract_portable_app_config_updates(incoming)

    if "ui" in updates:
        out["ui"] = updates["ui"]

    if "network" in updates:
        merged_net = dict(existing.get("network")) if isinstance(existing.get("network"), dict) else {}
        merged_net.update(updates["network"])
        out["network"] = merged_net

    if "app" in updates:
        merged_app = normalize_app_settings(existing.get("app"))
        merged_app.update(updates["app"])
        out["app"] = merged_app

    if "auto_backup" in updates:
        merged_ab = normalize_auto_backup_config(
            existing.get("auto_backup") if isinstance(existing.get("auto_backup"), dict) else None
        )
        merged_ab.update(updates["auto_backup"])
        out["auto_backup"] = normalize_auto_backup_config(merged_ab)

    return _dump_app_config(out)


def merge_timeline_bytes(local_path: Path, incoming_bytes: bytes) -> int:
    """Объединяет две timeline.jsonl с дедупликацией записей и сортировкой по времени."""
    def _parse_incoming(raw: bytes) -> List[Dict]:
        out: List[Dict] = []
        for line in raw.decode("utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                obj = loads_json_bounded(s, max_bytes=4 * 1024 * 1024, max_depth=16)
                if isinstance(obj, dict):
                    out.append(obj)
            except (json.JSONDecodeError, ValueError):
                continue
        return out

    def _rec_key(obj: Dict) -> str:
        rtype = str(obj.get("type") or "")
        if rtype == "interval" and obj.get("start") and obj.get("end"):
            return json.dumps(
                [
                    "interval",
                    str(obj.get("start") or ""),
                    str(obj.get("end") or ""),
                    str(obj.get("state") or ""),
                    str(obj.get("proc") or obj.get("process") or ""),
                ],
                ensure_ascii=False,
                separators=(",", ":"),
            )
        return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    def _sort_key(obj: Dict) -> str:
        return str(obj.get("start") or obj.get("at") or obj.get("ts") or obj.get("time") or obj.get("end") or "")

    local_recs = read_jsonl_records_strict(local_path) if local_path.is_file() else []
    incoming_recs = _parse_incoming(incoming_bytes)

    seen: Dict[str, Dict] = {}
    for rec in local_recs:
        seen[_rec_key(rec)] = rec
    added = 0
    for rec in incoming_recs:
        k = _rec_key(rec)
        if k not in seen:
            seen[k] = rec
            added += 1

    if added > 0 or not local_path.is_file():
        merged = sorted(seen.values(), key=_sort_key)
        payload = ("\n".join(json.dumps(r, ensure_ascii=False) for r in merged) + ("\n" if merged else "")).encode("utf-8")
        atomic_write_bytes(local_path, payload)
        invalidate_timeline_cache(local_path)
    return added


def _loads_game_json_bytes(raw: bytes) -> Any:
    """Разбирает JSON в пределах читателя библиотеки. Иначе None, без подмены байт."""
    try:
        return loads_json_bounded(
            raw.decode("utf-8"),
            max_bytes=GAME_JSON_MAX_BYTES,
            max_depth=GAME_JSON_MAX_DEPTH,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None


def _read_game_json_file(path: Path) -> Any:
    """Локальный annotations/achievements, который библиотека смогла бы открыть. Иначе None."""
    try:
        raw = read_bytes_bounded(path, max_bytes=GAME_JSON_MAX_BYTES)
    except (OSError, ValueError):
        return None
    return _loads_game_json_bytes(raw)


def _write_game_json_if_readable(path: Path, data: Any) -> bool:
    """Пишет JSON, только если результат снова укладывается в лимит читателя."""
    payload = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    if len(payload) > GAME_JSON_MAX_BYTES:
        return False
    atomic_write_bytes(path, payload)
    return True


def merge_annotations_bytes(local_path: Path, incoming_bytes: bytes) -> int:
    """Объединяет annotations.json по id, не затирая файл, который библиотека уже открывает.

    Локальный документ читается теми же 16 МиБ и глубиной 32, что `_read_json_file_safe`.
    Ошибка разбора или размер сверх лимита оставляет байты на диске как есть.
    """
    if local_path.is_file():
        local_data = _read_game_json_file(local_path)
        if not isinstance(local_data, list):
            return 0
        local_list = [x for x in local_data if isinstance(x, dict)]
    else:
        local_list = []

    incoming_data = _loads_game_json_bytes(incoming_bytes)
    if not isinstance(incoming_data, list):
        return 0
    incoming_list = [x for x in incoming_data if isinstance(x, dict)]

    def _ann_key(item: Dict) -> str:
        aid = str(item.get("id") or "").strip()
        if aid:
            return f"id:{aid}"
        return json.dumps(
            [str(item.get("label") or ""), str(item.get("start") or ""), str(item.get("end") or "")],
            ensure_ascii=False,
            separators=(",", ":"),
        )

    existing_keys = {_ann_key(x) for x in local_list}
    added = 0
    for item in incoming_list:
        k = _ann_key(item)
        if k not in existing_keys:
            local_list.append(item)
            existing_keys.add(k)
            added += 1

    if added > 0 or not local_path.is_file():
        if not _write_game_json_if_readable(local_path, local_list):
            return 0
    return added


def merge_achievements_bytes(local_path: Path, incoming_bytes: bytes) -> int:
    """Умно объединяет achievements.json по id/name без потери ручного прогресса, заметок и кастомных ачивок.

    Локальный каталог читается теми же 16 МиБ и глубиной 32, что библиотека.
    Файл, который она открывает, из-за более тесного лимита слияния не подменяется архивом.
    """
    incoming_doc = _loads_game_json_bytes(incoming_bytes)
    if not isinstance(incoming_doc, dict):
        return 0
    incoming_items = [x for x in (incoming_doc.get("items") or []) if isinstance(x, dict)]
    game_dir = local_path.parent

    if not local_path.is_file():
        try:
            sanitized = _sanitize_imported_achievements_bytes(incoming_bytes, game_dir=game_dir)
        except ValueError:
            return 0
        if len(sanitized) > GAME_JSON_MAX_BYTES:
            return 0
        atomic_write_bytes(local_path, sanitized)
        return len(incoming_items)

    local_doc = _read_game_json_file(local_path)
    if not isinstance(local_doc, dict):
        return 0

    local_items = [dict(x) for x in (local_doc.get("items") or []) if isinstance(x, dict)]
    by_id: Dict[str, Dict] = {}
    by_name: Dict[str, Dict] = {}
    for it in local_items:
        iid = str(it.get("id") or "").strip().lower()
        nm = str(it.get("name") or "").strip().lower()
        if iid:
            by_id[iid] = it
        if nm:
            by_name[nm] = it

    added = 0
    changed = False

    # Метаданные каталога: дополняем, если локально пусты
    for hdr_key in ("source_mode", "source_ref", "active_source", "active_source_label", "synced_at", "note"):
        if not local_doc.get(hdr_key) and incoming_doc.get(hdr_key):
            local_doc[hdr_key] = incoming_doc[hdr_key]
            changed = True

    for inc in incoming_items:
        iid = str(inc.get("id") or "").strip().lower()
        nm = str(inc.get("name") or "").strip().lower()
        loc = (by_id.get(iid) if iid else None) or (by_name.get(nm) if nm else None)
        if loc is None:
            new_item = dict(inc)
            if new_item.get("icon_local"):
                new_item["icon_local"] = _sanitize_ach_icon_local(new_item.get("icon_local"), game_dir)
            local_items.append(new_item)
            if iid:
                by_id[iid] = new_item
            if nm:
                by_name[nm] = new_item
            added += 1
            changed = True
            continue

        # Объединяем прогресс и пользовательские поля
        for flag in ("manual_unlocked", "auto_unlocked", "unlocked", "custom", "imported"):
            if inc.get(flag) and not loc.get(flag):
                loc[flag] = True
                changed = True
        if loc.get("manual_unlocked") or loc.get("auto_unlocked"):
            if not loc.get("unlocked"):
                loc["unlocked"] = True
                changed = True

        if not loc.get("unlocked_at") and inc.get("unlocked_at") and loc.get("unlocked"):
            loc["unlocked_at"] = inc["unlocked_at"]
            changed = True

        inc_cur = inc.get("progress_current")
        loc_cur = loc.get("progress_current")
        if isinstance(inc_cur, (int, float)):
            if not isinstance(loc_cur, (int, float)) or inc_cur > loc_cur:
                loc["progress_current"] = inc_cur
                changed = True

        for meta_key in ("progress_target", "ach_type", "confidence", "user_note"):
            if not loc.get(meta_key) and inc.get(meta_key):
                loc[meta_key] = inc[meta_key]
                changed = True
        if not loc.get("icon_local") and inc.get("icon_local"):
            safe_icon = _sanitize_ach_icon_local(inc.get("icon_local"), game_dir)
            if safe_icon:
                loc["icon_local"] = safe_icon
                changed = True

    if changed:
        local_doc["items"] = local_items
        if not _write_game_json_if_readable(local_path, local_doc):
            return 0
    return added



def _load_imported_game_json(raw: bytes, *, max_bytes: int, max_depth: int, name: str) -> Dict[str, Any]:
    """Разбирает JSON игры до лимита чтения библиотеки. Ошибка не возвращает исходные байты."""
    try:
        data = loads_json_bounded(raw.decode("utf-8"), max_bytes=max_bytes, max_depth=max_depth)
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError(f"{name} не разобран и не записывается") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{name} не разобран и не записывается")
    return data


def _sanitize_imported_meta_bytes(raw: bytes, *, max_entry_bytes: int = BACKUP_MAX_ENTRY_BYTES) -> bytes:
    """Очищает небезопасные пути запуска/URI в импортированном meta.json (защита от LOLBin/UNC/file://)."""
    data = _load_imported_game_json(
        raw,
        max_bytes=min(max_entry_bytes, META_JSON_MAX_BYTES),
        max_depth=META_JSON_MAX_DEPTH,
        name="meta.json",
    )
    changed = False
    exe = str(data.get("executable_path") or "").strip()
    if exe and not is_safe_local_executable_path(exe):
        data["executable_path"] = ""
        data["launch_args"] = ""
        changed = True
    idir = str(data.get("install_dir") or "").strip()
    if idir and not is_safe_local_dir_path(idir):
        data["install_dir"] = ""
        changed = True
    luri = str(data.get("launch_uri") or "").strip()
    if luri and not is_safe_launch_uri(luri):
        data["launch_uri"] = ""
        changed = True
    if not changed:
        return raw
    return json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")


def _sanitize_imported_profile_bytes(raw: bytes, *, max_entry_bytes: int = BACKUP_MAX_ENTRY_BYTES) -> bytes:
    """Очищает абсолютные пути логов и небезопасные template_paths/log_watch.path в импортированном profile.json."""
    data = _load_imported_game_json(
        raw,
        max_bytes=min(max_entry_bytes, PROFILE_JSON_MAX_BYTES),
        max_depth=PROFILE_JSON_MAX_DEPTH,
        name="profile.json",
    )
    cleaned, changed = sanitize_profile_dict(data, strip_log_watch_path=False)
    if not changed:
        return raw
    return json.dumps(cleaned, ensure_ascii=False, indent=2).encode("utf-8")


def _sanitize_ach_icon_local(raw_val: object, game_dir: Optional[Path]) -> str:
    """Возвращает безопасный `icon_local`, только если файл реально существует внутри `assets/achievements/`."""
    val = str(raw_val or "").strip().replace("\\", "/")
    if not val or game_dir is None:
        return ""
    parts = [p for p in val.split("/") if p]
    if len(parts) != 3 or parts[0] != "assets" or parts[1] != "achievements" or parts[2] in (".", ".."):
        return ""
    cand = game_dir / parts[0] / parts[1] / parts[2]
    if cand.is_file() and not has_symlink_in_path(Path(*parts), stop_at=game_dir):
        return "/".join(parts)
    return ""


def _sanitize_imported_achievements_bytes(
    raw: bytes,
    *,
    game_dir: Optional[Path] = None,
    max_entry_bytes: int = BACKUP_MAX_ENTRY_BYTES,
) -> bytes:
    """Очищает несуществующие или небезопасные пути `icon_local` в импортированном achievements.json."""
    data = _load_imported_game_json(
        raw,
        max_bytes=min(max_entry_bytes, GAME_JSON_MAX_BYTES),
        max_depth=GAME_JSON_MAX_DEPTH,
        name="achievements.json",
    )
    items = data.get("items")
    if not isinstance(items, list):
        return raw
    changed = False
    clean_items = []
    for it in items:
        if not isinstance(it, dict):
            clean_items.append(it)
            continue
        cur_icon = it.get("icon_local")
        if cur_icon:
            safe_icon = _sanitize_ach_icon_local(cur_icon, game_dir)
            if safe_icon != cur_icon:
                it = dict(it)
                it["icon_local"] = safe_icon
                changed = True
        clean_items.append(it)
    if not changed:
        return raw
    out = dict(data)
    out["items"] = clean_items
    return json.dumps(out, ensure_ascii=False, indent=2).encode("utf-8")


def _sanitize_imported_game_file_bytes(
    fname: str, raw: bytes, *, max_entry_bytes: int = BACKUP_MAX_ENTRY_BYTES
) -> bytes:
    if fname == "meta.json":
        return _sanitize_imported_meta_bytes(raw, max_entry_bytes=max_entry_bytes)
    if fname == "profile.json":
        return _sanitize_imported_profile_bytes(raw, max_entry_bytes=max_entry_bytes)
    if fname == "achievements.json":
        return _sanitize_imported_achievements_bytes(raw, game_dir=None, max_entry_bytes=max_entry_bytes)
    if fname == "annotations.json":
        return _sanitize_imported_annotations_bytes(raw, max_entry_bytes=max_entry_bytes)
    return raw


def _sanitize_imported_annotations_bytes(
    raw: bytes, *, max_entry_bytes: int = BACKUP_MAX_ENTRY_BYTES
) -> bytes:
    """Не записывает annotations.json, который читатель библиотеки не откроет."""
    limit = min(max_entry_bytes, GAME_JSON_MAX_BYTES)
    try:
        data = loads_json_bounded(raw.decode("utf-8"), max_bytes=limit, max_depth=GAME_JSON_MAX_DEPTH)
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError("annotations.json не разобран и не записывается") from exc
    if not isinstance(data, list):
        raise ValueError("annotations.json не разобран и не записывается")
    return raw


def _extract_timeline_bounds(timeline_path: Path) -> Tuple[str, str]:
    """Возвращает (min_start, max_end) по записям timeline.jsonl в ISO-формате."""
    min_start = ""
    max_end = ""
    for rec in iter_jsonl_records(timeline_path):
        st = str(rec.get("start") or rec.get("at") or rec.get("ts") or rec.get("time") or "").strip()
        en = str(rec.get("end") or rec.get("at") or rec.get("ts") or rec.get("time") or st).strip()
        if st and (not min_start or st < min_start):
            min_start = st
        if en and (not max_end or en > max_end):
            max_end = en
    return min_start, max_end


def merge_game_directories(
    source_dir: Path,
    target_dir: Path,
    *,
    merge_achievements: bool = False,
    add_store_playtime: bool = False,
    create_demo_annotation: bool = False,
    annotation_label: str = "",
) -> Dict[str, Any]:
    """
    Атомарно переносит историю (timeline.jsonl, annotations.json и опционально achievements.json /
    store_playtime_sec) из каталога `source_dir` в `target_dir`, после чего удаляет `source_dir`.
    """
    src = Path(source_dir)
    dst = Path(target_dir)
    if not src.is_dir() or not dst.is_dir():
        raise ValueError("Каталог исходной или целевой игры не найден.")
    if has_symlink_in_path(src) or has_symlink_in_path(dst):
        raise ValueError("Символические ссылки в каталогах игр запрещены.")
    if src.resolve() == dst.resolve():
        raise ValueError("Нельзя объединить игру саму с собой.")

    src_meta_path = src / "meta.json"
    dst_meta_path = dst / "meta.json"
    src_meta = (
        read_json_file_bounded(src_meta_path, max_bytes=4 * 1024 * 1024, max_depth=24)
        if src_meta_path.is_file() and not src_meta_path.is_symlink()
        else {}
    )
    dst_meta = (
        read_json_file_bounded(dst_meta_path, max_bytes=4 * 1024 * 1024, max_depth=24)
        if dst_meta_path.is_file() and not dst_meta_path.is_symlink()
        else {}
    )
    if not isinstance(src_meta, dict):
        src_meta = {}
    if not isinstance(dst_meta, dict):
        dst_meta = {}

    dst_proc = str(dst_meta.get("process_name") or "").strip()

    timeline_added = 0
    min_start = ""
    max_end = ""
    src_tl = src / "timeline.jsonl"
    if src_tl.is_file() and not src_tl.is_symlink():
        if create_demo_annotation:
            min_start, max_end = _extract_timeline_bounds(src_tl)
        src_tl_bytes = read_bytes_bounded(src_tl, max_bytes=BACKUP_MAX_ENTRY_BYTES)
        if dst_proc:
            rebound_lines: List[str] = []
            for raw_line in src_tl_bytes.decode("utf-8", errors="replace").splitlines():
                s = raw_line.strip()
                if not s:
                    continue
                try:
                    rec = loads_json_bounded(s, max_bytes=4 * 1024 * 1024, max_depth=16)
                except (json.JSONDecodeError, ValueError):
                    continue
                if isinstance(rec, dict):
                    if "proc" in rec:
                        rec["proc"] = dst_proc
                    if "process" in rec or "proc" not in rec:
                        rec["process"] = dst_proc
                    rebound_lines.append(json.dumps(rec, ensure_ascii=False))
            src_tl_bytes = ("\n".join(rebound_lines) + ("\n" if rebound_lines else "")).encode("utf-8")
        timeline_added = merge_timeline_bytes(dst / "timeline.jsonl", src_tl_bytes)

    annotations_added = 0
    src_ann = src / "annotations.json"
    if src_ann.is_file() and not src_ann.is_symlink():
        src_ann_bytes = read_bytes_bounded(src_ann, max_bytes=BACKUP_MAX_ENTRY_BYTES)
        if dst_proc:
            try:
                parsed_anns = loads_json_bounded(src_ann_bytes.decode("utf-8", errors="replace"), max_bytes=BACKUP_MAX_ENTRY_BYTES, max_depth=24)
            except (json.JSONDecodeError, ValueError):
                parsed_anns = None
            if isinstance(parsed_anns, list):
                rebound_anns = []
                for item in parsed_anns:
                    if isinstance(item, dict):
                        upd = dict(item)
                        upd["process"] = dst_proc
                        rebound_anns.append(upd)
                src_ann_bytes = json.dumps(rebound_anns, ensure_ascii=False).encode("utf-8")
        annotations_added += merge_annotations_bytes(dst / "annotations.json", src_ann_bytes)

    demo_ann_created = False
    if create_demo_annotation and min_start and max_end and max_end > min_start:
        lbl = str(annotation_label or src_meta.get("title") or "Demo").strip()[:80] or "Demo"
        ann_item = {
            "id": uuid.uuid4().hex[:10],
            "process": str(dst_meta.get("process_name") or ""),
            "label": lbl,
            "parent_id": None,
            "active": False,
            "start": min_start,
            "end": max_end,
            "segments": [{"start": min_start, "end": max_end}],
            "is_test": False,
        }
        ann_bytes = json.dumps([ann_item], ensure_ascii=False).encode("utf-8")
        if merge_annotations_bytes(dst / "annotations.json", ann_bytes) > 0:
            annotations_added += 1
            demo_ann_created = True

    achievements_added = 0
    if merge_achievements:
        src_ach = src / "achievements.json"
        if src_ach.is_file() and not src_ach.is_symlink():
            src_ach_bytes = read_bytes_bounded(src_ach, max_bytes=BACKUP_MAX_ENTRY_BYTES)
            achievements_added = merge_achievements_bytes(dst / "achievements.json", src_ach_bytes)

    meta_changed = False
    src_lp = str(src_meta.get("last_played") or "").strip()
    dst_lp = str(dst_meta.get("last_played") or "").strip()
    if src_lp and src_lp > dst_lp:
        dst_meta["last_played"] = src_lp
        meta_changed = True

    added_sp = 0.0
    if add_store_playtime:
        try:
            src_sp = max(0.0, float(src_meta.get("store_playtime_sec") or 0.0))
        except (TypeError, ValueError):
            src_sp = 0.0
        if src_sp > 0.0:
            try:
                cur_sp = max(0.0, float(dst_meta.get("store_playtime_sec") or 0.0))
            except (TypeError, ValueError):
                cur_sp = 0.0
            dst_meta["store_playtime_sec"] = cur_sp + src_sp
            added_sp = src_sp
            meta_changed = True

    if meta_changed and dst_meta:
        atomic_write_json(dst_meta_path, dst_meta)

    invalidate_timeline_cache(dst / "timeline.jsonl")
    shutil.rmtree(src)

    return {
        "ok": True,
        "timeline_records_added": timeline_added,
        "annotations_added": annotations_added,
        "achievements_added": achievements_added,
        "demo_annotation_created": demo_ann_created,
        "store_playtime_added_sec": added_sp,
    }

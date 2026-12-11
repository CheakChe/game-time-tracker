"""
Потокобезопасное чтение и атомарная запись конфигурации лаунчера (app_config.json).

Единый слой хранения секций:
- `window`  — геометрия окна (width, height, x, y, maximized, fullscreen);
- `ui`      — настройки интерфейса (sidebar_width, lib_filters, lib_sort, lib_sort_dir);
- `network` — сетевая политика (offline_mode, enabled_sources, ra_api_key).
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Callable, Dict, Tuple

from launcher.runtime import APP_CONFIG_PATH, boot_log
from library.network import get_network_policy, set_network_policy
from tracker.io_utils import atomic_write_json

__all__ = [
    "_CONFIG_LOCK",
    "_load_network_policy",
    "_load_ui_prefs",
    "_load_window_state",
    "_save_network_policy",
    "_save_ui_pref",
    "_save_ui_prefs",
    "_save_window_state",
    "_write_config_atomic",
    "load_network_policy",
    "load_ui_prefs",
    "load_window_state",
    "sanitize_ui_pref",
    "save_network_policy",
    "save_ui_pref",
    "save_ui_prefs",
    "save_window_state",
    "write_config_atomic",
]

_CONFIG_LOCK = threading.Lock()


def write_config_atomic(config_path: Path, data: Dict[str, Any]) -> None:
    """Атомарно записывает app_config.json через tracker.io_utils.atomic_write_json (с fsync)."""
    atomic_write_json(config_path, data, indent=2)


def _read_config_dict_unlocked(config_path: Path) -> Dict[str, Any]:
    """Читает app_config.json как dict (вызывать под _CONFIG_LOCK)."""
    if not config_path.exists():
        return {}
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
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
) -> None:
    """Атомарно обновляет одну секцию app_config.json под _CONFIG_LOCK."""
    with _CONFIG_LOCK:
        try:
            data = _read_config_dict_unlocked(config_path)
            data[section] = updater(data.get(section))
            write_config_atomic(config_path, data)
        except (OSError, TypeError, ValueError) as e:
            boot_log(f"[CONFIG] Failed to save {err_label}: {e}")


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


def sanitize_ui_pref(key: str, value: Any) -> Tuple[bool, Any]:
    """Валидирует и нормализует отдельную настройку UI."""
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
        }
    if k == "lib_sort":
        allowed = {"title", "recent", "playtime", "store_time", "size", "rating", "deaths", "added"}
        sv = str(value or "title").strip()
        return (True, sv) if sv in allowed else (False, None)
    if k == "lib_sort_dir":
        dv = str(value or "asc").strip().lower()
        return (True, dv) if dv in ("asc", "desc") else (False, None)
    return False, None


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


def load_network_policy(config_path: Path = APP_CONFIG_PATH) -> Dict[str, Any]:
    """Загружает секцию `network` из app_config.json и применяет её в library.network."""
    with _CONFIG_LOCK:
        data = _read_config_dict_unlocked(config_path)
    raw = data.get("network")
    if isinstance(raw, dict):
        return set_network_policy(
            offline_mode=raw.get("offline_mode"),
            enabled_sources=raw.get("enabled_sources") if isinstance(raw.get("enabled_sources"), dict) else None,
            ra_api_key=raw.get("ra_api_key") if isinstance(raw.get("ra_api_key"), str) else None,
        )
    return get_network_policy()


def save_network_policy(policy: Dict[str, Any], config_path: Path = APP_CONFIG_PATH) -> Dict[str, Any]:
    """Применяет сетевую политику в памяти и атомарно сохраняет её в app_config.json."""
    updated = set_network_policy(
        offline_mode=policy.get("offline_mode") if "offline_mode" in policy else None,
        enabled_sources=policy.get("enabled_sources") if isinstance(policy.get("enabled_sources"), dict) else None,
        ra_api_key=policy.get("ra_api_key") if "ra_api_key" in policy else None,
    )
    _update_config_section(config_path, "network", lambda _prev: updated, "network policy")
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

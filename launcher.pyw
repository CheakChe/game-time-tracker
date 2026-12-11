"""
Game Time Tracker — Modern Desktop Launcher (pywebview + Edge WebView2).

Точка входа для запуска из исходников (`.pyw` без консоли и без Linux-shebang).
Вся логика запуска вынесена в пакет `src/launcher/` (`launcher.main`).
"""

from __future__ import annotations

import sys
from pathlib import Path

if not getattr(sys, "frozen", False):
    _SRC_DIR = Path(__file__).resolve().parent / "src"
    if str(_SRC_DIR) not in sys.path:
        sys.path.insert(0, str(_SRC_DIR))

from launcher import (  # noqa: E402
    APP_CONFIG_PATH,
    APP_DIR,
    APP_ICON_ICO_PATH,
    APP_ICON_PNG_PATH,
    APP_VERSION,
    BASE_DIR,
    BOOT_LOG_PATH,
    BUNDLE_DIR,
    IS_FROZEN,
    UI_DIR,
    UI_HTML_PATH,
    LauncherApi,
    _acquire_single_instance,
    _apply_win32_window_icon,
    _boot_log,
    _ensure_ico_from_png,
    _focus_existing_launcher_window,
    _init_boot_logging,
    _is_win32_window_maximized,
    _load_network_policy,
    _load_ui_prefs,
    _load_window_state,
    _save_network_policy,
    _save_ui_pref,
    _save_ui_prefs,
    _save_window_state,
    _set_win32_app_id,
    _show_fatal_box,
    _start_local_asset_server,
    _write_config_atomic,
    main,
    run_self_check,
)

__all__ = [
    "APP_CONFIG_PATH",
    "APP_DIR",
    "APP_ICON_ICO_PATH",
    "APP_ICON_PNG_PATH",
    "APP_VERSION",
    "BASE_DIR",
    "BOOT_LOG_PATH",
    "BUNDLE_DIR",
    "IS_FROZEN",
    "LauncherApi",
    "UI_DIR",
    "UI_HTML_PATH",
    "_acquire_single_instance",
    "_apply_win32_window_icon",
    "_boot_log",
    "_ensure_ico_from_png",
    "_focus_existing_launcher_window",
    "_init_boot_logging",
    "_is_win32_window_maximized",
    "_load_network_policy",
    "_load_ui_prefs",
    "_load_window_state",
    "_save_network_policy",
    "_save_ui_pref",
    "_save_ui_prefs",
    "_save_window_state",
    "_set_win32_app_id",
    "_show_fatal_box",
    "_start_local_asset_server",
    "_write_config_atomic",
    "main",
    "run_self_check",
]

if __name__ == "__main__":
    main()

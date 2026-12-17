"""Единые проверки платформы.

Windows-only подсистемы (DXGI/`dxcam`, WinRT OCR, Win32-трей, реестр, DPAPI, XInput)
импортируются и запускаются только если соответствующий флаг истинен.
На macOS лаунчер поднимает окно pywebview (Cocoa) и библиотеку без этих подсистем.
"""

from __future__ import annotations

import importlib
import sys
from types import ModuleType
from typing import Dict, Optional

__all__ = [
    "IS_WINDOWS",
    "IS_MACOS",
    "IS_LINUX",
    "SUPPORTS_LIVE_TRACKING",
    "SUPPORTS_FOCUS_POLLING",
    "SUPPORTS_LAUNCHED_TIME",
    "activity_heatmap_color",
    "SUPPORTS_SYSTEM_TRAY",
    "SUPPORTS_AUTOSTART",
    "SUPPORTS_DXGI_CAPTURE",
    "SUPPORTS_WINRT_OCR",
    "SUPPORTS_DPAPI",
    "SUPPORTS_WIN32_GUI",
    "SUPPORTS_NATIVE_WINDOW",
    "SUPPORTS_MENU_BAR",
    "SUPPORTS_LOGIN_ITEM",
    "SUPPORTS_KEYCHAIN",
    "platform_capabilities",
    "import_windows_module",
]

IS_WINDOWS: bool = sys.platform == "win32"
IS_MACOS: bool = sys.platform == "darwin"
IS_LINUX: bool = sys.platform.startswith("linux")

# Живой трекинг (фокус, DXGI, OCR) завязан на Windows.
# Время, пока процесс игры запущен, считается на любой ОС через список процессов.
SUPPORTS_LIVE_TRACKING: bool = IS_WINDOWS
# Опрос фокуса: Windows и macOS отличают чистую игру от «процесс запущен».
# Linux фокус не опрашивает, поэтому календарь активности остаётся по времени запуска.
SUPPORTS_FOCUS_POLLING: bool = IS_WINDOWS or IS_MACOS
SUPPORTS_LAUNCHED_TIME: bool = True
SUPPORTS_SYSTEM_TRAY: bool = IS_WINDOWS
SUPPORTS_AUTOSTART: bool = IS_WINDOWS
SUPPORTS_DXGI_CAPTURE: bool = IS_WINDOWS
SUPPORTS_WINRT_OCR: bool = IS_WINDOWS
SUPPORTS_DPAPI: bool = IS_WINDOWS
SUPPORTS_WIN32_GUI: bool = IS_WINDOWS
# pywebview: Edge WebView2 на Windows, Cocoa на macOS.
SUPPORTS_NATIVE_WINDOW: bool = IS_WINDOWS or IS_MACOS
# Аналоги Windows-трея, HKCU Run и DPAPI. Сами флаги трея/реестра/DPAPI остаются только Windows.
SUPPORTS_MENU_BAR: bool = IS_MACOS
SUPPORTS_LOGIN_ITEM: bool = IS_MACOS
SUPPORTS_KEYCHAIN: bool = IS_MACOS


def platform_capabilities() -> Dict[str, object]:
    """Снимок возможностей текущей ОС для лаунчера и UI."""
    if IS_WINDOWS:
        os_name = "windows"
    elif IS_MACOS:
        os_name = "macos"
    elif IS_LINUX:
        os_name = "linux"
    else:
        os_name = sys.platform
    return {
        "os": os_name,
        "live_tracking": SUPPORTS_LIVE_TRACKING,
        "focus_polling": SUPPORTS_FOCUS_POLLING,
        "launched_tracking": SUPPORTS_LAUNCHED_TIME,
        "system_tray": SUPPORTS_SYSTEM_TRAY,
        "autostart": SUPPORTS_AUTOSTART,
        "dxgi_capture": SUPPORTS_DXGI_CAPTURE,
        "winrt_ocr": SUPPORTS_WINRT_OCR,
        "dpapi": SUPPORTS_DPAPI,
        "native_window": SUPPORTS_NATIVE_WINDOW,
        "menu_bar": SUPPORTS_MENU_BAR,
        "login_item": SUPPORTS_LOGIN_ITEM,
        "keychain": SUPPORTS_KEYCHAIN,
    }


def activity_heatmap_color() -> str:
    """Метрика календаря активности и рекорда дня.

    Windows и macOS опрашивают фокус и пишут чистую игру в real_play_sec.
    Без опроса фокуса календарь остаётся по времени, пока процесс был запущен.
    """
    if SUPPORTS_FOCUS_POLLING:
        return "real_play"
    return "launched"


def import_windows_module(module_name: str) -> Optional[ModuleType]:
    """Импортирует модуль только на Windows. На остальных ОС и при ошибке импорта возвращает None."""
    if not IS_WINDOWS:
        return None
    try:
        return importlib.import_module(module_name)
    except (ImportError, OSError, AttributeError):
        return None

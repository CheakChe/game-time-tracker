r"""
Инфраструктура запуска, boot-логирования и Win32-утилит слоя launcher.

Отвечает за:
- разделение путей проекта на APP_DIR/BASE_DIR (данные пользователя рядом с .exe:
  games/, logs/, app_config.json) и BUNDLE_DIR (read-only ресурсы в _internal/src/ui/
  и встроенные иконки) для корректной работы как из исходников, так и в PyInstaller;
- пошаговое логирование старта в launcher_boot.log и перенаправление stdout/stderr под pythonw.exe;
- Win32 single-instance mutex, установку AppUserModelID и иконки окна (.ico из .png),
  проверку maximized-состояния, мягкое закрытие окон через WM_CLOSE и открытие путей в ОС.
"""

from __future__ import annotations

import faulthandler
import logging
import os
import struct
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, Optional

from tracker.capture import IS_WINDOWS
from tracker.io_utils import atomic_write_bytes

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
    "LOGS_DIR",
    "SRC_DIR",
    "UI_DIR",
    "UI_HTML_PATH",
    "_acquire_single_instance",
    "_apply_win32_window_icon",
    "_boot_log",
    "_ensure_ico_from_png",
    "_focus_existing_launcher_window",
    "_init_boot_logging",
    "_is_win32_window_maximized",
    "_send_win32_wm_close",
    "_set_win32_app_id",
    "_show_fatal_box",
    "acquire_single_instance",
    "apply_win32_window_icon",
    "boot_log",
    "ensure_ico_from_png",
    "focus_existing_launcher_window",
    "get_webview_storage_dir",
    "init_boot_logging",
    "is_win32_window_maximized",
    "open_path_in_os",
    "resolve_runtime_paths",
    "send_win32_wm_close",
    "set_win32_app_id",
    "show_fatal_box",
]

APP_VERSION: str = "1.0.0"
IS_FROZEN: bool = bool(getattr(sys, "frozen", False))


def _resolve_icon_path(filename: str, app_dir: Path, bundle_dir: Path) -> Path:
    """Ищет иконку с приоритетом: пользовательская рядом с .exe -> assets/ -> встроенная в BUNDLE_DIR."""
    candidates = [
        app_dir / filename,
        app_dir / "assets" / filename,
        bundle_dir / filename,
        bundle_dir / "assets" / filename,
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return app_dir / filename


def resolve_runtime_paths(
    *,
    frozen: Optional[bool] = None,
    executable: Optional[Path | str] = None,
    meipass: Optional[Path | str] = None,
    source_file: Optional[Path | str] = None,
) -> Dict[str, Path]:
    """
    Вычисляет канонические пути приложения для source- и frozen-режимов (PyInstaller).

    - `app_dir` (`base_dir`): каталог пользовательских данных (`games/`, `logs/`, `app_config.json`).
      В frozen-режиме — папка, в которой лежит `.exe`.
    - `bundle_dir`: каталог read-only ресурсов сборки (`src/ui/`, встроенные иконки).
      В frozen-режиме — `sys._MEIPASS` (например, `_internal/` при `--onedir`).
    """
    is_frozen = IS_FROZEN if frozen is None else bool(frozen)
    if is_frozen:
        exe_path = Path(executable if executable is not None else sys.executable).resolve()
        app_dir = exe_path.parent
        raw_meipass = meipass if meipass is not None else getattr(sys, "_MEIPASS", None)
        bundle_dir = Path(raw_meipass).resolve() if raw_meipass else app_dir
    else:
        src_origin = Path(source_file if source_file is not None else __file__).resolve()
        app_dir = src_origin.parent.parent.parent
        bundle_dir = app_dir

    src_dir = bundle_dir / "src"
    ui_dir = (src_dir / "ui") if (src_dir / "ui").is_dir() else (bundle_dir / "ui")
    if not ui_dir.is_dir():
        ui_dir = src_dir / "ui"

    logs_dir = app_dir / "logs"
    return {
        "app_dir": app_dir,
        "base_dir": app_dir,
        "bundle_dir": bundle_dir,
        "src_dir": src_dir,
        "ui_dir": ui_dir,
        "ui_html_path": ui_dir / "index.html",
        "logs_dir": logs_dir,
        "boot_log_path": logs_dir / "launcher_boot.log",
        "app_config_path": app_dir / "app_config.json",
        "app_icon_ico_path": _resolve_icon_path("app_icon.ico", app_dir, bundle_dir),
        "app_icon_png_path": _resolve_icon_path("app_icon.png", app_dir, bundle_dir),
    }


_PATHS = resolve_runtime_paths()
APP_DIR: Path = _PATHS["app_dir"]
BASE_DIR: Path = _PATHS["base_dir"]
BUNDLE_DIR: Path = _PATHS["bundle_dir"]
SRC_DIR: Path = _PATHS["src_dir"]
UI_DIR: Path = _PATHS["ui_dir"]
LOGS_DIR: Path = _PATHS["logs_dir"]
UI_HTML_PATH: Path = _PATHS["ui_html_path"]
BOOT_LOG_PATH: Path = _PATHS["boot_log_path"]
APP_ICON_ICO_PATH: Path = _PATHS["app_icon_ico_path"]
APP_ICON_PNG_PATH: Path = _PATHS["app_icon_png_path"]
APP_CONFIG_PATH: Path = _PATHS["app_config_path"]

_FAULT_LOG_FH = None
_SINGLE_INSTANCE_HANDLE = None


def get_webview_storage_dir() -> Optional[Path]:
    """
    Возвращает каталог кэша Edge WebView2 вне портативной папки приложения.
    Поскольку UI не использует localStorage/cookies, вынос EBWebView в LOCALAPPDATA
    не засоряет портативную папку с .exe и не раздувает бэкапы.
    """
    if sys.platform != "win32":
        return None
    local_app_data = (os.environ.get("LOCALAPPDATA") or "").strip()
    if not local_app_data:
        return None
    target = Path(local_app_data) / "GameTimeTracker" / "WebView2"
    try:
        target.mkdir(parents=True, exist_ok=True)
        return target
    except OSError:
        return None


def boot_log(msg: str) -> None:
    """Пишет диагностическую строку в launcher_boot.log и (если доступен) в stdout."""
    line = f"[{datetime.now().strftime('%H:%M:%S.%f')[:-3]}] {msg}"
    try:
        BOOT_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with BOOT_LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
            fh.flush()
    except OSError:
        pass
    if sys.stdout is not None and sys.stdout is not _FAULT_LOG_FH:
        try:
            print(line, flush=True)
        except OSError:
            pass


def init_boot_logging() -> None:
    """Инициализирует launcher_boot.log, faulthandler и перенаправление stdout/stderr под pythonw.exe."""
    global _FAULT_LOG_FH
    try:
        BOOT_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with BOOT_LOG_PATH.open("w", encoding="utf-8"):
            pass
        _FAULT_LOG_FH = BOOT_LOG_PATH.open("a", encoding="utf-8")
        if sys.stdout is None:
            sys.stdout = _FAULT_LOG_FH
        if sys.stderr is None:
            sys.stderr = _FAULT_LOG_FH
        faulthandler.enable(file=_FAULT_LOG_FH)
    except OSError:
        pass
    try:
        logging.basicConfig(
            level=logging.DEBUG,
            format="[%(asctime)s] [%(levelname)s] %(name)s: %(message)s",
            handlers=[logging.FileHandler(BOOT_LOG_PATH, mode="a", encoding="utf-8")],
            force=True,
        )
    except OSError:
        pass
    boot_log(f"START version={APP_VERSION} frozen={IS_FROZEN} python={sys.version.splitlines()[0]} exe={sys.executable}")
    boot_log(f"APP_DIR={APP_DIR} BUNDLE_DIR={BUNDLE_DIR} CWD={os.getcwd()} UI_EXISTS={UI_HTML_PATH.exists()}")


def show_fatal_box(title: str, message: str) -> None:
    """Логирует критическую ошибку и на Windows показывает диалог MessageBoxW."""
    boot_log(f"FATAL {title}:\n{message}")
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, message[:1800], title, 0x10)
        except (OSError, AttributeError):
            pass


def open_path_in_os(target: Path) -> None:
    """Открывает файл или папку средствами ОС (Windows Explorer / xdg-open)."""
    if IS_WINDOWS or sys.platform == "win32":
        os.startfile(str(target))  # type: ignore[attr-defined]
    else:
        subprocess.Popen(["xdg-open", str(target)])


def set_win32_app_id(app_id: str = "GameTimeTracker.Launcher.1") -> None:
    """Задаёт AppUserModelID для корректной группировки и иконки на панели задач Windows."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except (OSError, AttributeError) as e:
        boot_log(f"SetCurrentProcessExplicitAppUserModelID failed: {e}")


def ensure_ico_from_png(
    png_path: Path = APP_ICON_PNG_PATH,
    ico_path: Path = APP_ICON_ICO_PATH,
) -> bool:
    """Создаёт app_icon.ico из app_icon.png (если .ico отсутствует) для Win32 LoadImageW."""
    if ico_path.exists():
        return True
    if not png_path.exists():
        return False
    if IS_FROZEN:
        try:
            ico_path.resolve().relative_to(BUNDLE_DIR.resolve())
            return False
        except ValueError:
            pass
    try:
        from PIL import Image
        img = Image.open(png_path).convert("RGBA")
        img.save(
            ico_path,
            format="ICO",
            sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
        )
        return True
    except (ImportError, OSError, ValueError):
        pass
    try:
        raw_png = png_path.read_bytes()
        if len(raw_png) < 24 or raw_png[:8] != b"\x89PNG\r\n\x1a\n":
            return False
        w = int.from_bytes(raw_png[16:20], "big")
        h = int.from_bytes(raw_png[20:24], "big")
        wb = 0 if w >= 256 else w
        hb = 0 if h >= 256 else h
        header = struct.pack("<HHH", 0, 1, 1)
        entry = struct.pack("<BBBBHHII", wb, hb, 0, 0, 1, 32, len(raw_png), 22)
        atomic_write_bytes(ico_path, header + entry + raw_png)
        return True
    except (OSError, struct.error) as e:
        boot_log(f"Failed to build ICO from PNG: {e}")
        return False


def apply_win32_window_icon(title: str, ico_path: Path = APP_ICON_ICO_PATH) -> bool:
    """Устанавливает .ico-иконку окна через Win32 WM_SETICON."""
    if sys.platform != "win32":
        return False
    if not ico_path.exists():
        ensure_ico_from_png(APP_ICON_PNG_PATH, ico_path)
    if not ico_path.exists():
        return False
    try:
        import ctypes
        user32 = ctypes.windll.user32
        hwnd = user32.FindWindowW(None, title)
        if not hwnd:
            return False
        image_icon = 1
        lr_loadfromfile = 0x0010
        lr_defaultsize = 0x0040
        wm_seticon = 0x0080
        icon_small = 0
        icon_big = 1
        hicon_big = user32.LoadImageW(0, str(ico_path), image_icon, 256, 256, lr_loadfromfile)
        if not hicon_big:
            hicon_big = user32.LoadImageW(0, str(ico_path), image_icon, 0, 0, lr_loadfromfile | lr_defaultsize)
        hicon_small = user32.LoadImageW(0, str(ico_path), image_icon, 32, 32, lr_loadfromfile) or hicon_big
        if hicon_big:
            user32.SendMessageW(hwnd, wm_seticon, icon_big, hicon_big)
        if hicon_small:
            user32.SendMessageW(hwnd, wm_seticon, icon_small, hicon_small)
        return bool(hicon_big or hicon_small)
    except (OSError, AttributeError) as e:
        boot_log(f"Failed to apply Win32 window icon: {e}")
        return False


def is_win32_window_maximized(title: str) -> Optional[bool]:
    """Проверяет, развёрнуто ли окно лаунчера на весь экран через Win32 IsZoomed."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        hwnd = ctypes.windll.user32.FindWindowW(None, title)
        if hwnd:
            return bool(ctypes.windll.user32.IsZoomed(hwnd))
    except (OSError, AttributeError):
        pass
    return None


def focus_existing_launcher_window(title: str = "Game Time Tracker") -> bool:
    """Активирует уже запущенное окно лаунчера (снимает сворачивание и выводит на передний план)."""
    if not IS_WINDOWS:
        return False
    try:
        import ctypes
        user32 = ctypes.windll.user32
        hwnd = user32.FindWindowW(None, title)
        if hwnd:
            sw_restore = 9
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, sw_restore)
            user32.SetForegroundWindow(hwnd)
            return True
    except (OSError, AttributeError):
        pass
    return False


def acquire_single_instance(title: str = "Game Time Tracker") -> bool:
    """Гарантирует максимум 1 запущенный экземпляр лаунчера. Возвращает False, если копия уже работает."""
    global _SINGLE_INSTANCE_HANDLE
    if IS_WINDOWS:
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            mutex_name = "Local\\GameTimeTrackerLauncher_SingleInstance_v1"
            handle = kernel32.CreateMutexW(None, False, mutex_name)
            last_err = kernel32.GetLastError()
            if handle and last_err == 183:  # ERROR_ALREADY_EXISTS
                try:
                    kernel32.CloseHandle(handle)
                except OSError:
                    pass
                focus_existing_launcher_window(title)
                return False
            _SINGLE_INSTANCE_HANDLE = handle
            return True
        except (OSError, AttributeError) as e:
            boot_log(f"Single-instance mutex check failed (continuing): {e}")
            return True
    else:
        try:
            import fcntl
            lock_path = APP_DIR / ".launcher.lock"
            # Lock-файл удерживается открытым через fcntl.flock; атомарная замена здесь неприменима
            fh = open(lock_path, "w", encoding="utf-8")
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                fh.close()
                return False
            fh.write(str(os.getpid()))
            fh.flush()
            _SINGLE_INSTANCE_HANDLE = fh
            return True
        except (ImportError, OSError) as e:
            boot_log(f"Single-instance flock check failed (continuing): {e}")
            return True


def send_win32_wm_close(pids: set[int]) -> int:
    """Отправляет мягкое сообщение WM_CLOSE всем видимым окнам процессов из pids."""
    if not IS_WINDOWS or not pids:
        return 0
    sent = 0
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        wm_close = 0x0010

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def _enum_cb(hwnd, _lparam):
            nonlocal sent
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value in pids and user32.IsWindowVisible(hwnd):
                user32.PostMessageW(hwnd, wm_close, 0, 0)
                sent += 1
            return True

        user32.EnumWindows(_enum_cb, 0)
    except (OSError, AttributeError) as e:
        boot_log(f"send_win32_wm_close failed: {e}")
    return sent


# Алиасы обратной совместимости
_boot_log = boot_log
_init_boot_logging = init_boot_logging
_show_fatal_box = show_fatal_box
_set_win32_app_id = set_win32_app_id
_ensure_ico_from_png = ensure_ico_from_png
_apply_win32_window_icon = apply_win32_window_icon
_is_win32_window_maximized = is_win32_window_maximized
_focus_existing_launcher_window = focus_existing_launcher_window
_acquire_single_instance = acquire_single_instance
_send_win32_wm_close = send_win32_wm_close

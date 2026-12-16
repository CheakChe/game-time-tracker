r"""
Инфраструктура запуска, boot-логирования и Win32-утилит слоя launcher.

Отвечает за:
- разделение путей проекта на APP_DIR/BASE_DIR (данные пользователя рядом с .exe:
  games/, logs/, app_config.json) и BUNDLE_DIR (read-only ресурсы в _internal/src/ui/
  и встроенные иконки) для корректной работы как из исходников, так и в PyInstaller;
- пошаговое логирование старта в launcher_boot.log и перенаправление stdout/stderr под pythonw.exe;
- Win32 single-instance mutex, установку AppUserModelID и иконки окна (.ico из .png),
  проверку maximized-состояния, мягкое закрытие окон через WM_CLOSE и открытие путей в ОС;
- на macOS повторный запуск тем же сигналом `GameTimeTracker_ShowWindow` просит уже
  открытый экземпляр показать окно и развернуть его из Dock, без записи на диск.
"""

from __future__ import annotations

import faulthandler
import logging
import os
import struct
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from tracker.platform_gate import IS_MACOS, IS_WINDOWS
from tracker.io_utils import LOG_MAX_BYTES, atomic_write_bytes, read_bytes_bounded, read_text_bounded, rotate_log_file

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
    "is_macos_window_maximized",
    "is_win32_window_maximized",
    "open_argv_for_path",
    "open_path_in_os",
    "resolve_runtime_paths",
    "send_win32_wm_close",
    "SHOW_WINDOW_SIGNAL",
    "set_win32_app_id",
    "show_fatal_box",
]

# Одно имя и для Win32 RegisterWindowMessage, и для уведомления между процессами macOS.
SHOW_WINDOW_SIGNAL: str = "GameTimeTracker_ShowWindow"

APP_VERSION: str = "1.1.0"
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


def _is_macos_app_bundle(exe_path: Path) -> bool:
    """True, если исполняемый файл лежит в `Something.app/Contents/MacOS`."""
    if exe_path.suffix:
        return False
    parts = exe_path.parts
    if "Contents" not in parts or "MacOS" not in parts:
        return False
    return any(part.endswith(".app") for part in parts)


def _frozen_user_data_dir(exe_path: Path) -> Path:
    """Папка данных frozen-сборки. Внутри `.app` это Application Support, чтобы не писать в бандл."""
    if IS_MACOS and _is_macos_app_bundle(exe_path):
        override = os.environ.get("GTT_APP_DIR", "").strip()
        if override:
            return Path(override).expanduser()
        return Path.home() / "Library" / "Application Support" / "GameTimeTracker"
    return exe_path.parent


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
      В Windows frozen-режиме — папка, в которой лежит `.exe`.
      В macOS `.app` — `~/Library/Application Support/GameTimeTracker` (не `Contents/MacOS`).
    - `bundle_dir`: каталог read-only ресурсов сборки (`src/ui/`, встроенные иконки).
      В frozen-режиме — `sys._MEIPASS` (например, `_internal/` при `--onedir`).
    """
    is_frozen = IS_FROZEN if frozen is None else bool(frozen)
    if is_frozen:
        exe_path = Path(executable if executable is not None else sys.executable).resolve()
        app_dir = _frozen_user_data_dir(exe_path)
        raw_meipass = meipass if meipass is not None else getattr(sys, "_MEIPASS", None)
        bundle_dir = Path(raw_meipass).resolve() if raw_meipass else exe_path.parent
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
_BOOT_LOG_HANDLER: Optional[logging.FileHandler] = None
_BOOT_LOG_LOCK = threading.Lock()
_SINGLE_INSTANCE_HANDLE = None


def get_webview_storage_dir() -> Optional[Path]:
    """
    Возвращает каталог кэша Edge WebView2 вне портативной папки приложения.
    Поскольку UI не использует localStorage/cookies, вынос EBWebView в LOCALAPPDATA
    не засоряет портативную папку с .exe и не раздувает бэкапы.
    """
    if not IS_WINDOWS:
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


def _rotate_boot_log_locked(max_bytes: int = LOG_MAX_BYTES) -> bool:
    """
    Безопасно ротирует BOOT_LOG_PATH под _BOOT_LOG_LOCK (с учётом Windows WinError 32):
    временно закрывает _BOOT_LOG_HANDLER и _FAULT_LOG_FH, выполняет os.replace() и переоткрывает их.
    """
    global _FAULT_LOG_FH
    try:
        if not BOOT_LOG_PATH.exists() or BOOT_LOG_PATH.stat().st_size <= max_bytes:
            return False
    except OSError:
        return False

    had_fault_fh = _FAULT_LOG_FH is not None
    redirected_stdout = had_fault_fh and (sys.stdout is _FAULT_LOG_FH)
    redirected_stderr = had_fault_fh and (sys.stderr is _FAULT_LOG_FH)

    if _BOOT_LOG_HANDLER is not None:
        try:
            _BOOT_LOG_HANDLER.acquire()
            _BOOT_LOG_HANDLER.close()
        except OSError:
            pass
        finally:
            try:
                _BOOT_LOG_HANDLER.release()
            except RuntimeError:
                pass

    if had_fault_fh and _FAULT_LOG_FH is not None:
        try:
            faulthandler.disable()
        except (OSError, RuntimeError):
            pass
        try:
            _FAULT_LOG_FH.flush()
            _FAULT_LOG_FH.close()
        except OSError:
            pass
        _FAULT_LOG_FH = None

    rotated = rotate_log_file(BOOT_LOG_PATH, max_bytes=max_bytes)

    if had_fault_fh:
        try:
            _FAULT_LOG_FH = BOOT_LOG_PATH.open("a", encoding="utf-8")
            if redirected_stdout:
                sys.stdout = _FAULT_LOG_FH
            if redirected_stderr:
                sys.stderr = _FAULT_LOG_FH
            faulthandler.enable(file=_FAULT_LOG_FH)
        except OSError:
            _FAULT_LOG_FH = None

    if _BOOT_LOG_HANDLER is not None:
        try:
            _BOOT_LOG_HANDLER.baseFilename = str(BOOT_LOG_PATH.resolve())
        except OSError:
            pass

    return rotated


def boot_log(msg: str) -> None:
    """Пишет диагностическую строку в launcher_boot.log (с ротацией 1 МБ) и (если доступен) в stdout."""
    line = f"[{datetime.now().strftime('%H:%M:%S.%f')[:-3]}] {msg}"
    with _BOOT_LOG_LOCK:
        try:
            BOOT_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
            _rotate_boot_log_locked(LOG_MAX_BYTES)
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
    """Инициализирует launcher_boot.log с ротацией (1 МБ), faulthandler и перенаправлением stdout/stderr под pythonw.exe."""
    global _FAULT_LOG_FH, _BOOT_LOG_HANDLER
    with _BOOT_LOG_LOCK:
        try:
            BOOT_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
            if _BOOT_LOG_HANDLER is not None:
                try:
                    _BOOT_LOG_HANDLER.close()
                except OSError:
                    pass
                _BOOT_LOG_HANDLER = None
            if _FAULT_LOG_FH is not None:
                try:
                    faulthandler.disable()
                except (OSError, RuntimeError):
                    pass
                try:
                    _FAULT_LOG_FH.close()
                except OSError:
                    pass
                _FAULT_LOG_FH = None
            rotate_log_file(BOOT_LOG_PATH, max_bytes=LOG_MAX_BYTES)
            _FAULT_LOG_FH = BOOT_LOG_PATH.open("a", encoding="utf-8")
            if sys.stdout is None:
                sys.stdout = _FAULT_LOG_FH
            if sys.stderr is None:
                sys.stderr = _FAULT_LOG_FH
            faulthandler.enable(file=_FAULT_LOG_FH)
        except OSError:
            pass
        try:
            _BOOT_LOG_HANDLER = logging.FileHandler(BOOT_LOG_PATH, mode="a", encoding="utf-8")
            logging.basicConfig(
                level=logging.DEBUG,
                format="[%(asctime)s] [%(levelname)s] %(name)s: %(message)s",
                handlers=[_BOOT_LOG_HANDLER],
                force=True,
            )
        except OSError:
            pass
    boot_log(f"START version={APP_VERSION} frozen={IS_FROZEN} python={sys.version.splitlines()[0]} exe={sys.executable}")
    boot_log(f"APP_DIR={APP_DIR} BUNDLE_DIR={BUNDLE_DIR} CWD={os.getcwd()} UI_EXISTS={UI_HTML_PATH.exists()}")


def _load_win32_user32() -> Any:
    """Загружает `user32` через `WinDLL(..., use_last_error=True)` с явными 64-bit сигнатурами."""
    if not IS_WINDOWS:
        raise OSError("user32 доступен только в Windows")
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    lresult_t = ctypes.c_ssize_t

    user32.MessageBoxW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
    user32.MessageBoxW.restype = ctypes.c_int

    user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.FindWindowW.restype = wintypes.HWND

    user32.LoadImageW.argtypes = [
        wintypes.HINSTANCE,
        wintypes.LPCWSTR,
        wintypes.UINT,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    user32.LoadImageW.restype = wintypes.HANDLE

    user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.SendMessageW.restype = lresult_t

    user32.IsZoomed.argtypes = [wintypes.HWND]
    user32.IsZoomed.restype = wintypes.BOOL

    user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
    user32.RegisterWindowMessageW.restype = wintypes.UINT

    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL

    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL

    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL

    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL

    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL

    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD

    return user32


def _load_win32_kernel32() -> Any:
    """Загружает `kernel32` через `WinDLL(..., use_last_error=True)` с явными 64-bit сигнатурами."""
    if not IS_WINDOWS:
        raise OSError("kernel32 доступен только в Windows")
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    return kernel32


def _load_win32_shell32() -> Any:
    """Загружает `shell32` через `WinDLL(..., use_last_error=True)` с явной сигнатурой AppUserModelID."""
    if not IS_WINDOWS:
        raise OSError("shell32 доступен только в Windows")
    import ctypes
    from ctypes import wintypes

    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [wintypes.LPCWSTR]
    shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long
    return shell32


def show_fatal_box(title: str, message: str) -> None:
    """Логирует критическую ошибку и на Windows показывает диалог MessageBoxW."""
    boot_log(f"FATAL {title}:\n{message}")
    if IS_WINDOWS:
        try:
            user32 = _load_win32_user32()
            user32.MessageBoxW(0, message[:1800], title, 0x10)
        except (OSError, AttributeError):
            pass


def _is_launchable_bundle_dir(target: Path) -> bool:
    """Каталог, который `open` запустил бы как приложение, а не показал в Finder."""
    try:
        if not target.is_dir():
            return False
        if target.name.lower().endswith(".app"):
            return True
        return (target / "Contents" / "Info.plist").is_file()
    except OSError:
        return False


def open_argv_for_path(target: Path, platform_name: str | None = None) -> list[str]:
    """Аргументы открытия пути. Для бандла macOS это `open -R`: Finder, не запуск.

    Путь на macOS абсолютный: имя `-Game.app` не становится флагом `open`.
    На Windows список пустой: там используется `os.startfile`.
    """
    if platform_name is None:
        if IS_MACOS:
            name = "darwin"
        elif IS_WINDOWS:
            name = "win32"
        else:
            name = "linux"
    else:
        name = platform_name
    if name == "darwin":
        # absolute(), не resolve(): симлинк `.app` остаётся собой и уходит в `-R`.
        shown = target if target.is_absolute() else target.absolute()
        text = str(shown)
        if _is_launchable_bundle_dir(target):
            return ["open", "-R", text]
        return ["open", text]
    text = str(target)
    if name == "win32":
        return []
    return ["xdg-open", text]


def open_path_in_os(target: Path) -> None:
    """Открывает файл или папку средствами ОС (Windows Explorer / macOS Finder / xdg-open).

    Каталог `.app` на macOS показывается в Finder и не запускается.
    """
    if IS_WINDOWS:
        os.startfile(str(target))  # type: ignore[attr-defined]
        return
    subprocess.Popen(open_argv_for_path(target))


def set_win32_app_id(app_id: str = "GameTimeTracker.Launcher.1") -> None:
    """Задаёт AppUserModelID для корректной группировки и иконки на панели задач Windows."""
    if not IS_WINDOWS:
        return
    try:
        shell32 = _load_win32_shell32()
        shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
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
        import io
        from PIL import Image
        img = Image.open(png_path).convert("RGBA")
        buf = io.BytesIO()
        img.save(
            buf,
            format="ICO",
            sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
        )
        atomic_write_bytes(ico_path, buf.getvalue())
        return True
    except (ImportError, OSError, ValueError):
        pass
    try:
        raw_png = read_bytes_bounded(png_path, max_bytes=16 * 1024 * 1024)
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
    if not IS_WINDOWS:
        return False
    if not ico_path.exists():
        ensure_ico_from_png(APP_ICON_PNG_PATH, ico_path)
    if not ico_path.exists():
        return False
    try:
        user32 = _load_win32_user32()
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


# pywebview 6.2.1 maximize() ставит setFrame с (0, 0); AppKit иногда сдвигает кадр на 1 пункт.
_MACOS_FRAME_SLACK = 2.0


def _cocoa_rect_parts(rect: Any) -> Optional[tuple[float, float, float, float]]:
    """(x, y, width, height) кадра Cocoa. None, если прямоугольник не прочитан."""
    try:
        return (
            float(rect.origin.x),
            float(rect.origin.y),
            float(rect.size.width),
            float(rect.size.height),
        )
    except (AttributeError, TypeError, ValueError):
        return None


def _cocoa_parts_close(
    left: tuple[float, float, float, float],
    right: tuple[float, float, float, float],
    slack: float = _MACOS_FRAME_SLACK,
) -> bool:
    """Оба кадра почти совпадают и не вырождены."""
    if left[2] <= 1 or left[3] <= 1:
        return False
    return all(abs(a - b) <= slack for a, b in zip(left, right))


def _cocoa_covers(
    outer: tuple[float, float, float, float],
    inner: tuple[float, float, float, float],
    slack: float = _MACOS_FRAME_SLACK,
) -> bool:
    """outer накрывает inner с допуском slack."""
    ox, oy, ow, oh = outer
    ix, iy, iw, ih = inner
    return (
        ox <= ix + slack
        and oy <= iy + slack
        and ox + ow >= ix + iw - slack
        and oy + oh >= iy + ih - slack
    )


def _cocoa_inside(
    inner: tuple[float, float, float, float],
    outer: tuple[float, float, float, float],
    slack: float = _MACOS_FRAME_SLACK,
) -> bool:
    """inner лежит внутри outer с допуском slack."""
    ix, iy, iw, ih = inner
    ox, oy, ow, oh = outer
    return (
        ix >= ox - slack
        and iy >= oy - slack
        and ix + iw <= ox + ow + slack
        and iy + ih <= oy + oh + slack
    )


def _macos_frame_is_launcher_maximized(window: Any) -> Optional[bool]:
    """True, если кадр — тот, что включает pywebview 6.2.1 `maximize()`.

    Это `setFrame` на весь экран с `(0, 0)`, не zoom и не fullscreen.
    AppKit часто ужимает такой кадр до `visibleFrame`: оба варианта развёрнуты.
    None — кадр или экран прочитать не удалось, False — окно меньше экрана.
    """
    try:
        frame = _cocoa_rect_parts(window.frame())
        screen = window.screen()
    except (OSError, AttributeError, TypeError, ValueError):
        return None
    if screen is None or frame is None:
        return None
    try:
        screen_frame = _cocoa_rect_parts(screen.frame())
    except (OSError, AttributeError, TypeError, ValueError):
        return None
    if screen_frame is None:
        return None
    visible: Optional[tuple[float, float, float, float]] = None
    try:
        visible = _cocoa_rect_parts(screen.visibleFrame())
    except (OSError, AttributeError, TypeError, ValueError):
        visible = None
    if _cocoa_parts_close(frame, screen_frame):
        return True
    if visible is not None and _cocoa_parts_close(frame, visible):
        return True
    # До ужатия AppKit maximize() передаёт именно (0, 0) и размер экрана.
    if _cocoa_parts_close(frame, (0.0, 0.0, screen_frame[2], screen_frame[3])):
        return True
    if visible is not None and _cocoa_covers(frame, visible) and _cocoa_inside(frame, screen_frame):
        return True
    return False


def is_macos_window_maximized() -> Optional[bool]:
    """True, если окно этого процесса развёрнуто так же, как его включает лаунчер.

    Канон — zoom (`isZoomed`) или маска полноэкранного режима, плюс кадр
    `maximize()` pywebview 6.2.1: `setFrame` на весь экран с `(0, 0)`.
    Событие при этом `resized`, не `maximized`.

    None — AppKit не ответил. Вызывающий тогда не затирает сохранённый maximized:
    `restored` от `deminiaturize_` приходит и когда окно всё ещё развёрнуто.
    """
    if not IS_MACOS:
        return None
    try:
        import AppKit
    except ImportError as exc:
        boot_log(f"AppKit недоступен, состояние окна не прочитано: {exc}")
        return None
    ns_app = AppKit.NSApp
    app = ns_app() if callable(ns_app) else ns_app
    if app is None:
        return None
    try:
        windows = list(app.windows() or [])
    except (OSError, AttributeError, TypeError) as exc:
        boot_log(f"Не удалось прочитать окна для maximized: {type(exc).__name__}")
        return None
    fullscreen_mask = int(getattr(AppKit, "NSWindowStyleMaskFullScreen", 1 << 14) or (1 << 14))
    saw_window = False
    for window in windows:
        try:
            zoomed = bool(window.isZoomed())
        except (OSError, AttributeError, TypeError, ValueError):
            zoomed = False
        if zoomed:
            return True
        try:
            mask = int(window.styleMask())
        except (OSError, AttributeError, TypeError, ValueError):
            mask = None
        if mask is not None:
            saw_window = True
            if mask & fullscreen_mask:
                return True
        frame_max = _macos_frame_is_launcher_maximized(window)
        if frame_max is True:
            return True
        if frame_max is False:
            saw_window = True
    return False if saw_window else None


def is_win32_window_maximized(title: str) -> Optional[bool]:
    """Проверяет, развёрнуто ли окно лаунчера на весь экран через Win32 IsZoomed."""
    if not IS_WINDOWS:
        return None
    try:
        user32 = _load_win32_user32()
        hwnd = user32.FindWindowW(None, title)
        if hwnd:
            return bool(user32.IsZoomed(hwnd))
    except (OSError, AttributeError):
        pass
    return None


def _on_appkit_main_thread() -> bool:
    """True на главном потоке. Если AppKit ещё не импортирован — считаем текущий поток главным."""
    try:
        from Foundation import NSThread

        return bool(NSThread.isMainThread())
    except (ImportError, OSError, AttributeError, TypeError):
        return True


def _raise_own_macos_windows_now() -> bool:
    """Разворачивает окна этого процесса из Dock. `sharedApplication` не вызывает и на диск не пишет."""
    try:
        from AppKit import NSApp
    except ImportError as exc:
        boot_log(f"AppKit недоступен, свёрнутое окно не развёрнуто: {exc}")
        return False
    app = NSApp() if callable(NSApp) else NSApp
    if app is None:
        return False
    try:
        windows = list(app.windows() or [])
    except (OSError, AttributeError, TypeError) as exc:
        boot_log(f"Не удалось получить окна уже запущенной копии: {type(exc).__name__}")
        return False
    restored = False
    for window in windows:
        try:
            if not window.isMiniaturized():
                continue
            window.deminiaturize_(None)
            restored = True
        except (OSError, AttributeError, TypeError) as exc:
            boot_log(f"Не удалось развернуть окно из Dock: {type(exc).__name__}")
    return restored


def _raise_own_macos_windows() -> bool:
    """Аналог ShowWindow(SW_RESTORE) для своих окон. Чужой процесс этим вызовом не поднимается."""
    if not IS_MACOS:
        return False
    if _on_appkit_main_thread():
        return _raise_own_macos_windows_now()
    try:
        from PyObjCTools import AppHelper

        AppHelper.callAfter(_raise_own_macos_windows_now)
        return True
    except (ImportError, OSError, AttributeError, TypeError) as exc:
        boot_log(f"Не удалось запланировать разворот окна из Dock: {type(exc).__name__}")
        return False


def focus_existing_launcher_window(title: str = "Game Time Tracker", *, via_tray: bool = True) -> bool:
    """Показывает уже запущенное окно: на Windows через трей или ShowWindow, на macOS разворачивает свои окна из Dock."""
    if not IS_WINDOWS:
        if IS_MACOS:
            return _raise_own_macos_windows()
        return False
    try:
        user32 = _load_win32_user32()
        if via_tray:
            tray_hwnd = user32.FindWindowW("GameTimeTrackerTrayWnd", None)
            if tray_hwnd:
                show_msg = user32.RegisterWindowMessageW(SHOW_WINDOW_SIGNAL)
                if show_msg:
                    user32.PostMessageW(tray_hwnd, show_msg, 0, 0)
                    return True
        hwnd = user32.FindWindowW(None, title)
        if hwnd:
            sw_show = 5
            sw_restore = 9
            if not user32.IsWindowVisible(hwnd):
                user32.ShowWindow(hwnd, sw_show)
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, sw_restore)
            user32.SetForegroundWindow(hwnd)
            return True
    except (OSError, AttributeError):
        pass
    return False


def _read_lock_pid(lock_path: Path) -> int:
    """Читает pid из lock-файла. При ошибке возвращает 0 и файл не меняет."""
    try:
        text = read_text_bounded(lock_path, 64, errors="replace").strip()
        return int(text) if text.isdigit() else 0
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        boot_log(f"Не удалось прочитать pid уже запущенного экземпляра: {type(exc).__name__}")
        return 0


def _post_show_window_notification() -> bool:
    """Просит уже запущенную копию показать окно. На диск не пишет."""
    try:
        from Foundation import NSDistributedNotificationCenter
    except ImportError as exc:
        boot_log(f"Foundation недоступен, окно уже запущенной копии не поднято: {exc}")
        return False
    try:
        center = NSDistributedNotificationCenter.defaultCenter()
        center.postNotificationName_object_userInfo_deliverImmediately_(
            SHOW_WINDOW_SIGNAL,
            None,
            None,
            True,
        )
        return True
    except (OSError, AttributeError, TypeError, ValueError) as exc:
        boot_log(f"Не удалось попросить уже запущенную копию показать окно: {type(exc).__name__}")
        return False


def _activate_macos_application(pid: int) -> None:
    """Выводит процесс на передний план. Скрытое и свёрнутое окно поднимает сама эта копия."""
    try:
        import AppKit
    except ImportError as exc:
        boot_log(f"AppKit недоступен, окно уже запущенной копии не поднято: {exc}")
        return
    try:
        app = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        if app is None:
            return
        ignore_others = int(AppKit.NSApplicationActivateIgnoringOtherApps)
        all_windows = int(getattr(AppKit, "NSApplicationActivateAllWindows", 0) or 0)
        app.activateWithOptions_(ignore_others | all_windows)
    except (OSError, AttributeError, TypeError, ValueError) as exc:
        boot_log(f"Не удалось активировать уже запущенное окно: {type(exc).__name__}")


def _activate_locked_macos_instance(lock_path: Path) -> None:
    """Просит уже запущенную копию показать окно, если второй экземпляр не получил flock."""
    if not IS_MACOS:
        return
    pid = _read_lock_pid(lock_path)
    if pid == os.getpid():
        return
    _post_show_window_notification()
    if pid <= 0:
        return
    _activate_macos_application(pid)


def acquire_single_instance(title: str = "Game Time Tracker") -> bool:
    """Гарантирует максимум 1 запущенный экземпляр лаунчера. Возвращает False, если копия уже работает."""
    global _SINGLE_INSTANCE_HANDLE
    if IS_WINDOWS:
        try:
            import ctypes
            kernel32 = _load_win32_kernel32()
            mutex_name = "Local\\GameTimeTrackerLauncher_SingleInstance_v1"
            handle = kernel32.CreateMutexW(None, False, mutex_name)
            last_err = ctypes.get_last_error()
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
            # Lock-файл удерживается открытым через fcntl.flock; атомарная замена здесь неприменима.
            # "a+" не обнуляет pid уже запущенной копии, если flock не получен: режим "w"
            # стирал файл до захвата блокировки, и второе окно некого было поднимать.
            fh = open(lock_path, "a+", encoding="utf-8")
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                fh.close()
                _activate_locked_macos_instance(lock_path)
                return False
            fh.seek(0)
            fh.truncate()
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
        user32 = _load_win32_user32()
        wm_close = 0x0010
        enum_proc_t = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user32.EnumWindows.argtypes = [enum_proc_t, wintypes.LPARAM]
        user32.EnumWindows.restype = wintypes.BOOL

        @enum_proc_t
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

"""
Иконка системного трея Windows на базе Win32 `ctypes` (`Shell_NotifyIconW`, скрытое top-level окно, `CreatePopupMenu`).

Особенности реализации:
- Работает в отдельном фоновом потоке с собственным циклом сообщений (`GetMessageW`), не блокируя `pywebview`.
- Использует только разрешённые Win32 UI API (без хуков, инъекций и чтения памяти чужих процессов).
- Задаёт явные 64-bit `argtypes` / `restype` для всех Win32 вызовов, хранит ссылку на `WNDPROC` от GC,
  пересоздаёт иконку при перезапуске `explorer.exe` (`TaskbarCreated`) и принимает сообщение
  `GameTimeTracker_ShowWindow` от повторного экземпляра приложения.
"""

from __future__ import annotations

import ctypes
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from launcher.runtime import APP_ICON_ICO_PATH, APP_ICON_PNG_PATH, SHOW_WINDOW_SIGNAL, boot_log, ensure_ico_from_png
from launcher.status_controller import status_menu_labels
from tracker.platform_gate import IS_WINDOWS

__all__ = [
    "CMD_OPEN",
    "CMD_QUIT",
    "CMD_TOGGLE_TRACKING",
    "TRAY_SHOW_WINDOW_MSG_NAME",
    "TRAY_WINDOW_CLASS",
    "TrayController",
    "build_tray_menu_items",
]

TRAY_WINDOW_CLASS: str = "GameTimeTrackerTrayWnd"
TRAY_SHOW_WINDOW_MSG_NAME: str = SHOW_WINDOW_SIGNAL

CMD_OPEN: int = 1001
CMD_TOGGLE_TRACKING: int = 1002
CMD_QUIT: int = 1003

_WM_NULL = 0x0000
_WM_DESTROY = 0x0002
_WM_CLOSE = 0x0010
_WM_QUERYENDSESSION = 0x0011
_WM_ENDSESSION = 0x0016
_WM_COMMAND = 0x0111
_WM_USER = 0x0400
_WM_TRAYICON = _WM_USER + 20
_WM_LBUTTONUP = 0x0202
_WM_LBUTTONDBLCLK = 0x0203
_WM_RBUTTONUP = 0x0205
_WM_CONTEXTMENU = 0x007B

_NIM_ADD = 0x00000000
_NIM_DELETE = 0x00000002
_NIF_MESSAGE = 0x00000001
_NIF_ICON = 0x00000002
_NIF_TIP = 0x00000004

_IMAGE_ICON = 1
_LR_LOADFROMFILE = 0x0010
_LR_DEFAULTSIZE = 0x0040
_IDI_APPLICATION = 32512

_MF_STRING = 0x0000
_MF_SEPARATOR = 0x0800
_TPM_LEFTALIGN = 0x0000
_TPM_BOTTOMALIGN = 0x0020
_TPM_RIGHTBUTTON = 0x0002

_TRAY_COMMAND_BY_KIND = {
    "open": CMD_OPEN,
    "toggle": CMD_TOGGLE_TRACKING,
    "quit": CMD_QUIT,
}


def build_tray_menu_items(tracking_running: bool) -> List[Tuple[int, str]]:
    """Пункты контекстного меню трея. Текст берётся из status_menu_labels."""
    return [
        (_TRAY_COMMAND_BY_KIND[kind], label)
        for kind, label in status_menu_labels(tracking_running)
    ]


def _build_win32_bindings() -> Dict[str, Any]:
    """Инициализирует 64-bit Win32 структуры и argtypes/restype для трея."""
    if not IS_WINDOWS:
        raise OSError("Системный трей Win32 доступен только в Windows.")
    from ctypes import wintypes

    lresult_t = ctypes.c_ssize_t
    wndproc_t = ctypes.WINFUNCTYPE(lresult_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

    class WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("style", wintypes.UINT),
            ("lpfnWndProc", wndproc_t),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
            ("hIconSm", wintypes.HICON),
        ]

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class NOTIFYICONDATAW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("hWnd", wintypes.HWND),
            ("uID", wintypes.UINT),
            ("uFlags", wintypes.UINT),
            ("uCallbackMessage", wintypes.UINT),
            ("hIcon", wintypes.HICON),
            ("szTip", wintypes.WCHAR * 128),
            ("dwState", wintypes.DWORD),
            ("dwStateMask", wintypes.DWORD),
            ("szInfo", wintypes.WCHAR * 256),
            ("uVersion", wintypes.UINT),
            ("szInfoTitle", wintypes.WCHAR * 64),
            ("dwInfoFlags", wintypes.DWORD),
            ("guidItem", GUID),
            ("hBalloonIcon", wintypes.HICON),
        ]

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE

    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.DefWindowProcW.restype = lresult_t
    user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
    user32.RegisterClassExW.restype = wintypes.ATOM
    user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
    user32.UnregisterClassW.restype = wintypes.BOOL
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL
    user32.LoadImageW.argtypes = [
        wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
        ctypes.c_int, ctypes.c_int, wintypes.UINT,
    ]
    user32.LoadImageW.restype = wintypes.HANDLE
    user32.LoadIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
    user32.LoadIconW.restype = wintypes.HICON
    user32.DestroyIcon.argtypes = [wintypes.HICON]
    user32.DestroyIcon.restype = wintypes.BOOL
    user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
    user32.RegisterWindowMessageW.restype = wintypes.UINT
    user32.CreatePopupMenu.argtypes = []
    user32.CreatePopupMenu.restype = wintypes.HMENU
    user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
    user32.AppendMenuW.restype = wintypes.BOOL
    user32.TrackPopupMenu.argtypes = [
        wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, wintypes.HWND, wintypes.LPVOID,
    ]
    user32.TrackPopupMenu.restype = wintypes.BOOL
    user32.DestroyMenu.argtypes = [wintypes.HMENU]
    user32.DestroyMenu.restype = wintypes.BOOL
    user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    user32.GetCursorPos.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.PostQuitMessage.restype = None
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    user32.GetMessageW.restype = wintypes.BOOL
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.TranslateMessage.restype = wintypes.BOOL
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.restype = lresult_t
    shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
    shell32.Shell_NotifyIconW.restype = wintypes.BOOL

    return {
        "wintypes": wintypes,
        "WNDPROC": wndproc_t,
        "WNDCLASSEXW": WNDCLASSEXW,
        "NOTIFYICONDATAW": NOTIFYICONDATAW,
        "user32": user32,
        "shell32": shell32,
        "kernel32": kernel32,
    }


class TrayController:
    """Управляет иконкой приложения в системном трее Windows и контекстным меню.

    Вместе с MacStatusController удовлетворяет StatusController: start, stop, is_active.
    """

    def __init__(
        self,
        *,
        tooltip: str = "Game Time Tracker",
        ico_path: Path = APP_ICON_ICO_PATH,
        on_show: Optional[Callable[[], None]] = None,
        on_toggle_tracking: Optional[Callable[[], None]] = None,
        on_quit: Optional[Callable[[], None]] = None,
        on_system_shutdown: Optional[Callable[[], None]] = None,
        is_tracking_running: Optional[Callable[[], bool]] = None,
    ) -> None:
        self._tooltip = str(tooltip or "Game Time Tracker")[:127]
        self._ico_path = Path(ico_path)
        self._on_show = on_show
        self._on_toggle_tracking = on_toggle_tracking
        self._on_quit = on_quit
        self._on_system_shutdown = on_system_shutdown
        self._is_tracking_running = is_tracking_running

        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._ready_evt = threading.Event()
        self._hwnd: int = 0
        self._hicon: int = 0
        self._hinst: int = 0
        self._active: bool = False
        self._wndproc: object = None
        self._user32: Any = None
        self._wm_taskbar_created: int = 0
        self._wm_show_window: int = 0

    @property
    def is_active(self) -> bool:
        with self._lock:
            return self._active

    def handle_system_shutdown(self) -> None:
        """Безопасно сохраняет активные сессии при завершении работы или выходе из ОС."""
        cb = self._on_system_shutdown or self._on_quit
        if cb is None:
            return
        try:
            cb()
        except Exception as exc:
            boot_log(f"[TRAY] Ошибка обработчика завершения работы ОС: {exc}")

    def dispatch_command(self, cmd_id: int) -> bool:
        """Выполняет действие пункта меню трея; безопасно логирует исключения колбэка."""
        cb: Optional[Callable[[], None]] = None
        if cmd_id == CMD_OPEN:
            cb = self._on_show
        elif cmd_id == CMD_TOGGLE_TRACKING:
            cb = self._on_toggle_tracking
        elif cmd_id == CMD_QUIT:
            cb = self._on_quit
        else:
            return False

        if cb is None:
            return True
        try:
            cb()
        except Exception as exc:
            boot_log(f"[TRAY] Ошибка обработчика команды {cmd_id}: {exc}")
        return True

    def start(self) -> bool:
        """Запускает фоновый поток системного трея на Windows. Вне Windows возвращает False."""
        if not IS_WINDOWS:
            return False
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return self._active
            self._ready_evt.clear()
            self._thread = threading.Thread(target=self._run_win32_loop, name="TrayMessageLoop", daemon=True)
            self._thread.start()
        self._ready_evt.wait(timeout=3.0)
        return self.is_active

    def stop(self) -> None:
        """Корректно закрывает окно трея и удаляет иконку."""
        with self._lock:
            hwnd = self._hwnd
            thread = self._thread
            user32 = self._user32
        if hwnd and IS_WINDOWS:
            try:
                if user32 is not None:
                    user32.PostMessageW(hwnd, _WM_CLOSE, 0, 0)
                else:
                    ctypes.windll.user32.PostMessageW(ctypes.c_void_p(hwnd), _WM_CLOSE, 0, 0)
            except (OSError, AttributeError) as exc:
                boot_log(f"[TRAY] Не удалось отправить WM_CLOSE окну трея: {exc}")
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        with self._lock:
            self._active = False
            self._hwnd = 0

    def _load_tray_icon(self, user32: Any, wintypes: Any) -> Tuple[int, bool]:
        if not self._ico_path.is_file():
            ensure_ico_from_png(APP_ICON_PNG_PATH, self._ico_path)
        hicon = 0
        owned_icon = False
        if self._ico_path.is_file():
            hicon = int(user32.LoadImageW(None, str(self._ico_path), _IMAGE_ICON, 16, 16, _LR_LOADFROMFILE) or 0)
            if not hicon:
                hicon = int(
                    user32.LoadImageW(
                        None,
                        str(self._ico_path),
                        _IMAGE_ICON,
                        0,
                        0,
                        _LR_LOADFROMFILE | _LR_DEFAULTSIZE,
                    )
                    or 0
                )
            owned_icon = bool(hicon)
        if not hicon:
            hicon = int(user32.LoadIconW(None, ctypes.cast(_IDI_APPLICATION, wintypes.LPCWSTR)) or 0)
        return hicon, owned_icon

    def _run_win32_loop(self) -> None:
        """Создаёт скрытое top-level окно (получает TaskbarCreated и находится через FindWindowW), регистрирует иконку в трее и крутит Win32 message loop."""
        win = _build_win32_bindings()
        wintypes = win["wintypes"]
        user32 = win["user32"]
        shell32 = win["shell32"]
        kernel32 = win["kernel32"]
        nid_cls = win["NOTIFYICONDATAW"]
        wndcls_cls = win["WNDCLASSEXW"]

        def _make_nid(hwnd_val: int, hicon_val: int) -> Any:
            nid = nid_cls()
            nid.cbSize = ctypes.sizeof(nid_cls)
            nid.hWnd = hwnd_val
            nid.uID = 1
            nid.uFlags = _NIF_MESSAGE | _NIF_ICON | _NIF_TIP
            nid.uCallbackMessage = _WM_TRAYICON
            nid.hIcon = hicon_val
            nid.szTip = self._tooltip
            return nid

        def _show_popup_menu(hwnd_val: int) -> None:
            hmenu = user32.CreatePopupMenu()
            if not hmenu:
                return
            try:
                is_running = bool(self._is_tracking_running()) if self._is_tracking_running else False
                items = build_tray_menu_items(is_running)
                for idx, (cmd_id, label) in enumerate(items):
                    if idx == len(items) - 1:
                        user32.AppendMenuW(hmenu, _MF_SEPARATOR, 0, None)
                    user32.AppendMenuW(hmenu, _MF_STRING, cmd_id, label)
                pt = wintypes.POINT()
                user32.GetCursorPos(ctypes.byref(pt))
                user32.SetForegroundWindow(hwnd_val)
                user32.TrackPopupMenu(
                    hmenu,
                    _TPM_LEFTALIGN | _TPM_BOTTOMALIGN | _TPM_RIGHTBUTTON,
                    pt.x,
                    pt.y,
                    0,
                    hwnd_val,
                    None,
                )
                user32.PostMessageW(hwnd_val, _WM_NULL, 0, 0)
            finally:
                user32.DestroyMenu(hmenu)

        def _wnd_proc(hwnd_val: int, msg: int, wparam: int, lparam: int) -> int:
            if msg == self._wm_taskbar_created and self._wm_taskbar_created:
                nid = _make_nid(hwnd_val, self._hicon)
                shell32.Shell_NotifyIconW(_NIM_ADD, ctypes.byref(nid))
                return 0
            if msg == self._wm_show_window and self._wm_show_window:
                self.dispatch_command(CMD_OPEN)
                return 0
            if msg == _WM_TRAYICON:
                ev = int(lparam) & 0xFFFF
                if ev in (_WM_LBUTTONUP, _WM_LBUTTONDBLCLK):
                    self.dispatch_command(CMD_OPEN)
                elif ev in (_WM_RBUTTONUP, _WM_CONTEXTMENU):
                    _show_popup_menu(hwnd_val)
                return 0
            if msg == _WM_COMMAND:
                if self.dispatch_command(int(wparam) & 0xFFFF):
                    return 0
            if msg == _WM_QUERYENDSESSION:
                return 1
            if msg == _WM_ENDSESSION:
                if wparam:
                    self.handle_system_shutdown()
                return 0
            if msg == _WM_CLOSE:
                user32.DestroyWindow(hwnd_val)
                return 0
            if msg == _WM_DESTROY:
                nid = _make_nid(hwnd_val, self._hicon)
                shell32.Shell_NotifyIconW(_NIM_DELETE, ctypes.byref(nid))
                user32.PostQuitMessage(0)
                return 0
            return user32.DefWindowProcW(hwnd_val, msg, wparam, lparam)

        self._wndproc = win["WNDPROC"](_wnd_proc)
        self._wm_taskbar_created = int(user32.RegisterWindowMessageW("TaskbarCreated") or 0)
        self._wm_show_window = int(user32.RegisterWindowMessageW(TRAY_SHOW_WINDOW_MSG_NAME) or 0)

        hinst = int(kernel32.GetModuleHandleW(None) or 0)
        self._hinst = hinst
        cls = wndcls_cls()
        cls.cbSize = ctypes.sizeof(wndcls_cls)
        cls.lpfnWndProc = self._wndproc
        cls.hInstance = hinst
        cls.lpszClassName = TRAY_WINDOW_CLASS

        atom = user32.RegisterClassExW(ctypes.byref(cls))
        if not atom and ctypes.get_last_error() != 1410:
            boot_log(f"[TRAY] RegisterClassExW failed (err={ctypes.get_last_error()})")
            self._ready_evt.set()
            return

        hwnd = int(
            user32.CreateWindowExW(
                0, TRAY_WINDOW_CLASS, "GameTimeTrackerTray", 0,
                0, 0, 0, 0, None, None, hinst, None,
            )
            or 0
        )
        if not hwnd:
            boot_log(f"[TRAY] CreateWindowExW failed (err={ctypes.get_last_error()})")
            self._ready_evt.set()
            return

        hicon, owned_icon = self._load_tray_icon(user32, wintypes)
        self._hicon = hicon
        nid = _make_nid(hwnd, hicon)
        if not bool(shell32.Shell_NotifyIconW(_NIM_ADD, ctypes.byref(nid))):
            boot_log(f"[TRAY] Shell_NotifyIconW(NIM_ADD) failed (err={ctypes.get_last_error()})")
            user32.DestroyWindow(hwnd)
            if owned_icon and hicon:
                user32.DestroyIcon(hicon)
            self._ready_evt.set()
            return

        with self._lock:
            self._hwnd = hwnd
            self._user32 = user32
            self._active = True
        self._ready_evt.set()

        msg = wintypes.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            with self._lock:
                self._active = False
                self._hwnd = 0
                self._user32 = None
            if owned_icon and hicon:
                user32.DestroyIcon(hicon)
            self._hicon = 0
            user32.UnregisterClassW(TRAY_WINDOW_CLASS, hinst)

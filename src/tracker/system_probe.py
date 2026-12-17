"""Системные адаптеры Windows (Win32/XInput, фокус окна, курсор, аудио, I/O, слой tracker)."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import os
import time
from typing import Dict, List, Optional, Tuple

try:
    import psutil
except ImportError:
    psutil = None

from .input_patterns import KEY_TOKEN_TO_VK, InputSample
from .platform_gate import IS_WINDOWS

__all__ = [
    "IS_WINDOWS",
    "psutil",
    "HOST_PROCESS_NAMES",
    "HOST_RUNTIME_SUFFIXES",
    "clamp_region",
    "find_monitor_for_bounds",
    "is_gamepad_active_sample",
    "extract_gamepad_roles",
    "WindowsSystemProbe",
    "PosixProcessProbe",
    "iter_matching_processes",
    "process_names_match",
    "runtime_markers_for_name",
    "runtime_markers_match",
]


def clamp_region(
    bounds: Optional[Tuple[int, int, int, int]],
    monitor_rect: Tuple[int, int, int, int],
) -> Optional[Tuple[int, int, int, int]]:
    """
    Пересчитывает глобальные координаты окна в локальные координаты монитора
    monitor_rect = (mon_l, mon_t, mon_r, mon_b).
    Возвращает None, если окно занимает весь монитор целиком ИЛИ вообще не пересекается с ним.
    """
    if not bounds:
        return None
    mon_l, mon_t, mon_r, mon_b = monitor_rect
    mon_w = mon_r - mon_l
    mon_h = mon_b - mon_t
    if mon_w <= 0 or mon_h <= 0:
        return None

    left, top, right, bottom = bounds
    # Если окно вообще не пересекается с этим монитором — не зажимаем в полосу 1px
    if right <= mon_l or left >= mon_r or bottom <= mon_t or top >= mon_b:
        return None

    local_l = max(0, left - mon_l)
    local_t = max(0, top - mon_t)
    local_r = min(mon_w, right - mon_l)
    local_b = min(mon_h, bottom - mon_t)
    if local_r <= local_l or local_b <= local_t:
        return None
    if local_l == 0 and local_t == 0 and local_r == mon_w and local_b == mon_h:
        return None
    return (local_l, local_t, local_r, local_b)


def find_monitor_for_bounds(
    bounds: Optional[Tuple[int, int, int, int]],
    monitors: List[Tuple[int, int, int, int]],
) -> Tuple[int, Tuple[int, int, int, int]]:
    """Выбирает индекс монитора с максимальной площадью пересечения с окном игры."""
    if not monitors:
        return 0, (0, 0, 0, 0)
    if not bounds:
        return 0, monitors[0]

    wl, wt, wr, wb = bounds
    best_idx = 0
    best_area = -1
    for idx, (ml, mt, mr, mb) in enumerate(monitors):
        ix = max(0, min(wr, mr) - max(wl, ml))
        iy = max(0, min(wb, mb) - max(wt, mt))
        area = ix * iy
        if area > best_area:
            best_area = area
            best_idx = idx
    return best_idx, monitors[best_idx]


if IS_WINDOWS:
    class _LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

    class _CURSORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("flags", wintypes.DWORD),
            ("hCursor", wintypes.HANDLE),
            ("ptScreenPos", wintypes.POINT),
        ]

    class _XINPUT_GAMEPAD(ctypes.Structure):
        _fields_ = [
            ("wButtons", wintypes.WORD),
            ("bLeftTrigger", ctypes.c_ubyte),
            ("bRightTrigger", ctypes.c_ubyte),
            ("sThumbLX", ctypes.c_short),
            ("sThumbLY", ctypes.c_short),
            ("sThumbRX", ctypes.c_short),
            ("sThumbRY", ctypes.c_short),
        ]

    class _XINPUT_STATE(ctypes.Structure):
        _fields_ = [
            ("dwPacketNumber", wintypes.DWORD),
            ("Gamepad", _XINPUT_GAMEPAD),
        ]


def is_gamepad_active_sample(
    buttons: int,
    lt: int,
    rt: int,
    lx: int,
    ly: int,
    rx: int,
    ry: int,
    stick_deadzone: int,
    trigger_deadzone: int,
) -> bool:
    if buttons != 0:
        return True
    if lt > trigger_deadzone or rt > trigger_deadzone:
        return True
    if (
        abs(lx) > stick_deadzone
        or abs(ly) > stick_deadzone
        or abs(rx) > stick_deadzone
        or abs(ry) > stick_deadzone
    ):
        return True
    return False


def extract_gamepad_roles(
    buttons: int,
    lt: int,
    rt: int,
    lx: int,
    ly: int,
    rx: int,
    ry: int,
    stick_deadzone: int,
    trigger_deadzone: int,
) -> Tuple[str, ...]:
    """Преобразует сырое состояние XInput-геймпада в канонические токены ролей (без записи истории)."""
    roles: List[str] = []
    if abs(lx) > stick_deadzone or abs(ly) > stick_deadzone:
        roles.append("GP_LSTICK")
    if abs(rx) > stick_deadzone or abs(ry) > stick_deadzone:
        roles.append("GP_RSTICK")
    if lt > trigger_deadzone:
        roles.append("GP_LT")
    if rt > trigger_deadzone:
        roles.append("GP_RT")
    if buttons & 0x000F:
        roles.append("GP_DPAD")
    if buttons & 0x0010:
        roles.append("GP_START")
    if buttons & 0x0020:
        roles.append("GP_BACK")
    if buttons & 0x0100:
        roles.append("GP_LB")
    if buttons & 0x0200:
        roles.append("GP_RB")
    if buttons & 0x1000:
        roles.append("GP_A")
    if buttons & 0x2000:
        roles.append("GP_B")
    if buttons & 0x4000:
        roles.append("GP_X")
    if buttons & 0x8000:
        roles.append("GP_Y")
    return tuple(roles)


class WindowsSystemProbe:
    """Лёгкий сборщик сигналов Windows без глобальных хуков (0% CPU)."""

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    CURSOR_SHOWING = 0x00000001
    DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)

    def __init__(self, stick_deadzone: int = 7849, trigger_deadzone: int = 30):
        if not IS_WINDOWS:
            raise RuntimeError("WindowsSystemProbe работает только под Windows.")
        self._user32 = ctypes.windll.user32
        self._kernel32 = ctypes.windll.kernel32
        self._enable_dpi_awareness()

        self._stick_deadzone = stick_deadzone
        self._trigger_deadzone = trigger_deadzone
        self._xinput = self._load_xinput()
        self._last_gamepad_input_ts: float = 0.0
        self._last_gamepad_roles: Tuple[str, ...] = ()
        self._prev_key_down: Dict[str, bool] = {}
        self._latched_tokens: set[str] = set()
        self._prev_cursor_pos: Optional[Tuple[int, int]] = None
        self._last_io_sample: Dict[int, Tuple[float, int]] = {}
        self._last_fg_pid: int = 0
        self._last_fg_hwnd: int = 0
        self._self_elevated: bool = self._detect_self_elevated()
        self._pid_elevated_cache: Dict[int, bool] = {}

    def set_deadzones(self, stick_deadzone: int, trigger_deadzone: int) -> None:
        self._stick_deadzone = stick_deadzone
        self._trigger_deadzone = trigger_deadzone

    @staticmethod
    def _detect_self_elevated() -> bool:
        if not IS_WINDOWS:
            return False
        try:
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            return False

    def is_uipi_blocked_for_pid(self, pid: int) -> bool:
        """
        Проверяет несовпадение прав (UIPI): True, если текущий процесс не повышен,
        а процесс игры `pid` запущен от имени администратора (GetAsyncKeyState блокируется Windows).
        Использует только неинвазивные PROCESS_QUERY_LIMITED_INFORMATION + TOKEN_QUERY, с кэшем по PID.
        """
        if self._self_elevated or pid <= 0:
            return False
        cached = self._pid_elevated_cache.get(pid)
        if cached is not None:
            return cached

        elevated = False
        h_proc = None
        h_tok = wintypes.HANDLE()
        try:
            kernel32 = self._kernel32
            advapi32 = getattr(self, "_advapi32", None)
            if advapi32 is None and IS_WINDOWS:
                advapi32 = ctypes.windll.advapi32
                self._advapi32 = advapi32
            h_proc = kernel32.OpenProcess(self.PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not h_proc:
                err = int(kernel32.GetLastError()) if hasattr(kernel32, "GetLastError") else 0
                elevated = err == 5  # ERROR_ACCESS_DENIED
            elif advapi32 is not None:
                token_query = 0x0008
                if not advapi32.OpenProcessToken(h_proc, token_query, ctypes.byref(h_tok)):
                    err = int(kernel32.GetLastError()) if hasattr(kernel32, "GetLastError") else 0
                    elevated = err == 5  # ERROR_ACCESS_DENIED (классический признак UIPI)
                else:
                    token_elevation = 20
                    elev_val = wintypes.DWORD(0)
                    ret_len = wintypes.DWORD(0)
                    ok = advapi32.GetTokenInformation(
                        h_tok,
                        token_elevation,
                        ctypes.byref(elev_val),
                        ctypes.sizeof(elev_val),
                        ctypes.byref(ret_len),
                    )
                    if ok:
                        elevated = bool(elev_val.value != 0)
        except Exception:
            elevated = False
        finally:
            try:
                if h_tok.value:
                    self._kernel32.CloseHandle(h_tok)
            except Exception:
                pass
            try:
                if h_proc:
                    self._kernel32.CloseHandle(h_proc)
            except Exception:
                pass

        if len(self._pid_elevated_cache) >= 64:
            self._pid_elevated_cache.clear()
        self._pid_elevated_cache[pid] = elevated
        return elevated

    def _enable_dpi_awareness(self) -> None:
        try:
            self._user32.SetProcessDpiAwarenessContext(self.DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)
        except (AttributeError, OSError):
            try:
                self._user32.SetProcessDPIAware()
            except (AttributeError, OSError):
                pass

    @staticmethod
    def _load_xinput():
        for dll_name in ("xinput1_4.dll", "xinput1_3.dll", "xinput9_1_0.dll"):
            try:
                return ctypes.windll.LoadLibrary(dll_name)
            except OSError:
                continue
        return None

    def get_monitors_with_names(self) -> List[Tuple[str, Tuple[int, int, int, int]]]:
        """Возвращает [(DeviceName, (left, top, right, bottom)), ...] для точного сопоставления с DXGI."""
        result: List[Tuple[str, Tuple[int, int, int, int]]] = []

        class _MONITORINFOEXW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD),
                ("szDevice", wintypes.WCHAR * 32),
            ]

        MONITORENUMPROC = ctypes.WINFUNCTYPE(
            wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM
        )

        def _cb(hmon, _hdc, lprc, _data):
            r = lprc.contents
            dev_name = ""
            mi = _MONITORINFOEXW()
            mi.cbSize = ctypes.sizeof(_MONITORINFOEXW)
            try:
                if self._user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                    dev_name = mi.szDevice
            except (OSError, ctypes.ArgumentError):
                pass
            result.append((dev_name, (r.left, r.top, r.right, r.bottom)))
            return True

        try:
            self._user32.EnumDisplayMonitors(0, 0, MONITORENUMPROC(_cb), 0)
        except (OSError, ctypes.ArgumentError):
            pass
        return result

    def get_monitor_rects(self) -> List[Tuple[int, int, int, int]]:
        return [rect for _, rect in self.get_monitors_with_names()]

    def get_running_process_names(self) -> set[str]:
        if psutil is None:
            return set()
        names = set()
        for proc in psutil.process_iter(["name"]):
            try:
                name = proc.info.get("name")
                if name:
                    names.add(name.lower())
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return names

    def is_process_running(self, process_name: str) -> bool:
        return process_name.lower() in self.get_running_process_names()

    def get_foreground_info(self) -> Tuple[Optional[str], Optional[Tuple[int, int, int, int]]]:
        hwnd = self._user32.GetForegroundWindow()
        if not hwnd:
            return None, None

        pid = wintypes.DWORD()
        self._user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return None, None

        self._last_fg_pid = int(pid.value)
        self._last_fg_hwnd = int(hwnd)
        proc_name = self._get_process_name_by_pid(pid.value)
        rect = wintypes.RECT()
        bounds = None
        if self._user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            if rect.right > rect.left and rect.bottom > rect.top:
                bounds = (rect.left, rect.top, rect.right, rect.bottom)

        return proc_name, bounds

    def _get_process_name_by_pid(self, pid: int) -> Optional[str]:
        handle = self._kernel32.OpenProcess(self.PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return None
        try:
            buf_len = wintypes.DWORD(1024)
            buf = ctypes.create_unicode_buffer(buf_len.value)
            if self._kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_len)):
                return os.path.basename(buf.value)
            return None
        finally:
            self._kernel32.CloseHandle(handle)

    def get_idle_seconds(self) -> float:
        kb_mouse_idle = self._get_kb_mouse_idle_seconds()
        self._poll_gamepads()
        if self._last_gamepad_input_ts > 0:
            gp_idle = max(0.0, time.monotonic() - self._last_gamepad_input_ts)
            return min(kb_mouse_idle, gp_idle)
        return kb_mouse_idle

    def _get_kb_mouse_idle_seconds(self) -> float:
        lii = _LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if not self._user32.GetLastInputInfo(ctypes.byref(lii)):
            return 0.0
        now_ms = self._kernel32.GetTickCount() & 0xFFFFFFFF
        elapsed_ms = (now_ms - lii.dwTime) & 0xFFFFFFFF
        return elapsed_ms / 1000.0

    def _poll_gamepads(self) -> None:
        """
        Опрашивает все XInput-геймпады без пропуска по dwPacketNumber:
        зажатая кнопка или отклонённый стик не меняют dwPacketNumber, но это всё равно активный ввод.
        """
        if self._xinput is None:
            return
        state = _XINPUT_STATE()
        for idx in range(4):
            res = self._xinput.XInputGetState(idx, ctypes.byref(state))
            if res != 0:
                continue
            gp = state.Gamepad
            if is_gamepad_active_sample(
                gp.wButtons,
                gp.bLeftTrigger,
                gp.bRightTrigger,
                gp.sThumbLX,
                gp.sThumbLY,
                gp.sThumbRX,
                gp.sThumbRY,
                self._stick_deadzone,
                self._trigger_deadzone,
            ):
                self._last_gamepad_input_ts = time.monotonic()
                self._last_gamepad_roles = extract_gamepad_roles(
                    gp.wButtons,
                    gp.bLeftTrigger,
                    gp.bRightTrigger,
                    gp.sThumbLX,
                    gp.sThumbLY,
                    gp.sThumbRX,
                    gp.sThumbRY,
                    self._stick_deadzone,
                    self._trigger_deadzone,
                )
                return
        self._last_gamepad_roles = ()

    def get_foreground_window_meta(self) -> Dict[str, object]:
        """Tier 0: метаданные активного окна (title, is_hung, cursor_clipped, pid) без инвазивных API."""
        hwnd = self._last_fg_hwnd or self._user32.GetForegroundWindow()
        title = ""
        is_hung = False
        if hwnd:
            try:
                buf = ctypes.create_unicode_buffer(256)
                if self._user32.GetWindowTextW(hwnd, buf, 256) > 0:
                    title = buf.value
            except (OSError, ctypes.ArgumentError):
                pass
            try:
                is_hung = bool(self._user32.IsHungAppWindow(hwnd))
            except (AttributeError, OSError, ctypes.ArgumentError):
                pass
        return {
            "pid": self._last_fg_pid,
            "title": title,
            "is_hung": is_hung,
            "cursor_clipped": self.is_cursor_clipped(),
        }

    def is_cursor_clipped(self) -> bool:
        """Tier 0: True, если игра заперла курсор в ограниченной области (типично для 3D-геймплея)."""
        clip = wintypes.RECT()
        try:
            if not self._user32.GetClipCursor(ctypes.byref(clip)):
                return False
            sw = int(self._user32.GetSystemMetrics(78) or self._user32.GetSystemMetrics(0) or 0)
            sh = int(self._user32.GetSystemMetrics(79) or self._user32.GetSystemMetrics(1) or 0)
            cw = clip.right - clip.left
            ch = clip.bottom - clip.top
            if sw > 0 and sh > 0 and cw > 0 and ch > 0:
                return (cw < sw - 8) or (ch < sh - 8)
        except (OSError, ctypes.ArgumentError):
            pass
        return False

    def clear_latched_tokens(self) -> None:
        """Сбрасывает накопленные между тиками нажатия (Privacy by Design при потере фокуса)."""
        self._latched_tokens.clear()

    def sample_toggle_keys(self, toggle_tokens: Tuple[str, ...]) -> bool:
        """
        Быстрый allowlist-допрос только toggle-клавиш профиля (GetAsyncKeyState & 0x8000)
        между основными тиками, чтобы короткие клики не терялись из-за сброса бита 0x0001 игрой.
        """
        latched_now = False
        for tok in toggle_tokens:
            vk = KEY_TOKEN_TO_VK.get(tok)
            if vk is None:
                continue
            try:
                raw_state = int(self._user32.GetAsyncKeyState(vk))
            except (OSError, ctypes.ArgumentError):
                continue
            is_down = bool(raw_state & 0x8000)
            was_pressed_since = bool(raw_state & 0x0001)
            prev_down = self._prev_key_down.get(tok, False)
            if (is_down and not prev_down) or was_pressed_since:
                self._latched_tokens.add(tok)
                latched_now = True
            self._prev_key_down[tok] = is_down
        return latched_now

    def poll_input_sample(
        self,
        watched_tokens: Tuple[str, ...],
        cursor_visible: bool,
        cursor_clipped: bool,
    ) -> InputSample:
        """
        Tier 1: безопасный allowlist-опрос только клавиш профиля (GetAsyncKeyState) + дельта курсора + XInput.
        Не использует глобальные хуки и не читает произвольный вводимый текст.
        """
        now = time.monotonic()
        pressed: List[str] = []
        held: List[str] = []
        mouse_clicks = 0
        latched = set(self._latched_tokens)
        self._latched_tokens.clear()

        for tok in watched_tokens:
            vk = KEY_TOKEN_TO_VK.get(tok)
            if vk is None:
                continue
            try:
                raw_state = int(self._user32.GetAsyncKeyState(vk))
            except (OSError, ctypes.ArgumentError):
                continue
            is_down = bool(raw_state & 0x8000)
            was_pressed_since = bool(raw_state & 0x0001)
            prev_down = self._prev_key_down.get(tok, False)
            if is_down:
                held.append(tok)
            if (is_down and not prev_down) or was_pressed_since or (tok in latched):
                pressed.append(tok)
                if tok in ("LMB", "RMB", "MMB"):
                    mouse_clicks += 1
            self._prev_key_down[tok] = is_down

        mouse_delta = 0.0
        pt = wintypes.POINT()
        try:
            if self._user32.GetCursorPos(ctypes.byref(pt)):
                cur_pos = (int(pt.x), int(pt.y))
                if self._prev_cursor_pos is not None:
                    dx = cur_pos[0] - self._prev_cursor_pos[0]
                    dy = cur_pos[1] - self._prev_cursor_pos[1]
                    mouse_delta = float((dx * dx + dy * dy) ** 0.5)
                self._prev_cursor_pos = cur_pos
        except (OSError, ctypes.ArgumentError):
            pass

        return InputSample(
            ts=now,
            pressed_tokens=tuple(pressed),
            held_tokens=tuple(held),
            mouse_delta_px=mouse_delta,
            mouse_clicks=mouse_clicks,
            mouse_scrolls=0,
            cursor_visible=cursor_visible,
            cursor_clipped=cursor_clipped,
            gamepad_roles=self._last_gamepad_roles,
        )

    def get_process_disk_read_bps(self, pid: int) -> float:
        """Tier 1: скорость чтения процесса с диска (байт/сек) через psutil (read-only)."""
        if psutil is None or pid <= 0:
            return 0.0
        now = time.monotonic()
        try:
            io = psutil.Process(pid).io_counters()
            read_bytes = int(getattr(io, "read_bytes", 0) or 0)
        except (psutil.NoSuchProcess, psutil.AccessDenied, AttributeError, OSError):
            return 0.0
        prev = self._last_io_sample.get(pid)
        self._last_io_sample[pid] = (now, read_bytes)
        if prev is None:
            return 0.0
        dt = now - prev[0]
        if dt <= 0.05:
            return 0.0
        return max(0.0, float(read_bytes - prev[1]) / dt)

    def get_process_audio_peak(self, pid: int) -> Optional[float]:
        """Tier 1: пиковый уровень звука аудиосессии процесса (WASAPI, опционально через pycaw)."""
        if pid <= 0:
            return None
        try:
            from pycaw.pycaw import AudioUtilities, IAudioMeterInformation
            sessions = AudioUtilities.GetAllSessions()
            for sess in sessions:
                proc = getattr(sess, "Process", None)
                if proc is not None and getattr(proc, "pid", None) == pid:
                    meter = sess._ctl.QueryInterface(IAudioMeterInformation)
                    return float(meter.GetPeakValue())
        except Exception:
            return None
        return None

    def is_cursor_visible(self) -> bool:
        ci = _CURSORINFO()
        ci.cbSize = ctypes.sizeof(_CURSORINFO)
        if not self._user32.GetCursorInfo(ctypes.byref(ci)):
            return False
        return bool(ci.flags & self.CURSOR_SHOWING)


# java и javaw несут игру в .jar, dotnet — в .dll. Голое имя хоста совпадением не является.
_HOST_RUNTIME_SUFFIX = {
    "java": ".jar",
    "javaw": ".jar",
    "dotnet": ".dll",
}
HOST_PROCESS_NAMES = frozenset(_HOST_RUNTIME_SUFFIX)
# Значения той же таблицы: матчинг, cmdline и усечение comm не держат свой литерал .jar/.dll.
HOST_RUNTIME_SUFFIXES = tuple(dict.fromkeys(_HOST_RUNTIME_SUFFIX.values()))


def _runtime_suffix(name_low: str) -> str:
    """Суффикс jar/dll хост-процесса. У обычного имени пусто: процесс виден по имени."""
    return _HOST_RUNTIME_SUFFIX.get(name_low, "")


def _marker_text(name: object) -> str:
    return str(name or "").strip().lower()


def _path_runtime_marker(name: str) -> bool:
    """Хвост пути jar/dll (`1.20.1/client.jar`), а не голое имя файла."""
    low = _marker_text(name)
    return "/" in low and low.endswith(HOST_RUNTIME_SUFFIXES)


def _bare_runtime_name(name: str) -> bool:
    low = _marker_text(name)
    return bool(low) and "/" not in low and low.endswith(HOST_RUNTIME_SUFFIXES)


def _normalized_names(names: object) -> set[str]:
    if isinstance(names, str) or not isinstance(names, (set, list, tuple, frozenset)):
        return set()
    found: set[str] = set()
    for item in names:
        low = _marker_text(item)
        if low:
            found.add(low)
    return found


def runtime_markers_match(wanted: object, observed: object) -> bool:
    """jar/dll совпадают по хвосту пути, если он есть у обеих сторон.

    Голое имя (`client.jar`) участвует, только когда у профиля или у процесса
    хвоста пути нет. Две версии с одним basename не делят один java/dotnet.
    """
    names = _normalized_names(wanted)
    markers = _normalized_names(observed)
    path_names = {name for name in names if _path_runtime_marker(name)}
    path_markers = {name for name in markers if _path_runtime_marker(name)}
    if path_names and path_markers:
        return not path_names.isdisjoint(path_markers)
    bare_names = {name for name in names if _bare_runtime_name(name)}
    bare_markers = {name for name in markers if _bare_runtime_name(name)}
    return not bare_names.isdisjoint(bare_markers)


def process_names_match(wanted: object, observed: object) -> bool:
    """Имя процесса или jar/dll. Хвост пути важнее общего basename.

    Обычное имя (`horizon-launcher`, `game.exe`) сравнивается как есть.
    `java`, `javaw` и `dotnet` — хосты: голое имя совпадением не является
    и не проверяется раньше хвоста пути. Дальше решает `runtime_markers_match`.
    """
    names = _normalized_names(wanted)
    running = _normalized_names(observed)
    if not names or not running:
        return False
    plain = {
        name for name in names
        if not name.endswith(HOST_RUNTIME_SUFFIXES) and not _runtime_suffix(name)
    }
    if not plain.isdisjoint(running):
        return True
    return runtime_markers_match(names, running)


def iter_matching_processes(names: set[str]) -> list[object]:
    """psutil-процессы, чьё имя или jar/dll из cmdline java/dotnet входит в names.

    Общая для всех ОС: «Закрыть игру» не создаёт PosixProcessProbe.
    java, javaw и dotnet не выбираются по голому имени хоста: смотрится cmdline.
    Если и у профиля, и у этого процесса есть хвост пути, голое имя
    jar/dll процесс не выбирает. Чужая версия с тем же client.jar не закрывается.
    """
    if psutil is None:
        return []
    wanted = {str(name or "").strip().lower() for name in names if str(name or "").strip()}
    if not wanted:
        return []
    matched: list[object] = []
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            raw_name = str(proc.info.get("name") or "")
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            continue
        low = raw_name.strip().lower()
        if low and low in wanted and not _runtime_suffix(low):
            matched.append(proc)
            continue
        if not _runtime_suffix(low):
            continue
        try:
            cmdline = proc.cmdline()
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            continue
        if runtime_markers_match(wanted, runtime_markers_for_name(low, cmdline)):
            matched.append(proc)
    return matched


def runtime_markers_for_name(process_name: str, cmdline: object) -> set[str]:
    """Имена jar/dll из cmdline именно этого процесса. Для прочих имён пусто.

    В журнал и на диск не пишутся: сравнение только с именами профиля в RAM.
    """
    suffix = _runtime_suffix(str(process_name or "").strip().lower())
    if not suffix:
        return set()
    return _runtime_markers_in_cmdline(cmdline, suffix)


def _classpath_pieces(token: str) -> list[str]:
    """Куски classpath: разделитель `:` или `;`, двоеточие диска Windows не режет путь."""
    text = str(token or "").strip().strip('"').strip("'")
    if "=" in text:
        text = text.rsplit("=", 1)[-1]
    parts: list[str] = []
    start = 0
    for index, ch in enumerate(text):
        drive = ch == ":" and index == start + 1 and text[start:start + 1].isalpha()
        if ch == ";" or (ch == ":" and not drive):
            parts.append(text[start:index])
            start = index + 1
    parts.append(text[start:])
    return [part for part in parts if part]


def _path_markers(path: str, suffix: str) -> set[str]:
    """Basename и хвосты пути. `versions/1.20.1/client.jar` даёт и `client.jar`, и `1.20.1/client.jar`."""
    parts = [part for part in path.replace("\\", "/").split("/") if part not in {"", ".", ".."}]
    if not parts or not parts[-1].lower().endswith(suffix):
        return set()
    found: set[str] = set()
    acc = ""
    for part in reversed(parts):
        low = part.lower()
        acc = low if not acc else f"{low}/{acc}"
        found.add(acc)
    return found


def _runtime_markers_in_cmdline(cmdline: object, suffix: str) -> set[str]:
    """Имена jar/dll из командной строки и каталог, в котором они лежат.

    Голый basename общий у двух версий (`client.jar`). Хвост пути их различает.
    В журнал и на диск не пишутся.
    """
    if not isinstance(cmdline, (list, tuple)) or suffix not in HOST_RUNTIME_SUFFIXES:
        return set()
    found: set[str] = set()
    for part in cmdline:
        for piece in _classpath_pieces(str(part)):
            found.update(_path_markers(piece, suffix))
    return found


class PosixProcessProbe:
    """Список запущенных процессов без захвата экрана (macOS и Linux)."""

    def get_running_process_names(self) -> set[str]:
        if psutil is None:
            return set()
        names: set[str] = set()
        for proc in psutil.process_iter(["name"]):
            try:
                name = str(proc.info.get("name") or "")
            except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                continue
            low = name.lower()
            if low:
                names.add(low)
            if not _runtime_suffix(low):
                continue
            try:
                cmdline = proc.cmdline()
            except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                continue
            names.update(runtime_markers_for_name(low, cmdline))
        return names

    def iter_matching_processes(self, names: set[str]) -> list[object]:
        """Тот же отбор, что у модульной iter_matching_processes."""
        return iter_matching_processes(names)

    def is_process_running(self, process_name: str) -> bool:
        return str(process_name or "").lower() in self.get_running_process_names()

    def get_foreground_info(self) -> Tuple[Optional[str], Optional[Tuple[int, int, int, int]]]:
        """Фокус окна на этих ОС не читаем: запущенная игра учитывается и в фоне."""
        return None, None

    def get_foreground_window_meta(self) -> Dict[str, object]:
        return {}

    def get_monitors_with_names(self) -> List[Tuple[str, Tuple[int, int, int, int]]]:
        return []

    def clear_latched_tokens(self) -> None:
        return None



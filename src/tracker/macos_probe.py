"""Передний план и простой на macOS без захвата экрана.

Опрос AppKit, Quartz и IOHID живёт в слое tracker, рядом с Win32/XInput
в `system_probe.py`. Лаунчер только подключает свой boot-лог через
`set_presence_log`: этот модуль не знает про `pywebview` и `launcher`.

Имя процесса берётся из пути исполняемого файла переднего приложения.
Если это java, javaw или dotnet, к сравнению добавляются jar/dll только
этого процесса: они живут в RAM и не пишутся в журнал.
Простой — минимум из клавиатуры/мыши (Quartz) и геймпада (IOHID), как
`WindowsSystemProbe.get_idle_seconds` с XInput. Quartz и IOHID вызываются
только когда эта игра на переднем плане: свёрнутая игра их не опрашивает,
и нажатие геймпада в другом окне не двигает отметку простоя.
Менеджер HID создаётся
на потоке, который его опрашивает, и снимается с run loop до выхода
этого потока: следующий запуск трекинга — новый поток и новый менеджер.
Менеджер с чужого run loop не читается. Цикл прокручивается перед
перечислением устройств: без расписания IOHIDManagerCopyDevices пуст
и в минимум попадает только Quartz.
Имя java, javaw и dotnet само по себе игру не включает: передним считается
только процесс, в чьей командной строке есть jar или dll этой игры.
Общий basename не подходит: `1.20.1/client.jar` и `1.21.1/client.jar` — разные игры.
Если AppKit недоступен, учёт остаётся «запущена, не в фокусе».
Нет модуля Quartz — idle_seconds() возвращает 0.0 и сессию сам не пишет.
Сбой вызова уже импортированного Quartz пишется в лог один раз и считается
бесконечным простоем: передний план без живого геймпада — AFK, не GAMEPLAY.
Нечисловой простой в describe_presence тоже не становится нулём: метка idle.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable, Iterable, List, Optional, Set, Tuple

from .platform_gate import IS_MACOS
from .system_probe import (
    HOST_PROCESS_NAMES,
    is_gamepad_active_sample,
    process_names_match,
    psutil,
    runtime_markers_for_name,
    runtime_markers_match,
)

__all__ = [
    "current_presence",
    "describe_presence",
    "frontmost_process_name",
    "frontmost_snapshot",
    "idle_seconds",
    "release_gamepad_monitor",
    "set_gamepad_unavailable_hook",
    "set_presence_log",
]


def _silent_presence_log(_msg: str) -> None:
    """Пока лаунчер не подключит boot-лог, сбои опроса никуда не пишутся."""
    return None


_presence_log: Callable[[str], None] = _silent_presence_log


def set_presence_log(callback: Callable[[str], None] | None) -> None:
    """Куда писать сбои Quartz и IOHID. None возвращает тихий лог."""
    global _presence_log
    _presence_log = callback if callback is not None else _silent_presence_log


_gamepad_unavailable_hook: Callable[[BaseException], None] | None = None


def set_gamepad_unavailable_hook(callback: Callable[[BaseException], None] | None) -> None:
    """Кого звать, когда ImportError отключил геймпад до конца процесса.

    None снимает подписчика. OSError загрузки IOKit или CoreFoundation сюда не
    приходит и диалог не показывает: на обычном Mac эти библиотеки уже в системе,
    сбой только пишется в лог, а опрос всё равно выключен до конца процесса.
    Лаунчер на ImportError показывает диалог: без сэмплов игра только с контроллера
    пишется как AFK.
    """
    global _gamepad_unavailable_hook
    _gamepad_unavailable_hook = callback


def _disable_hid_for_process(exc: BaseException) -> None:
    """Геймпад до конца процесса недоступен. ImportError ещё зовёт подписчика."""
    global _hid_unavailable, _gamepad_error_logged
    _hid_unavailable = True
    if not _gamepad_error_logged:
        _gamepad_error_logged = True
        _presence_log(
            "[PRESENCE] Геймпад macOS недоступен, простой считается по клавиатуре и мыши: "
            f"{type(exc).__name__}"
        )
    if not isinstance(exc, ImportError):
        return
    hook = _gamepad_unavailable_hook
    if hook is None:
        return
    try:
        hook(exc)
    except Exception as hook_exc:
        _presence_log(
            f"[PRESENCE] Не удалось сообщить, что геймпад недоступен: {type(hook_exc).__name__}"
        )


_presence_error_logged = False
_quartz_idle_error_logged = False
_gamepad_error_logged = False
_gamepad_lock = threading.Lock()
_last_gamepad_mono = 0.0

# Generic Desktop: джойстик, геймпад, multi-axis. Клавиатура (0x06) и мышь сюда не входят.
_HID_DESKTOP_USAGES = (4, 5, 8)
_HID_PAGE_DESKTOP = 0x01
_HID_PAGE_BUTTON = 0x09
_HID_STICK_USAGE = {0x30: 0, 0x31: 1, 0x33: 2, 0x34: 3}
_HID_EXTRA_STICK = {0x32: 2, 0x35: 3}
_HID_TRIGGER_USAGE = {0x32: 0, 0x35: 1}
_HID_HAT_USAGE = 0x39
_HID_INPUT_TYPES = frozenset({1, 2, 3})
_HidControl = Tuple[int, int, int, int, int]
class _HidOpenRetry(OSError):
    """IOHIDManagerOpen не открылся. Менеджер уже освобождён, повтор после паузы."""


_hid_api: Optional[object] = None
_hid_unavailable = False
_hid_run_loop_mode: Optional[int] = None
_hid_owner_ident: Optional[int] = None
_hid_run_loop: Optional[int] = None
# Тик опроса бывает 0.2 с. Повтор Open чаще этой паузы только нагружает IOKit.
_HID_OPEN_RETRY_SEC = 5.0
_hid_retry_after = 0.0
_gamepad_open_retry_logged = False
# CFRunLoopRunResult.kCFRunLoopRunHandledSource — источник обработан, можно забрать ещё один.
_HID_RUN_LOOP_HANDLED_SOURCE = 4
_HID_RUN_LOOP_PUMP_ROUNDS = 8


def _front_is_this_game(front: str, names: Set[str], markers: Set[str]) -> bool:
    """java/javaw/dotnet совпадают по jar/dll этого процесса, не по имени хоста.

    Если у игры есть путь от папки установки, общий `client.jar` её не включает.
    То же правило, что у запуска, живого статуса и «Закрыть игру».
    """
    if not front:
        return False
    if front in HOST_PROCESS_NAMES:
        return runtime_markers_match(names, markers)
    return front in names or not set(markers).isdisjoint(names)


def _is_front_game(
    process_names: Iterable[str],
    running_procs: Iterable[str],
    front_name: str,
    front_markers: Iterable[str] = (),
) -> bool:
    """Игра запущена и сейчас на переднем плане. Чужой java/dotnet сюда не проходит."""
    names = {str(name).strip().lower() for name in process_names if str(name).strip()}
    running = {str(name).strip().lower() for name in running_procs}
    if not process_names_match(names, running):
        return False
    front = str(front_name or "").strip().lower()
    markers = {str(item).strip().lower() for item in front_markers if str(item).strip()}
    return _front_is_this_game(front, names, markers)


def describe_presence(
    process_names: Iterable[str],
    running_procs: Iterable[str],
    idle_limit_sec: float,
    front_name: str,
    idle_sec: float,
    front_markers: Iterable[str] = (),
) -> str:
    """front — игра на переднем плане, idle — на переднем плане и без ввода, иначе пусто.

    front_markers — jar/dll переднего java/dotnet, не маркеры всех процессов в системе.
    Путь от папки установки важнее общего basename: чужой `client.jar` передний план не даёт.
    Имя java, javaw или dotnet в списке профиля само по себе передний план не даёт.
    Сюда приходит уже посчитанный простой. Нечисло даёт метку idle.
    """
    if not _is_front_game(process_names, running_procs, front_name, front_markers):
        return ""
    try:
        limit = float(idle_limit_sec)
    except (TypeError, ValueError):
        limit = 30.0
    try:
        idle = float(idle_sec)
    except (TypeError, ValueError):
        return "idle"
    if idle > limit:
        return "idle"
    return "front"


def _frontmost_application() -> Tuple[str, int]:
    """Имя исполняемого файла и pid переднего приложения. Вне macOS — пустое имя и 0."""
    if not IS_MACOS:
        return "", 0
    try:
        from AppKit import NSWorkspace
    except ImportError:
        return "", 0
    try:
        app = NSWorkspace.sharedWorkspace().frontmostApplication()
        if app is None:
            return "", 0
        try:
            pid = int(app.processIdentifier() or 0)
        except (TypeError, ValueError):
            pid = 0
        url = app.executableURL()
        if url is not None:
            name = str(url.lastPathComponent() or "").strip()
            if name:
                return name.lower(), pid
        return str(app.localizedName() or "").strip().lower(), pid
    except (OSError, AttributeError, TypeError):
        return "", 0


def frontmost_process_name() -> str:
    """Имя исполняемого файла приложения на переднем плане. Вне macOS — пустая строка."""
    name, _pid = _frontmost_application()
    return name


def frontmost_snapshot() -> Tuple[str, Set[str]]:
    """Имя и jar/dll переднего приложения. Вне macOS — пустые имя и маркеры.

    Учёт запуска снимает этот снимок один раз за тик и передаёт его в
    `current_presence`, чтобы AppKit и cmdline java/dotnet не читались
    заново для каждой активной игры.
    """
    global _presence_error_logged
    if not IS_MACOS:
        return "", set()
    try:
        front_name, front_pid = _frontmost_application()
        return front_name, _frontmost_runtime_markers(front_name, front_pid)
    except (OSError, AttributeError, TypeError, ValueError, RuntimeError) as exc:
        if not _presence_error_logged:
            _presence_error_logged = True
            _presence_log(
                f"[PRESENCE] Фокус macOS недоступен, остаётся учёт запуска: {type(exc).__name__}"
            )
        return "", set()


def _frontmost_runtime_markers(process_name: str, pid: int) -> Set[str]:
    """Jar/dll cmdline переднего java/javaw/dotnet. Чужие процессы не читаются."""
    low = str(process_name or "").strip().lower()
    if pid <= 0 or low not in HOST_PROCESS_NAMES or psutil is None:
        return set()
    try:
        cmdline = psutil.Process(pid).cmdline()
    except (psutil.Error, OSError, ValueError, AttributeError):
        return set()
    return runtime_markers_for_name(low, cmdline)


def _reset_gamepad_idle() -> None:
    """Сбрасывает отметку геймпада. Нужно тестам, чтобы тики не делили одно время."""
    global _last_gamepad_mono
    with _gamepad_lock:
        _last_gamepad_mono = 0.0


def _note_gamepad_activity() -> None:
    global _last_gamepad_mono
    with _gamepad_lock:
        _last_gamepad_mono = time.monotonic()


def _gamepad_idle_seconds() -> Optional[float]:
    """Секунды с последнего ненулевого сэмпла. None — в этом процессе геймпад ещё не оживал."""
    with _gamepad_lock:
        seen = _last_gamepad_mono
    if seen <= 0:
        return None
    return max(0.0, time.monotonic() - seen)


def _axis_to_signed(value: int, logical_min: int, logical_max: int) -> int:
    """Линейно переводит ось HID в диапазон стика XInput, центр диапазона — ноль."""
    span = logical_max - logical_min
    if span <= 0:
        return 0
    norm = ((int(value) - logical_min) / span) * 2.0 - 1.0
    norm = max(-1.0, min(1.0, norm))
    return max(-32767, min(32767, int(round(norm * 32767))))


def _axis_to_trigger(value: int, logical_min: int, logical_max: int) -> int:
    span = logical_max - logical_min
    if span <= 0:
        return 0
    norm = (int(value) - logical_min) / span
    norm = max(0.0, min(1.0, norm))
    return max(0, min(255, int(round(norm * 255))))


def _hat_is_down(value: int, logical_min: int, logical_max: int) -> bool:
    """8 и 15 — типичные нейтрали крестовины. Направление внутри диапазона — нажатие."""
    if value in (8, 15, -1):
        return False
    return logical_min <= value <= logical_max and (logical_max - logical_min) >= 7


def _prefer_abs(current: int, new: int) -> int:
    return new if abs(new) > abs(current) else current


def _xinput_sample_from_controls(
    controls: Iterable[_HidControl],
) -> Tuple[int, int, int, int, int, int, int]:
    """Сводит элементы одного устройства к сэмплу, который понимает `is_gamepad_active_sample`."""
    buttons = 0
    triggers = [0, 0]
    sticks = [0, 0, 0, 0]
    for page, usage, value, logical_min, logical_max in controls:
        if page == _HID_PAGE_BUTTON and value:
            buttons = 1
            continue
        if page != _HID_PAGE_DESKTOP:
            continue
        if usage == _HID_HAT_USAGE and _hat_is_down(value, logical_min, logical_max):
            buttons = 1
            continue
        if usage in _HID_STICK_USAGE or (usage in _HID_EXTRA_STICK and logical_min < 0):
            slot = _HID_STICK_USAGE[usage] if usage in _HID_STICK_USAGE else _HID_EXTRA_STICK[usage]
            sticks[slot] = _prefer_abs(sticks[slot], _axis_to_signed(value, logical_min, logical_max))
            continue
        if usage in _HID_TRIGGER_USAGE and logical_min >= 0:
            slot = _HID_TRIGGER_USAGE[usage]
            triggers[slot] = max(triggers[slot], _axis_to_trigger(value, logical_min, logical_max))
    return (buttons, triggers[0], triggers[1], sticks[0], sticks[1], sticks[2], sticks[3])


def _pump_hid_run_loop(cf: Any, mode: Optional[int] = None) -> None:
    """Коротко прокручивает run loop, чтобы матчинг HID успел заполнить список устройств."""
    chosen = _hid_run_loop_mode if mode is None else mode
    if not chosen:
        return
    for _ in range(_HID_RUN_LOOP_PUMP_ROUNDS):
        if int(cf.CFRunLoopRunInMode(chosen, 0.0, True)) != _HID_RUN_LOOP_HANDLED_SOURCE:
            return


def _release_hid_manager(cf: Any, manager: int) -> None:
    """Освобождает менеджер, который ещё не открыт и не стоит на run loop."""
    try:
        if manager:
            cf.CFRelease(manager)
    except (OSError, AttributeError, TypeError, ValueError):
        pass


def _release_unopened_hid_manager(iokit: Any, cf: Any, manager: int, run_loop: int, mode: int) -> None:
    """Снимает менеджер, который уже на run loop, но IOHIDManagerOpen не удался.

    Close не вызывается: сессия не открыта. Сбой снятия не мешает CFRelease.
    """
    try:
        iokit.IOHIDManagerUnscheduleFromRunLoop(manager, run_loop, mode)
    except (OSError, AttributeError, TypeError, ValueError):
        pass
    _release_hid_manager(cf, manager)


def _schedule_and_open_hid_manager(iokit: Any, cf: Any, manager: int, mode: int) -> None:
    """Schedule, затем Open. Без расписания IOHIDManagerCopyDevices остаётся пустым.

    Ошибка Open снимает менеджер с run loop и освобождает его. Флаг недоступности
    не ставится: вызывающий повторит создание после паузы. Нулевой run loop
    освобождает менеджер до Schedule.
    """
    global _hid_owner_ident, _hid_run_loop
    run_loop = cf.CFRunLoopGetCurrent()
    if not run_loop:
        _release_hid_manager(cf, manager)
        raise OSError("CFRunLoopGetCurrent")
    iokit.IOHIDManagerScheduleWithRunLoop(manager, run_loop, mode)
    if int(iokit.IOHIDManagerOpen(manager, 0)) != 0:
        _release_unopened_hid_manager(iokit, cf, manager, int(run_loop), mode)
        raise _HidOpenRetry("IOHIDManagerOpen")
    _hid_run_loop = int(run_loop)
    _hid_owner_ident = threading.get_ident()
    _pump_hid_run_loop(cf, mode)


def _configure_hid_manager(
    iokit: Any,
    cf: Any,
    ctypes: Any,
    objc: Any,
    array_type: Any,
    dict_type: Any,
    manager: int,
) -> int:
    """Фильтр устройств и режим run loop. До Open сбой освобождает менеджер."""
    try:
        matches = array_type.arrayWithArray_([
            dict_type.dictionaryWithDictionary_({"DeviceUsagePage": _HID_PAGE_DESKTOP, "DeviceUsage": usage})
            for usage in _HID_DESKTOP_USAGES
        ])
        iokit.IOHIDManagerSetDeviceMatchingMultiple(manager, objc.pyobjc_id(matches))
        mode_ref = ctypes.c_void_p.in_dll(cf, "kCFRunLoopDefaultMode")
        mode = int(mode_ref.value or 0)
        if not mode:
            raise OSError("kCFRunLoopDefaultMode")
        return mode
    except Exception:
        _release_hid_manager(cf, manager)
        raise


def _load_hid_api() -> object:
    """IOHIDManager потока, который его создал. Клавиатура и мышь в выборку не попадают."""
    import ctypes

    import objc
    from Foundation import NSArray, NSDictionary

    iokit = ctypes.CDLL("/System/Library/Frameworks/IOKit.framework/IOKit")
    cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    iokit.IOHIDManagerCreate.restype = ctypes.c_void_p
    iokit.IOHIDManagerCreate.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    iokit.IOHIDManagerSetDeviceMatchingMultiple.restype = None
    iokit.IOHIDManagerSetDeviceMatchingMultiple.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    iokit.IOHIDManagerOpen.restype = ctypes.c_int32
    iokit.IOHIDManagerOpen.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    iokit.IOHIDManagerScheduleWithRunLoop.restype = None
    iokit.IOHIDManagerScheduleWithRunLoop.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    # void, не IOReturn: restype=c_int32 читает мусор из регистра возврата.
    iokit.IOHIDManagerUnscheduleFromRunLoop.restype = None
    iokit.IOHIDManagerUnscheduleFromRunLoop.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    iokit.IOHIDManagerClose.restype = ctypes.c_int32
    iokit.IOHIDManagerClose.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    iokit.IOHIDManagerCopyDevices.restype = ctypes.c_void_p
    iokit.IOHIDManagerCopyDevices.argtypes = [ctypes.c_void_p]
    iokit.IOHIDDeviceCopyMatchingElements.restype = ctypes.c_void_p
    iokit.IOHIDDeviceCopyMatchingElements.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32]
    iokit.IOHIDDeviceGetValue.restype = ctypes.c_int32
    iokit.IOHIDDeviceGetValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    iokit.IOHIDValueGetIntegerValue.restype = ctypes.c_int64
    iokit.IOHIDValueGetIntegerValue.argtypes = [ctypes.c_void_p]
    for name in (
        "IOHIDElementGetUsagePage",
        "IOHIDElementGetUsage",
        "IOHIDElementGetType",
    ):
        fn = getattr(iokit, name)
        fn.restype = ctypes.c_uint32
        fn.argtypes = [ctypes.c_void_p]
    for name in ("IOHIDElementGetLogicalMin", "IOHIDElementGetLogicalMax"):
        fn = getattr(iokit, name)
        fn.restype = ctypes.c_int64
        fn.argtypes = [ctypes.c_void_p]
    cf.CFSetGetCount.restype = ctypes.c_ssize_t
    cf.CFSetGetCount.argtypes = [ctypes.c_void_p]
    cf.CFSetGetValues.restype = None
    cf.CFSetGetValues.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    cf.CFArrayGetCount.restype = ctypes.c_ssize_t
    cf.CFArrayGetCount.argtypes = [ctypes.c_void_p]
    cf.CFArrayGetValueAtIndex.restype = ctypes.c_void_p
    cf.CFArrayGetValueAtIndex.argtypes = [ctypes.c_void_p, ctypes.c_ssize_t]
    cf.CFRelease.restype = None
    cf.CFRelease.argtypes = [ctypes.c_void_p]
    cf.CFRunLoopGetCurrent.restype = ctypes.c_void_p
    cf.CFRunLoopGetCurrent.argtypes = []
    cf.CFRunLoopRunInMode.restype = ctypes.c_int32
    cf.CFRunLoopRunInMode.argtypes = [ctypes.c_void_p, ctypes.c_double, ctypes.c_bool]

    manager = iokit.IOHIDManagerCreate(None, 0)
    if not manager:
        raise OSError("IOHIDManagerCreate")
    mode = _configure_hid_manager(iokit, cf, ctypes, objc, NSArray, NSDictionary, manager)
    global _hid_run_loop_mode
    _hid_run_loop_mode = mode
    _schedule_and_open_hid_manager(iokit, cf, manager, mode)
    return iokit, cf, manager, ctypes


def _drop_foreign_hid_api() -> None:
    """Забывает менеджер другого потока. Его run loop отсюда не трогаем."""
    global _hid_api, _hid_owner_ident, _hid_run_loop
    _hid_api = None
    _hid_owner_ident = None
    _hid_run_loop = None


def _this_thread_owns_hid() -> bool:
    """Менеджер создан на этом потоке. Чужой run loop отсюда не читается и не закрывается."""
    return _hid_api is not None and _hid_owner_ident == threading.get_ident()


def _hid_api_or_none() -> Optional[Tuple[object, object, int, object]]:
    """Менеджер этого потока. Чужой run loop не опрашивается: сэмплы на нём не обновляются.

    ImportError модулей objc или Foundation и OSError загрузки IOKit или CoreFoundation
    отключают опрос до конца процесса. Диалог зовёт только ImportError
    (set_gamepad_unavailable_hook): сэмплов нет, игра только с контроллера пишется
    как AFK по простою Quartz. OSError этих системных библиотек диалог не показывает.
    Сбой IOHIDManagerOpen менеджер уже освободил: флаг недоступности не ставится,
    следующая попытка — после паузы.
    """
    global _hid_api, _gamepad_open_retry_logged
    global _hid_owner_ident, _hid_retry_after
    if _hid_unavailable:
        return None
    if _hid_retry_after > time.monotonic():
        return None
    ident = threading.get_ident()
    if _this_thread_owns_hid():
        return _hid_api  # type: ignore[return-value]
    if _hid_api is not None:
        _drop_foreign_hid_api()
    try:
        _hid_api = _load_hid_api()
    except _HidOpenRetry:
        _hid_retry_after = time.monotonic() + _HID_OPEN_RETRY_SEC
        if not _gamepad_open_retry_logged:
            _gamepad_open_retry_logged = True
            _presence_log("[PRESENCE] IOHIDManagerOpen не открылся, повтор после паузы")
        return None
    except Exception as exc:
        _disable_hid_for_process(exc)
        return None
    _hid_retry_after = 0.0
    _hid_owner_ident = ident
    return _hid_api  # type: ignore[return-value]


def release_gamepad_monitor() -> None:
    """Снимает IOHIDManager с run loop этого потока. Следующий запуск создаёт новый.

    Вызывается из worker до выхода потока. Чужой поток менеджер не закрывает:
    Unschedule с мёртвого run loop не вызывается.
    """
    global _hid_api, _hid_owner_ident, _hid_run_loop
    api = _hid_api
    loop = _hid_run_loop
    mode = _hid_run_loop_mode
    if not _this_thread_owns_hid():
        return
    _hid_api = None
    _hid_owner_ident = None
    _hid_run_loop = None
    iokit, cf, manager, _ctypes = api  # type: ignore[misc]
    try:
        if loop and mode:
            try:
                iokit.IOHIDManagerUnscheduleFromRunLoop(manager, loop, mode)
            except (OSError, AttributeError, TypeError, ValueError) as exc:
                _presence_log(f"[PRESENCE] Не удалось снять геймпад с run loop: {type(exc).__name__}")
        iokit.IOHIDManagerClose(manager, 0)
        cf.CFRelease(manager)
    except (OSError, AttributeError, TypeError, ValueError) as exc:
        _presence_log(f"[PRESENCE] Не удалось закрыть геймпад: {type(exc).__name__}")


def _device_controls(api: Tuple[object, object, int, object], device: int) -> List[_HidControl]:
    iokit, cf, _manager, ctypes = api
    elements = iokit.IOHIDDeviceCopyMatchingElements(device, None, 0)
    if not elements:
        return []
    found: List[_HidControl] = []
    try:
        count = int(cf.CFArrayGetCount(elements))
        for index in range(count):
            element = cf.CFArrayGetValueAtIndex(elements, index)
            if not element or int(iokit.IOHIDElementGetType(element)) not in _HID_INPUT_TYPES:
                continue
            logical_min = int(iokit.IOHIDElementGetLogicalMin(element))
            logical_max = int(iokit.IOHIDElementGetLogicalMax(element))
            if logical_max <= logical_min:
                continue
            out = ctypes.c_void_p()
            status = iokit.IOHIDDeviceGetValue(device, element, ctypes.byref(out))
            # Get-правило: IOHIDValueRef принадлежит IOKit. CFRelease на ней роняет процесс.
            value_ref = out.value
            if status != 0 or not value_ref:
                continue
            reading = int(iokit.IOHIDValueGetIntegerValue(value_ref))
            found.append((
                int(iokit.IOHIDElementGetUsagePage(element)),
                int(iokit.IOHIDElementGetUsage(element)),
                reading,
                logical_min,
                logical_max,
            ))
    finally:
        cf.CFRelease(elements)
    return found


def _connected_gamepad_samples() -> List[Tuple[int, int, int, int, int, int, int]]:
    """Текущие сэмплы геймпадов в шкале XInput. Нет устройств или IOHID — пустой список."""
    global _gamepad_error_logged
    if not IS_MACOS:
        return []
    api = _hid_api_or_none()
    if api is None:
        return []
    iokit, cf, manager, ctypes = api
    try:
        _pump_hid_run_loop(cf)
        devices = iokit.IOHIDManagerCopyDevices(manager)
    except (OSError, AttributeError, TypeError, ValueError, RuntimeError) as exc:
        devices = None
        if not _gamepad_error_logged:
            _gamepad_error_logged = True
            _presence_log(f"[PRESENCE] Геймпад macOS недоступен, простой считается по клавиатуре и мыши: {type(exc).__name__}")
    if not devices:
        return []
    samples: List[Tuple[int, int, int, int, int, int, int]] = []
    try:
        count = int(cf.CFSetGetCount(devices))
        buf = (ctypes.c_void_p * count)() if count > 0 else ()
        if count > 0:
            cf.CFSetGetValues(devices, buf)
        for device in buf:
            if not device:
                continue
            controls = _device_controls(api, device)
            if controls:
                samples.append(_xinput_sample_from_controls(controls))
    except (OSError, AttributeError, TypeError, ValueError, RuntimeError) as exc:
        if not _gamepad_error_logged:
            _gamepad_error_logged = True
            _presence_log(f"[PRESENCE] Геймпад macOS недоступен, простой считается по клавиатуре и мыши: {type(exc).__name__}")
        return []
    finally:
        cf.CFRelease(devices)
    return samples


def _poll_gamepads(stick_deadzone: int, trigger_deadzone: int) -> None:
    """Как XInput: зажатая кнопка и отклонённый стик — это всё ещё ввод, не только смена пакета."""
    try:
        stick = int(stick_deadzone)
        trigger = int(trigger_deadzone)
    except (TypeError, ValueError):
        stick, trigger = 7849, 30
    for sample in _connected_gamepad_samples():
        buttons, lt, rt, lx, ly, rx, ry = sample
        if is_gamepad_active_sample(buttons, lt, rt, lx, ly, rx, ry, stick, trigger):
            _note_gamepad_activity()
            return


def _session_idle_seconds(stick_deadzone: int, trigger_deadzone: int) -> float:
    """Минимум простоя указателя и геймпада. Геймпад без единого сэмпла в минимум не входит."""
    pointer = idle_seconds()
    _poll_gamepads(stick_deadzone, trigger_deadzone)
    gamepad = _gamepad_idle_seconds()
    if gamepad is None:
        return pointer
    return min(pointer, gamepad)


def idle_seconds() -> float:
    """Секунды с последнего события клавиатуры или мыши.

    Вне macOS и без модуля Quartz — 0.0. Этот ноль сессию не пишет.
    Сбой уже импортированного Quartz пишется в лог один раз и возвращает бесконечный
    простой: передний план без живого геймпада пишется как AFK. Живой геймпад берёт
    минимум и по-прежнему держит игру.
    """
    global _quartz_idle_error_logged
    if not IS_MACOS:
        return 0.0
    try:
        import Quartz
    except ImportError:
        return 0.0
    try:
        idle = Quartz.CGEventSourceSecondsSinceLastEventType(
            Quartz.kCGEventSourceStateCombinedSessionState,
            Quartz.kCGAnyInputEventType,
        )
        return max(0.0, float(idle))
    except (OSError, AttributeError, TypeError, ValueError) as exc:
        if not _quartz_idle_error_logged:
            _quartz_idle_error_logged = True
            _presence_log(
                "[PRESENCE] Quartz не отдал простой, передний план без геймпада "
                f"пишется как AFK: {type(exc).__name__}"
            )
        return float("inf")


def current_presence(
    process_names: Iterable[str],
    running_procs: Set[str],
    idle_limit_sec: float,
    *,
    stick_deadzone: int = 7849,
    trigger_deadzone: int = 30,
    front: Optional[Tuple[str, Iterable[str]]] = None,
) -> str:
    """Метка фокуса для цикла учёта запуска. На Windows и Linux всегда пустая.

    stick_deadzone и trigger_deadzone — пороги профиля, те же числа, что у XInput.
    front — снимок (имя, jar/dll) с этого тика. Без него снимок читается здесь.
    Quartz и IOHID опрашиваются только если эта игра на переднем плане:
    свёрнутая игра системный простой не читает и отметку геймпада не двигает.
    """
    global _presence_error_logged
    if not IS_MACOS:
        return ""
    try:
        if front is None:
            front_name, front_markers = frontmost_snapshot()
        else:
            front_name, front_markers = front
        names = tuple(process_names)
        markers = tuple(front_markers)
        if not _is_front_game(names, running_procs, front_name, markers):
            return ""
        return describe_presence(
            names,
            running_procs,
            idle_limit_sec,
            front_name,
            _session_idle_seconds(stick_deadzone, trigger_deadzone),
            markers,
        )
    except (OSError, AttributeError, TypeError, ValueError, RuntimeError) as exc:
        if not _presence_error_logged:
            _presence_error_logged = True
            _presence_log(f"[PRESENCE] Фокус macOS недоступен, остаётся учёт запуска: {type(exc).__name__}")
        return ""

"""Передний план и простой на macOS без захвата экрана.

Имя процесса берётся из пути исполняемого файла переднего приложения.
Если это java, javaw или dotnet, к сравнению добавляются jar/dll только
этого процесса: они живут в RAM и не пишутся в журнал.
Простой — время с последнего события ввода в текущей сессии.
Если AppKit или Quartz недоступны, учёт остаётся «запущена, не в фокусе».
"""

from __future__ import annotations

import sys
from typing import Iterable, Set, Tuple

from launcher.runtime import boot_log
from tracker.system_probe import psutil, runtime_markers_for_name

__all__ = ["current_presence", "describe_presence", "frontmost_process_name", "idle_seconds"]

_presence_error_logged = False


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
    """
    names = {str(name).strip().lower() for name in process_names if str(name).strip()}
    running = {str(name).strip().lower() for name in running_procs}
    if not names or names.isdisjoint(running):
        return ""
    front = str(front_name or "").strip().lower()
    markers = {str(item).strip().lower() for item in front_markers if str(item).strip()}
    if not front or (front not in names and markers.isdisjoint(names)):
        return ""
    try:
        limit = float(idle_limit_sec)
    except (TypeError, ValueError):
        limit = 30.0
    try:
        idle = float(idle_sec)
    except (TypeError, ValueError):
        idle = 0.0
    if idle > limit:
        return "idle"
    return "front"


def _frontmost_application() -> Tuple[str, int]:
    """Имя исполняемого файла и pid переднего приложения. Вне macOS — пустое имя и 0."""
    if sys.platform != "darwin":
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


def _frontmost_runtime_markers(process_name: str, pid: int) -> Set[str]:
    """Jar/dll cmdline переднего java/javaw/dotnet. Чужие процессы не читаются."""
    low = str(process_name or "").strip().lower()
    if pid <= 0 or low not in {"java", "javaw", "dotnet"} or psutil is None:
        return set()
    try:
        cmdline = psutil.Process(pid).cmdline()
    except (psutil.Error, OSError, ValueError, AttributeError):
        return set()
    return runtime_markers_for_name(low, cmdline)


def idle_seconds() -> float:
    """Секунды с последнего ввода в сессии. Вне macOS и при ошибке Quartz — 0."""
    if sys.platform != "darwin":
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
    except (OSError, AttributeError, TypeError, ValueError):
        return 0.0


def current_presence(process_names: Iterable[str], running_procs: Set[str], idle_limit_sec: float) -> str:
    """Метка фокуса для цикла учёта запуска. На Windows и Linux всегда пустая."""
    global _presence_error_logged
    if sys.platform != "darwin":
        return ""
    try:
        front_name, front_pid = _frontmost_application()
        return describe_presence(
            process_names,
            running_procs,
            idle_limit_sec,
            front_name,
            idle_seconds(),
            _frontmost_runtime_markers(front_name, front_pid),
        )
    except (OSError, AttributeError, TypeError, ValueError, RuntimeError) as exc:
        if not _presence_error_logged:
            _presence_error_logged = True
            boot_log(f"[PRESENCE] Фокус macOS недоступен, остаётся учёт запуска: {type(exc).__name__}")
        return ""

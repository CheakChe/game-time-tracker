"""Проводник учёта запуска: boot-лог лаунчера для опроса в tracker.

Сам опрос переднего плана, Quartz и IOHID живёт в `tracker.macos_probe`.
Этот модуль подключает `boot_log` и диалог, если ImportError отключил геймпад.
"""

from __future__ import annotations

from launcher.runtime import BOOT_LOG_PATH, boot_log, show_fatal_box
from tracker.macos_probe import (
    current_presence,
    describe_presence,
    frontmost_process_name,
    idle_seconds,
    release_gamepad_monitor,
    set_gamepad_unavailable_hook,
    set_presence_log,
)

__all__ = [
    "current_presence",
    "describe_presence",
    "frontmost_process_name",
    "idle_seconds",
    "release_gamepad_monitor",
]

def _report_gamepad_import_failure(exc: BaseException) -> None:
    """Игра только с контроллера без этого диалога молча пишется как AFK."""
    show_fatal_box(
        "Game Time Tracker — геймпад",
        "Опрос геймпада не включился: нет PyObjC.\n"
        "Сэмплов контроллера нет, простой берётся по клавиатуре и мыши, "
        "поэтому игра только с контроллера записывается как AFK.\n\n"
        f"{type(exc).__name__}: {exc}\n\nЛог: {BOOT_LOG_PATH}",
        once_key="gamepad-import",
    )


set_presence_log(boot_log)
set_gamepad_unavailable_hook(_report_gamepad_import_failure)

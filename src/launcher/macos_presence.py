"""Проводник учёта запуска: boot-лог лаунчера для опроса в tracker.

Сам опрос переднего плана, Quartz и IOHID живёт в `tracker.macos_probe`.
Этот модуль подключает `boot_log` и диалог, если ImportError отключил геймпад.
OSError загрузки IOKit диалог не вызывает: библиотека уже в системе, сбой только в логе.
"""

from __future__ import annotations

from launcher.runtime import BOOT_LOG_PATH, boot_log, show_fatal_box
from tracker.macos_probe import (
    current_presence,
    describe_presence,
    frontmost_process_name,
    frontmost_snapshot,
    idle_seconds,
    release_gamepad_monitor,
    set_gamepad_unavailable_hook,
    set_presence_log,
)

__all__ = [
    "current_presence",
    "describe_presence",
    "frontmost_process_name",
    "frontmost_snapshot",
    "idle_seconds",
    "release_gamepad_monitor",
]

def _report_gamepad_import_failure(exc: BaseException) -> None:
    """Игра только с контроллера без этого диалога молча пишется как AFK.

    Имя модуля остаётся в boot-логе. В диалоге его нет.
    """
    boot_log(
        "[PRESENCE] Опрос геймпада не включился, игра только с контроллера "
        f"записывается как AFK: {type(exc).__name__}: {exc}"
    )
    show_fatal_box(
        "Game Time Tracker — геймпад",
        "Опрос геймпада не включился.\n"
        "Сэмплов контроллера нет, простой берётся по клавиатуре и мыши, "
        "поэтому игра только с контроллера записывается как AFK.\n\n"
        f"Лог: {BOOT_LOG_PATH}",
        once_key="gamepad-import",
    )


set_presence_log(boot_log)
set_gamepad_unavailable_hook(_report_gamepad_import_failure)

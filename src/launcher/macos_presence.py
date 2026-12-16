"""Проводник учёта запуска: boot-лог лаунчера для опроса в tracker.

Сам опрос переднего плана, Quartz и IOHID живёт в `tracker.macos_probe`.
Этот модуль только подключает `boot_log` и отдаёт те же функции циклу учёта.
"""

from __future__ import annotations

from launcher.runtime import boot_log
from tracker.macos_probe import (
    current_presence,
    describe_presence,
    frontmost_process_name,
    idle_seconds,
    release_gamepad_monitor,
    set_presence_log,
)

__all__ = [
    "current_presence",
    "describe_presence",
    "frontmost_process_name",
    "idle_seconds",
    "release_gamepad_monitor",
]

set_presence_log(boot_log)

"""Общий контракт иконки в строке состояния: Win32-трей и меню macOS (слой launcher)."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

__all__ = ["StatusController", "status_menu_labels"]


def status_menu_labels(tracking_running: bool) -> list[tuple[str, str]]:
    """Подписи пунктов строки состояния. Одни слова у трея Windows и меню macOS.

    Ключи open, toggle и quit. Команды Win32 и селекторы AppKit к ним подключаются снаружи.
    """
    track = "Остановить трекинг" if tracking_running else "Запустить трекинг"
    return [
        ("open", "Открыть Game Time Tracker"),
        ("toggle", track),
        ("quit", "Выход"),
    ]


@runtime_checkable
class StatusController(Protocol):
    """Иконка, которую main создаёт один раз и закрывает через stop()."""

    def start(self) -> bool:
        """Показывает иконку. False, если платформа или API недоступны."""
        ...

    def stop(self) -> None:
        """Убирает иконку. Повторный вызов ничего не делает."""
        ...

    @property
    def is_active(self) -> bool:
        """True, пока иконка показана."""
        ...

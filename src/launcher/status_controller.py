"""Общий контракт иконки в строке состояния: Win32-трей и меню macOS (слой launcher)."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

__all__ = ["StatusController"]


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

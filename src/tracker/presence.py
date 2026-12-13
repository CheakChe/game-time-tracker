"""Состояние «процесс запущен» без захвата экрана.

Windows по-прежнему считает чистую игру через DXGI и OCR.
На macOS цикл учёта запуска только помечает, на переднем плане окно или нет.
FOCUSED и AFK увеличивают «в фокусе», но не «чистую игру».
"""

from __future__ import annotations

from tracker.state import GameState

__all__ = ["presence_reason", "presence_state"]


def presence_state(is_running: bool, presence: str) -> GameState:
    """Возвращает состояние по факту запуска и метке фокуса (front / idle / пусто)."""
    if not is_running:
        return GameState.NOT_RUNNING
    if presence == "idle":
        return GameState.AFK
    if presence == "front":
        return GameState.FOCUSED
    return GameState.UNFOCUSED


def presence_reason(is_running: bool, presence: str) -> str:
    """Короткий код причины. Пустая метка на Windows сохраняет прежние строки."""
    if not is_running:
        return "tier0_not_running"
    if presence == "front":
        return "tier0_front"
    if presence == "idle":
        return "tier0_idle"
    return "tier0_unfocused"

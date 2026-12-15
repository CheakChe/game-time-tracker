"""Состояние «процесс запущен» без захвата экрана.

Windows по-прежнему различает меню и геймплей через DXGI и OCR.
Без захвата передний план пишется как GAMEPLAY — то же состояние, что чистая игра в Windows.
AFK и отсутствие фокуса чистую игру не увеличивают.
"""

from __future__ import annotations

from .state import GameState

__all__ = ["presence_reason", "presence_state"]


def presence_state(is_running: bool, presence: str) -> GameState:
    """Возвращает состояние по факту запуска и метке фокуса (front / idle / пусто)."""
    if not is_running:
        return GameState.NOT_RUNNING
    if presence == "idle":
        return GameState.AFK
    if presence == "front":
        return GameState.GAMEPLAY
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

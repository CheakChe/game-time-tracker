"""Состояния игровой сессии (доменный слой tracker)."""

from __future__ import annotations

from enum import Enum

__all__ = [
    "GameState",
    "_BUILTIN_STATE_VALUES",
    "as_play_state",
    "state_str",
]


class GameState(str, Enum):
    NOT_RUNNING = "NOT_RUNNING"
    UNFOCUSED = "UNFOCUSED"
    FOCUSED = "FOCUSED"  # старые интервалы переднего плана; новые пишутся как GAMEPLAY
    AFK = "AFK"
    CUTSCENE = "CUTSCENE"
    LOADING = "LOADING"
    DEATH = "DEATH"
    MENU = "MENU"
    SETTINGS = "SETTINGS"
    PAUSE = "PAUSE"
    INVENTORY = "INVENTORY"
    GAMEPLAY = "GAMEPLAY"


_BUILTIN_STATE_VALUES = {s.value for s in GameState}


def as_play_state(state: str) -> str:
    """Считает прежнюю метку FOCUSED геймплеем. Новые интервалы так не пишутся."""
    if state == GameState.FOCUSED.value:
        return GameState.GAMEPLAY.value
    return state


def state_str(state) -> str:
    """Преобразует GameState или произвольное пользовательское состояние в строку."""
    if state is None:
        return ""
    if isinstance(state, GameState):
        return state.value
    return str(state)

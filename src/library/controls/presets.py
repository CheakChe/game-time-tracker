"""Жанровые пресеты управления по умолчанию (fallback при отсутствии читаемого конфига) (слой library)."""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Optional, Tuple

from tracker.input_patterns import DEFAULT_INPUT_BINDINGS

from ..models import GameMeta
from .base import DetectedControls, merge_detected_bindings

__all__ = [
    "GENRE_PRESETS",
    "pick_genre_preset",
    "GenrePresetControlParser",
]

GENRE_PRESETS: Dict[str, Tuple[str, Dict[str, List[str]]]] = {
    "fps": (
        "Жанровый пресет: Шутер / FPS",
        {
            "move": ["W", "A", "S", "D", "GP_LSTICK"],
            "action_combat": ["LMB", "RMB", "R", "SPACE", "LSHIFT", "LCTRL", "G", "Q", "1", "2", "3", "4", "GP_RT", "GP_LT", "GP_RB"],
            "pause_toggle": ["ESC", "GP_START"],
            "inventory_toggle": ["TAB", "I", "B", "GP_BACK"],
            "map_toggle": ["M", "TAB"],
            "interact_dialogue": ["E", "F", "GP_X"],
            "skip_cutscene": ["ESC", "SPACE", "GP_B"],
        },
    ),
    "rpg": (
        "Жанровый пресет: RPG / Action-RPG",
        {
            "move": ["W", "A", "S", "D", "GP_LSTICK"],
            "action_combat": ["LMB", "RMB", "SPACE", "LSHIFT", "Q", "E", "R", "1", "2", "3", "4", "GP_X", "GP_Y", "GP_RB", "GP_RT"],
            "pause_toggle": ["ESC", "GP_START"],
            "inventory_toggle": ["I", "TAB", "B", "K", "J", "GP_BACK"],
            "map_toggle": ["M", "G"],
            "interact_dialogue": ["E", "F", "SPACE", "ENTER", "GP_A"],
            "skip_cutscene": ["ESC", "SPACE", "ENTER", "GP_B"],
        },
    ),
    "strategy": (
        "Жанровый пресет: Стратегия / Изометрия",
        {
            "move": ["W", "A", "S", "D", "UP", "DOWN", "LEFT", "RIGHT"],
            "action_combat": ["LMB", "RMB", "Q", "W", "E", "R", "1", "2", "3", "4", "SPACE"],
            "pause_toggle": ["ESC", "SPACE", "P"],
            "inventory_toggle": ["I", "TAB", "C"],
            "map_toggle": ["M", "TAB"],
            "interact_dialogue": ["LMB", "ENTER", "SPACE"],
            "skip_cutscene": ["ESC", "SPACE"],
        },
    ),
    "platformer": (
        "Жанровый пресет: Платформер / Метроидвания",
        {
            "move": ["A", "D", "W", "S", "LEFT", "RIGHT", "UP", "DOWN", "GP_LSTICK", "GP_DPAD"],
            "action_combat": ["SPACE", "Z", "X", "C", "LSHIFT", "LMB", "RMB", "GP_A", "GP_X", "GP_Y", "GP_RB"],
            "pause_toggle": ["ESC", "GP_START"],
            "inventory_toggle": ["I", "TAB", "GP_BACK"],
            "map_toggle": ["M", "TAB"],
            "interact_dialogue": ["E", "UP", "W", "ENTER", "GP_A"],
            "skip_cutscene": ["ESC", "SPACE", "GP_B"],
        },
    ),
    "vn": (
        "Жанровый пресет: Визуальная новелла / Квест",
        {
            "move": ["UP", "DOWN", "LEFT", "RIGHT"],
            "action_combat": ["LMB"],
            "pause_toggle": ["ESC", "RMB", "GP_START"],
            "inventory_toggle": ["I", "TAB"],
            "map_toggle": ["M"],
            "interact_dialogue": ["LMB", "SPACE", "ENTER", "GP_A"],
            "skip_cutscene": ["LCTRL", "TAB", "ESC"],
        },
    ),
}


def pick_genre_preset(genres: List[str]) -> Tuple[str, Dict[str, List[str]]]:
    """Подбирает наиболее подходящий жанровый пресет по списку meta.genres."""
    joined = " ".join(str(g or "").lower() for g in (genres or []))
    if any(tok in joined for tok in ("visual novel", "новелла", "point & click", "interactive fiction")):
        return GENRE_PRESETS["vn"]
    if any(tok in joined for tok in ("shooter", "fps", "шутер", "tactical")):
        return GENRE_PRESETS["fps"]
    if any(tok in joined for tok in ("strategy", "стратег", "rts", "4x", "city builder", "simulation", "симулятор")):
        return GENRE_PRESETS["strategy"]
    if any(tok in joined for tok in ("platform", "metroidvania", "платформер", "метроидвания", "roguelike")):
        return GENRE_PRESETS["platformer"]
    if any(tok in joined for tok in ("rpg", "role-playing", "ролев", "souls", "action", "экшен", "adventure", "horror", "хоррор")):
        return GENRE_PRESETS["rpg"]
    return "Стандартный ПК-пресет (WASD + Мышь + Геймпад)", {k: list(v) for k, v in DEFAULT_INPUT_BINDINGS.items()}


class GenrePresetControlParser:
    """Fallback-провайдер: подбирает раскладку управления по жанрам игры."""

    parser_id: str = "genre_preset"
    source_label: str = "Жанровый пресет"

    def detect(
        self,
        meta: GameMeta,
        search_dirs: Optional[List[Path]] = None,
    ) -> Optional[DetectedControls]:
        label, raw_bindings = pick_genre_preset(meta.genres or [])
        return DetectedControls(
            source="genre_preset",
            parser_id=self.parser_id,
            source_label=label,
            bindings=merge_detected_bindings(raw_bindings),
            config_path="",
            confidence=0.45,
            warnings=["Локальный текстовый конфиг управления не найден — применён жанровый пресет (можно уточнить вручную)."],
        )

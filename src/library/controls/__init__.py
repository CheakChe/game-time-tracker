"""Подпакет автоподхвата управления игр по единому ControlConfigParserProtocol (слой library)."""

from __future__ import annotations

from .base import (
    CONTROL_CONFIG_MAX_BYTES,
    ControlConfigParserProtocol,
    DetectedControls,
    candidate_game_config_dirs,
    classify_action_to_role,
    is_safe_config_file,
    merge_detected_bindings,
    safe_read_config_text,
)
from .orchestrator import (
    CONTROL_PARSERS,
    detect_game_controls,
    get_control_parser,
    list_control_parsers,
)
from .presets import GENRE_PRESETS, GenrePresetControlParser, pick_genre_preset
from .source import SourceControlParser, parse_source_cfg
from .unity_json import UnityJsonControlParser, parse_generic_json_bindings
from .unreal import UnrealControlParser, parse_unreal_input_ini

__all__ = [
    "CONTROL_CONFIG_MAX_BYTES",
    "ControlConfigParserProtocol",
    "DetectedControls",
    "is_safe_config_file",
    "safe_read_config_text",
    "candidate_game_config_dirs",
    "classify_action_to_role",
    "merge_detected_bindings",
    "UnrealControlParser",
    "parse_unreal_input_ini",
    "SourceControlParser",
    "parse_source_cfg",
    "UnityJsonControlParser",
    "parse_generic_json_bindings",
    "GENRE_PRESETS",
    "pick_genre_preset",
    "GenrePresetControlParser",
    "CONTROL_PARSERS",
    "get_control_parser",
    "list_control_parsers",
    "detect_game_controls",
]

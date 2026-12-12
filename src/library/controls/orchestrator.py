"""Реестр и оркестратор автоподхвата управления игр (единый шаблон провайдеров, слой library)."""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Optional, Tuple

from ..models import GameMeta
from ..network import INTEGRATION_HEALTH
from .base import ControlConfigParserProtocol, DetectedControls
from .presets import GenrePresetControlParser
from .source import SourceControlParser
from .unity_json import UnityJsonControlParser
from .unreal import UnrealControlParser

__all__ = [
    "CONTROL_PARSERS",
    "get_control_parser",
    "list_control_parsers",
    "detect_game_controls",
]

_CONFIG_PARSERS: Tuple[ControlConfigParserProtocol, ...] = (
    UnrealControlParser(),
    SourceControlParser(),
    UnityJsonControlParser(),
)
_FALLBACK_PARSER: ControlConfigParserProtocol = GenrePresetControlParser()

CONTROL_PARSERS: Tuple[ControlConfigParserProtocol, ...] = (
    *_CONFIG_PARSERS,
    _FALLBACK_PARSER,
)
_CONTROL_PARSERS_BY_ID: Dict[str, ControlConfigParserProtocol] = {
    p.parser_id: p for p in CONTROL_PARSERS
}


def get_control_parser(parser_id: str) -> Optional[ControlConfigParserProtocol]:
    """Возвращает провайдер парсинга управления по его идентификатору."""
    return _CONTROL_PARSERS_BY_ID.get(str(parser_id or "").strip().lower())


def list_control_parsers() -> Tuple[ControlConfigParserProtocol, ...]:
    """Возвращает упорядоченный кортеж зарегистрированных провайдеров парсинга управления."""
    return CONTROL_PARSERS


def detect_game_controls(
    meta: GameMeta,
    search_dirs: Optional[List[Path]] = None,
) -> DetectedControls:
    """
    Каскадный автоподхват управления:
    1. Парсеры локальных конфигов движков (Unreal, Source, Unity/JSON).
    2. Fallback на жанровый пресет по meta.genres.
    """
    warnings: List[str] = []
    for parser in _CONFIG_PARSERS:
        try:
            detected = parser.detect(meta, search_dirs=search_dirs)
        except (OSError, ValueError) as e:
            INTEGRATION_HEALTH.record_error(
                "local_scan",
                "parse",
                f"Ошибка парсинга конфига управления ({parser.parser_id}): {e}",
                context=meta.slug or meta.title,
            )
            warnings.append(f"Парсер {parser.parser_id}: {e}")
            continue
        if detected is not None:
            if warnings:
                detected.warnings.extend(warnings)
            else:
                INTEGRATION_HEALTH.record_ok("local_scan", f"controls:{detected.parser_id}")
            return detected

    fallback = _FALLBACK_PARSER.detect(meta, search_dirs=search_dirs)
    assert fallback is not None
    if warnings:
        fallback.warnings.extend(warnings)
    else:
        INTEGRATION_HEALTH.record_ok("local_scan", f"controls:{fallback.parser_id}")
    return fallback

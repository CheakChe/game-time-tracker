"""Парсер конфигов управления Source / GoldSrc (config.cfg, userconfig.cfg) (слой library)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Dict, List, Optional

from tracker.input_patterns import normalize_key_token

from ..models import GameMeta
from .base import (
    DetectedControls,
    candidate_game_config_dirs,
    classify_action_to_role,
    merge_detected_bindings,
    safe_read_config_text,
)

__all__ = [
    "SourceControlParser",
    "parse_source_cfg",
]

_SOURCE_BIND_RE = re.compile(
    r'^\s*bind\s+"?([^"\s]+)"?\s+"?([^"\r\n]+?)"?\s*$',
    re.IGNORECASE | re.MULTILINE,
)


def parse_source_cfg(text: str) -> Dict[str, List[str]]:
    """Извлекает команды bind из Source/GoldSrc config.cfg."""
    found: Dict[str, List[str]] = {}
    for match in _SOURCE_BIND_RE.finditer(text or ""):
        raw_key = match.group(1)
        raw_cmd = match.group(2)
        role = classify_action_to_role(raw_cmd)
        tok = normalize_key_token(raw_key)
        if role and tok:
            found.setdefault(role, []).append(tok)
    return found


class SourceControlParser:
    """Провайдер автоподхвата управления для игр на движках Source / GoldSrc."""

    parser_id: str = "source"
    source_label: str = "Source Engine (config.cfg)"

    def detect(
        self,
        meta: GameMeta,
        search_dirs: Optional[List[Path]] = None,
    ) -> Optional[DetectedControls]:
        dirs = candidate_game_config_dirs(meta, extra_dirs=search_dirs)
        candidates: List[Path] = []
        for d in dirs:
            for rel in (
                Path("cfg/config.cfg"),
                Path("cfg/userconfig.cfg"),
                Path("config.cfg"),
                Path("userconfig.cfg"),
            ):
                p = d / rel
                if p not in candidates:
                    candidates.append(p)

        for cfg_path in candidates:
            text = safe_read_config_text(cfg_path)
            if not text:
                continue
            parsed = parse_source_cfg(text)
            if parsed:
                return DetectedControls(
                    source="auto_config",
                    parser_id=self.parser_id,
                    source_label=self.source_label,
                    bindings=merge_detected_bindings(parsed),
                    config_path=str(cfg_path),
                    confidence=0.88,
                )
        return None

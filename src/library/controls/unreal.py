"""Парсер конфигов управления Unreal Engine (Input.ini / GameUserSettings.ini) (слой library)."""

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
    "UnrealControlParser",
    "parse_unreal_input_ini",
]

_UE_ACTION_RE = re.compile(
    r'(?:ActionMappings|AxisMappings)\s*=\s*\(([^)]+)\)',
    re.IGNORECASE,
)
_UE_NAME_RE = re.compile(r'(?:ActionName|AxisName)\s*=\s*"?([^",)]+)"?', re.IGNORECASE)
_UE_KEY_RE = re.compile(r'Key\s*=\s*"?([^",)]+)"?', re.IGNORECASE)


def parse_unreal_input_ini(text: str) -> Dict[str, List[str]]:
    """Извлекает ActionMappings/AxisMappings из Unreal Engine Input.ini."""
    found: Dict[str, List[str]] = {}
    for match in _UE_ACTION_RE.finditer(text or ""):
        body = match.group(1)
        nm_m = _UE_NAME_RE.search(body)
        key_m = _UE_KEY_RE.search(body)
        if not nm_m or not key_m:
            continue
        role = classify_action_to_role(nm_m.group(1))
        tok = normalize_key_token(key_m.group(1))
        if role and tok:
            found.setdefault(role, []).append(tok)
    return found


class UnrealControlParser:
    """Провайдер автоподхвата управления для игр на Unreal Engine."""

    parser_id: str = "unreal"
    source_label: str = "Unreal Engine (Input.ini)"

    def detect(
        self,
        meta: GameMeta,
        search_dirs: Optional[List[Path]] = None,
    ) -> Optional[DetectedControls]:
        dirs = candidate_game_config_dirs(meta, extra_dirs=search_dirs)
        candidates: List[Path] = []
        for d in dirs:
            for rel in (
                Path("Input.ini"),
                Path("Saved/Config/WindowsNoEditor/Input.ini"),
                Path("Saved/Config/Windows/Input.ini"),
                Path("Config/DefaultInput.ini"),
            ):
                p = d / rel
                if p not in candidates:
                    candidates.append(p)

        for cfg_path in candidates:
            text = safe_read_config_text(cfg_path)
            if not text:
                continue
            parsed = parse_unreal_input_ini(text)
            if parsed:
                return DetectedControls(
                    source="auto_config",
                    parser_id=self.parser_id,
                    source_label=self.source_label,
                    bindings=merge_detected_bindings(parsed),
                    config_path=str(cfg_path),
                    confidence=0.9,
                )
        return None

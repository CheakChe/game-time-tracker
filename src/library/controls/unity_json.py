"""Парсер JSON/INI-конфигов управления (Unity InputSystem, типовые controls.json / bindings.json) (слой library)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from tracker.input_patterns import normalize_key_token
from tracker.io_utils import loads_json_bounded

from ..models import GameMeta
from .base import (
    CONTROL_CONFIG_MAX_BYTES,
    DetectedControls,
    candidate_game_config_dirs,
    classify_action_to_role,
    merge_detected_bindings,
    safe_read_config_text,
)

__all__ = [
    "UnityJsonControlParser",
    "parse_generic_json_bindings",
]


def _extract_tokens_from_value(val: Any) -> List[str]:
    out: List[str] = []
    if isinstance(val, str):
        # Unity InputSystem формат вида "<Keyboard>/w" или "<Mouse>/leftButton"
        cleaned = val.split("/")[-1].strip()
        tok = normalize_key_token(cleaned)
        if tok:
            out.append(tok)
    elif isinstance(val, list):
        for item in val:
            out.extend(_extract_tokens_from_value(item))
    elif isinstance(val, dict):
        for k in ("key", "path", "overridePath", "effectivePath", "primary", "secondary", "binding"):
            if k in val:
                out.extend(_extract_tokens_from_value(val[k]))
    return out


def parse_generic_json_bindings(text: str) -> Dict[str, List[str]]:
    """Извлекает раскладку клавиш из типового JSON-конфига управления."""
    try:
        data = loads_json_bounded(text, max_bytes=CONTROL_CONFIG_MAX_BYTES, max_depth=12)
    except (json.JSONDecodeError, ValueError):
        return {}

    found: Dict[str, List[str]] = {}

    def _walk(obj: Any) -> None:
        if isinstance(obj, dict):
            # Формат списка биндов: {"action": "Inventory", "path": "<Keyboard>/i"}
            act = obj.get("action") or obj.get("name") or obj.get("id")
            if isinstance(act, str):
                role = classify_action_to_role(act)
                if role:
                    toks = _extract_tokens_from_value(obj)
                    if toks:
                        found.setdefault(role, []).extend(toks)
            # Плоский словарь {"MoveForward": "W", "OpenMap": ["M"]}
            for k, v in obj.items():
                if isinstance(k, str):
                    role = classify_action_to_role(k)
                    if role and isinstance(v, (str, list)):
                        toks = _extract_tokens_from_value(v)
                        if toks:
                            found.setdefault(role, []).extend(toks)
                if isinstance(v, (dict, list)):
                    _walk(v)
        elif isinstance(obj, list):
            for item in obj:
                _walk(item)

    _walk(data)
    return found


class UnityJsonControlParser:
    """Провайдер автоподхвата управления для Unity и игр с JSON-конфигами управления."""

    parser_id: str = "unity_json"
    source_label: str = "JSON-конфиг управления (Unity / PC)"

    def detect(
        self,
        meta: GameMeta,
        search_dirs: Optional[List[Path]] = None,
    ) -> Optional[DetectedControls]:
        dirs = candidate_game_config_dirs(meta, extra_dirs=search_dirs)
        candidates: List[Path] = []
        for d in dirs:
            for rel in (
                Path("controls.json"),
                Path("bindings.json"),
                Path("keybindings.json"),
                Path("input.json"),
                Path("config/controls.json"),
                Path("config/keybindings.json"),
            ):
                p = d / rel
                if p not in candidates:
                    candidates.append(p)

        for cfg_path in candidates:
            text = safe_read_config_text(cfg_path)
            if not text:
                continue
            parsed = parse_generic_json_bindings(text)
            if parsed:
                return DetectedControls(
                    source="auto_config",
                    parser_id=self.parser_id,
                    source_label=self.source_label,
                    bindings=merge_detected_bindings(parsed),
                    config_path=str(cfg_path),
                    confidence=0.82,
                )
        return None

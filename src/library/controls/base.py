"""Общий протокол и безопасные утилиты автоподхвата управления игр (слой library)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Protocol, Set, Tuple, runtime_checkable

from tracker.input_patterns import DEFAULT_INPUT_BINDINGS, INPUT_ROLES, normalize_key_token
from tracker.io_utils import has_symlink_in_path, is_unc_or_control_path, read_text_bounded

from ..models import GameMeta, is_safe_local_dir_path

__all__ = [
    "CONTROL_CONFIG_MAX_BYTES",
    "ControlConfigParserProtocol",
    "DetectedControls",
    "is_safe_config_file",
    "safe_read_config_text",
    "candidate_game_config_dirs",
    "classify_action_to_role",
    "merge_detected_bindings",
]

CONTROL_CONFIG_MAX_BYTES: int = 1024 * 1024  # 1 МиБ

_ACTION_ROLE_PATTERNS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("pause_toggle", ("pause", "menu", "escape", "systemmenu", "ingamemenu", "cancelselect")),
    ("inventory_toggle", ("inventory", "backpack", "equipment", "character", "bag", "loadout", "gear", "crafting", "skills", "journal", "quest")),
    ("map_toggle", ("map", "worldmap", "minimap", "radar")),
    ("interact_dialogue", ("interact", "use", "talk", "dialogue", "dialog", "activate", "confirm", "accept", "pickup")),
    ("skip_cutscene", ("skip", "cutscene")),
    ("move", ("forward", "back", "backward", "moveleft", "moveright", "strafe", "left", "right", "move_x", "move_y", "walk", "run")),
    ("action_combat", ("attack", "fire", "shoot", "aim", "block", "parry", "dodge", "roll", "jump", "sprint", "crouch", "reload", "heal", "potion", "cast", "ability", "ultimate", "melee", "dash")),
)


@dataclass
class DetectedControls:
    """Результат автоподхвата управления из конфига игры или жанрового пресета."""

    source: str  # "auto_config" | "genre_preset"
    parser_id: str
    source_label: str
    bindings: Dict[str, List[str]]
    config_path: str = ""
    confidence: float = 0.0
    warnings: List[str] = field(default_factory=list)


@runtime_checkable
class ControlConfigParserProtocol(Protocol):
    """Единый протокол парсера конфигурации управления (симметрично StoreScannerProtocol)."""

    parser_id: str
    source_label: str

    def detect(
        self,
        meta: GameMeta,
        search_dirs: Optional[List[Path]] = None,
    ) -> Optional[DetectedControls]:
        """Пытается определить раскладку управления для игры."""
        ...


def is_safe_config_file(path: Path) -> bool:
    """Проверяет, что файл локальный, не UNC, не симлинк и существует."""
    raw = str(path or "").strip()
    if is_unc_or_control_path(raw):
        return False
    try:
        if has_symlink_in_path(path) or not path.is_file():
            return False
    except OSError:
        return False
    return True


def safe_read_config_text(path: Path) -> Optional[str]:
    """Безопасное read-only чтение текстового конфига игры с лимитом CONTROL_CONFIG_MAX_BYTES."""
    if not is_safe_config_file(path):
        return None
    try:
        return read_text_bounded(path, CONTROL_CONFIG_MAX_BYTES, encodings=("utf-8-sig", "utf-8", "cp1251", "latin-1"))
    except (OSError, ValueError):
        return None


def candidate_game_config_dirs(meta: GameMeta, extra_dirs: Optional[List[Path]] = None) -> List[Path]:
    """Собирает безопасные локальные каталоги, где игра может хранить конфиги управления."""
    dirs: List[Path] = []
    seen: Set[str] = set()

    def _add(p: Optional[Path]) -> None:
        if p is None:
            return
        s = str(p)
        if not s or not is_safe_local_dir_path(s):
            return
        try:
            if has_symlink_in_path(p) or not p.is_dir():
                return
            key = str(p.resolve()).lower()
        except OSError:
            return
        if key not in seen:
            seen.add(key)
            dirs.append(p)

    for p in extra_dirs or []:
        _add(p)

    if meta.install_dir:
        _add(Path(meta.install_dir))
    if meta.executable_path:
        _add(Path(meta.executable_path).parent)

    # Стандартные локальные каталоги Windows (без сетевых/UNC-путей и path traversal в имени игры)
    raw_names = {meta.title.strip(), Path(meta.process_name or "").stem.strip()}
    slug_names = [
        n for n in raw_names
        if n and "/" not in n and "\\" not in n and n not in (".", "..") and ".." not in n
    ]
    for env_var in ("LOCALAPPDATA", "APPDATA"):
        base = os.environ.get(env_var)
        if not base or not is_safe_local_dir_path(base):
            continue
        base_p = Path(base)
        try:
            base_resolved = base_p.resolve()
        except OSError:
            continue
        for nm in slug_names:
            for cand in (
                base_p / nm,
                base_p / nm / "Saved" / "Config" / "WindowsNoEditor",
                base_p / nm / "Saved" / "Config" / "Windows",
            ):
                try:
                    cand.resolve().relative_to(base_resolved)
                except (OSError, ValueError):
                    continue
                _add(cand)

    return dirs


def classify_action_to_role(action_name: str) -> Optional[str]:
    """Сопоставляет имя действия из конфига движка с канонической ролью INPUT_ROLES."""
    low = str(action_name or "").strip().lower().replace("+", "").replace("-", "").replace("_", "")
    if not low:
        return None
    for role, tokens in _ACTION_ROLE_PATTERNS:
        for tok in tokens:
            if tok in low:
                return role
    return None


def merge_detected_bindings(parsed: Dict[str, Iterable[str]]) -> Dict[str, List[str]]:
    """Нормализует найденные бинды и дополняет отсутствующие роли безопасными дефолтами."""
    out: Dict[str, List[str]] = {}
    for role in INPUT_ROLES:
        seen: Set[str] = set()
        items: List[str] = []
        raw_vals = list(parsed.get(role) or [])
        for raw_k in raw_vals:
            tok = normalize_key_token(str(raw_k or ""))
            if tok and tok not in seen:
                seen.add(tok)
                items.append(tok)
        out[role] = items if items else list(DEFAULT_INPUT_BINDINGS.get(role, []))
    return out

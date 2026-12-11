"""Базовые модели и утилиты домена библиотеки игр (слой library)."""

from __future__ import annotations

import re
import sys
import urllib.parse
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

__all__ = [
    "IS_WINDOWS",
    "VALID_ACH_TYPES",
    "VALID_ACH_CONFIDENCES",
    "ALLOWED_LAUNCH_URI_SCHEMES",
    "slugify",
    "validate_slug",
    "format_size_bytes",
    "is_safe_launch_uri",
    "_clamp_ach_progress",
    "make_achievement_item",
    "GameMeta",
    "ScannedGame",
]

IS_WINDOWS = sys.platform == "win32"

_SLUG_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")

VALID_ACH_TYPES = ("", "event", "cumulative", "constraint")
VALID_ACH_CONFIDENCES = ("", "certain", "likely", "unsure")

ALLOWED_LAUNCH_URI_SCHEMES = frozenset({
    "steam",
    "com.epicgames.launcher",
    "goggalaxy",
    "uplay",
    "ubisoft",
    "origin",
    "origin2",
    "ea",
    "eadm",
    "battlenet",
    "xbox",
    "ms-xbox",
    "playnite",
    "heroic",
    "lutris",
    "itch",
    "rockstar",
    "minecraft",
})


def slugify(name: str) -> str:
    """Преобразует название игры в безопасное имя папки."""
    s = (name or "").strip().lower()
    trans = {
        "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
        "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
        "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
        "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "",
        "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
    }
    out = "".join(trans.get(ch, ch) for ch in s)
    out = re.sub(r"[^a-z0-9]+", "_", out).strip("_")
    return out[:64] or f"game_{uuid.uuid4().hex[:6]}"


def validate_slug(slug: str) -> str:
    """Проверяет безопасность slug (защита от Path Traversal)."""
    if not isinstance(slug, str) or not _SLUG_RE.fullmatch(slug):
        raise ValueError(f"Некорректный slug игры: {slug!r}")
    return slug


def format_size_bytes(size_bytes: int) -> str:
    """Форматирует размер в байтах в человекочитаемый вид (МБ / ГБ)."""
    if not size_bytes or size_bytes <= 0:
        return "—"
    gb = size_bytes / (1024 ** 3)
    if gb >= 1.0:
        return f"{gb:.1f} ГБ"
    mb = size_bytes / (1024 ** 2)
    return f"{mb:.0f} МБ"


def is_safe_launch_uri(uri: str) -> bool:
    """Проверяет, что launch_uri использует разрешённую игровую URI-схему (защита от file://, UNC и локальных команд)."""
    s = str(uri or "").strip()
    if not s or "://" not in s or any(ch in s for ch in ("\r", "\n", "\x00")):
        return False
    if s.startswith(("\\\\", "//")):
        return False
    parsed = urllib.parse.urlsplit(s)
    scheme = (parsed.scheme or "").strip().lower()
    return scheme in ALLOWED_LAUNCH_URI_SCHEMES


def _clamp_ach_progress(val: Any) -> int:
    """Нормализует счётчик прогресса ачивки в диапазон [0, 1_000_000]."""
    try:
        return max(0, min(1_000_000, int(val or 0)))
    except (TypeError, ValueError):
        return 0


def make_achievement_item(
    *,
    ach_id: str,
    name: str,
    description: str = "",
    icon: str = "",
    icon_gray: str = "",
    hidden: bool = False,
    percent: Optional[float] = None,
    unlocked: bool = False,
    unlocked_at: str = "",
    auto_unlocked: bool = False,
    manual_unlocked: bool = False,
    custom: bool = False,
    imported: bool = False,
    ach_type: Optional[str] = None,
    confidence: Optional[str] = None,
    progress_current: Optional[int] = None,
    progress_target: Optional[int] = None,
    user_note: Optional[str] = None,
) -> Dict:
    """Единая фабрика словаря ачивки для всех источников, импорта и пользовательских записей."""
    item: Dict = {
        "id": str(ach_id or "").strip(),
        "name": str(name or "").strip(),
        "description": str(description or "").strip(),
        "icon": str(icon or "").strip(),
        "icon_gray": str(icon_gray or "").strip(),
        "hidden": bool(hidden),
        "percent": percent,
        "unlocked": bool(unlocked),
        "unlocked_at": str(unlocked_at or "").strip(),
        "auto_unlocked": bool(auto_unlocked),
        "manual_unlocked": bool(manual_unlocked),
        "custom": bool(custom),
    }
    if imported:
        item["imported"] = True
    if ach_type is not None:
        item["ach_type"] = str(ach_type)
    if confidence is not None:
        item["confidence"] = str(confidence)
    if progress_current is not None:
        item["progress_current"] = _clamp_ach_progress(progress_current)
    if progress_target is not None:
        item["progress_target"] = _clamp_ach_progress(progress_target)
    if user_note is not None:
        item["user_note"] = str(user_note)[:300]
    return item


@dataclass
class GameMeta:
    slug: str
    title: str
    process_name: str
    store: str = "manual"           # steam | epic | gog | manual
    app_id: str = ""                # Steam appid / Epic AppName / GOG gameID
    install_dir: str = ""
    executable_path: str = ""
    launch_uri: str = ""            # steam://rungameid/... или com.epicgames.launcher://...
    launch_args: str = ""
    size_bytes: int = 0
    version: str = ""
    developer: str = ""
    publisher: str = ""
    release_date: str = ""
    last_updated: str = ""
    description: str = ""
    genres: List[str] = field(default_factory=list)
    favorite: bool = False
    collections: List[str] = field(default_factory=list)
    added_at: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    last_played: str = ""
    hero_image: str = ""            # относительный путь внутри папки игры, напр. assets/hero.jpg
    icon_image: str = ""            # относительный путь внутри папки игры, напр. assets/icon.png
    hltb_main_hours: float = 0.0    # HowLongToBeat: Main Story (часы)
    hltb_extra_hours: float = 0.0   # HowLongToBeat: Main + Sides (часы)
    hltb_complete_hours: float = 0.0  # HowLongToBeat: Completionist (часы)
    store_playtime_sec: float = 0.0   # Базовое время в магазине на момент синка/ввода
    store_playtime_anchor_sec: float = 0.0  # Значение launched_sec трекера в момент установки store_playtime_sec
    rating: Optional[float] = None    # Личная оценка от 0.1 до 10.0
    review: str = ""                  # Личный отзыв / заметка об игре
    completed: bool = False           # Отметка «игра пройдена / завершена»
    metadata_sources: List[str] = field(default_factory=list)
    metadata_source_ref: Dict = field(default_factory=dict)  # Выбранный пользователем вариант {source, id, title, year}
    hltb_source_ref: Dict = field(default_factory=dict)      # Отдельно закреплённый источник HLTB {id, title, year}
    custom_cover: bool = False                               # Обложка выбрана вручную с ПК (защита от перезаписи)

    def to_dict(self) -> Dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict) -> "GameMeta":
        valid = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in data.items() if k in valid}
        if not filtered.get("slug"):
            filtered["slug"] = slugify(filtered.get("title") or filtered.get("process_name") or "game")
        if not filtered.get("title"):
            filtered["title"] = Path(filtered.get("process_name") or filtered["slug"]).stem
        if not filtered.get("process_name"):
            filtered["process_name"] = f"{filtered['slug']}.exe"
        if "rating" in filtered:
            raw_r = filtered.get("rating")
            if raw_r is None or raw_r == "":
                filtered["rating"] = None
            else:
                try:
                    rv = round(float(raw_r), 1)
                    filtered["rating"] = max(0.1, min(10.0, rv)) if rv > 0 else None
                except (TypeError, ValueError):
                    filtered["rating"] = None
        if "completed" in filtered:
            filtered["completed"] = bool(filtered.get("completed"))
        if "review" in filtered and filtered["review"] is None:
            filtered["review"] = ""
        return cls(**filtered)


@dataclass
class ScannedGame:
    title: str
    store: str
    app_id: str
    install_dir: str
    executable_path: str
    process_name: str
    launch_uri: str
    size_bytes: int = 0
    version: str = ""
    last_updated: str = ""
    store_playtime_sec: float = 0.0

    def to_dict(self) -> Dict:
        return asdict(self)

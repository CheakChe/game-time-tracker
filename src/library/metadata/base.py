"""Общий протокол и базовые хелперы провайдеров онлайн-метаданных (слой library)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Dict, List, Optional, Protocol, Tuple, runtime_checkable

from ..models import GameMeta
from ..scanners.base import _normalize_title_key
from ..network import _download_best_image

__all__ = [
    "MetadataProviderProtocol",
    "_dedup_urls",
    "_apply_source_fields",
    "_apply_cover_images",
    "_NON_GAME_TOKENS",
    "_EDITION_TOKENS",
    "_ROMAN_NUM_MAP",
    "_title_match_score",
    "_clean_title_and_year",
]


@runtime_checkable
class MetadataProviderProtocol(Protocol):
    """Единый протокол источника онлайн-метаданных игры."""

    source_id: str

    def fetch(self, title: str, *, store_app_id: str = "", year: str = "") -> Optional[Dict]:
        """Возвращает нормализованный словарь метаданных или None."""
        ...

    def search_candidates(self, query: str, limit: int = 5) -> List[Dict]:
        """Ищет кандидатов игры в источнике для ручного выбора."""
        ...

    def resolve_candidate(self, meta: GameMeta, candidate: Dict) -> Optional[Dict]:
        """Загружает нормализованный словарь метаданных для выбранного кандидата."""
        ...


def _dedup_urls(urls: List[str]) -> List[str]:
    """Удаляет дубликаты URL с сохранением порядка."""
    seen = set()
    out: List[str] = []
    for u in urls:
        s = str(u or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _apply_source_fields(meta: GameMeta, src_data: Dict, prefer_longer_description: bool = False) -> None:
    """Единообразно переносит найденные поля метаданных из словаря источника в GameMeta."""
    desc = src_data.get("description")
    if desc:
        desc_s = str(desc)
        if not prefer_longer_description or not meta.description or len(desc_s) > len(meta.description):
            meta.description = desc_s
    if src_data.get("developer"):
        meta.developer = str(src_data["developer"])
    if src_data.get("publisher"):
        meta.publisher = str(src_data["publisher"])
    if src_data.get("release_date"):
        meta.release_date = str(src_data["release_date"])
    if src_data.get("genres"):
        meta.genres = list(src_data["genres"])
    if src_data.get("hltb_main_hours"):
        meta.hltb_main_hours = float(src_data["hltb_main_hours"])
    if src_data.get("hltb_extra_hours"):
        meta.hltb_extra_hours = float(src_data["hltb_extra_hours"])
    if src_data.get("hltb_complete_hours"):
        meta.hltb_complete_hours = float(src_data["hltb_complete_hours"])


def _apply_cover_images(
    meta: GameMeta,
    game_dir: Path,
    hero_urls: List[str],
    icon_urls: List[str],
    force_cover: bool = False,
    force_icon: bool = False,
    min_hero_width: int = 800,
    min_icon_width: int = 230,
) -> Optional[Path]:
    """
    Скачивает и сохраняет обложку и иконку игры с раздельной защитой `custom_cover` и `custom_icon`.
    Возвращает путь к сохранённой hero-обложке (или None).
    """
    keep_custom_hero = (
        bool(meta.custom_cover)
        and (not force_cover)
        and bool(meta.hero_image)
        and (game_dir / meta.hero_image).exists()
    )
    keep_custom_icon = (
        bool(meta.custom_icon)
        and (not force_icon)
        and bool(meta.icon_image)
        and (game_dir / meta.icon_image).exists()
    )
    assets_dir = game_dir / "assets"
    hero_saved: Optional[Path] = None
    if not keep_custom_hero:
        dedup_hero = _dedup_urls(hero_urls)
        hero_saved = _download_best_image(dedup_hero, assets_dir / "hero", min_width=min_hero_width) if dedup_hero else None
        if hero_saved is not None:
            meta.hero_image = f"assets/{hero_saved.name}"
            if force_cover:
                meta.custom_cover = False
    if not keep_custom_icon:
        dedup_icon = _dedup_urls(icon_urls)
        icon_saved = _download_best_image(dedup_icon, assets_dir / "icon", min_width=min_icon_width) if dedup_icon else None
        if icon_saved is not None:
            meta.icon_image = f"assets/{icon_saved.name}"
            if force_icon:
                meta.custom_icon = False
    return hero_saved


_NON_GAME_TOKENS = {
    "demo", "playtest", "soundtrack", "ost", "artbook", "dlc", "bundle",
    "pack", "trial", "prologue", "benchmark", "sdk", "editor", "dedicated",
    "server", "wallpaper", "season", "pass",
}
_EDITION_TOKENS = {
    "remake", "remastered", "remaster", "definitive", "redux", "hd",
    "classic", "original", "anniversary", "directors", "director", "goty",
    "complete", "ultimate", "enhanced", "scholar",
}
_ROMAN_NUM_MAP = {"ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7", "viii": "8", "ix": "9", "x": "10"}


def _title_match_score(query: str, candidate: str) -> float:
    nq = _normalize_title_key(query)
    nc = _normalize_title_key(candidate)
    if not nq or not nc:
        return 0.0
    if nq == nc:
        return 1.0

    raw_q = re.findall(r"[a-zа-я0-9]+", query.lower())
    raw_c = re.findall(r"[a-zа-я0-9]+", candidate.lower())
    if not raw_q or not raw_c:
        return 0.0

    tq = {_ROMAN_NUM_MAP.get(w, w) for w in raw_q}
    tc = {_ROMAN_NUM_MAP.get(w, w) for w in raw_c}

    # Симметричная F1-метрика по токенам (лишние слова у кандидата снижают балл)
    common = len(tq & tc)
    if common == 0:
        return 0.0
    prec = common / len(tc)
    rec = common / len(tq)
    score = (2.0 * prec * rec) / (prec + rec)

    # Бонус за вхождение нормализованной строки, но с учётом разницы в длине
    if len(nq) >= 5 and (nq in nc or nc in nq):
        len_ratio = min(len(nq), len(nc)) / max(len(nq), len(nc))
        score = max(score, 0.72 + 0.22 * len_ratio)

    # Жёсткий штраф за DLC / саундтрек / демо, если их нет в запросе
    extra_non_game = (tc - tq) & _NON_GAME_TOKENS
    if extra_non_game:
        score -= 0.45

    # Штраф за расхождение по ремейку / ремастеру / изданию
    edition_diff = (tc ^ tq) & _EDITION_TOKENS
    if edition_diff:
        score -= 0.22

    # Штраф за несовпадение номера части (например, Outlast vs Outlast 2)
    nums_q = {w for w in tq if w.isdigit()}
    nums_c = {w for w in tc if w.isdigit()}
    if nums_q != nums_c:
        score -= 0.35

    return max(0.0, min(1.0, score))


def _clean_title_and_year(title: str) -> Tuple[str, str]:
    """
    Очищает название от вики-суффиксов в скобках вроде (video game), (2001 video game), (игра, 2001)
    и возвращает (clean_title, extracted_year).
    """
    raw = str(title or "").strip()
    extracted_year = ""
    m_yr = re.search(r"\((?:[^)]*?)((?:19|20)\d{2})(?:[^)]*?)\)", raw)
    if m_yr:
        extracted_year = m_yr.group(1)
    # Убираем скобочные уточнения Wikipedia / изданий в конце строки
    cleaned = re.sub(
        r"\s*\((?:(?:19|20)\d{2}\s+)?(?:video\s+game|game|компьютерная\s+игра|игра|серия|series|remake|ремейк)(?:[^)]*)?\)\s*$",
        "",
        raw,
        flags=re.IGNORECASE,
    ).strip()
    cleaned = re.sub(r"\s*\(((?:19|20)\d{2})\)\s*$", "", cleaned).strip()
    return (cleaned or raw), extracted_year


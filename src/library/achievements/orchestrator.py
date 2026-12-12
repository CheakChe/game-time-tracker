"""Оркестратор поиска источников достижений (Steam / Epic / RetroAchievements, слой library)."""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from ..models import GameMeta
from ..network import is_offline_mode, is_source_enabled
from ..scanners.base import find_gog_galaxy_db, find_steam_roots
from .base import AchievementSourceProtocol
from .epic import EpicAchievementSource
from .gog import GogAchievementSource
from .retroachievements import RetroAchievementsSource, _get_last_ra_search_error
from .steam import SteamAchievementSource, resolve_steam_app_id

__all__ = [
    "ACHIEVEMENT_SOURCES",
    "get_achievement_source",
    "list_achievement_sources",
    "search_achievement_sources",
]

ACHIEVEMENT_SOURCES: Tuple[AchievementSourceProtocol, ...] = (
    SteamAchievementSource(),
    GogAchievementSource(),
    EpicAchievementSource(),
    RetroAchievementsSource(),
)

_ACHIEVEMENT_SOURCES_BY_ID: Dict[str, AchievementSourceProtocol] = {
    src.source_id: src for src in ACHIEVEMENT_SOURCES
}


def get_achievement_source(source_id: str) -> Optional[AchievementSourceProtocol]:
    """Возвращает зарегистрированный провайдер ачивок по `source_id` из `ACHIEVEMENT_SOURCES`."""
    return _ACHIEVEMENT_SOURCES_BY_ID.get(str(source_id or "").strip().lower())


def list_achievement_sources() -> Tuple[AchievementSourceProtocol, ...]:
    """Возвращает упорядоченный кортеж всех зарегистрированных источников ачивок."""
    return ACHIEVEMENT_SOURCES


def search_achievement_sources(meta: GameMeta, query: str = "", provider: str = "steam_web") -> Dict:
    """
    Возвращает список доступных источников ачивок для модалки «Выбрать источник»:
    - локальные источники с автопрогрессом (Steam local, GOG Galaxy local),
    - кандидаты Steam Community Web / Epic Games Store / RetroAchievements через реестр ACHIEVEMENT_SOURCES.
    """
    q = str(query or "").strip() or str(meta.title or "").strip()
    local_sources: List[Dict] = []

    steam_app_id = resolve_steam_app_id(meta, allow_search=False)
    steam_local_avail = False
    if steam_app_id:
        for sr in find_steam_roots():
            if (sr / "appcache" / "stats" / f"UserGameStatsSchema_{steam_app_id}.bin").is_file():
                steam_local_avail = True
                break
    local_sources.append({
        "source": "steam_local",
        "label": "Steam (локальный кэш)",
        "auto_progress": True,
        "available": steam_local_avail,
        "app_id": steam_app_id,
        "hint": (
            f"Найден локальный кэш для AppID {steam_app_id} — автопрогресс без ключей"
            if steam_local_avail
            else "Файл схемы Steam на этом ПК не найден (нужно хотя бы раз запустить игру в Steam)"
        ),
    })

    gog_db_exists = any(p.is_file() for p in find_gog_galaxy_db())
    local_sources.append({
        "source": "gog_local",
        "label": "GOG Galaxy (локальная БД)",
        "auto_progress": True,
        "available": gog_db_exists and (meta.store == "gog" or bool(meta.title)),
        "app_id": meta.app_id if meta.store == "gog" else "",
        "hint": (
            "Найдена локальная база GOG Galaxy — автопрогресс без авторизации"
            if gog_db_exists
            else "GOG Galaxy не установлен или база galaxy-2.0.db не найдена"
        ),
    })

    prov = str(provider or "steam_web").strip().lower()
    web_candidates: List[Dict] = []
    web_error = ""

    if is_offline_mode():
        web_error = "Включён офлайн-режим — сетевой поиск достижений отключён."
    elif prov == "retroachievements":
        src = get_achievement_source("retroachievements")
        web_candidates = src.search(q) if src else []
        if not web_candidates:
            last_err = _get_last_ra_search_error()
            if last_err:
                web_error = last_err
    elif prov == "epic_web":
        if not is_source_enabled("epic"):
            web_error = "Источник Epic Games отключён в настройках сети."
        else:
            src = get_achievement_source("epic")
            web_candidates = src.search(q) if src else []
    else:
        if not is_source_enabled("steam"):
            web_error = "Источник Steam отключён в настройках сети."
        elif q:
            src = get_achievement_source("steam")
            if src is not None:
                web_candidates.extend(src.search(q))

    return {
        "ok": True,
        "query": q,
        "local_sources": local_sources,
        "web_candidates": web_candidates,
        "web_error": web_error,
    }

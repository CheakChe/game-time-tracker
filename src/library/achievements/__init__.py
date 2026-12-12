"""Источники достижений (Steam / GOG / Epic / RetroAchievements), слияние и кэш иконок (слой library)."""

from __future__ import annotations

from .base import (
    AchievementSourceProtocol,
    _STEAM_ACH_CDN,
    _STEAM_ACH_CDN_MIRRORS,
    _STEAM_ACH_URL_RE,
    cache_achievement_icons,
)
from .epic import (
    EpicAchievementSource,
    _parse_epic_ach_slug_or_sandbox,
    _parse_epic_achievements_list,
    _parse_epic_achievements_ssr_html,
    _resolve_epic_sandbox_by_slug,
    fetch_epic_web_achievements,
    search_epic_achievement_games,
)
from .gog import (
    GogAchievementSource,
    load_gog_galaxy_achievements,
)
from .merge import merge_achievement_items
from .orchestrator import (
    ACHIEVEMENT_SOURCES,
    get_achievement_source,
    list_achievement_sources,
    search_achievement_sources,
)
from .service import (
    add_custom_achievement_in_doc,
    default_achievements_doc,
    delete_custom_achievement_in_doc,
    import_achievements_into_doc,
    sync_achievements_for_game,
    toggle_achievement_in_doc,
    update_achievement_meta_in_doc,
)
from . import retroachievements as _ra_mod
from .retroachievements import (
    RetroAchievementsSource,
    _extract_inertia_data_page,
    _fetch_retroachievements_api,
    _get_last_ra_search_error,
    _is_cloudflare_challenge,
    _load_ra_api_catalog,
    _parse_ra_game_id,
    _parse_retroachievements_game_html,
    _parse_retroachievements_search_html,
    _search_retroachievements_via_api,
    _LAST_RA_SEARCH_ERROR,
    _RA_API_CATALOG_KEY,
    _RA_API_CATALOG_LOCK,
    _RA_API_CATALOG_TS,
    _set_last_ra_search_error,
    clear_ra_api_catalog_cache,
    fetch_retroachievements_web,
    search_retroachievements_games,
)
from .steam import (
    SteamAchievementSource,
    _fetch_steam_global_percentages,
    _parse_binary_vdf,
    _parse_steam_community_achievements_html,
    _steam_icon_url,
    _vdf_pick_localized,
    fetch_steam_web_achievements,
    load_steam_local_achievements,
    resolve_steam_app_id,
)

__all__ = [
    "AchievementSourceProtocol",
    "ACHIEVEMENT_SOURCES",
    "get_achievement_source",
    "list_achievement_sources",
    "default_achievements_doc",
    "sync_achievements_for_game",
    "toggle_achievement_in_doc",
    "update_achievement_meta_in_doc",
    "add_custom_achievement_in_doc",
    "delete_custom_achievement_in_doc",
    "import_achievements_into_doc",
    "SteamAchievementSource",
    "GogAchievementSource",
    "EpicAchievementSource",
    "RetroAchievementsSource",
    "merge_achievement_items",
    "_STEAM_ACH_CDN",
    "_STEAM_ACH_CDN_MIRRORS",
    "_STEAM_ACH_URL_RE",
    "_LAST_RA_SEARCH_ERROR",
    "_RA_API_CATALOG_KEY",
    "_RA_API_CATALOG_LOCK",
    "_RA_API_CATALOG_TS",
    "_set_last_ra_search_error",
    "_get_last_ra_search_error",
    "clear_ra_api_catalog_cache",
    "resolve_steam_app_id",
    "_parse_binary_vdf",
    "_vdf_pick_localized",
    "_steam_icon_url",
    "_fetch_steam_global_percentages",
    "load_steam_local_achievements",
    "_parse_steam_community_achievements_html",
    "fetch_steam_web_achievements",
    "load_gog_galaxy_achievements",
    "_extract_inertia_data_page",
    "_parse_ra_game_id",
    "_parse_retroachievements_search_html",
    "_parse_retroachievements_game_html",
    "_is_cloudflare_challenge",
    "_load_ra_api_catalog",
    "_search_retroachievements_via_api",
    "search_retroachievements_games",
    "_fetch_retroachievements_api",
    "fetch_retroachievements_web",
    "_parse_epic_ach_slug_or_sandbox",
    "_parse_epic_achievements_list",
    "_resolve_epic_sandbox_by_slug",
    "search_epic_achievement_games",
    "_parse_epic_achievements_ssr_html",
    "fetch_epic_web_achievements",
    "search_achievement_sources",
    "cache_achievement_icons",
]


def __getattr__(name: str):
    if name in ("_RA_API_CATALOG", "_LAST_RA_SEARCH_ERROR", "_RA_API_CATALOG_KEY", "_RA_API_CATALOG_TS"):
        return getattr(_ra_mod, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

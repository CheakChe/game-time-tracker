"""Оркестратор каскадного обогащения и ручного выбора метаданных игры (слой library)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from ..media_preview import MEDIA_PREVIEW_MAX_BYTES, fetch_image_previews_batch
from ..models import GameMeta
from ..network import (
    ALL_ONLINE_SOURCES,
    INTEGRATION_HEALTH,
    is_offline_mode,
    is_source_enabled,
)
from ..scanners.fs_probe import enrich_local_game_info
from .base import (
    MetadataProviderProtocol,
    _apply_cover_images,
    _apply_source_fields,
    _clean_title_and_year,
    _dedup_urls,
)
from .hltb import (
    HltbMetadataProvider,
    _fetch_hltb_page_details,
    _fetch_hltb_source,
)
from .stores import (
    EpicMetadataProvider,
    GogMetadataProvider,
    SteamMetadataProvider,
    _epic_element_to_dict,
)
from .wiki import (
    PCGamingWikiMetadataProvider,
    WikipediaMetadataProvider,
    _fetch_wikidata_entity,
    _find_wikipedia_with_wikidata,
)

__all__ = [
    "METADATA_PROVIDERS",
    "get_metadata_provider",
    "list_metadata_providers",
    "_cascade_enrich_missing_metadata",
    "fetch_and_cache_metadata",
    "search_metadata_candidates",
    "apply_selected_candidate",
    "search_media_candidates",
]

METADATA_PROVIDERS: Tuple[MetadataProviderProtocol, ...] = (
    SteamMetadataProvider(),
    EpicMetadataProvider(),
    GogMetadataProvider(),
    WikipediaMetadataProvider(),
    PCGamingWikiMetadataProvider(),
    HltbMetadataProvider(),
)

_METADATA_PROVIDERS_BY_ID: Dict[str, MetadataProviderProtocol] = {
    prov.source_id: prov for prov in METADATA_PROVIDERS
}

_PROVIDER_HEALTH_KEY: Dict[str, str] = {
    "steam": "steam_store",
    "epic": "epic_graphql",
    "gog": "gog_api",
    "hltb": "hltb",
    "pcgamingwiki": "pcgamingwiki",
    "wikipedia": "wikidata_wiki",
    "wikidata": "wikidata_wiki",
}

_CANDIDATE_SEARCH_ORDER: Tuple[Tuple[str, int], ...] = (
    ("steam", 5),
    ("epic", 4),
    ("gog", 4),
    ("hltb", 5),
    ("wikipedia", 4),
)


def _apply_hltb_hours(meta: GameMeta, h_res: Optional[Dict], added_sources: List[str]) -> None:
    """Переносит часы HLTB из результата провайдера в GameMeta и добавляет 'HLTB' в added_sources."""
    if not h_res:
        return
    if h_res.get("hltb_main_hours"):
        meta.hltb_main_hours = float(h_res["hltb_main_hours"])
    if h_res.get("hltb_extra_hours"):
        meta.hltb_extra_hours = float(h_res["hltb_extra_hours"])
    if h_res.get("hltb_complete_hours"):
        meta.hltb_complete_hours = float(h_res["hltb_complete_hours"])
    if any((meta.hltb_main_hours, meta.hltb_extra_hours, meta.hltb_complete_hours)) and "HLTB" not in added_sources:
        added_sources.append("HLTB")


def _record_provider_error(source_id: str, exc: Exception, context: str) -> None:
    """Фиксирует ошибку разбора/вызова провайдера в INTEGRATION_HEALTH."""
    key = _PROVIDER_HEALTH_KEY.get(str(source_id or "").strip().lower(), "wikidata_wiki")
    INTEGRATION_HEALTH.record_error(
        key,
        "parse_error",
        f"{type(exc).__name__}: {exc}",
        context=context,
    )


def get_metadata_provider(source_id: str) -> Optional[MetadataProviderProtocol]:
    """Возвращает зарегистрированный провайдер метаданных по `source_id` из `METADATA_PROVIDERS`."""
    return _METADATA_PROVIDERS_BY_ID.get(str(source_id or "").strip().lower())


def list_metadata_providers() -> Tuple[MetadataProviderProtocol, ...]:
    """Возвращает упорядоченный кортеж всех зарегистрированных провайдеров метаданных."""
    return METADATA_PROVIDERS


def _cascade_enrich_missing_metadata(
    meta: GameMeta,
    search_title: str,
    pref_year: str = "",
    primary_source: str = "",
    wiki_qid: str = "",
    known_hltb_id: str = "",
    primary_hltb_id: str = "",
) -> List[str]:
    """
    Ленивый каскад добора недостающих полей (разработчик, издатель, жанры, дата выхода, описание, HLTB)
    и локальных данных с диска. Не делает лишних запросов, если поля уже заполнены.
    """
    added_sources: List[str] = []
    clean_t, yr_in_t = _clean_title_and_year(search_title or meta.title)
    eff_year = str(pref_year or yr_in_t or (meta.release_date[:4] if meta.release_date else "")).strip()[:4]
    hltb_id_hint = str(known_hltb_id or "").strip()

    def _merge_missing(d: Optional[Dict]) -> None:
        nonlocal hltb_id_hint, eff_year
        if not isinstance(d, dict):
            return
        used = False
        if not meta.developer and d.get("developer"):
            meta.developer = str(d["developer"])
            used = True
        if not meta.publisher and d.get("publisher"):
            meta.publisher = str(d["publisher"])
            used = True
        if not meta.genres and d.get("genres"):
            meta.genres = list(d["genres"])
            used = True
        if (not meta.release_date or len(meta.release_date) <= 4) and d.get("release_date"):
            meta.release_date = str(d["release_date"])
            if not eff_year and len(meta.release_date) >= 4:
                eff_year = meta.release_date[:4]
            used = True
        if not meta.description and d.get("description"):
            meta.description = str(d["description"])
            used = True
        if d.get("hltb_id") and not hltb_id_hint:
            hltb_id_hint = str(d["hltb_id"])
        if used and d.get("source") and str(d["source"]) not in added_sources:
            added_sources.append(str(d["source"]))

    need_meta = not (meta.developer and meta.publisher and meta.genres and meta.release_date and meta.description)

    # Шаг 1: Wikidata (напрямую по Q-ID или через year-matched Wikipedia)
    if wiki_qid and (need_meta or (primary_source != "hltb" and not hltb_id_hint)):
        try:
            _merge_missing(_fetch_wikidata_entity(wiki_qid))
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
            _record_provider_error("wikidata", exc, f"cascade:wikidata:{wiki_qid}")
    elif need_meta:
        try:
            _merge_missing(_find_wikipedia_with_wikidata(clean_t, preferred_year=eff_year))
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
            _record_provider_error("wikipedia", exc, f"cascade:wikipedia:{clean_t}")

    # Шаг 2: PCGamingWiki (только если всё ещё пусты разработчик / издатель / жанры)
    if not (meta.developer and meta.publisher and meta.genres):
        try:
            pcgw_prov = get_metadata_provider("pcgamingwiki")
            _merge_missing(pcgw_prov.fetch(clean_t, year=eff_year) if pcgw_prov else None)
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
            _record_provider_error("pcgamingwiki", exc, f"cascade:pcgamingwiki:{clean_t}")

    # Шаг 3: HTML-страница HLTB (последний резерв, только когда основной источник — HLTB и не хватает полей)
    if primary_source == "hltb" and primary_hltb_id and not (meta.developer and meta.genres):
        try:
            _merge_missing(_fetch_hltb_page_details(primary_hltb_id))
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
            _record_provider_error("hltb", exc, f"cascade:hltb_page:{primary_hltb_id}")

    # Шаг 4: HLTB-время (с приоритетом: закреплённый hltb_source_ref -> точный HLTB ID -> строгий автоподбор)
    pinned_hltb = meta.hltb_source_ref if isinstance(meta.hltb_source_ref, dict) else {}
    if pinned_hltb.get("id"):
        try:
            h_res = _fetch_hltb_source(
                str(pinned_hltb.get("title") or clean_t),
                preferred_year=str(pinned_hltb.get("year") or eff_year),
                known_hltb_id=str(pinned_hltb["id"]),
            )
            _apply_hltb_hours(meta, h_res, added_sources)
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
            _record_provider_error("hltb", exc, f"cascade:hltb_pinned:{pinned_hltb.get('id')}")
    elif primary_source != "hltb":
        try:
            h_res = _fetch_hltb_source(
                clean_t,
                preferred_year=eff_year,
                strict=True,
                known_hltb_id=hltb_id_hint,
            )
            _apply_hltb_hours(meta, h_res, added_sources)
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
            _record_provider_error("hltb", exc, f"cascade:hltb_auto:{clean_t}")

    # Шаг 5: Локальные данные с диска (корень игры, размер, дата обновления, версия + PE CompanyName fallback)
    enrich_local_game_info(meta, fill_dev_from_pe=True)
    return added_sources


def fetch_and_cache_metadata(meta: GameMeta, game_dir: Path, force_cover: bool = False, force_icon: bool = False) -> Tuple[GameMeta, bool, str]:
    """
    Загружает описание, разработчика, жанры, HLTB-время и HD-обложки (hero + icon)
    из нескольких источников (Steam Store, Epic Games, GOG, Wikipedia, HowLongToBeat)
    и кэширует картинки в <game_dir>/assets/.
    """
    if is_offline_mode():
        loc_ch, _ = enrich_local_game_info(meta, fill_dev_from_pe=True)
        return meta, loc_ch, "Офлайн-режим: обновлены только локальные данные с диска."
    _, local_extras = enrich_local_game_info(meta, fill_dev_from_pe=False)
    known_steam_id = meta.app_id if (meta.store == "steam" and meta.app_id.isdigit()) else (local_extras.get("steam_appid_hint") or None)

    if meta.store == "epic":
        provider_order = ("epic", "steam", "gog", "wikipedia")
    elif meta.store == "gog":
        provider_order = ("gog", "steam", "epic", "wikipedia")
    else:
        provider_order = ("steam", "epic", "gog", "wikipedia")

    hero_urls: List[str] = []
    icon_urls: List[str] = []
    sources_used: List[str] = []

    for pid in provider_order:
        # Если уже есть описание, разработчик, жанры и хотя бы 2 HD-кандидата — не тратим лишние запросы
        if meta.description and meta.developer and meta.genres and len(hero_urls) >= 2:
            break
        prov = get_metadata_provider(pid)
        if prov is None:
            continue
        try:
            res = prov.fetch(meta.title, store_app_id=str(known_steam_id or "") if pid == "steam" else "")
        except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
            _record_provider_error(pid, exc, f"fetch:{pid}:{meta.title}")
            res = None
        if not res:
            continue
        src_name = str(res.get("source") or "")
        if src_name and src_name not in sources_used:
            sources_used.append(src_name)
        _apply_source_fields(meta, res, prefer_longer_description=True)
        hero_urls.extend(res.get("hero_urls") or [])
        icon_urls.extend(res.get("icon_urls") or [])

    # Ленивый каскад добора недостающих полей (Wikidata / PCGamingWiki / строгий HLTB) + локальные данные с диска
    extra_srcs = _cascade_enrich_missing_metadata(
        meta,
        search_title=meta.title,
        pref_year=str(meta.release_date or "")[:4],
        primary_source="",
    )
    for es in extra_srcs:
        if es not in sources_used:
            sources_used.append(es)

    hero_saved = _apply_cover_images(
        meta,
        game_dir,
        hero_urls=hero_urls,
        icon_urls=icon_urls,
        force_cover=force_cover,
        force_icon=force_icon,
        min_hero_width=800,
        min_icon_width=230,
    )

    if sources_used:
        meta.metadata_sources = sources_used

    if not sources_used and hero_saved is None:
        return meta, False, f"«{meta.title}» не найдена в Steam / Epic / GOG / Wikipedia — можно загрузить арт вручную («Своя обложка»)."
    src_str = ", ".join(sources_used) if sources_used else "сеть"
    return meta, True, f"«{meta.title}»: обновлено ({src_str})."


def search_metadata_candidates(title: str, limit: int = 16) -> List[Dict]:
    """
    Ищет кандидатов игры по названию через зарегистрированных провайдеров (Steam, GOG, HLTB, Wikipedia),
    чтобы пользователь мог вручную выбрать нужную версию (оригинал vs ремейк/ремастер).
    """
    q_raw = (title or "").strip()
    if not q_raw or is_offline_mode():
        return []
    candidates: List[Dict] = []
    seen: set = set()

    for pid, per_limit in _CANDIDATE_SEARCH_ORDER:
        prov = get_metadata_provider(pid)
        if prov is None:
            continue
        try:
            for cand in prov.search_candidates(q_raw, limit=per_limit):
                key = (pid, str(cand.get("id") or "").lower())
                if key not in seen:
                    seen.add(key)
                    candidates.append(cand)
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
            _record_provider_error(pid, exc, f"search_candidates:{pid}")

    return candidates[:limit]


def apply_selected_candidate(meta: GameMeta, game_dir: Path, candidate: Dict, force_cover: bool = False, force_icon: bool = False) -> Tuple[GameMeta, bool, str]:
    """Загружает метаданные и обложку строго из выбранного пользователем кандидата."""
    if not isinstance(candidate, dict) or not candidate.get("source"):
        return fetch_and_cache_metadata(meta, game_dir, force_cover=force_cover, force_icon=force_icon)

    src_kind = str(candidate.get("source") or "").lower()
    cid = str(candidate.get("id") or "")
    if is_offline_mode():
        loc_ch, _ = enrich_local_game_info(meta, fill_dev_from_pe=True)
        return meta, loc_ch, "Офлайн-режим: сетевые запросы отключены, обновлены только локальные данные."
    if src_kind in ALL_ONLINE_SOURCES and not is_source_enabled(src_kind):
        return meta, False, f"Источник «{src_kind.upper()}» отключён в настройках сети."
    assets_dir = game_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    src_data: Optional[Dict] = None

    prov = get_metadata_provider(src_kind)
    if prov is not None:
        try:
            src_data = prov.resolve_candidate(meta, candidate)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, json.JSONDecodeError) as exc:
            _record_provider_error(src_kind, exc, f"resolve_candidate:{src_kind}:{cid}")
            src_data = None

    if not src_data:
        return meta, False, "Не удалось загрузить данные выбранного варианта."

    _apply_source_fields(meta, src_data, prefer_longer_description=False)
    sources_list = [str(src_data["source"])] if src_data.get("source") else []
    pref_yr = str(candidate.get("year") or meta.release_date or "").strip()[:4]
    extra_srcs = _cascade_enrich_missing_metadata(
        meta,
        search_title=str(candidate.get("title") or meta.title),
        pref_year=pref_yr,
        primary_source=src_kind,
        wiki_qid=str(src_data.get("wikibase_item") or ""),
        primary_hltb_id=cid if src_kind == "hltb" else "",
    )
    for es in extra_srcs:
        if es not in sources_list:
            sources_list.append(es)
    if sources_list:
        meta.metadata_sources = sources_list
    meta.metadata_source_ref = {
        "source": src_kind,
        "id": cid,
        "title": str(candidate.get("title") or meta.title),
        "year": str(candidate.get("year") or (meta.release_date[:4] if meta.release_date else "")),
    }

    hero_urls = src_data.get("hero_urls") or []
    icon_urls = src_data.get("icon_urls") or hero_urls
    _apply_cover_images(
        meta,
        game_dir,
        hero_urls=hero_urls,
        icon_urls=icon_urls,
        force_cover=force_cover,
        force_icon=force_icon,
        min_hero_width=400,
        min_icon_width=120,
    )

    return meta, True, f"Данные загружены ({src_data.get('source', src_kind)})."


_MEDIA_SEARCH_ORDER: Tuple[Tuple[str, int], ...] = (
    ("steam", 4),
    ("epic", 4),
    ("gog", 4),
    ("hltb", 2),
    ("wikipedia", 2),
)


def _extract_candidate_media_urls(
    pid: str,
    prov: MetadataProviderProtocol,
    cand: Dict,
    media_kind: str,
    dummy_meta: GameMeta,
) -> List[str]:
    """Извлекает список URL обложек или иконок кандидата без лишних сетевых вызовов."""
    cid = str(cand.get("id") or "").strip()
    if pid == "steam" and cid.isdigit():
        if media_kind == "icon":
            return [
                f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{cid}/library_600x900_2x.jpg",
                f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{cid}/header.jpg",
                f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{cid}/capsule_231x87.jpg",
            ]
        return [
            f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{cid}/library_hero.jpg",
            f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{cid}/header.jpg",
            f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{cid}/capsule_616x353.jpg",
        ]
    if pid == "epic":
        payload = cand.get("payload") if isinstance(cand.get("payload"), dict) else None
        if payload:
            res = _epic_element_to_dict(payload)
            key = "icon_urls" if media_kind == "icon" else "hero_urls"
            return list(res.get(key) or res.get("hero_urls") or [])
    if pid == "gog":
        payload = cand.get("payload") if isinstance(cand.get("payload"), dict) else {}
        urls: List[str] = []
        if media_kind == "icon":
            if payload.get("coverVertical"):
                urls.append(str(payload["coverVertical"]))
            if payload.get("coverHorizontal"):
                urls.append(str(payload["coverHorizontal"]))
        else:
            if payload.get("coverHorizontal"):
                urls.append(str(payload["coverHorizontal"]))
            for sc in (payload.get("screenshots") or [])[:2]:
                if isinstance(sc, str) and sc.startswith("http"):
                    urls.append(sc.replace("{formatter}", "product_card_v2_mobile_slider_639"))
        return urls

    res = prov.resolve_candidate(dummy_meta, cand)
    if not isinstance(res, dict):
        return []
    key = "icon_urls" if media_kind == "icon" else "hero_urls"
    return list(res.get(key) or res.get("hero_urls") or [])


def search_media_candidates(
    title: str,
    kind: str = "cover",
    limit: int = 12,
) -> List[Dict]:
    """
    Ищет кандидатов обложек (`kind="cover"`) или иконок (`kind="icon"`) через единый реестр
    `get_metadata_provider()` и подгружает CSP-безопасные превью через `fetch_image_previews_batch()`.
    """
    q_raw = str(title or "").strip()
    media_kind = "icon" if str(kind or "").strip().lower() == "icon" else "cover"
    max_items = max(1, min(24, int(limit or 12)))
    if not q_raw or is_offline_mode():
        return []

    dummy_meta = GameMeta(slug="preview_query", title=q_raw, process_name="preview_query.exe")
    raw_entries: List[Dict] = []
    seen_urls: set[str] = set()

    for pid, per_limit in _MEDIA_SEARCH_ORDER:
        if pid in ALL_ONLINE_SOURCES and not is_source_enabled(pid):
            continue
        prov = get_metadata_provider(pid)
        if prov is None:
            continue
        try:
            cands = prov.search_candidates(q_raw, limit=per_limit)
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
            _record_provider_error(pid, exc, f"search_media:{pid}")
            continue
        for cand in cands[:per_limit]:
            if not isinstance(cand, dict):
                continue
            try:
                urls = _extract_candidate_media_urls(pid, prov, cand, media_kind, dummy_meta)
            except (OSError, ValueError, RuntimeError, TypeError, KeyError, json.JSONDecodeError) as exc:
                _record_provider_error(pid, exc, f"resolve_media:{pid}")
                continue
            per_cand_cap = 2 if pid in ("steam", "epic") else 1
            added_for_cand = 0
            for url in _dedup_urls(urls):
                if url in seen_urls:
                    continue
                seen_urls.add(url)
                raw_entries.append({
                    "source": pid,
                    "source_label": str(cand.get("source_label") or pid.upper()),
                    "title": str(cand.get("title") or q_raw),
                    "year": str(cand.get("year") or ""),
                    "kind": media_kind,
                    "url": url,
                })
                added_for_cand += 1
                if added_for_cand >= per_cand_cap or len(raw_entries) >= max_items * 2:
                    break
            if len(raw_entries) >= max_items * 2:
                break

    if not raw_entries:
        return []

    previews = fetch_image_previews_batch(
        [e["url"] for e in raw_entries],
        max_bytes=MEDIA_PREVIEW_MAX_BYTES,
        timeout=5.0,
        max_workers=4,
    )
    out: List[Dict] = []
    for entry in raw_entries:
        data_uri, w, h = previews.get(entry["url"], ("", 0, 0))
        if not data_uri:
            continue
        item = dict(entry)
        item["preview_data_uri"] = data_uri
        item["width"] = int(w)
        item["height"] = int(h)
        out.append(item)
        if len(out) >= max_items:
            break
    return out

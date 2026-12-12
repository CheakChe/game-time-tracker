"""Провайдеры онлайн-метаданных цифровых магазинов Steam / Epic / GOG (слой library)."""

from __future__ import annotations

import re
import urllib.parse
from typing import Dict, List, Optional

from ..models import GameMeta
from ..network import (
    _http_get_json,
    _http_post_json,
    is_source_enabled,
)
from .base import _title_match_score

__all__ = [
    "SteamMetadataProvider",
    "search_steam_metadata_candidates",
    "search_epic_metadata_candidates",
    "search_gog_metadata_candidates",
    "EpicMetadataProvider",
    "GogMetadataProvider",
    "_find_steam_appid_by_title",
    "_fetch_steam_source",
    "_fetch_epic_source",
    "_fetch_gog_source",
]


def _find_steam_appid_by_title(title: str) -> Optional[str]:
    if not is_source_enabled("steam"):
        return None
    q = urllib.parse.quote(title.strip())
    data = _http_get_json(f"https://store.steampowered.com/api/storesearch/?term={q}&l=russian&cc=ru")
    if not data or not isinstance(data.get("items"), list) or not data["items"]:
        data = _http_get_json(f"https://store.steampowered.com/api/storesearch/?term={q}&l=english&cc=us")
    if not data or not isinstance(data.get("items"), list) or not data["items"]:
        return None
    best_id: Optional[str] = None
    best_score = 0.0
    for item in data["items"][:8]:
        item_name = str(item.get("name") or "")
        sc = _title_match_score(title, item_name)
        if sc > best_score:
            best_score = sc
            best_id = str(item.get("id"))
    if best_score >= 0.5:
        return best_id
    return None



def _fetch_steam_source(title: str, known_steam_id: Optional[str] = None) -> Optional[Dict]:
    if not is_source_enabled("steam"):
        return None
    """Метаданные и HD-обложки из Steam Store API."""
    steam_id = known_steam_id if (known_steam_id and known_steam_id.isdigit()) else _find_steam_appid_by_title(title)
    if not steam_id:
        return None

    details_resp = _http_get_json(f"https://store.steampowered.com/api/appdetails?appids={steam_id}&l=russian")
    entry = (details_resp or {}).get(str(steam_id), {})
    if not entry.get("success"):
        details_resp = _http_get_json(f"https://store.steampowered.com/api/appdetails?appids={steam_id}&l=english")
        entry = (details_resp or {}).get(str(steam_id), {})
    info = entry.get("data") if isinstance(entry, dict) else None

    out: Dict = {"source": "Steam", "hero_urls": [], "icon_urls": []}
    if isinstance(info, dict):
        if info.get("short_description"):
            out["description"] = re.sub(r"<[^>]+>", "", str(info["short_description"])).strip()
        devs = info.get("developers")
        if isinstance(devs, list) and devs:
            out["developer"] = ", ".join(str(d) for d in devs[:3])
        pubs = info.get("publishers")
        if isinstance(pubs, list) and pubs:
            out["publisher"] = ", ".join(str(p) for p in pubs[:3])
        rel = info.get("release_date")
        if isinstance(rel, dict) and rel.get("date"):
            out["release_date"] = str(rel["date"])
        genres = info.get("genres")
        if isinstance(genres, list):
            out["genres"] = [str(g.get("description")) for g in genres if isinstance(g, dict) and g.get("description")]

    hero_urls = [
        f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{steam_id}/library_hero_2x.jpg",
        f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{steam_id}/library_hero.jpg",
        f"https://cdn.cloudflare.steamstatic.com/steam/apps/{steam_id}/library_hero.jpg",
    ]
    if isinstance(info, dict):
        if info.get("background_raw"):
            hero_urls.append(str(info["background_raw"]))
        hero_urls.append(f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{steam_id}/page_bg_raw.jpg")
        shots = info.get("screenshots")
        if isinstance(shots, list):
            for s in shots[:2]:
                if isinstance(s, dict) and s.get("path_full"):
                    hero_urls.append(str(s["path_full"]))
        if info.get("background"):
            hero_urls.append(str(info["background"]))
    hero_urls.append(f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{steam_id}/capsule_616x353.jpg")
    if isinstance(info, dict) and info.get("header_image"):
        hero_urls.append(str(info["header_image"]))
    hero_urls.append(f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{steam_id}/header.jpg")
    out["hero_urls"] = hero_urls

    icon_urls = []
    if isinstance(info, dict) and info.get("header_image"):
        icon_urls.append(str(info["header_image"]))
    icon_urls.extend([
        f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{steam_id}/capsule_616x353.jpg",
        f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{steam_id}/header.jpg",
        f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{steam_id}/capsule_231x87.jpg",
    ])
    out["icon_urls"] = icon_urls
    return out


def _query_epic_store_elements(title: str, count: int = 6) -> List[Dict]:
    """Выполняет поиск игр в Epic Games Store GraphQL (без ключа)."""
    q_raw = str(title or "").strip()
    if not q_raw or not is_source_enabled("epic"):
        return []
    query = """
    query searchStoreQuery($keywords: String!, $locale: String, $country: String!, $count: Int) {
      Catalog {
        searchStore(keywords: $keywords, locale: $locale, country: $country, count: $count, category: "games/edition/base|games") {
          elements {
            id
            title
            description
            effectiveDate
            seller { name }
            developerDisplayName
            publisherDisplayName
            keyImages { type url }
            tags { name groupName }
          }
        }
      }
    }
    """
    payload = {
        "query": query,
        "variables": {"keywords": q_raw, "locale": "ru", "country": "US", "count": max(1, min(12, int(count or 6)))},
    }
    resp = _http_post_json(
        "https://store.epicgames.com/graphql",
        payload,
        headers={"Origin": "https://store.epicgames.com", "Referer": "https://store.epicgames.com/"},
        timeout=7.0,
    )
    elements = (((resp or {}).get("data") or {}).get("Catalog") or {}).get("searchStore", {}).get("elements")
    if not isinstance(elements, list):
        return []
    return [el for el in elements if isinstance(el, dict)]


def _epic_element_to_dict(el: Dict) -> Dict:
    """Нормализует запись товара Epic Games Store в единый словарь метаданных."""
    out: Dict = {"source": "Epic Games", "hero_urls": [], "icon_urls": []}
    if el.get("description"):
        out["description"] = str(el["description"]).strip()
    dev = el.get("developerDisplayName") or (el.get("seller") or {}).get("name")
    if dev:
        out["developer"] = str(dev).strip()
    if el.get("publisherDisplayName"):
        out["publisher"] = str(el["publisherDisplayName"]).strip()
    eff = str(el.get("effectiveDate") or "")
    if len(eff) >= 10:
        out["release_date"] = eff[:10]
    tags = el.get("tags")
    if isinstance(tags, list):
        genres = [str(t.get("name")) for t in tags if isinstance(t, dict) and t.get("groupName") == "genre" and t.get("name")]
        if genres:
            out["genres"] = genres[:5]

    wide_priority = ("DieselGameBoxWide", "OfferImageWide", "DieselStoreFrontWide", "FeaturedMedia", "featuredMedia")
    icon_priority = ("Thumbnail", "DieselGameBoxTall", "OfferImageTall", "DieselGameBox")
    imgs = el.get("keyImages") if isinstance(el.get("keyImages"), list) else []
    by_type: Dict[str, List[str]] = {}
    for im in imgs:
        if isinstance(im, dict) and im.get("url"):
            by_type.setdefault(str(im.get("type") or ""), []).append(str(im["url"]))
    for t in wide_priority:
        out["hero_urls"].extend(by_type.get(t, []))
    for t in icon_priority:
        out["icon_urls"].extend(by_type.get(t, []))
    return out


def _fetch_epic_source(title: str) -> Optional[Dict]:
    """Метаданные и HD-обложки из Epic Games Store GraphQL (без ключа)."""
    elements = _query_epic_store_elements(title, count=6)
    if not elements:
        return None
    best_el = None
    best_sc = 0.0
    for el in elements:
        sc = _title_match_score(title, str(el.get("title") or ""))
        if sc > best_sc:
            best_sc = sc
            best_el = el
    if not best_el or best_sc < 0.5:
        return None
    return _epic_element_to_dict(best_el)


def _fetch_gog_source(title: str) -> Optional[Dict]:
    if not is_source_enabled("gog"):
        return None
    """Метаданные и HD-обложки из публичного каталога GOG (без ключа)."""
    q = urllib.parse.quote(title.strip())
    data = _http_get_json(
        f"https://catalog.gog.com/v1/catalog?limit=8&query=like%3A{q}&productType=in%3Agame%2Cpack&locale=ru-RU",
        timeout=7.0,
    )
    products = (data or {}).get("products")
    if not isinstance(products, list) or not products:
        return None

    best_p = None
    best_sc = 0.0
    for p in products:
        if not isinstance(p, dict):
            continue
        sc = _title_match_score(title, str(p.get("title") or ""))
        if sc > best_sc:
            best_sc = sc
            best_p = p
    if not best_p or best_sc < 0.5:
        return None

    return _gog_product_to_dict(best_p)


def _gog_product_to_dict(product: Dict) -> Dict:
    """Нормализует запись товара из каталога GOG в единый словарь метаданных."""
    out: Dict = {"source": "GOG", "hero_urls": [], "icon_urls": []}
    devs = product.get("developers")
    if isinstance(devs, list) and devs:
        out["developer"] = ", ".join(str(d) for d in devs[:3])
    pubs = product.get("publishers")
    if isinstance(pubs, list) and pubs:
        out["publisher"] = ", ".join(str(p) for p in pubs[:3])
    if product.get("releaseDate"):
        out["release_date"] = str(product["releaseDate"])[:10]
    genres = product.get("genres")
    if isinstance(genres, list):
        g_names = [str(g.get("name")) for g in genres if isinstance(g, dict) and g.get("name")]
        if g_names:
            out["genres"] = g_names[:5]

    if product.get("coverHorizontal"):
        out["hero_urls"].append(str(product["coverHorizontal"]))
    shots = product.get("screenshots")
    if isinstance(shots, list):
        for s in shots[:2]:
            s_url = str(s).replace("{formatter}", "ggvgm_2x")
            if s_url.startswith("http"):
                out["hero_urls"].append(s_url)
    if product.get("coverVertical"):
        out["icon_urls"].append(str(product["coverVertical"]))
    if product.get("coverHorizontal"):
        out["icon_urls"].append(str(product["coverHorizontal"]))
    return out




def search_steam_metadata_candidates(title: str, limit: int = 5) -> List[Dict]:
    """Ищет кандидатов игры в Steam Store для ручного выбора источника метаданных."""
    q_raw = str(title or "").strip()
    if not q_raw or not is_source_enabled("steam"):
        return []
    q = urllib.parse.quote(q_raw)
    sdata = _http_get_json(f"https://store.steampowered.com/api/storesearch/?term={q}&l=russian&cc=ru", timeout=6.0)
    if not sdata or not sdata.get("items"):
        sdata = _http_get_json(f"https://store.steampowered.com/api/storesearch/?term={q}&l=english&cc=us", timeout=6.0)
    out: List[Dict] = []
    seen: set = set()
    for item in ((sdata or {}).get("items") or [])[:limit]:
        aid = str(item.get("id") or "")
        name = str(item.get("name") or "").strip()
        if not aid or not name or aid in seen:
            continue
        seen.add(aid)
        out.append({
            "source": "steam",
            "source_label": "Steam",
            "id": aid,
            "title": name,
            "subtitle": f"Steam · AppID {aid}",
            "year": "",
        })
    return out


def search_gog_metadata_candidates(title: str, limit: int = 4) -> List[Dict]:
    """Ищет кандидатов игры в каталоге GOG для ручного выбора источника метаданных."""
    q_raw = str(title or "").strip()
    if not q_raw or not is_source_enabled("gog"):
        return []
    q = urllib.parse.quote(q_raw)
    gdata = _http_get_json(
        f"https://catalog.gog.com/v1/catalog?limit=5&query=like%3A{q}&productType=in%3Agame%2Cpack&locale=ru-RU",
        timeout=6.0,
    )
    out: List[Dict] = []
    seen: set = set()
    for p_item in ((gdata or {}).get("products") or [])[:limit]:
        if not isinstance(p_item, dict):
            continue
        gid = str(p_item.get("id") or p_item.get("slug") or "")
        name = str(p_item.get("title") or "").strip()
        if not gid or not name or gid in seen:
            continue
        seen.add(gid)
        rel = str(p_item.get("releaseDate") or "")[:10]
        yr = rel[:4] if len(rel) >= 4 else ""
        devs = p_item.get("developers") or []
        dev_s = ", ".join(str(d) for d in devs[:2]) if isinstance(devs, list) else ""
        sub_parts = ["GOG"]
        if yr:
            sub_parts.append(yr)
        if dev_s:
            sub_parts.append(dev_s)
        out.append({
            "source": "gog",
            "source_label": "GOG",
            "id": gid,
            "title": name,
            "subtitle": " · ".join(sub_parts),
            "year": yr,
            "payload": {
                "developers": p_item.get("developers"),
                "publishers": p_item.get("publishers"),
                "releaseDate": p_item.get("releaseDate"),
                "genres": p_item.get("genres"),
                "coverHorizontal": p_item.get("coverHorizontal"),
                "coverVertical": p_item.get("coverVertical"),
                "screenshots": p_item.get("screenshots"),
            },
        })
    return out


class SteamMetadataProvider:
    source_id: str = "steam"

    def fetch(self, title: str, *, store_app_id: str = "", year: str = "") -> Optional[Dict]:
        return _fetch_steam_source(title, known_steam_id=store_app_id or None)

    def search_candidates(self, query: str, limit: int = 5) -> List[Dict]:
        return search_steam_metadata_candidates(query, limit=limit)

    def resolve_candidate(self, meta: GameMeta, candidate: Dict) -> Optional[Dict]:
        cid = str(candidate.get("id") or "").strip()
        if not cid:
            return None
        return _fetch_steam_source(meta.title, known_steam_id=cid)


def search_epic_metadata_candidates(title: str, limit: int = 4) -> List[Dict]:
    """Ищет кандидатов игры в каталоге Epic Games Store для ручного выбора источника и медиа."""
    q_raw = str(title or "").strip()
    if not q_raw or not is_source_enabled("epic"):
        return []
    elements = _query_epic_store_elements(q_raw, count=max(4, int(limit or 4)))
    out: List[Dict] = []
    seen: set = set()
    for el in elements[:limit]:
        name = str(el.get("title") or "").strip()
        eid = str(el.get("id") or name).strip()
        if not eid or not name or eid in seen:
            continue
        seen.add(eid)
        eff = str(el.get("effectiveDate") or "")[:10]
        yr = eff[:4] if len(eff) >= 4 else ""
        dev = str(el.get("developerDisplayName") or (el.get("seller") or {}).get("name") or "").strip()
        sub_parts = ["Epic Games"]
        if yr:
            sub_parts.append(yr)
        if dev:
            sub_parts.append(dev)
        out.append({
            "source": "epic",
            "source_label": "Epic Games",
            "id": eid,
            "title": name,
            "subtitle": " · ".join(sub_parts),
            "year": yr,
            "payload": {
                "title": name,
                "description": el.get("description"),
                "effectiveDate": el.get("effectiveDate"),
                "seller": el.get("seller"),
                "developerDisplayName": el.get("developerDisplayName"),
                "publisherDisplayName": el.get("publisherDisplayName"),
                "keyImages": el.get("keyImages"),
                "tags": el.get("tags"),
            },
        })
    return out


class EpicMetadataProvider:
    source_id: str = "epic"

    def fetch(self, title: str, *, store_app_id: str = "", year: str = "") -> Optional[Dict]:
        return _fetch_epic_source(title)

    def search_candidates(self, query: str, limit: int = 4) -> List[Dict]:
        return search_epic_metadata_candidates(query, limit=limit)

    def resolve_candidate(self, meta: GameMeta, candidate: Dict) -> Optional[Dict]:
        p = candidate.get("payload") if isinstance(candidate.get("payload"), dict) else None
        if p:
            return _epic_element_to_dict(p)
        return _fetch_epic_source(str(candidate.get("title") or meta.title))


class GogMetadataProvider:
    source_id: str = "gog"

    def fetch(self, title: str, *, store_app_id: str = "", year: str = "") -> Optional[Dict]:
        return _fetch_gog_source(title)

    def search_candidates(self, query: str, limit: int = 4) -> List[Dict]:
        return search_gog_metadata_candidates(query, limit=limit)

    def resolve_candidate(self, meta: GameMeta, candidate: Dict) -> Optional[Dict]:
        p = candidate.get("payload") if isinstance(candidate.get("payload"), dict) else None
        if p:
            return _gog_product_to_dict(p)
        return _fetch_gog_source(str(candidate.get("title") or meta.title))

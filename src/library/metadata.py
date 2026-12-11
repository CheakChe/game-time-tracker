"""Онлайн-метаданные игр, HLTB, каскадное обогащение и кэширование обложек (слой library)."""

from __future__ import annotations

import html as _html
import json
import re
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .models import GameMeta
from .network import (
    ALL_ONLINE_SOURCES,
    INTEGRATION_HEALTH,
    _HTTP_HEADERS,
    _download_best_image,
    _http_get_json,
    _http_post_json,
    _monitored_urlopen,
    is_offline_mode,
    is_source_enabled,
)
from .scanners import _normalize_title_key, enrich_local_game_info

__all__ = [
    "_NON_GAME_TOKENS",
    "_EDITION_TOKENS",
    "_ROMAN_NUM_MAP",
    "_HLTB_ENDPOINT_LOCK",
    "_HLTB_CACHED_ENDPOINT",
    "_hltb_seconds_to_hours",
    "_is_safe_hltb_chunk_url",
    "_is_safe_hltb_image_name",
    "_dedup_urls",
    "_apply_source_fields",
    "_apply_cover_images",
    "_title_match_score",
    "_find_steam_appid_by_title",
    "_fetch_steam_source",
    "_fetch_epic_source",
    "_fetch_gog_source",
    "_clean_title_and_year",
    "_fetch_wikidata_entity",
    "_find_wikipedia_with_wikidata",
    "_fetch_pcgamingwiki_source",
    "_fetch_hltb_page_details",
    "_fetch_wikipedia_source",
    "_discover_hltb_endpoints",
    "_query_hltb_items",
    "_hltb_item_to_dict",
    "_fetch_hltb_source",
    "search_hltb_candidates",
    "apply_hltb_only_candidate",
    "_cascade_enrich_missing_metadata",
    "fetch_and_cache_metadata",
    "search_metadata_candidates",
    "apply_selected_candidate",
]

_ALLOWED_HLTB_HOSTS = frozenset({"howlongtobeat.com", "www.howlongtobeat.com"})


def _hltb_seconds_to_hours(sec_val) -> float:
    """Переводит секунды HLTB в часы с округлением до 0.1."""
    try:
        v = float(sec_val or 0)
        return round(v / 3600.0, 1) if v > 0 else 0.0
    except (TypeError, ValueError):
        return 0.0


def _is_safe_hltb_chunk_url(url: str) -> bool:
    """Проверяет, что URL JS-чанка ведёт строго на https://howlongtobeat.com."""
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return False
    return parsed.scheme == "https" and (parsed.hostname or "").lower() in _ALLOWED_HLTB_HOSTS


def _is_safe_hltb_image_name(img: str) -> bool:
    """Проверяет, что имя файла обложки HLTB не содержит path traversal или инъекции URL."""
    if not img or len(img) > 256:
        return False
    if any(bad in img for bad in ("..", "//", "\\", "\r", "\n", "?", "#")):
        return False
    return not img.lower().startswith(("http:", "https:", "file:"))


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
    min_hero_width: int = 800,
    min_icon_width: int = 230,
) -> Optional[Path]:
    """
    Скачивает и сохраняет обложку и иконку игры с соблюдением инварианта custom_cover.
    Возвращает путь к сохранённой hero-обложке (или None).
    """
    keep_custom = (
        bool(meta.custom_cover)
        and (not force_cover)
        and bool(meta.hero_image)
        and (game_dir / meta.hero_image).exists()
    )
    if keep_custom:
        return None
    assets_dir = game_dir / "assets"
    dedup_hero = _dedup_urls(hero_urls)
    dedup_icon = _dedup_urls(icon_urls)
    hero_saved = _download_best_image(dedup_hero, assets_dir / "hero", min_width=min_hero_width) if dedup_hero else None
    if hero_saved is not None:
        meta.hero_image = f"assets/{hero_saved.name}"
        if force_cover:
            meta.custom_cover = False
    icon_saved = _download_best_image(dedup_icon, assets_dir / "icon", min_width=min_icon_width) if dedup_icon else None
    if icon_saved is not None:
        meta.icon_image = f"assets/{icon_saved.name}"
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


def _fetch_epic_source(title: str) -> Optional[Dict]:
    if not is_source_enabled("epic"):
        return None
    """Метаданные и HD-обложки из Epic Games Store GraphQL (без ключа)."""
    query = """
    query searchStoreQuery($keywords: String!, $locale: String, $country: String!) {
      Catalog {
        searchStore(keywords: $keywords, locale: $locale, country: $country, count: 6, category: "games/edition/base|games") {
          elements {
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
        "variables": {"keywords": title.strip(), "locale": "ru", "country": "US"},
    }
    resp = _http_post_json(
        "https://store.epicgames.com/graphql",
        payload,
        headers={"Origin": "https://store.epicgames.com", "Referer": "https://store.epicgames.com/"},
        timeout=7.0,
    )
    elements = (((resp or {}).get("data") or {}).get("Catalog") or {}).get("searchStore", {}).get("elements")
    if not isinstance(elements, list) or not elements:
        return None

    best_el = None
    best_sc = 0.0
    for el in elements:
        if not isinstance(el, dict):
            continue
        sc = _title_match_score(title, str(el.get("title") or ""))
        if sc > best_sc:
            best_sc = sc
            best_el = el
    if not best_el or best_sc < 0.5:
        return None

    out: Dict = {"source": "Epic Games", "hero_urls": [], "icon_urls": []}
    if best_el.get("description"):
        out["description"] = str(best_el["description"]).strip()
    dev = best_el.get("developerDisplayName") or (best_el.get("seller") or {}).get("name")
    if dev:
        out["developer"] = str(dev).strip()
    if best_el.get("publisherDisplayName"):
        out["publisher"] = str(best_el["publisherDisplayName"]).strip()
    eff = str(best_el.get("effectiveDate") or "")
    if len(eff) >= 10:
        out["release_date"] = eff[:10]
    tags = best_el.get("tags")
    if isinstance(tags, list):
        genres = [str(t.get("name")) for t in tags if isinstance(t, dict) and t.get("groupName") == "genre" and t.get("name")]
        if genres:
            out["genres"] = genres[:5]

    wide_priority = ("DieselGameBoxWide", "OfferImageWide", "DieselStoreFrontWide", "FeaturedMedia", "featuredMedia")
    icon_priority = ("Thumbnail", "DieselGameBoxTall", "OfferImageTall", "DieselGameBox")
    imgs = best_el.get("keyImages") if isinstance(best_el.get("keyImages"), list) else []
    by_type: Dict[str, List[str]] = {}
    for im in imgs:
        if isinstance(im, dict) and im.get("url"):
            by_type.setdefault(str(im.get("type") or ""), []).append(str(im["url"]))
    for t in wide_priority:
        out["hero_urls"].extend(by_type.get(t, []))
    for t in icon_priority:
        out["icon_urls"].extend(by_type.get(t, []))
    return out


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

    out: Dict = {"source": "GOG", "hero_urls": [], "icon_urls": []}
    devs = best_p.get("developers")
    if isinstance(devs, list) and devs:
        out["developer"] = ", ".join(str(d) for d in devs[:3])
    pubs = best_p.get("publishers")
    if isinstance(pubs, list) and pubs:
        out["publisher"] = ", ".join(str(p) for p in pubs[:3])
    if best_p.get("releaseDate"):
        out["release_date"] = str(best_p["releaseDate"])[:10]
    genres = best_p.get("genres")
    if isinstance(genres, list):
        g_names = [str(g.get("name")) for g in genres if isinstance(g, dict) and g.get("name")]
        if g_names:
            out["genres"] = g_names[:5]

    if best_p.get("coverHorizontal"):
        out["hero_urls"].append(str(best_p["coverHorizontal"]))
    shots = best_p.get("screenshots")
    if isinstance(shots, list):
        for s in shots[:2]:
            s_url = str(s).replace("{formatter}", "ggvgm_2x")
            if s_url.startswith("http"):
                out["hero_urls"].append(s_url)
    if best_p.get("coverVertical"):
        out["icon_urls"].append(str(best_p["coverVertical"]))
    if best_p.get("coverHorizontal"):
        out["icon_urls"].append(str(best_p["coverHorizontal"]))
    return out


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


def _fetch_wikidata_entity(qid: str) -> Optional[Dict]:
    if not is_source_enabled("wikidata"):
        return None
    """
    Получает структурированные метаданные игры из Wikidata по Q-ID:
    разработчик (P178), издатель (P123), жанры (P136), дата выхода (P577),
    HLTB ID (P2816), Steam AppID (P1733).
    """
    qid = str(qid or "").strip().upper()
    if not re.fullmatch(r"Q\d+", qid):
        return None
    data = _http_get_json(
        f"https://www.wikidata.org/w/api.php?action=wbgetentities&ids={qid}&props=claims&format=json",
        timeout=6.0,
    )
    ent = ((data or {}).get("entities") or {}).get(qid)
    if not isinstance(ent, dict):
        return None
    claims = ent.get("claims") or {}

    def _claim_qids(prop: str, limit: int = 4) -> List[str]:
        res: List[str] = []
        for c in (claims.get(prop) or [])[:limit + 2]:
            try:
                val = c["mainsnak"]["datavalue"]["value"]
                if isinstance(val, dict) and val.get("id"):
                    cid = str(val["id"])
                    if cid not in res:
                        res.append(cid)
                        if len(res) >= limit:
                            break
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
        return res

    def _claim_str(prop: str) -> str:
        for c in (claims.get(prop) or []):
            try:
                val = c["mainsnak"]["datavalue"]["value"]
                if isinstance(val, str) and val.strip():
                    return val.strip()
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
        return ""

    dev_ids = _claim_qids("P178", 3)
    pub_ids = _claim_qids("P123", 3)
    genre_ids = _claim_qids("P136", 5)
    hltb_id = _claim_str("P2816")
    steam_id = _claim_str("P1733")

    # Дата выхода (P577) — берём самую раннюю валидную дату
    earliest_date = ""
    for c in (claims.get("P577") or []):
        try:
            t_str = str(c["mainsnak"]["datavalue"]["value"].get("time") or "")
            m = re.search(r"(\d{4})-(\d{2})-(\d{2})", t_str)
            if m:
                y, mo, d = m.group(1), m.group(2), m.group(3)
                d_fmt = y if (mo == "00" or d == "00") else f"{y}-{mo}-{d}"
                if not earliest_date or d_fmt[:4] < earliest_date[:4] or (d_fmt[:4] == earliest_date[:4] and len(d_fmt) > len(earliest_date)):
                    earliest_date = d_fmt
        except (KeyError, TypeError, ValueError, AttributeError):
            continue

    all_ids = list(dict.fromkeys(dev_ids + pub_ids + genre_ids))
    labels_en: Dict[str, str] = {}
    labels_ru: Dict[str, str] = {}
    if all_ids:
        lbl_data = _http_get_json(
            f"https://www.wikidata.org/w/api.php?action=wbgetentities&ids={'|'.join(all_ids)}&props=labels&languages=ru|en&format=json",
            timeout=6.0,
        )
        ents = (lbl_data or {}).get("entities") or {}
        for eid in all_ids:
            eb = ents.get(eid) or {}
            lbs = eb.get("labels") or {}
            if isinstance(lbs.get("en"), dict) and lbs["en"].get("value"):
                labels_en[eid] = str(lbs["en"]["value"]).strip()
            if isinstance(lbs.get("ru"), dict) and lbs["ru"].get("value"):
                labels_ru[eid] = str(lbs["ru"]["value"]).strip()

    out: Dict = {"source": "Wikidata", "qid": qid}
    devs = [labels_en.get(i) or labels_ru.get(i) for i in dev_ids if (labels_en.get(i) or labels_ru.get(i))]
    pubs = [labels_en.get(i) or labels_ru.get(i) for i in pub_ids if (labels_en.get(i) or labels_ru.get(i))]
    genres = [labels_ru.get(i) or labels_en.get(i) for i in genre_ids if (labels_ru.get(i) or labels_en.get(i))]
    if devs:
        out["developer"] = ", ".join(devs[:3])
    if pubs:
        out["publisher"] = ", ".join(pubs[:3])
    if genres:
        out["genres"] = genres[:5]
    if earliest_date:
        out["release_date"] = earliest_date
    if hltb_id:
        out["hltb_id"] = hltb_id
    if steam_id:
        out["steam_id"] = steam_id
    return out


def _find_wikipedia_with_wikidata(title: str, preferred_year: str = "") -> Optional[Dict]:
    if not is_source_enabled("wikipedia"):
        return None
    """Ищет статью Wikipedia с учётом года релиза и добирает поля из Wikidata по wikibase_item."""
    clean_t, yr_in_t = _clean_title_and_year(title)
    pref_y = str(preferred_year or yr_in_t or "").strip()[:4]
    for lang in ("en", "ru"):
        q_str = f"{clean_t} {pref_y} video game".strip() if lang == "en" else f"{clean_t} {pref_y} игра".strip()
        q = urllib.parse.quote(q_str)
        search = _http_get_json(
            f"https://{lang}.wikipedia.org/w/api.php?action=query&list=search&srsearch={q}&srlimit=6&format=json",
            timeout=6.0,
        )
        hits = ((search or {}).get("query") or {}).get("search")
        if not isinstance(hits, list) or not hits:
            continue
        best_title = None
        best_sc = 0.0
        for h in hits:
            page_title = str(h.get("title") or "")
            snippet = re.sub(r"<[^>]+>", "", str(h.get("snippet") or ""))
            pt_clean, pt_yr = _clean_title_and_year(page_title)
            sc = _title_match_score(clean_t, pt_clean)
            if pref_y:
                if pt_yr == pref_y or re.search(rf"\b{re.escape(pref_y)}\b", snippet):
                    sc += 0.25
                elif pt_yr and pt_yr != pref_y:
                    sc -= 0.35
            if sc > best_sc:
                best_sc = sc
                best_title = page_title
        if not best_title or best_sc < 0.65:
            continue
        summary = _http_get_json(
            f"https://{lang}.wikipedia.org/api/rest_v1/page/summary/{urllib.parse.quote(best_title.replace(' ', '_'))}",
            timeout=6.0,
        )
        if not isinstance(summary, dict):
            continue
        out: Dict = {"source": f"Wikipedia ({lang.upper()})", "hero_urls": [], "icon_urls": []}
        if summary.get("extract"):
            out["description"] = str(summary["extract"]).strip()[:600]
        orig = (summary.get("originalimage") or {}).get("source")
        thumb = (summary.get("thumbnail") or {}).get("source")
        if orig:
            out["hero_urls"].append(str(orig))
            out["icon_urls"].append(str(thumb or orig))
        qid = str(summary.get("wikibase_item") or "").strip()
        if qid:
            wd = _fetch_wikidata_entity(qid)
            if wd:
                # Проверяем, не расходится ли год Wikidata с pref_y (защита от ремейка)
                wd_yr = str(wd.get("release_date") or "")[:4]
                if pref_y and wd_yr and abs(int(wd_yr) - int(pref_y)) > 2:
                    continue
                for k in ("developer", "publisher", "genres", "release_date", "hltb_id", "steam_id", "qid"):
                    if wd.get(k):
                        out[k] = wd[k]
                out["source"] = "Wikidata"
        return out
    return None


def _fetch_pcgamingwiki_source(title: str, preferred_year: str = "") -> Optional[Dict]:
    if not is_source_enabled("pcgamingwiki"):
        return None
    """Резервный источник метаданных ПК-версий: PCGamingWiki Cargo API (без ключа)."""
    clean_t, yr_in_t = _clean_title_and_year(title)
    pref_y = str(preferred_year or yr_in_t or "").strip()[:4]
    safe_q = clean_t.replace("'", "''").replace('"', "")
    if not safe_q:
        return None
    params = urllib.parse.urlencode({
        "action": "cargoquery",
        "tables": "Infobox_game",
        "fields": "Infobox_game._pageName=Page,Infobox_game.Developers=Developers,Infobox_game.Publishers=Publishers,Infobox_game.Genres=Genres,Infobox_game.Released=Released,Infobox_game.HowLongToBeat_ID=HLTB_ID,Infobox_game.Steam_AppID=Steam_ID",
        "where": f'Infobox_game._pageName LIKE "%{safe_q}%"',
        "limit": "6",
        "format": "json",
    })
    data = _http_get_json(f"https://www.pcgamingwiki.com/w/api.php?{params}", timeout=6.0)
    rows = (data or {}).get("cargoquery")
    if not isinstance(rows, list) or not rows:
        return None
    best = None
    best_sc = 0.0
    for r in rows:
        t = (r or {}).get("title") or {}
        page = str(t.get("Page") or "")
        pt_clean, pt_yr = _clean_title_and_year(page)
        sc = _title_match_score(clean_t, pt_clean)
        rel_raw = str(t.get("Released") or "")
        m_rel = re.search(r"((?:19|20)\d{2})", rel_raw)
        rel_yr = m_rel.group(1) if m_rel else pt_yr
        if pref_y and rel_yr:
            if abs(int(rel_yr) - int(pref_y)) <= 1:
                sc += 0.25
            elif abs(int(rel_yr) - int(pref_y)) > 2:
                sc -= 0.40
        if sc > best_sc:
            best_sc = sc
            best = (t, rel_yr, rel_raw)
    if not best or best_sc < 0.72:
        return None
    t, rel_yr, rel_raw = best
    out: Dict = {"source": "PCGamingWiki"}
    if t.get("Developers"):
        out["developer"] = ", ".join([x.strip() for x in str(t["Developers"]).split(",") if x.strip()][:3])
    if t.get("Publishers"):
        out["publisher"] = ", ".join([x.strip() for x in str(t["Publishers"]).split(",") if x.strip()][:3])
    if t.get("Genres"):
        out["genres"] = [x.strip() for x in str(t["Genres"]).split(",") if x.strip()][:5]
    m_ymd = re.search(r"((?:19|20)\d{2}-\d{2}-\d{2})", rel_raw)
    if m_ymd:
        out["release_date"] = m_ymd.group(1)
    elif rel_yr:
        out["release_date"] = rel_yr
    if t.get("HLTB_ID"):
        m_h = re.search(r"(\d+)", str(t["HLTB_ID"]))
        if m_h:
            out["hltb_id"] = m_h.group(1)
    return out


def _fetch_hltb_page_details(hltb_id: str) -> Optional[Dict]:
    """
    Последний резерв: читает __NEXT_DATA__ JSON со страницы https://howlongtobeat.com/game/<id>
    (разработчик, издатель, жанры, дата выхода и точные часы по ID).
    """
    if not is_source_enabled("hltb"):
        return None
    hid = re.sub(r"[^0-9]", "", str(hltb_id or ""))
    if not hid:
        return None
    try:
        req = urllib.request.Request(
            f"https://howlongtobeat.com/game/{hid}",
            headers={"User-Agent": _HTTP_HEADERS["User-Agent"], "Referer": "https://howlongtobeat.com/"},
        )
        raw, status, _, _ = _monitored_urlopen(req, timeout=6.0)
        if not raw or status != 200:
            return None
        html = raw.decode("utf-8", errors="ignore")
        m = re.search(r'<script[^>]+id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, flags=re.DOTALL)
        if not m:
            return None
        nd = json.loads(m.group(1))
        game_list = (
            (((nd.get("props") or {}).get("pageProps") or {}).get("game") or {}).get("data") or {}
        ).get("game")
        if not isinstance(game_list, list) or not game_list:
            return None
        g = game_list[0]
        if not isinstance(g, dict):
            return None

        def _h(v) -> float:
            try:
                fv = float(v or 0)
                return round(fv / 3600.0, 1) if fv > 0 else 0.0
            except Exception:
                return 0.0

        hm, he, hc = _h(g.get("comp_main")), _h(g.get("comp_plus")), _h(g.get("comp_100"))
        if hm <= 0 and _h(g.get("comp_all")) > 0:
            hm = _h(g.get("comp_all"))
        out: Dict = {
            "source": "HLTB",
            "hltb_main_hours": hm,
            "hltb_extra_hours": he,
            "hltb_complete_hours": hc,
            "hero_urls": [],
            "icon_urls": [],
        }
        if g.get("profile_dev"):
            out["developer"] = str(g["profile_dev"]).strip()
        if g.get("profile_pub"):
            out["publisher"] = str(g["profile_pub"]).strip()
        if g.get("profile_genre"):
            out["genres"] = [x.strip() for x in str(g["profile_genre"]).split(",") if x.strip()][:5]
        if g.get("profile_summary"):
            out["description"] = str(g["profile_summary"]).strip()[:600]
        rel = str(g.get("release_world") or g.get("release_na") or g.get("release_eu") or "").strip()
        if rel and rel != "0000-00-00" and rel != "0":
            out["release_date"] = rel[:10]
        img = str(g.get("game_image") or "").strip()
        if img:
            u = f"https://howlongtobeat.com/games/{img}"
            out["hero_urls"].append(u)
            out["icon_urls"].append(u)
        return out
    except Exception:
        return None


def _fetch_wikipedia_source(title: str) -> Optional[Dict]:
    if not is_source_enabled("wikipedia"):
        return None
    """Резервный источник для эксклюзивов и новых игр (например, Arknights: Endfield): Wikipedia REST API."""
    for lang in ("ru", "en"):
        q = urllib.parse.quote(f"{title.strip()} video game" if lang == "en" else f"{title.strip()} игра")
        search = _http_get_json(
            f"https://{lang}.wikipedia.org/w/api.php?action=query&list=search&srsearch={q}&srlimit=5&format=json",
            timeout=6.0,
        )
        hits = ((search or {}).get("query") or {}).get("search")
        if not isinstance(hits, list) or not hits:
            continue
        best_title = None
        best_sc = 0.0
        for h in hits:
            page_title = str(h.get("title") or "")
            clean_pt = re.sub(r"\s*\([^)]*\)$", "", page_title).strip()
            sc = _title_match_score(title, clean_pt)
            if sc > best_sc:
                best_sc = sc
                best_title = page_title
        if not best_title or best_sc < 0.6:
            continue
        summary = _http_get_json(
            f"https://{lang}.wikipedia.org/api/rest_v1/page/summary/{urllib.parse.quote(best_title.replace(' ', '_'))}",
            timeout=6.0,
        )
        if not isinstance(summary, dict) or not summary.get("extract"):
            continue
        out: Dict = {
            "source": f"Wikipedia ({lang.upper()})",
            "description": str(summary["extract"]).strip()[:600],
            "hero_urls": [],
            "icon_urls": [],
        }
        orig = (summary.get("originalimage") or {}).get("source")
        thumb = (summary.get("thumbnail") or {}).get("source")
        if orig:
            out["hero_urls"].append(str(orig))
            out["icon_urls"].append(str(thumb or orig))
        return out
    return None


_HLTB_ENDPOINT_LOCK = threading.Lock()
_HLTB_CACHED_ENDPOINT: Tuple[str, float] = ("", 0.0)


def _discover_hltb_endpoints(ua: str) -> List[str]:
    """
    Динамически находит актуальный search-эндпоинт HowLongToBeat (/api/<name> + /init)
    из JS-чанков главной страницы howlongtobeat.com (кэшируется на 30 минут).
    """
    global _HLTB_CACHED_ENDPOINT
    if not is_source_enabled("hltb"):
        return []
    with _HLTB_ENDPOINT_LOCK:
        cached_ep, cached_ts = _HLTB_CACHED_ENDPOINT
    if cached_ep and (time.monotonic() - cached_ts) < 1800.0:
        return [cached_ep]

    ignored_segs = {
        "error", "errors", "logout", "login", "user", "users", "submit",
        "analytics", "game", "games", "image", "images", "auth", "log",
        "logs", "track", "event", "events", "stats", "list", "lists",
        "forum", "profile", "account", "settings", "csrf", "session",
    }

    def _is_valid_ep(ep_path: str) -> bool:
        ep_clean = (ep_path or "").strip("/")
        if not ep_clean or len(ep_clean) > 48:
            return False
        first_seg = ep_clean.split("/")[0].lower()
        return first_seg not in ignored_segs

    discovered: List[str] = []
    try:
        req = urllib.request.Request(
            "https://howlongtobeat.com/",
            headers={"User-Agent": ua, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"},
        )
        raw_html, status, _, _ = _monitored_urlopen(req, timeout=6.0)
        if not raw_html or status >= 400:
            return []
        html = raw_html.decode("utf-8", errors="ignore")

        # Собираем ВСЕ Next.js JS-чанки со страницы (включая Turbopack-хэши)
        raw_chunks = re.findall(r"""(?:src|href)=["']([^"']*?/_next/static/chunks/[^"']+\.js(?:\?[^"']*)?)["']""", html)
        seen_c: set = set()
        chunks: List[str] = []
        for c in raw_chunks:
            if c not in seen_c:
                seen_c.add(c)
                chunks.append(c)

        def _prio(u: str) -> int:
            low = u.lower()
            if "_app" in low:
                return 0
            if "layout" in low or "/app/" in low or "app-" in low:
                return 1
            if "page" in low or "main-" in low:
                return 2
            if "webpack" in low or "framework" in low or "polyfill" in low:
                return 9
            return 5

        chunks.sort(key=_prio)
        for ch in chunks[:25]:
            if _prio(ch) >= 9:
                continue
            full_js = ch if ch.startswith("http") else f"https://howlongtobeat.com{ch}"
            if not _is_safe_hltb_chunk_url(full_js):
                continue
            try:
                js_req = urllib.request.Request(
                    full_js,
                    headers={"User-Agent": ua, "Referer": "https://howlongtobeat.com/"},
                )
                raw_js, js_st, _, _ = _monitored_urlopen(js_req, timeout=5.0)
                if not raw_js or js_st >= 400:
                    continue
                js_txt = raw_js.decode("utf-8", errors="ignore")

                # Паттерн 1 (высокий приоритет): явный /api/<ep>/init
                for ep_m in re.findall(r"""/api/([a-zA-Z0-9_/-]{1,40})/init""", js_txt):
                    if _is_valid_ep(ep_m):
                        cand = f"https://howlongtobeat.com/api/{ep_m.strip('/')}"
                        if cand not in discovered:
                            discovered.append(cand)

                # Паттерн 2: "/api/<ep>".concat("/init") или "/api/<ep>"+"/init"
                for ep_m in re.findall(r"""["']/api/([a-zA-Z0-9_/-]{1,40})["']\s*(?:\+|\.concat\()\s*["']/init""", js_txt):
                    if _is_valid_ep(ep_m):
                        cand = f"https://howlongtobeat.com/api/{ep_m.strip('/')}"
                        if cand not in discovered:
                            discovered.append(cand)

                # Паттерн 3: чанк содержит searchTerms / searchOptions — ищем POST-эндпоинт внутри него
                if not discovered and ("searchTerms" in js_txt or "searchOptions" in js_txt):
                    # 3a: fetch("/api/<ep>", ...) или "/api/<ep>".concat("<suffix>")
                    for m_pair in re.findall(r"""["']/api/([a-zA-Z0-9_-]+)/?["']\s*(?:\+|\.concat\()\s*["']/?([a-zA-Z0-9_-]+)["']""", js_txt):
                        ep_m = f"{m_pair[0]}/{m_pair[1]}" if m_pair[1] != "init" else m_pair[0]
                        if _is_valid_ep(ep_m):
                            cand = f"https://howlongtobeat.com/api/{ep_m.strip('/')}"
                            if cand not in discovered:
                                discovered.append(cand)
                    # 3b: прямой "/api/<ep>" в том же чанке
                    for ep_m in re.findall(r"""["']/api/([a-zA-Z0-9_/-]{1,40})["']""", js_txt):
                        if _is_valid_ep(ep_m):
                            cand = f"https://howlongtobeat.com/api/{ep_m.strip('/')}"
                            if cand not in discovered:
                                discovered.append(cand)

                if discovered:
                    with _HLTB_ENDPOINT_LOCK:
                        _HLTB_CACHED_ENDPOINT = (discovered[0], time.monotonic())
                    break
            except (OSError, UnicodeDecodeError, ValueError, TypeError):
                continue
    except Exception as e:
        INTEGRATION_HEALTH.record_error(
            "hltb",
            "parse_error",
            f"Ошибка разбора JS/HTML HowLongToBeat: {e}",
            context="https://howlongtobeat.com/",
        )
    if not discovered:
        INTEGRATION_HEALTH.record_error(
            "hltb",
            "schema_changed",
            "Не удалось извлечь API-эндпоинт поиска из JS/HTML HowLongToBeat",
            context="https://howlongtobeat.com/",
        )
    return discovered


def _query_hltb_items(title: str, size: int = 10) -> List[Dict]:
    """Ищет список игр в HowLongToBeat через динамический эндпоинт и /init?t=<ms> handshake."""
    if not is_source_enabled("hltb"):
        return []
    global _HLTB_CACHED_ENDPOINT
    terms = [w for w in re.findall(r"[A-Za-z0-9]+", title) if w]
    if not terms:
        return []

    ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    base_headers = {
        "User-Agent": ua,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Origin": "https://howlongtobeat.com",
        "Referer": "https://howlongtobeat.com/",
    }

    endpoints = _discover_hltb_endpoints(ua)
    for fb in (
        "https://howlongtobeat.com/api/finder",
        "https://howlongtobeat.com/api/find",
        "https://howlongtobeat.com/api/seek",
        "https://howlongtobeat.com/api/s",
    ):
        if fb not in endpoints:
            endpoints.append(fb)

    base_payload = {
        "searchType": "games",
        "searchTerms": terms,
        "searchPage": 1,
        "size": size,
        "searchOptions": {
            "games": {
                "userId": 0,
                "platform": "",
                "sortCategory": "popular",
                "rangeCategory": "main",
                "rangeTime": {"min": None, "max": None},
                "gameplay": {"perspective": "", "flow": "", "genre": "", "difficulty": ""},
                "rangeYear": {"min": "", "max": ""},
                "modifier": "",
            },
            "users": {"sortCategory": "postcount"},
            "lists": {"sortCategory": "follows"},
            "filter": "",
            "sort": 0,
            "randomizer": 0,
        },
        "useCache": True,
    }

    data = None
    got_valid_response = False
    last_err_ep = ""
    for ep in endpoints:
        req_headers = dict(base_headers)
        payload = json.loads(json.dumps(base_payload))
        # Шаг 1: получаем x-auth-token и hpKey/hpVal через /init?t=<ms>
        init_status = 0
        try:
            init_url = f"{ep}/init?t={int(time.time() * 1000)}"
            init_req = urllib.request.Request(init_url, headers=base_headers)
            raw_init, init_status, _, _ = _monitored_urlopen(init_req, timeout=5.0, suppress_health_error=True)
            tok_data = json.loads(raw_init.decode("utf-8", errors="ignore")) if (raw_init and init_status == 200) else None
            if isinstance(tok_data, dict):
                if tok_data.get("token"):
                    req_headers["x-auth-token"] = str(tok_data["token"])
                if tok_data.get("hpKey") and tok_data.get("hpVal") is not None:
                    req_headers["x-hp-key"] = str(tok_data["hpKey"])
                    req_headers["x-hp-val"] = str(tok_data["hpVal"])
                    payload[str(tok_data["hpKey"])] = tok_data["hpVal"]
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError):
            pass

        # Если /init вернул 404, эндпоинт мёртв — не тратим лишний POST
        if init_status == 404:
            last_err_ep = f"{ep}/init (404)"
            with _HLTB_ENDPOINT_LOCK:
                if _HLTB_CACHED_ENDPOINT[0] == ep:
                    _HLTB_CACHED_ENDPOINT = ("", 0.0)
            continue

        resp = _http_post_json(ep, payload, headers=req_headers, timeout=6.0, suppress_health_error=True)
        if isinstance(resp, dict) and isinstance(resp.get("data"), list):
            with _HLTB_ENDPOINT_LOCK:
                _HLTB_CACHED_ENDPOINT = (ep, time.monotonic())
            data = resp["data"]
            got_valid_response = True
            INTEGRATION_HEALTH.record_ok("hltb", ep)
            break
        last_err_ep = ep

    if not got_valid_response and endpoints:
        INTEGRATION_HEALTH.record_error(
            "hltb",
            "http_error",
            f"Ни один из {len(endpoints)} эндпоинтов поиска HowLongToBeat не ответил корректно",
            context=last_err_ep or endpoints[0],
        )

    return [it for it in (data or []) if isinstance(it, dict)]


def _hltb_item_to_dict(item: Dict) -> Dict:
    h_main = _hltb_seconds_to_hours(item.get("comp_main"))
    h_extra = _hltb_seconds_to_hours(item.get("comp_plus"))
    h_comp = _hltb_seconds_to_hours(item.get("comp_100"))
    if h_main <= 0:
        h_all = _hltb_seconds_to_hours(item.get("comp_all"))
        if h_all > 0:
            h_main = h_all
    out: Dict = {
        "source": "HLTB",
        "hltb_id": str(item.get("game_id") or ""),
        "title": str(item.get("game_name") or ""),
        "year": str(item.get("release_world") or "")[:4],
        "hltb_main_hours": h_main,
        "hltb_extra_hours": h_extra,
        "hltb_complete_hours": h_comp,
        "hero_urls": [],
        "icon_urls": [],
    }
    img = str(item.get("game_image") or "").strip()
    if img and _is_safe_hltb_image_name(img):
        u = f"https://howlongtobeat.com/games/{img}"
        out["hero_urls"].append(u)
        out["icon_urls"].append(u)
    return out


def _fetch_hltb_source(
    title: str,
    preferred_year: str = "",
    strict: bool = False,
    known_hltb_id: str = "",
) -> Optional[Dict]:
    """
    Получает ориентировочное время прохождения с HowLongToBeat (Main / Main+Extra / 100%).
    Поддерживает точный HLTB ID (из Wikidata P2816 / PCGamingWiki / закреплённого источника)
    и строгий режим совпадения по названию и году (±1 год), чтобы не путать оригинал с ремейком.
    """
    clean_t, yr_in_t = _clean_title_and_year(title)
    pref_y = str(preferred_year or yr_in_t or "").strip()[:4]
    if not re.fullmatch(r"(19|20)\d{2}", pref_y):
        pref_y = ""

    hid = re.sub(r"[^0-9]", "", str(known_hltb_id or ""))
    data = _query_hltb_items(clean_t, size=10) if clean_t else []

    if hid:
        for it in data:
            if str(it.get("game_id") or "") == hid:
                return _hltb_item_to_dict(it)
        page_res = _fetch_hltb_page_details(hid)
        if page_res:
            return page_res
        if not data:
            return None

    if not data:
        return None

    scored: List[Tuple[float, str, Dict]] = []
    for item in data[:10]:
        gname = str(item.get("game_name") or "")
        base_sc = _title_match_score(clean_t, gname)
        iy = str(item.get("release_world") or "").strip()[:4]
        if not re.fullmatch(r"(19|20)\d{2}", iy):
            iy = ""
        scored.append((base_sc, iy, item))

    if strict:
        high_matches = [row for row in scored if row[0] >= 0.80]
        if not high_matches:
            return None
        if pref_y:
            py_int = int(pref_y)
            year_ok = [row for row in high_matches if row[1] and abs(int(row[1]) - py_int) <= 1]
            if year_ok:
                year_ok.sort(key=lambda r: (r[0] + (0.15 if int(r[1]) == py_int else 0.0)), reverse=True)
                return _hltb_item_to_dict(year_ok[0][2])
            # Если в HLTB вообще ровно один точный кандидат и у него не указан год — принимаем
            if len(high_matches) == 1 and not high_matches[0][1] and high_matches[0][0] >= 0.90:
                return _hltb_item_to_dict(high_matches[0][2])
            # Иначе — конфликт версий (например, оригинал 2001 vs ремейк 2024): лучше не подставлять чужие часы
            return None
        else:
            high_matches.sort(key=lambda r: r[0], reverse=True)
            top_sc, top_y, top_it = high_matches[0]
            if top_sc < 0.85:
                return None
            # Проверяем, нет ли неоднозначности между версиями с разными годами и почти равным score
            distinct_years = {r[1] for r in high_matches if r[0] >= top_sc - 0.05 and r[1]}
            if len(distinct_years) > 1:
                return None
            return _hltb_item_to_dict(top_it)

    best_item = None
    best_sc = 0.0
    for base_sc, iy, item in scored:
        sc = base_sc
        if pref_y and iy:
            if iy == pref_y:
                sc += 0.30
            elif abs(int(iy) - int(pref_y)) == 1:
                sc += 0.15
        if sc > best_sc:
            best_sc = sc
            best_item = item
    if not best_item or best_sc < 0.6:
        return None
    return _hltb_item_to_dict(best_item)


def search_hltb_candidates(title: str, limit: int = 8) -> List[Dict]:
    """Ищет кандидатов строго на HowLongToBeat для отдельной привязки времени прохождения."""
    if is_offline_mode() or not is_source_enabled("hltb"):
        return []
    clean_t, _ = _clean_title_and_year(title)
    q = (clean_t or title or "").strip()
    if not q:
        return []
    out: List[Dict] = []
    for it in _query_hltb_items(q, size=limit):
        gid = str(it.get("game_id") or "")
        name = str(it.get("game_name") or "").strip()
        if not gid or not name:
            continue
        yr = str(it.get("release_world") or "").strip()[:4]
        yr = yr if (yr and yr != "0") else ""
        h_parts = []
        hm = _hltb_seconds_to_hours(it.get("comp_main"))
        he = _hltb_seconds_to_hours(it.get("comp_plus"))
        hc = _hltb_seconds_to_hours(it.get("comp_100"))
        if hm > 0:
            h_parts.append(f"Сюжет: {hm}ч")
        if he > 0:
            h_parts.append(f"+Доп: {he}ч")
        if hc > 0:
            h_parts.append(f"100%: {hc}ч")
        sub = " · ".join([x for x in ("HLTB", yr, " / ".join(h_parts)) if x])
        out.append({
            "source": "hltb",
            "source_label": "HLTB",
            "id": gid,
            "title": name,
            "year": yr,
            "subtitle": sub,
            "payload": it,
        })
    return out[:limit]


def apply_hltb_only_candidate(meta: GameMeta, candidate: Optional[Dict]) -> Tuple[GameMeta, bool, str]:
    """
    Обновляет или закрепляет ТОЛЬКО время прохождения (HLTB), не затрагивая основной источник,
    обложку, описание, разработчика и жанры.
    """
    if not isinstance(candidate, dict) or candidate.get("source") == "__auto__" or not candidate.get("id"):
        meta.hltb_source_ref = {}
        if is_offline_mode():
            return meta, True, "Закрепление HLTB сброшено (офлайн-режим: сетевой поиск отключён)."
        if not is_source_enabled("hltb"):
            return meta, True, "Закрепление HLTB сброшено (источник HLTB отключён в настройках сети)."
        pref_yr = str(meta.release_date or "")[:4]
        hltb = _fetch_hltb_source(meta.title, preferred_year=pref_yr, strict=True)
        if hltb:
            meta.hltb_main_hours = float(hltb.get("hltb_main_hours") or 0.0)
            meta.hltb_extra_hours = float(hltb.get("hltb_extra_hours") or 0.0)
            meta.hltb_complete_hours = float(hltb.get("hltb_complete_hours") or 0.0)
            if "HLTB" not in meta.metadata_sources:
                meta.metadata_sources.append("HLTB")
            return meta, True, f"HLTB обновлён автоматически ({meta.hltb_main_hours}ч)."
        return meta, True, "Закрепление HLTB сброшено (точного совпадения в HLTB не найдено)."

    cid = str(candidate.get("id") or "")
    p = candidate.get("payload") if isinstance(candidate.get("payload"), dict) else None
    if p is None:
        if is_offline_mode():
            return meta, False, "Офлайн-режим: сетевые запросы к HLTB отключены."
        if not is_source_enabled("hltb"):
            return meta, False, "Источник «HLTB» отключён в настройках сети."
    hltb_res = _hltb_item_to_dict(p) if p else _fetch_hltb_source(
        str(candidate.get("title") or meta.title),
        preferred_year=str(candidate.get("year") or ""),
        known_hltb_id=cid,
    )
    if not hltb_res:
        return meta, False, "Не удалось загрузить выбранную запись HLTB."

    meta.hltb_main_hours = float(hltb_res.get("hltb_main_hours") or 0.0)
    meta.hltb_extra_hours = float(hltb_res.get("hltb_extra_hours") or 0.0)
    meta.hltb_complete_hours = float(hltb_res.get("hltb_complete_hours") or 0.0)
    meta.hltb_source_ref = {
        "id": cid,
        "title": str(candidate.get("title") or hltb_res.get("title") or meta.title),
        "year": str(candidate.get("year") or hltb_res.get("year") or ""),
    }
    if "HLTB" not in meta.metadata_sources:
        meta.metadata_sources.append("HLTB")
    return meta, True, f"HLTB закреплён: «{meta.hltb_source_ref['title']}» ({meta.hltb_main_hours}ч)."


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
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
            pass
    elif need_meta:
        try:
            _merge_missing(_find_wikipedia_with_wikidata(clean_t, preferred_year=eff_year))
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
            pass

    # Шаг 2: PCGamingWiki (только если всё ещё пусты разработчик / издатель / жанры)
    if not (meta.developer and meta.publisher and meta.genres):
        try:
            _merge_missing(_fetch_pcgamingwiki_source(clean_t, preferred_year=eff_year))
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
            pass

    # Шаг 3: HTML-страница HLTB (последний резерв, только когда основной источник — HLTB и не хватает полей)
    if primary_source == "hltb" and primary_hltb_id and not (meta.developer and meta.genres):
        try:
            _merge_missing(_fetch_hltb_page_details(primary_hltb_id))
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
            pass

    # Шаг 4: HLTB-время (с приоритетом: закреплённый hltb_source_ref -> точный HLTB ID -> строгий автоподбор)
    pinned_hltb = meta.hltb_source_ref if isinstance(meta.hltb_source_ref, dict) else {}
    if pinned_hltb.get("id"):
        try:
            h_res = _fetch_hltb_source(
                str(pinned_hltb.get("title") or clean_t),
                preferred_year=str(pinned_hltb.get("year") or eff_year),
                known_hltb_id=str(pinned_hltb["id"]),
            )
            if h_res:
                if h_res.get("hltb_main_hours"):
                    meta.hltb_main_hours = float(h_res["hltb_main_hours"])
                if h_res.get("hltb_extra_hours"):
                    meta.hltb_extra_hours = float(h_res["hltb_extra_hours"])
                if h_res.get("hltb_complete_hours"):
                    meta.hltb_complete_hours = float(h_res["hltb_complete_hours"])
                if any((meta.hltb_main_hours, meta.hltb_extra_hours, meta.hltb_complete_hours)) and "HLTB" not in added_sources:
                    added_sources.append("HLTB")
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
            pass
    elif primary_source != "hltb":
        try:
            h_res = _fetch_hltb_source(
                clean_t,
                preferred_year=eff_year,
                strict=True,
                known_hltb_id=hltb_id_hint,
            )
            if h_res:
                if h_res.get("hltb_main_hours"):
                    meta.hltb_main_hours = float(h_res["hltb_main_hours"])
                if h_res.get("hltb_extra_hours"):
                    meta.hltb_extra_hours = float(h_res["hltb_extra_hours"])
                if h_res.get("hltb_complete_hours"):
                    meta.hltb_complete_hours = float(h_res["hltb_complete_hours"])
                if any((meta.hltb_main_hours, meta.hltb_extra_hours, meta.hltb_complete_hours)) and "HLTB" not in added_sources:
                    added_sources.append("HLTB")
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
            pass

    # Шаг 5: Локальные данные с диска (корень игры, размер, дата обновления, версия + PE CompanyName fallback)
    enrich_local_game_info(meta, fill_dev_from_pe=True)
    return added_sources


def fetch_and_cache_metadata(meta: GameMeta, game_dir: Path, force_cover: bool = False) -> Tuple[GameMeta, bool, str]:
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
        pipeline = [
            lambda: _fetch_epic_source(meta.title),
            lambda: _fetch_steam_source(meta.title, known_steam_id),
            lambda: _fetch_gog_source(meta.title),
            lambda: _fetch_wikipedia_source(meta.title),
        ]
    elif meta.store == "gog":
        pipeline = [
            lambda: _fetch_gog_source(meta.title),
            lambda: _fetch_steam_source(meta.title, known_steam_id),
            lambda: _fetch_epic_source(meta.title),
            lambda: _fetch_wikipedia_source(meta.title),
        ]
    else:
        pipeline = [
            lambda: _fetch_steam_source(meta.title, known_steam_id),
            lambda: _fetch_epic_source(meta.title),
            lambda: _fetch_gog_source(meta.title),
            lambda: _fetch_wikipedia_source(meta.title),
        ]

    hero_urls: List[str] = []
    icon_urls: List[str] = []
    sources_used: List[str] = []

    for fn in pipeline:
        # Если уже есть описание, разработчик, жанры и хотя бы 2 HD-кандидата — не тратим лишние запросы
        if meta.description and meta.developer and meta.genres and len(hero_urls) >= 2:
            break
        try:
            res = fn()
        except Exception:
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
        min_hero_width=800,
        min_icon_width=230,
    )

    if sources_used:
        meta.metadata_sources = sources_used

    if not sources_used and hero_saved is None:
        return meta, False, f"«{meta.title}» не найдена в Steam / Epic / GOG / Wikipedia — можно загрузить арт вручную («Своя обложка»)."
    src_str = ", ".join(sources_used) if sources_used else "сеть"
    return meta, True, f"«{meta.title}»: обновлено ({src_str})."


# ---------------------------------------------------------------------------
# Менеджер библиотеки (папка games/<slug>/ на каждую игру)
# ---------------------------------------------------------------------------

def search_metadata_candidates(title: str, limit: int = 16) -> List[Dict]:
    """
    Ищет кандидатов игры по названию в Steam, GOG и Wikipedia (RU/EN),
    чтобы пользователь мог вручную выбрать нужную версию (оригинал vs ремейк/ремастер).
    """
    q_raw = (title or "").strip()
    if not q_raw or is_offline_mode():
        return []
    q = urllib.parse.quote(q_raw)
    candidates: List[Dict] = []
    seen: set = set()

    # 1. Steam storesearch
    try:
        sdata = None
        if is_source_enabled("steam"):
            sdata = _http_get_json(f"https://store.steampowered.com/api/storesearch/?term={q}&l=russian&cc=ru", timeout=6.0)
            if not sdata or not sdata.get("items"):
                sdata = _http_get_json(f"https://store.steampowered.com/api/storesearch/?term={q}&l=english&cc=us", timeout=6.0)
        for item in ((sdata or {}).get("items") or [])[:5]:
            aid = str(item.get("id") or "")
            name = str(item.get("name") or "").strip()
            if not aid or not name or ("steam", aid) in seen:
                continue
            seen.add(("steam", aid))
            candidates.append({
                "source": "steam",
                "source_label": "Steam",
                "id": aid,
                "title": name,
                "subtitle": f"Steam · AppID {aid}",
                "year": "",
            })
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
        pass

    # 2. GOG catalog
    try:
        gdata = None if not is_source_enabled("gog") else _http_get_json(
            f"https://catalog.gog.com/v1/catalog?limit=5&query=like%3A{q}&productType=in%3Agame%2Cpack&locale=ru-RU",
            timeout=6.0,
        )
        for p in ((gdata or {}).get("products") or [])[:4]:
            if not isinstance(p, dict):
                continue
            gid = str(p.get("id") or p.get("slug") or "")
            name = str(p.get("title") or "").strip()
            if not gid or not name or ("gog", gid) in seen:
                continue
            seen.add(("gog", gid))
            rel = str(p.get("releaseDate") or "")[:10]
            yr = rel[:4] if len(rel) >= 4 else ""
            devs = p.get("developers") or []
            dev_s = ", ".join(str(d) for d in devs[:2]) if isinstance(devs, list) else ""
            sub_parts = ["GOG"]
            if yr:
                sub_parts.append(yr)
            if dev_s:
                sub_parts.append(dev_s)
            candidates.append({
                "source": "gog",
                "source_label": "GOG",
                "id": gid,
                "title": name,
                "subtitle": " · ".join(sub_parts),
                "year": yr,
                "payload": {
                    "developers": p.get("developers"),
                    "publishers": p.get("publishers"),
                    "releaseDate": p.get("releaseDate"),
                    "genres": p.get("genres"),
                    "coverHorizontal": p.get("coverHorizontal"),
                    "coverVertical": p.get("coverVertical"),
                    "screenshots": p.get("screenshots"),
                },
            })
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
        pass

    # 2.5. HowLongToBeat (HLTB) — отлично различает оригиналы и ремейки по году и времени прохождения
    try:
        hltb_items = _query_hltb_items(q_raw, size=6)
        for item in hltb_items[:5]:
            hid = str(item.get("game_id") or "")
            name = str(item.get("game_name") or "").strip()
            if not hid or not name or ("hltb", hid) in seen:
                continue
            seen.add(("hltb", hid))
            yr = str(item.get("release_world") or "").strip()[:4]
            if yr == "0":
                yr = ""
            def _h(v):
                try:
                    fv = float(v or 0)
                    return round(fv / 3600.0, 1) if fv > 0 else 0.0
                except Exception:
                    return 0.0
            hm, he, hc = _h(item.get("comp_main")), _h(item.get("comp_plus")), _h(item.get("comp_100"))
            if hm <= 0 and _h(item.get("comp_all")) > 0:
                hm = _h(item.get("comp_all"))
            parts = ["HLTB"]
            if yr:
                parts.append(yr)
            if hm > 0:
                parts.append(f"Сюжет: {hm}ч")
            if he > 0:
                parts.append(f"+Доп: {he}ч")
            if hc > 0:
                parts.append(f"100%: {hc}ч")
            candidates.append({
                "source": "hltb",
                "source_label": "HLTB",
                "id": hid,
                "title": name,
                "subtitle": " · ".join(parts),
                "year": yr,
                "payload": {
                    "comp_main": item.get("comp_main"),
                    "comp_plus": item.get("comp_plus"),
                    "comp_100": item.get("comp_100"),
                    "comp_all": item.get("comp_all"),
                    "game_image": item.get("game_image"),
                    "release_world": item.get("release_world"),
                },
            })
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
        pass

    # 3. Wikipedia (EN + RU) — особенно полезно для оригиналов/классики, которых нет в Steam (напр. Silent Hill 2 2001)
    for lang in (("en", "ru") if is_source_enabled("wikipedia") else ()):
        try:
            wq = urllib.parse.quote(f"{q_raw} video game" if lang == "en" else f"{q_raw} игра")
            wdata = _http_get_json(
                f"https://{lang}.wikipedia.org/w/api.php?action=query&list=search&srsearch={wq}&srlimit=4&format=json",
                timeout=6.0,
            )
            for h in (((wdata or {}).get("query") or {}).get("search") or [])[:4]:
                pt = str(h.get("title") or "").strip()
                if not pt or ("wiki", lang, pt.lower()) in seen:
                    continue
                seen.add(("wiki", lang, pt.lower()))
                snip = re.sub(r"<[^>]+>", "", str(h.get("snippet") or "")).strip()
                m_yr = re.search(r"\b(19[89]\d|20[0-2]\d)\b", f"{pt} {snip}")
                yr = m_yr.group(1) if m_yr else ""
                sub = f"Wikipedia ({lang.upper()})" + (f" · {yr}" if yr else "") + (f" — {snip[:90]}" if snip else "")
                candidates.append({
                    "source": "wikipedia",
                    "source_label": f"Wikipedia ({lang.upper()})",
                    "id": f"{lang}:{pt}",
                    "title": pt,
                    "subtitle": sub,
                    "year": yr,
                })
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
            pass

    return candidates[:limit]


def apply_selected_candidate(meta: GameMeta, game_dir: Path, candidate: Dict, force_cover: bool = False) -> Tuple[GameMeta, bool, str]:
    """Загружает метаданные и обложку строго из выбранного пользователем кандидата."""
    if not isinstance(candidate, dict) or not candidate.get("source"):
        return fetch_and_cache_metadata(meta, game_dir, force_cover=force_cover)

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

    if src_kind == "steam" and cid:
        src_data = _fetch_steam_source(meta.title, known_steam_id=cid)
    elif src_kind == "gog":
        p = candidate.get("payload") if isinstance(candidate.get("payload"), dict) else None
        if p:
            src_data = {"source": "GOG", "hero_urls": [], "icon_urls": []}
            devs = p.get("developers")
            if isinstance(devs, list) and devs:
                src_data["developer"] = ", ".join(str(d) for d in devs[:3])
            pubs = p.get("publishers")
            if isinstance(pubs, list) and pubs:
                src_data["publisher"] = ", ".join(str(x) for x in pubs[:3])
            if p.get("releaseDate"):
                src_data["release_date"] = str(p["releaseDate"])[:10]
            genres = p.get("genres")
            if isinstance(genres, list):
                g_names = [str(g.get("name")) for g in genres if isinstance(g, dict) and g.get("name")]
                if g_names:
                    src_data["genres"] = g_names[:5]
            if p.get("coverHorizontal"):
                src_data["hero_urls"].append(str(p["coverHorizontal"]))
                src_data["icon_urls"].append(str(p["coverHorizontal"]))
            if p.get("coverVertical"):
                src_data["icon_urls"].insert(0, str(p["coverVertical"]))
        else:
            src_data = _fetch_gog_source(str(candidate.get("title") or meta.title))
    elif src_kind == "hltb":
        p = candidate.get("payload") if isinstance(candidate.get("payload"), dict) else None
        if not p:
            items = _query_hltb_items(str(candidate.get("title") or meta.title), size=8)
            for it in items:
                if str(it.get("game_id") or "") == cid:
                    p = it
                    break
            if not p and items:
                p = items[0]
        if p:
            hm = _hltb_seconds_to_hours(p.get("comp_main"))
            he = _hltb_seconds_to_hours(p.get("comp_plus"))
            hc = _hltb_seconds_to_hours(p.get("comp_100"))
            if hm <= 0:
                ha = _hltb_seconds_to_hours(p.get("comp_all"))
                if ha > 0:
                    hm = ha
            src_data = {
                "source": "HLTB",
                "hltb_main_hours": hm,
                "hltb_extra_hours": he,
                "hltb_complete_hours": hc,
                "hero_urls": [],
                "icon_urls": [],
            }
            yr = str(p.get("release_world") or candidate.get("year") or "").strip()[:4]
            if yr and yr != "0":
                src_data["release_date"] = yr
            img = str(p.get("game_image") or "").strip()
            if img and _is_safe_hltb_image_name(img):
                img_url = f"https://howlongtobeat.com/games/{img}"
                src_data["hero_urls"].append(img_url)
                src_data["icon_urls"].append(img_url)
    elif src_kind == "wikipedia" and ":" in cid:
        lang, page_title = cid.split(":", 1)
        lang = "ru" if lang == "ru" else "en"
        summary = _http_get_json(
            f"https://{lang}.wikipedia.org/api/rest_v1/page/summary/{urllib.parse.quote(page_title.replace(' ', '_'))}",
            timeout=6.0,
        )
        if isinstance(summary, dict) and summary.get("extract"):
            src_data = {
                "source": f"Wikipedia ({lang.upper()})",
                "description": str(summary["extract"]).strip()[:600],
                "wikibase_item": str(summary.get("wikibase_item") or "").strip(),
                "hero_urls": [],
                "icon_urls": [],
            }
            if candidate.get("year"):
                src_data["release_date"] = str(candidate["year"])
            orig = (summary.get("originalimage") or {}).get("source")
            thumb = (summary.get("thumbnail") or {}).get("source")
            if orig:
                src_data["hero_urls"].append(str(orig))
                src_data["icon_urls"].append(str(thumb or orig))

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
        min_hero_width=400,
        min_icon_width=120,
    )

    return meta, True, f"Данные загружены ({src_data.get('source', src_kind)})."

"""Провайдер HowLongToBeat (динамический поиск API-эндпоинта, поиск и детали, слой library)."""

from __future__ import annotations

import copy
import json
from tracker.io_utils import loads_json_bounded
import re
import threading
import time
import urllib.parse
from typing import Dict, List, Optional, Tuple

from ..models import GameMeta
from ..network import (
    INTEGRATION_HEALTH,
    _http_get_text,
    _http_post_json,
    is_offline_mode,
    is_source_enabled,
)
from .base import _clean_title_and_year, _title_match_score

__all__ = [
    "HltbMetadataProvider",
    "_ALLOWED_HLTB_HOSTS",
    "_HLTB_ENDPOINT_LOCK",
    "_HLTB_CACHED_ENDPOINT",
    "_hltb_seconds_to_hours",
    "_is_safe_hltb_chunk_url",
    "_is_safe_hltb_image_name",
    "_fetch_hltb_page_details",
    "_discover_hltb_endpoints",
    "_query_hltb_items",
    "_hltb_item_to_dict",
    "_fetch_hltb_source",
    "search_hltb_candidates",
    "apply_hltb_only_candidate",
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
        html, status, _, _ = _http_get_text(
            f"https://howlongtobeat.com/game/{hid}",
            profile="browser",
            referer="https://howlongtobeat.com/",
            timeout=6.0,
            retries=2,
        )
        if not html or status != 200:
            return None
        m = re.search(r'<script[^>]+id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, flags=re.DOTALL)
        if not m:
            return None
        nd = loads_json_bounded(m.group(1), max_bytes=16 * 1024 * 1024, max_depth=32)
        game_list = (
            (((nd.get("props") or {}).get("pageProps") or {}).get("game") or {}).get("data") or {}
        ).get("game")
        if not isinstance(game_list, list) or not game_list:
            return None
        g = game_list[0]
        if not isinstance(g, dict):
            return None

        hm = _hltb_seconds_to_hours(g.get("comp_main"))
        he = _hltb_seconds_to_hours(g.get("comp_plus"))
        hc = _hltb_seconds_to_hours(g.get("comp_100"))
        if hm <= 0:
            ha = _hltb_seconds_to_hours(g.get("comp_all"))
            if ha > 0:
                hm = ha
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
    except (json.JSONDecodeError, ValueError, TypeError, KeyError):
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
        html, status, _, _ = _http_get_text(
            "https://howlongtobeat.com/",
            profile="browser",
            accept="text/html,application/xhtml+xml,*/*;q=0.8",
            timeout=6.0,
            retries=2,
        )
        if not html or status >= 400:
            return []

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
                js_txt, js_st, _, _ = _http_get_text(
                    full_js,
                    profile="browser",
                    referer="https://howlongtobeat.com/",
                    timeout=5.0,
                    retries=2,
                )
                if not js_txt or js_st >= 400:
                    continue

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
    except (OSError, ValueError, re.error) as e:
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
        payload = copy.deepcopy(base_payload)
        # Шаг 1: получаем x-auth-token и hpKey/hpVal через /init?t=<ms>
        init_status = 0
        try:
            init_url = f"{ep}/init?t={int(time.time() * 1000)}"
            init_txt, init_status, _, _ = _http_get_text(
                init_url,
                profile="browser",
                extra_headers=base_headers,
                timeout=5.0,
                retries=1,
                suppress_health_error=True,
            )
            tok_data = (
                loads_json_bounded(init_txt, max_bytes=1 * 1024 * 1024, max_depth=16)
                if (init_txt and init_status == 200)
                else None
            )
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
        if hm <= 0:
            ha = _hltb_seconds_to_hours(it.get("comp_all"))
            if ha > 0:
                hm = ha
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



class HltbMetadataProvider:
    source_id: str = "hltb"

    def fetch(self, title: str, *, store_app_id: str = "", year: str = "") -> Optional[Dict]:
        return _fetch_hltb_source(title, preferred_year=year)

    def search_candidates(self, query: str, limit: int = 5) -> List[Dict]:
        return search_hltb_candidates(query, limit=limit)

    def resolve_candidate(self, meta: GameMeta, candidate: Dict) -> Optional[Dict]:
        cid = str(candidate.get("id") or "")
        p = candidate.get("payload") if isinstance(candidate.get("payload"), dict) else None
        if not p:
            items = _query_hltb_items(str(candidate.get("title") or meta.title), size=8)
            for it in items:
                if str(it.get("game_id") or "") == cid:
                    p = it
                    break
            if not p and items:
                p = items[0]
        if not p:
            return None
        src_data = _hltb_item_to_dict(p)
        yr = str(p.get("release_world") or candidate.get("year") or "").strip()[:4]
        if yr and yr != "0":
            src_data["release_date"] = yr
        return src_data

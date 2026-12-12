"""Провайдер достижений RetroAchievements (Web API + HTML Inertia fallback, слой library)."""

from __future__ import annotations

import html as _html
import json
import re
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Optional, Tuple

from tracker.io_utils import loads_json_bounded

from ..models import make_achievement_item, slugify
from ..network import (
    INTEGRATION_HEALTH,
    _http_get_json,
    _http_get_text,
    get_ra_api_key,
    is_offline_mode,
    is_source_enabled,
    looks_like_cloudflare_html,
)
from ..metadata import _title_match_score

__all__ = [
    "RetroAchievementsSource",
    "_LAST_RA_SEARCH_ERROR",
    "_RA_SEARCH_ERROR_LOCK",
    "_RA_API_CATALOG_LOCK",
    "_RA_API_CATALOG",
    "_RA_API_CATALOG_KEY",
    "_RA_API_CATALOG_TS",
    "_set_last_ra_search_error",
    "_get_last_ra_search_error",
    "clear_ra_api_catalog_cache",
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
]


_RA_SEARCH_ERROR_LOCK = threading.Lock()
_LAST_RA_SEARCH_ERROR = ""
_RA_API_CATALOG_LOCK = threading.Lock()
_RA_API_CATALOG: List[Dict] = []
_RA_API_CATALOG_KEY = ""
_RA_API_CATALOG_TS = 0.0


def _set_last_ra_search_error(msg: str) -> None:
    global _LAST_RA_SEARCH_ERROR
    with _RA_SEARCH_ERROR_LOCK:
        _LAST_RA_SEARCH_ERROR = msg


def _get_last_ra_search_error() -> str:
    with _RA_SEARCH_ERROR_LOCK:
        return _LAST_RA_SEARCH_ERROR


def clear_ra_api_catalog_cache() -> None:
    """Сбрасывает in-memory кэш каталога RetroAchievements Web API."""
    global _RA_API_CATALOG, _RA_API_CATALOG_KEY, _RA_API_CATALOG_TS
    with _RA_API_CATALOG_LOCK:
        _RA_API_CATALOG = []
        _RA_API_CATALOG_KEY = ""
        _RA_API_CATALOG_TS = 0.0


def _extract_inertia_data_page(html_text: str) -> Optional[Dict]:
    """Извлекает и парсит JSON из Inertia.js атрибута data-page="..."."""
    m = re.search(r'data-page="([^"]+)"', html_text, re.IGNORECASE)
    if not m:
        m = re.search(r"data-page='([^']+)'", html_text, re.IGNORECASE)
    if not m:
        return None
    try:
        return loads_json_bounded(_html.unescape(m.group(1)), max_bytes=16 * 1024 * 1024, max_depth=32)
    except (json.JSONDecodeError, ValueError) as e:
        INTEGRATION_HEALTH.record_error(
            "retroachievements",
            "parse_error",
            f"Ошибка парсинга Inertia data-page: {e}",
            context="https://retroachievements.org/",
        )
        return None


def _parse_ra_game_id(raw: str) -> str:
    s = str(raw or "").strip()
    if s.isdigit():
        return s
    m = re.search(r"retroachievements\.org/game/(\d+)", s, re.IGNORECASE)
    return m.group(1) if m else ""


def _parse_retroachievements_search_html(html_text: str) -> List[Dict]:
    """Разбирает результаты поиска игр на retroachievements.org/search?query=...&scope=games."""
    out: List[Dict] = []
    seen = set()

    # 1) Inertia data-page JSON
    page = _extract_inertia_data_page(html_text)
    if isinstance(page, dict):
        props = page.get("props") if isinstance(page.get("props"), dict) else page

        def _walk_games(node, depth: int = 0) -> None:
            if depth > 8:
                return
            if isinstance(node, list):
                for el in node:
                    _walk_games(el, depth + 1)
            elif isinstance(node, dict):
                gid = node.get("id")
                title = node.get("title")
                sys_obj = node.get("system")
                if (
                    isinstance(gid, int)
                    and gid > 0
                    and isinstance(title, str)
                    and title.strip()
                    and (isinstance(sys_obj, dict) or "achievementsPublished" in node or "badgeUrl" in node or "badgeUri" in node)
                ):
                    sid = str(gid)
                    if sid not in seen:
                        seen.add(sid)
                        sys_name = ""
                        if isinstance(sys_obj, dict):
                            sys_name = str(sys_obj.get("nameShort") or sys_obj.get("name") or "").strip()
                        icon = str(node.get("badgeUrl") or node.get("badgeUri") or "").strip()
                        if icon.startswith("/"):
                            icon = "https://media.retroachievements.org" + icon
                        ach_cnt = node.get("achievementsPublished")
                        parts = ["RetroAchievements", f"ID {sid}"]
                        if sys_name:
                            parts.append(sys_name)
                        if isinstance(ach_cnt, int) and ach_cnt > 0:
                            parts.append(f"{ach_cnt} ачивок")
                        out.append({
                            "source": "retroachievements",
                            "app_id": sid,
                            "title": f"{title.strip()} ({sys_name})" if sys_name else title.strip(),
                            "icon": icon,
                            "hint": " · ".join(parts) + " · каталог + ручные отметки",
                        })
                    return
                for v in node.values():
                    if isinstance(v, (dict, list)):
                        _walk_games(v, depth + 1)

        _walk_games(props)

    # 2) HTML fallback по ссылкам /game/<id>
    if not out:
        for m in re.finditer(r'href="(?:https?://retroachievements\.org)?/game/(\d+)"[^>]*>([^<]{2,120})<', html_text, re.IGNORECASE):
            sid = m.group(1)
            title = _html.unescape(m.group(2)).strip()
            if not title or sid in seen:
                continue
            seen.add(sid)
            out.append({
                "source": "retroachievements",
                "app_id": sid,
                "title": title,
                "icon": "",
                "hint": f"RetroAchievements (ID {sid}) · каталог + ручные отметки",
            })
            if len(out) >= 12:
                break

    return out[:12]


def _parse_retroachievements_game_html(html_text: str, game_id: str) -> List[Dict]:
    """Разбирает ачивки с публичной страницы retroachievements.org/game/<id> (Inertia JSON + HTML fallback)."""
    items: List[Dict] = []
    seen = set()

    page = _extract_inertia_data_page(html_text)
    if isinstance(page, dict):
        props = page.get("props") if isinstance(page.get("props"), dict) else page
        players_total = 0

        def _find_players(node, depth: int = 0) -> None:
            nonlocal players_total
            if depth > 6 or players_total > 0:
                return
            if isinstance(node, dict):
                for k in ("playersTotal", "numDistinctPlayers", "playersCount"):
                    v = node.get(k)
                    if isinstance(v, int) and v > 0:
                        players_total = v
                        return
                for v in node.values():
                    if isinstance(v, (dict, list)):
                        _find_players(v, depth + 1)
            elif isinstance(node, list):
                for el in node[:6]:
                    _find_players(el, depth + 1)

        _find_players(props)

        def _walk_achs(node, depth: int = 0) -> None:
            if depth > 10:
                return
            if isinstance(node, list):
                for el in node:
                    if isinstance(el, dict) and isinstance(el.get("title"), str) and (
                        "description" in el or "badgeUnlockedUrl" in el or "badgeName" in el or "points" in el
                    ):
                        aid_raw = str(el.get("id") or slugify(el.get("title", ""))).strip()
                        aid = f"ra_{aid_raw}" if not aid_raw.startswith("ra_") else aid_raw
                        if aid in seen:
                            continue
                        seen.add(aid)
                        title = str(el.get("title") or "").strip()
                        if not title:
                            continue
                        desc = str(el.get("description") or "").strip()
                        pts = el.get("points")
                        if isinstance(pts, int) and pts > 0 and desc:
                            desc = f"{desc} ({pts} очк.)"
                        elif isinstance(pts, int) and pts > 0:
                            desc = f"{pts} очк."
                        badge_name = str(el.get("badgeName") or "").strip()
                        icon = str(el.get("badgeUnlockedUrl") or "").strip()
                        icon_gray = str(el.get("badgeLockedUrl") or "").strip()
                        if not icon and badge_name:
                            icon = f"https://media.retroachievements.org/Badge/{badge_name}.png"
                        if not icon_gray and badge_name:
                            icon_gray = f"https://media.retroachievements.org/Badge/{badge_name}_lock.png"
                        pct: Optional[float] = None
                        if el.get("unlockPercentage") is not None:
                            try:
                                val_p = float(el.get("unlockPercentage"))
                                pct = round(val_p * 100.0 if val_p <= 1.0 else val_p, 1)
                            except (TypeError, ValueError):
                                pct = None
                        elif players_total > 0 and isinstance(el.get("unlocksTotal"), int):
                            pct = round(min(100.0, (el["unlocksTotal"] / players_total) * 100.0), 1)
                        items.append(make_achievement_item(
                            ach_id=aid,
                            name=title,
                            description=desc,
                            icon=icon,
                            icon_gray=icon_gray or icon,
                            percent=pct,
                        ))
                    else:
                        _walk_achs(el, depth + 1)
            elif isinstance(node, dict):
                for v in node.values():
                    if isinstance(v, (dict, list)):
                        _walk_achs(v, depth + 1)

        _walk_achs(props)

    # HTML fallback
    if not items:
        for m in re.finditer(
            r'href="(?:https?://retroachievements\.org)?/achievement/(\d+)"[^>]*>([^<]{2,160})<',
            html_text,
            re.IGNORECASE,
        ):
            aid = f"ra_{m.group(1)}"
            title = _html.unescape(m.group(2)).strip()
            if not title or aid in seen:
                continue
            seen.add(aid)
            items.append(make_achievement_item(ach_id=aid, name=title))

    return items


def _is_cloudflare_challenge(status: int, raw: Optional[bytes] = None, err: str = "") -> bool:
    if status in (403, 503):
        if raw:
            txt = raw[:1200].decode("utf-8", errors="ignore")
            low = txt.lower()
            if looks_like_cloudflare_html(txt) or "just a moment" in low or "cf-chl" in low or "cloudflare" in low:
                return True
        if status == 403 and ("forbidden" in (err or "").lower() or not raw):
            return True
    return False


def _load_ra_api_catalog(api_key: str) -> List[Dict]:
    """Загружает и кэширует каталог игр с ачивками через официальный RetroAchievements Web API."""
    global _RA_API_CATALOG, _RA_API_CATALOG_KEY, _RA_API_CATALOG_TS
    if is_offline_mode() or not is_source_enabled("retroachievements"):
        return []
    key = str(api_key or "").strip()
    if not key:
        return []
    now = time.monotonic()
    with _RA_API_CATALOG_LOCK:
        if _RA_API_CATALOG and _RA_API_CATALOG_KEY == key and (now - _RA_API_CATALOG_TS) < 3600.0:
            return list(_RA_API_CATALOG)

    consoles_url = f"https://retroachievements.org/API/API_GetConsoleIDs.php?y={urllib.parse.quote(key)}&a=1&g=1"
    consoles = _http_get_json(consoles_url, timeout=12.0)
    if not isinstance(consoles, list) or not consoles:
        return []

    # Приоритетные популярные консоли идут первыми
    priority_cids = [21, 12, 41, 3, 5, 16, 40, 2, 18, 1, 7, 11, 27, 4, 6]
    raw_cids: List[int] = []
    for c in consoles:
        if not isinstance(c, dict):
            continue
        if c.get("IsGameSystem") is False or c.get("Active") is False:
            continue
        try:
            cid = int(c.get("ID") or 0)
        except (TypeError, ValueError):
            continue
        if cid > 0 and cid not in raw_cids:
            raw_cids.append(cid)
    cids = [c for c in priority_cids if c in raw_cids] + [c for c in raw_cids if c not in priority_cids]

    def _fetch_console(cid: int) -> List[Dict]:
        u = f"https://retroachievements.org/API/API_GetGameList.php?y={urllib.parse.quote(key)}&i={cid}&f=1"
        txt, status, _, _ = _http_get_text(
            u,
            profile="browser",
            timeout=18.0,
            retries=2,
            backoff=0.6,
            suppress_health_error=True,
        )
        if not txt or status != 200:
            return []
        try:
            arr = loads_json_bounded(txt, max_bytes=32 * 1024 * 1024, max_depth=24)
        except (json.JSONDecodeError, ValueError):
            return []
        if not isinstance(arr, list):
            return []
        out_c: List[Dict] = []
        for row in arr:
            if not isinstance(row, dict):
                continue
            gid = str(row.get("ID") or "").strip()
            title = str(row.get("Title") or "").strip()
            if not gid or not title:
                continue
            num_ach = int(row.get("NumAchievements") or 0)
            if num_ach <= 0:
                continue
            icon_p = str(row.get("ImageIcon") or "").strip()
            if icon_p.startswith("/"):
                icon_p = f"https://media.retroachievements.org{icon_p}"
            out_c.append({
                "id": gid,
                "title": title,
                "console": str(row.get("ConsoleName") or "").strip(),
                "icon": icon_p,
                "num_ach": num_ach,
            })
        return out_c

    catalog: List[Dict] = []
    with ThreadPoolExecutor(max_workers=3) as pool:
        for chunk in pool.map(_fetch_console, cids):
            catalog.extend(chunk)

    if catalog:
        with _RA_API_CATALOG_LOCK:
            _RA_API_CATALOG = catalog
            _RA_API_CATALOG_KEY = key
            _RA_API_CATALOG_TS = time.monotonic()
        INTEGRATION_HEALTH.record_ok("retroachievements", f"API_GetGameList ({len(catalog)})")
    return catalog


def _search_retroachievements_via_api(query: str, api_key: str) -> List[Dict]:
    catalog = _load_ra_api_catalog(api_key)
    if not catalog:
        _set_last_ra_search_error(
            "Не удалось загрузить список игр через RetroAchievements Web API. "
            "Проверьте правильность Web API Key в настройках «Сеть» или вставьте ID игры напрямую."
        )
        return []

    q_variants = [query.strip()]
    base_q = re.sub(
        r"\s*[:\-–]\s*(enhanced|definitive|complete|goty|remastered|hd|director'?s cut).*$",
        "",
        query,
        flags=re.IGNORECASE,
    ).strip()
    if base_q and base_q.lower() != q_variants[0].lower():
        q_variants.append(base_q)

    scored: List[Tuple[float, int, Dict]] = []
    for item in catalog:
        best_sc = 0.0
        for qv in q_variants:
            sc = _title_match_score(qv, item["title"])
            if sc > best_sc:
                best_sc = sc
        if best_sc >= 0.45:
            t_low = item["title"].lower()
            if any(tag in t_low for tag in ("~homebrew~", "~prototype~", "~hack~", "~demo~", "~unlicensed~")):
                best_sc = max(0.0, best_sc - 0.18)
            scored.append((best_sc, item["num_ach"], item))

    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    out: List[Dict] = []
    for _, _, it in scored[:15]:
        console_lbl = f" ({it['console']})" if it["console"] else ""
        out.append({
            "source": "retroachievements",
            "app_id": it["id"],
            "title": f"{it['title']}{console_lbl}",
            "icon": it["icon"],
            "hint": f"RetroAchievements Web API (ID {it['id']}, {it['num_ach']} ачивок) · каталог + ручные отметки",
        })
    return out


def search_retroachievements_games(query: str) -> List[Dict]:
    """Ищет ретро-игры на RetroAchievements (через Web API при наличии ключа, иначе через веб-поиск)."""
    _set_last_ra_search_error("")
    if is_offline_mode():
        return []
    if not is_source_enabled("retroachievements"):
        _set_last_ra_search_error("Источник RetroAchievements отключён в политике сети.")
        return []
    q = str(query or "").strip()
    if not q:
        return []
    direct_id = _parse_ra_game_id(q)
    if direct_id:
        return [{
            "source": "retroachievements",
            "app_id": direct_id,
            "title": f"RetroAchievements Game #{direct_id}",
            "icon": "",
            "hint": f"Прямой выбор по RetroAchievements ID {direct_id} · каталог + ручные отметки",
        }]
    ra_key = get_ra_api_key()
    if ra_key:
        return _search_retroachievements_via_api(q, ra_key)
    url = f"https://retroachievements.org/search?query={urllib.parse.quote(q)}&scope=games"
    html_text, status, _, err = _http_get_text(
        url,
        timeout=10.0,
        accept="text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        accept_language="en-US,en;q=0.9",
        retries=1,
    )
    if not html_text or status >= 400:
        raw_hint = html_text.encode("utf-8", errors="replace") if html_text else b""
        if _is_cloudflare_challenge(status, raw_hint, err):
            _set_last_ra_search_error(
                "RetroAchievements заблокировал поиск защитой Cloudflare (HTTP 403). "
                "Укажите числовой ID игры или ссылку напрямую — с бесплатным Web API Key в настройках «Сеть» каталог загрузится без Cloudflare."
            )
        elif status >= 400 or err:
            _set_last_ra_search_error(f"RetroAchievements недоступен ({err or f'HTTP {status}'}).")
        return []
    return _parse_retroachievements_search_html(html_text)


def _fetch_retroachievements_api(game_id: str, api_key: str) -> Tuple[List[Dict], str]:
    """Загружает каталог ачивок через официальный RetroAchievements Web API (API_GetGameExtended.php)."""
    if is_offline_mode() or not is_source_enabled("retroachievements"):
        return [], "Источник RetroAchievements отключён или включён офлайн-режим."
    gid = _parse_ra_game_id(game_id)
    key = str(api_key or "").strip()
    if not gid or not key:
        return [], ""
    url = f"https://retroachievements.org/API/API_GetGameExtended.php?y={urllib.parse.quote(key)}&i={gid}"
    data = _http_get_json(url, timeout=10.0)
    if not isinstance(data, dict):
        return [], "Не удалось получить ответ от RetroAchievements Web API (проверьте API Key и ID игры)."
    ach_map = data.get("Achievements")
    if not isinstance(ach_map, dict) or not ach_map:
        return [], f"В RetroAchievements Web API не найдены ачивки для игры ID {gid}."

    players_total = int(data.get("NumDistinctPlayersCasual") or data.get("NumDistinctPlayers") or 0)
    items: List[Dict] = []
    rows = sorted(
        [v for v in ach_map.values() if isinstance(v, dict)],
        key=lambda x: (int(x.get("DisplayOrder") or 0), int(x.get("ID") or 0)),
    )
    for row in rows:
        title = str(row.get("Title") or "").strip()
        if not title:
            continue
        aid = f"ra_{row.get('ID') or slugify(title)}"
        desc = str(row.get("Description") or "").strip()
        pts = row.get("Points")
        if isinstance(pts, int) and pts > 0 and desc:
            desc = f"{desc} ({pts} очк.)"
        elif isinstance(pts, int) and pts > 0:
            desc = f"{pts} очк."
        badge = str(row.get("BadgeName") or "").strip()
        icon = f"https://media.retroachievements.org/Badge/{badge}.png" if badge else ""
        icon_gray = f"https://media.retroachievements.org/Badge/{badge}_lock.png" if badge else ""
        pct: Optional[float] = None
        if players_total > 0 and isinstance(row.get("NumAwarded"), int):
            pct = round(min(100.0, (row["NumAwarded"] / players_total) * 100.0), 1)
        items.append(make_achievement_item(
            ach_id=aid,
            name=title,
            description=desc,
            icon=icon,
            icon_gray=icon_gray or icon,
            percent=pct,
        ))
    if not items:
        return [], f"В RetroAchievements Web API не найдены ачивки для игры ID {gid}."
    return items, "Каталог загружен через RetroAchievements Web API. Отмечайте полученные вручную."


def fetch_retroachievements_web(game_id: str) -> Tuple[List[Dict], str]:
    """Загружает каталог ачивок игры с RetroAchievements (сначала через Web API Key, если задан, иначе с публичной страницы)."""
    if is_offline_mode():
        return [], "Включён офлайн-режим."
    if not is_source_enabled("retroachievements"):
        return [], "Источник RetroAchievements отключён в политике сети."
    gid = _parse_ra_game_id(game_id)
    if not gid:
        return [], "Укажите числовой ID или ссылку на игру RetroAchievements (retroachievements.org/game/...)"

    ra_key = get_ra_api_key()
    if ra_key:
        api_items, api_msg = _fetch_retroachievements_api(gid, ra_key)
        if api_items:
            return api_items, api_msg

    url = f"https://retroachievements.org/game/{gid}"
    html_dec, status, _, err = _http_get_text(
        url,
        timeout=10.0,
        accept="text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        accept_language="en-US,en;q=0.9",
        retries=1,
    )
    if not html_dec or status >= 400:
        raw_hint = html_dec.encode("utf-8", errors="replace") if html_dec else b""
        if _is_cloudflare_challenge(status, raw_hint, err):
            return [], (
                "RetroAchievements заблокировал запрос защитой Cloudflare (HTTP 403). "
                "Укажите бесплатный Web API Key в настройках «Сеть», чтобы загружать ачивки без блокировки."
            )
        return [], f"RetroAchievements недоступен (HTTP {status or err}). Попробуйте позже или введите другой ID."
    items = _parse_retroachievements_game_html(html_dec, gid)
    if not items:
        if len(html_dec) > 4000 and "no achievements" not in html_dec.lower() and "0 achievements" not in html_dec.lower():
            INTEGRATION_HEALTH.record_error(
                "retroachievements",
                "schema_changed",
                "Страница RetroAchievements ответила 200 OK, но ачивки не извлеклись — возможно изменилась структура страницы",
                context=url,
            )
        return [], f"На странице RetroAchievements (ID {gid}) не найден список ачивок."
    return items, "Каталог загружен с RetroAchievements. Отмечайте полученные вручную."



class RetroAchievementsSource:
    source_id: str = "retroachievements"

    def search(self, query: str) -> List[Dict]:
        return search_retroachievements_games(query)

    def fetch(self, source_ref: str) -> Tuple[List[Dict], str]:
        return fetch_retroachievements_web(source_ref)

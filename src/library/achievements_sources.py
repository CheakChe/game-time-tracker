"""Источники ачивок (Steam local/web, GOG Galaxy SQLite, Epic Store, RetroAchievements) и кэш иконок (слой library)."""

from __future__ import annotations

import hashlib
import html as _html
import json
import re
import sqlite3
import struct
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from tracker.io_utils import atomic_write_bytes

from .metadata import _find_steam_appid_by_title, _title_match_score
from .models import GameMeta, make_achievement_item, slugify
from .network import (
    INTEGRATION_HEALTH,
    _APP_USER_AGENT,
    _HTTP_HEADERS,
    _detect_image_ext,
    _http_get_json,
    _http_post_json,
    _infer_integration_from_url,
    _monitored_urlopen,
    _policy_source_for_url,
    get_ra_api_key,
    is_offline_mode,
    is_safe_remote_image_url,
    is_source_enabled,
    looks_like_cloudflare_html,
)
from .scanners import find_gog_galaxy_db, find_steam_roots

__all__ = [
    "_STEAM_ACH_CDN",
    "_STEAM_ACH_CDN_MIRRORS",
    "_STEAM_ACH_URL_RE",
    "_LAST_RA_SEARCH_ERROR",
    "_RA_API_CATALOG_LOCK",
    "_RA_API_CATALOG",
    "_RA_API_CATALOG_KEY",
    "_RA_API_CATALOG_TS",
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

_STEAM_ACH_CDN = "https://shared.fastly.steamstatic.com/community_assets/images/apps"
_STEAM_ACH_CDN_MIRRORS = (
    "https://shared.fastly.steamstatic.com/community_assets/images/apps",
    "https://cdn.cloudflare.steamstatic.com/steamcommunity/public/images/apps",
    "https://steamcdn-a.akamaihd.net/steamcommunity/public/images/apps",
)
_STEAM_ACH_URL_RE = re.compile(
    r"^https?://[^/]+/(?:steamcommunity/public/images/apps|community_assets/images/apps)/(\d+)/([^/?#]+)",
    re.IGNORECASE,
)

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


def resolve_steam_app_id(
    meta: GameMeta,
    ref: Optional[Dict] = None,
    allow_search: bool = False,
) -> str:
    """Определяет числовой Steam AppID из source_ref, meta.app_id, metadata_source_ref или онлайн-поиска."""
    if isinstance(ref, dict) and ref.get("app_id") and str(ref.get("app_id")).isdigit():
        return str(ref["app_id"])
    if meta.store == "steam" and str(meta.app_id or "").isdigit():
        return str(meta.app_id)
    if isinstance(meta.metadata_source_ref, dict) and meta.metadata_source_ref.get("source") == "steam":
        cid = str(meta.metadata_source_ref.get("id") or "")
        if cid.isdigit():
            return cid
    if allow_search and meta.title:
        found = _find_steam_appid_by_title(meta.title)
        if found and str(found).isdigit():
            return str(found)
    return ""


def _parse_binary_vdf(data: bytes) -> Dict:
    """
    Парсер Valve Binary VDF (UserGameStatsSchema_*.bin и UserGameStats_*_*.bin).
    Возвращает вложенный dict без сторонних библиотек.
    """
    mv = memoryview(data)
    n = len(data)
    pos = 0

    def _read_cstr() -> str:
        nonlocal pos
        end = data.find(b"\x00", pos)
        if end < 0:
            end = n
        s = data[pos:end].decode("utf-8", errors="replace")
        pos = min(n, end + 1)
        return s

    def _read_wstr() -> str:
        nonlocal pos
        start = pos
        while pos + 1 < n:
            if data[pos] == 0 and data[pos + 1] == 0:
                s = data[start:pos].decode("utf-16-le", errors="replace")
                pos += 2
                return s
            pos += 2
        s = data[start:n].decode("utf-16-le", errors="replace")
        pos = n
        return s

    def _read_map(depth: int = 0) -> Dict:
        nonlocal pos
        if depth > 24:
            return {}
        out: Dict = {}
        while pos < n:
            t = data[pos]
            pos += 1
            if t == 0x08:  # End of map
                break
            key = _read_cstr()
            if t == 0x00:
                val = _read_map(depth + 1)
            elif t == 0x01:
                val = _read_cstr()
            elif t == 0x02:
                if pos + 4 > n:
                    break
                val = struct.unpack_from("<i", mv, pos)[0]
                pos += 4
            elif t == 0x03:
                if pos + 4 > n:
                    break
                val = struct.unpack_from("<f", mv, pos)[0]
                pos += 4
            elif t in (0x04, 0x06):
                if pos + 4 > n:
                    break
                val = struct.unpack_from("<I", mv, pos)[0]
                pos += 4
            elif t == 0x05:
                val = _read_wstr()
            elif t == 0x07:
                if pos + 8 > n:
                    break
                val = struct.unpack_from("<Q", mv, pos)[0]
                pos += 8
            elif t == 0x0A:
                if pos + 8 > n:
                    break
                val = struct.unpack_from("<q", mv, pos)[0]
                pos += 8
            else:
                break
            out[key] = val
        return out

    return _read_map(0)


def _vdf_pick_localized(val, langs: Tuple[str, ...] = ("russian", "english")) -> str:
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, dict):
        lower_map = {str(k).lower(): v for k, v in val.items()}
        for lang in langs:
            if lang in lower_map and str(lower_map[lang] or "").strip():
                return str(lower_map[lang]).strip()
        for v in val.values():
            if isinstance(v, str) and v.strip():
                return v.strip()
    return ""


def _steam_icon_url(app_id: str, icon_name: str) -> str:
    icon_name = str(icon_name or "").strip()
    if not icon_name:
        return ""
    if icon_name.startswith(("http://", "https://")):
        return icon_name
    return f"{_STEAM_ACH_CDN}/{app_id}/{icon_name}"


def _fetch_steam_global_percentages(app_id: str) -> Dict[str, float]:
    """Публичный безключевой endpoint Steam с глобальным % получения ачивок."""
    if not is_source_enabled("steam"):
        return {}
    app_id = str(app_id or "").strip()
    if not app_id.isdigit():
        return {}
    url = f"https://api.steampowered.com/ISteamUserStats/GetGlobalAchievementPercentagesForApp/v2/?gameid={app_id}"
    data = _http_get_json(url, timeout=6.0)
    out: Dict[str, float] = {}
    if not isinstance(data, dict):
        return out
    arr = ((data.get("achievementpercentages") or {}).get("achievements")) or []
    for row in arr:
        if not isinstance(row, dict):
            continue
        k = str(row.get("name") or "").strip()
        try:
            pct = round(float(row.get("percent")), 1)
        except (TypeError, ValueError):
            continue
        if k:
            out[k] = pct
    return out


def load_steam_local_achievements(
    app_id: str,
    steam_root_override: Optional[Path] = None,
    fetch_percentages: bool = True,
) -> Tuple[List[Dict], bool, str]:
    """
    Читает ачивки и личный прогресс напрямую из локального кэша Steam:
      Steam/appcache/stats/UserGameStatsSchema_<app_id>.bin
      Steam/appcache/stats/UserGameStats_<account_id>_<app_id>.bin
    Не требует API-ключа и авторизации.
    Возвращает (items, has_auto_progress, note).
    """
    app_id = str(app_id or "").strip()
    if not app_id.isdigit():
        return [], False, "Нет числового Steam AppID"

    schema_file: Optional[Path] = None
    stats_file: Optional[Path] = None
    for sr in find_steam_roots(steam_root_override):
        stats_dir = sr / "appcache" / "stats"
        if not stats_dir.is_dir():
            continue
        cand_schema = stats_dir / f"UserGameStatsSchema_{app_id}.bin"
        if cand_schema.is_file():
            schema_file = cand_schema
            user_bins = sorted(
                stats_dir.glob(f"UserGameStats_*_{app_id}.bin"),
                key=lambda p: p.stat().st_mtime if p.exists() else 0,
                reverse=True,
            )
            if user_bins:
                stats_file = user_bins[0]
            break

    if not schema_file:
        return [], False, "Локальный файл схемы Steam не найден (игра ещё не запускалась в Steam на этом ПК)"

    try:
        schema_vdf = _parse_binary_vdf(schema_file.read_bytes())
    except (OSError, struct.error, ValueError) as e:
        INTEGRATION_HEALTH.record_error(
            "steam_local",
            "parse_error",
            f"Ошибка чтения схемы Steam (.bin): {e}",
            context=str(schema_file),
        )
        return [], False, f"Ошибка чтения схемы Steam: {e}"

    app_node = schema_vdf.get(app_id) if isinstance(schema_vdf.get(app_id), dict) else None
    if app_node is None and len(schema_vdf) == 1:
        only_val = next(iter(schema_vdf.values()))
        if isinstance(only_val, dict):
            app_node = only_val
    stats_section = (app_node or {}).get("stats") if isinstance(app_node, dict) else None
    if not isinstance(stats_section, dict):
        stats_section = schema_vdf.get("stats") if isinstance(schema_vdf.get("stats"), dict) else {}

    user_stats: Dict = {}
    has_auto = False
    if stats_file and stats_file.is_file():
        try:
            user_vdf = _parse_binary_vdf(stats_file.read_bytes())
            u_root = user_vdf.get("stats") if isinstance(user_vdf.get("stats"), dict) else None
            if u_root is None:
                u_app = user_vdf.get(app_id) if isinstance(user_vdf.get(app_id), dict) else None
                if u_app is None and len(user_vdf) == 1:
                    only_v = next(iter(user_vdf.values()))
                    if isinstance(only_v, dict):
                        u_app = only_v
                if isinstance(u_app, dict) and isinstance(u_app.get("stats"), dict):
                    u_root = u_app.get("stats")
                elif isinstance(u_app, dict):
                    u_root = u_app
            if isinstance(u_root, dict):
                user_stats = u_root
                has_auto = True
        except (OSError, struct.error, ValueError) as e:
            INTEGRATION_HEALTH.record_error(
                "steam_local",
                "parse_error",
                f"Ошибка чтения локального прогресса Steam (.bin): {e}",
                context=str(stats_file),
            )

    global_pcts = _fetch_steam_global_percentages(app_id) if fetch_percentages else {}

    items: List[Dict] = []
    for stat_id, stat_node in stats_section.items():
        if not isinstance(stat_node, dict):
            continue
        bits = stat_node.get("bits")
        if not isinstance(bits, dict):
            continue
        u_stat = user_stats.get(str(stat_id)) if isinstance(user_stats.get(str(stat_id)), dict) else {}
        try:
            bitmask = int(u_stat.get("data", 0) or 0)
        except (TypeError, ValueError):
            bitmask = 0
        ach_times = u_stat.get("AchievementTimes") if isinstance(u_stat.get("AchievementTimes"), dict) else {}

        for bit_key, bit_node in bits.items():
            if not isinstance(bit_node, dict):
                continue
            api_name = str(bit_node.get("name") or f"ach_{stat_id}_{bit_key}").strip()
            disp = bit_node.get("display") if isinstance(bit_node.get("display"), dict) else bit_node
            title = _vdf_pick_localized(disp.get("name")) or api_name
            desc = _vdf_pick_localized(disp.get("desc"))
            hidden_raw = disp.get("hidden", disp.get("Hidden", 0))
            hidden = str(hidden_raw).strip().lower() in ("1", "true", "yes")
            icon = _steam_icon_url(app_id, disp.get("icon", ""))
            icon_gray = _steam_icon_url(app_id, disp.get("icon_gray", "")) or icon

            unlocked_auto = False
            unlocked_at = ""
            if has_auto:
                try:
                    bit_i = int(str(bit_key))
                    if 0 <= bit_i < 64 and (bitmask & (1 << bit_i)):
                        unlocked_auto = True
                except (TypeError, ValueError):
                    pass
                ts_raw = ach_times.get(str(bit_key))
                if ts_raw is not None:
                    try:
                        ts_int = int(ts_raw)
                        if ts_int > 0:
                            unlocked_auto = True
                            unlocked_at = datetime.fromtimestamp(ts_int).isoformat(timespec="seconds")
                    except (TypeError, ValueError, OSError, OverflowError):
                        pass

            items.append(make_achievement_item(
                ach_id=api_name,
                name=title,
                description=desc,
                icon=icon,
                icon_gray=icon_gray,
                hidden=hidden,
                percent=global_pcts.get(api_name),
                unlocked=unlocked_auto,
                unlocked_at=unlocked_at,
                auto_unlocked=unlocked_auto,
            ))

    if not items:
        return [], False, "В локальной схеме Steam нет ачивок для этой игры"
    note = (
        f"Прогресс загружен автоматически из локального кэша Steam ({stats_file.name})"
        if has_auto and stats_file is not None
        else "Список загружен из локальной схемы Steam (файл прогресса не найден — можно отмечать вручную)"
    )
    return items, has_auto, note


def _parse_steam_community_achievements_html(html_text: str) -> List[Dict]:
    """Разбирает HTML-страницу steamcommunity.com/stats/<appid>/achievements/."""
    row_chunks = html_text.split('class="achieveRow')
    items: List[Dict] = []
    seen_ids = set()
    for idx, chunk in enumerate(row_chunks[1:], 1):
        block = chunk[:3500]
        img_m = re.search(r'<img[^>]+src="([^"]+)"', block, re.IGNORECASE)
        h3_m = re.search(r'<h3[^>]*>(.*?)</h3>', block, re.IGNORECASE | re.DOTALL)
        h5_m = re.search(r'<h5[^>]*>(.*?)</h5>', block, re.IGNORECASE | re.DOTALL)
        pct_m = re.search(r'class="achievePercent"[^>]*>([^<]+)<', block, re.IGNORECASE)
        if not h3_m:
            continue
        title = _html.unescape(re.sub(r"<[^>]+>", "", h3_m.group(1))).strip()
        desc = _html.unescape(re.sub(r"<[^>]+>", "", h5_m.group(1))).strip() if h5_m else ""
        icon = _html.unescape(img_m.group(1)).strip() if img_m else ""
        pct: Optional[float] = None
        if pct_m:
            num_m = re.search(r"(\d+(?:[.,]\d+)?)", pct_m.group(1))
            if num_m:
                try:
                    pct = round(float(num_m.group(1).replace(",", ".")), 1)
                except ValueError:
                    pct = None
        if not title:
            continue
        base_id = slugify(title) or f"steam_ach_{idx}"
        ach_id = base_id
        suffix = 2
        while ach_id in seen_ids:
            ach_id = f"{base_id}_{suffix}"
            suffix += 1
        seen_ids.add(ach_id)
        items.append(make_achievement_item(
            ach_id=ach_id,
            name=title,
            description=desc,
            icon=icon,
            icon_gray=icon,
            hidden=not bool(desc),
            percent=pct,
        ))
    return items


def fetch_steam_web_achievements(app_id: str) -> Tuple[List[Dict], str]:
    """
    Загружает публичный каталог ачивок с Steam Community без API-ключа:
      https://steamcommunity.com/stats/<app_id>/achievements/?l=russian
    Подходит как fallback для игр из Epic, GOG, ручных .exe и незапущенных игр Steam.
    """
    if not is_source_enabled("steam"):
        return [], "Steam отключён в настройках сети или включён офлайн-режим."
    app_id = str(app_id or "").strip()
    if not app_id.isdigit():
        return [], "Укажите корректный числовой Steam AppID"

    html_text = ""
    for lang in ("russian", "english"):
        url = f"https://steamcommunity.com/stats/{app_id}/achievements/?l={lang}"
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": _HTTP_HEADERS["User-Agent"],
                "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
            },
        )
        raw, status, _, _ = _monitored_urlopen(req, timeout=10.0)
        if raw and status == 200:
            decoded = raw.decode("utf-8", errors="replace")
            if "achieveRow" in decoded:
                html_text = decoded
                break

    if not html_text:
        return [], "На Steam Community не найден публичный список ачивок для этого AppID"

    items = _parse_steam_community_achievements_html(html_text)
    if not items:
        INTEGRATION_HEALTH.record_error(
            "steam_ach_web",
            "schema_changed",
            "Страница Steam Community загрузилась (200 OK), но список ачивок не распарсился — возможно изменилась HTML-вёрстка",
            context=f"https://steamcommunity.com/stats/{app_id}/achievements/",
        )
        return [], "Не удалось разобрать ачивки со страницы Steam Community"
    return items, "Каталог загружен из Steam Community. Отмечайте полученные вручную."


def load_gog_galaxy_achievements(
    meta: GameMeta,
    db_path_override: Optional[Path] = None,
) -> Tuple[List[Dict], bool, str]:
    r"""
    Читает ачивки и личный прогресс из локальной SQLite-базы GOG Galaxy 2.0
    (C:\ProgramData\GOG.com\Galaxy\storage\galaxy-2.0.db) в режиме read-only.
    """
    db_path: Optional[Path] = None
    for cand in find_gog_galaxy_db(db_path_override):
        if cand.is_file():
            db_path = cand
            break
    if not db_path or not db_path.is_file():
        return [], False, "Локальная база GOG Galaxy (galaxy-2.0.db) не найдена"

    release_key = f"gog_{meta.app_id}" if (meta.store == "gog" and meta.app_id) else ""
    conn = None
    try:
        uri = f"file:{db_path.as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        cur = conn.cursor()
        tables = {
            r[0].lower(): r[0]
            for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }

        if not release_key and "limiteddetails" in tables:
            tbl = tables["limiteddetails"]
            cols = {c[1].lower() for c in cur.execute(f'PRAGMA table_info("{tbl}")').fetchall()}
            if "title" in cols and "productid" in cols:
                row = cur.execute(
                    f'SELECT productId FROM "{tbl}" WHERE lower(title) = lower(?) LIMIT 1',
                    (meta.title,),
                ).fetchone()
                if row and row[0]:
                    release_key = f"gog_{row[0]}"

        if not release_key:
            return [], False, "Не удалось определить GOG Product ID для этой игры"

        items: List[Dict] = []
        if "gamepieces" in tables and "gamepiecetypes" in tables:
            gp_tbl = tables["gamepieces"]
            gpt_tbl = tables["gamepiecetypes"]
            sql = (
                f'SELECT gp.value FROM "{gp_tbl}" gp '
                f'JOIN "{gpt_tbl}" gpt ON gp.gamePieceTypeId = gpt.id '
                "WHERE gp.releaseKey = ? AND lower(gpt.type) LIKE '%achiev%'"
            )
            rows = cur.execute(sql, (release_key,)).fetchall()
            for (val,) in rows:
                try:
                    parsed = json.loads(val) if isinstance(val, str) else None
                except json.JSONDecodeError:
                    continue
                ach_list = parsed if isinstance(parsed, list) else (parsed.get("achievements") if isinstance(parsed, dict) else None)
                if not isinstance(ach_list, list):
                    continue
                for a in ach_list:
                    if not isinstance(a, dict):
                        continue
                    aid = str(a.get("achievement_key") or a.get("id") or a.get("name") or "").strip()
                    name = str(a.get("name") or aid).strip()
                    if not name:
                        continue
                    desc = str(a.get("description") or "").strip()
                    icon = str(a.get("image_url_unlocked") or a.get("icon") or "").strip()
                    icon_gray = str(a.get("image_url_locked") or icon).strip()
                    date_u = str(a.get("date_unlocked") or "").strip()
                    unlocked = bool(a.get("unlocked") or date_u)
                    pct = None
                    if a.get("rarity") is not None:
                        try:
                            pct = round(float(a.get("rarity")), 1)
                        except (TypeError, ValueError):
                            pct = None
                    items.append(make_achievement_item(
                        ach_id=aid or slugify(name),
                        name=name,
                        description=desc,
                        icon=icon,
                        icon_gray=icon_gray,
                        hidden=bool(a.get("visible") is False or a.get("hidden")),
                        percent=pct,
                        unlocked=unlocked,
                        unlocked_at=date_u[:19] if date_u else "",
                        auto_unlocked=unlocked,
                    ))

        if not items and "achievements" in tables:
            atbl = tables["achievements"]
            cols = [c[1] for c in cur.execute(f'PRAGMA table_info("{atbl}")').fetchall()]
            col_l = {c.lower(): c for c in cols}
            rk_col = col_l.get("releasekey") or col_l.get("gameid")
            if rk_col:
                q_rows = cur.execute(
                    f'SELECT * FROM "{atbl}" WHERE "{rk_col}" = ?',
                    (release_key,),
                ).fetchall()
                for row in q_rows:
                    rd = dict(zip([c.lower() for c in cols], row))
                    name = str(rd.get("name") or rd.get("title") or "").strip()
                    if not name:
                        continue
                    aid = str(rd.get("achievementkey") or rd.get("id") or slugify(name)).strip()
                    date_u = str(rd.get("dateunlocked") or rd.get("unlockdate") or "").strip()
                    unlocked = bool(rd.get("unlocked") or date_u)
                    items.append(make_achievement_item(
                        ach_id=aid,
                        name=name,
                        description=str(rd.get("description") or "").strip(),
                        icon=str(rd.get("imageurlunlocked") or rd.get("icon") or "").strip(),
                        icon_gray=str(rd.get("imageurllocked") or "").strip(),
                        hidden=bool(rd.get("hidden") or (rd.get("visible") == 0)),
                        unlocked=unlocked,
                        unlocked_at=date_u[:19] if date_u else "",
                        auto_unlocked=unlocked,
                    ))

        if not items:
            return [], False, "В базе GOG Galaxy нет ачивок для этой игры"
        return items, True, "Прогресс загружен автоматически из локальной базы GOG Galaxy"
    except (sqlite3.Error, OSError) as e:
        msg = str(e)
        cat = "db_locked" if "locked" in msg.lower() else ("schema_changed" if "no such" in msg.lower() else "local_io")
        INTEGRATION_HEALTH.record_error("gog_local", cat, f"Ошибка чтения ачивок GOG Galaxy: {msg}", context=str(db_path))
        return [], False, f"Не удалось прочитать базу GOG Galaxy: {e}"
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass


def _extract_inertia_data_page(html_text: str) -> Optional[Dict]:
    """Извлекает и парсит JSON из Inertia.js атрибута data-page="..."."""
    m = re.search(r'data-page="([^"]+)"', html_text, re.IGNORECASE)
    if not m:
        m = re.search(r"data-page='([^']+)'", html_text, re.IGNORECASE)
    if not m:
        return None
    try:
        return json.loads(_html.unescape(m.group(1)))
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
    if is_offline_mode():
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
        raw = None
        status = 0
        for attempt in range(2):
            req = urllib.request.Request(u, headers={"User-Agent": _HTTP_HEADERS["User-Agent"]})
            raw, status, _, _ = _monitored_urlopen(req, timeout=18.0, suppress_health_error=True)
            if raw and status == 200:
                break
            if status in (429, 502, 503, 504) and attempt == 0:
                time.sleep(0.6)
                continue
            break
        if not raw or status != 200:
            return []
        try:
            arr = json.loads(raw.decode("utf-8", errors="ignore"))
        except json.JSONDecodeError:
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
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": _HTTP_HEADERS["User-Agent"],
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    raw, status, _, err = _monitored_urlopen(req, timeout=10.0)
    if not raw or status >= 400:
        if _is_cloudflare_challenge(status, raw, err):
            _set_last_ra_search_error(
                "RetroAchievements заблокировал поиск защитой Cloudflare (HTTP 403). "
                "Укажите числовой ID игры или ссылку напрямую — с бесплатным Web API Key в настройках «Сеть» каталог загрузится без Cloudflare."
            )
        elif status >= 400 or err:
            _set_last_ra_search_error(f"RetroAchievements недоступен ({err or f'HTTP {status}'}).")
        return []
    return _parse_retroachievements_search_html(raw.decode("utf-8", errors="replace"))


def _fetch_retroachievements_api(game_id: str, api_key: str) -> Tuple[List[Dict], str]:
    """Загружает каталог ачивок через официальный RetroAchievements Web API (API_GetGameExtended.php)."""
    if is_offline_mode():
        return [], "Включён офлайн-режим."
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
    gid = _parse_ra_game_id(game_id)
    if not gid:
        return [], "Укажите числовой ID или ссылку на игру RetroAchievements (retroachievements.org/game/...)"

    ra_key = get_ra_api_key()
    if ra_key:
        api_items, api_msg = _fetch_retroachievements_api(gid, ra_key)
        if api_items:
            return api_items, api_msg

    url = f"https://retroachievements.org/game/{gid}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": _HTTP_HEADERS["User-Agent"],
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    raw, status, _, err = _monitored_urlopen(req, timeout=10.0)
    if not raw or status >= 400:
        if _is_cloudflare_challenge(status, raw, err):
            return [], (
                "RetroAchievements заблокировал запрос защитой Cloudflare (HTTP 403). "
                "Укажите бесплатный Web API Key в настройках «Сеть», чтобы загружать ачивки без блокировки."
            )
        return [], f"RetroAchievements недоступен (HTTP {status or err}). Попробуйте позже или введите другой ID."
    html_dec = raw.decode("utf-8", errors="replace")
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


def _parse_epic_ach_slug_or_sandbox(raw: str) -> Tuple[str, str]:
    """Извлекает (sandbox_id, slug) из ввода пользователя (ссылка store.epicgames.com/achievements/<slug>, sandboxId или пусто)."""
    s = str(raw or "").strip()
    if not s:
        return "", ""
    m = re.search(r"store\.epicgames\.com/(?:[a-z]{2}(?:-[A-Z]{2})?/)?achievements/([^/?#]+)", s, re.IGNORECASE)
    if m:
        return "", m.group(1).strip()
    if re.fullmatch(r"[0-9a-f]{32}", s, re.IGNORECASE):
        return s.lower(), ""
    return "", ""


def _parse_epic_achievements_list(ach_rows: List[Dict]) -> List[Dict]:
    """Преобразует список achievements из Epic GraphQL productAchievementsRecordBySandbox в единый формат."""
    items: List[Dict] = []
    seen = set()
    for idx, row in enumerate(ach_rows or [], 1):
        if not isinstance(row, dict):
            continue
        a = row.get("achievement") if isinstance(row.get("achievement"), dict) else row
        if not isinstance(a, dict):
            continue
        raw_name = str(a.get("name") or "").strip()
        title = str(a.get("unlockedDisplayName") or a.get("lockedDisplayName") or raw_name).strip()
        if not title:
            continue
        desc = str(a.get("unlockedDescription") or a.get("lockedDescription") or "").strip()
        xp = a.get("XP")
        if isinstance(xp, int) and xp > 0:
            desc = f"{desc} ({xp} XP)" if desc else f"{xp} XP"
        icon = str(a.get("unlockedIconLink") or "").strip()
        icon_gray = str(a.get("lockedIconLink") or icon).strip()
        hidden = bool(a.get("hidden"))
        pct: Optional[float] = None
        rarity = a.get("rarity")
        if isinstance(rarity, dict) and rarity.get("percent") is not None:
            try:
                pct = round(float(rarity.get("percent")), 1)
            except (TypeError, ValueError):
                pct = None
        aid = f"epic_{raw_name}" if raw_name else f"epic_{slugify(title) or idx}"
        if aid in seen:
            aid = f"{aid}_{idx}"
        seen.add(aid)
        items.append(make_achievement_item(
            ach_id=aid,
            name=title,
            description=desc,
            icon=icon,
            icon_gray=icon_gray,
            hidden=hidden,
            percent=pct,
        ))
    return items


def _resolve_epic_sandbox_by_slug(slug: str) -> str:
    """Пробует получить sandboxId (namespace) по slug страницы Epic Games Store через GraphQL."""
    if is_offline_mode() or not is_source_enabled("epic"):
        return ""
    slug = str(slug or "").strip().strip("/")
    if not slug:
        return ""
    query = """
    query searchStoreAch($keywords: String!, $locale: String, $country: String!) {
      Catalog {
        searchStore(keywords: $keywords, locale: $locale, country: $country, count: 8) {
          elements {
            title
            namespace
            productSlug
            urlSlug
            catalogNs { mappings(pageType: "productHome") { pageSlug } }
            offerMappings { pageSlug }
          }
        }
      }
    }
    """
    kw = slug.replace("-", " ")
    resp = _http_post_json(
        "https://store.epicgames.com/graphql",
        {"query": query, "variables": {"keywords": kw, "locale": "ru", "country": "US"}},
        headers={"Origin": "https://store.epicgames.com", "Referer": "https://store.epicgames.com/"},
        timeout=8.0,
    )
    elements = (((resp or {}).get("data") or {}).get("Catalog") or {}).get("searchStore", {}).get("elements") or []
    slug_l = slug.lower()
    fallback_ns = ""
    for el in elements:
        if not isinstance(el, dict):
            continue
        ns = str(el.get("namespace") or "").strip()
        if not ns:
            continue
        if not fallback_ns:
            fallback_ns = ns
        cands = [str(el.get("productSlug") or ""), str(el.get("urlSlug") or "")]
        for m_list in ((el.get("offerMappings") or []), ((el.get("catalogNs") or {}).get("mappings") or [])):
            if isinstance(m_list, list):
                for m_item in m_list:
                    if isinstance(m_item, dict) and m_item.get("pageSlug"):
                        cands.append(str(m_item["pageSlug"]))
        for c in cands:
            c_clean = c.split("/")[0].strip().lower()
            if c_clean == slug_l:
                return ns
    return fallback_ns


def search_epic_achievement_games(query: str) -> List[Dict]:
    """Ищет игры в Epic Games Store (по названию, sandboxId или прямой ссылке /achievements/<slug>)."""
    if is_offline_mode() or not is_source_enabled("epic"):
        return []
    q = str(query or "").strip()
    if not q:
        return []
    sb_id, slug = _parse_epic_ach_slug_or_sandbox(q)
    if sb_id or slug:
        return [{
            "source": "epic_web",
            "app_id": sb_id or slug,
            "slug": slug,
            "title": f"Epic: {slug or sb_id}",
            "icon": "",
            "hint": f"Прямой выбор Epic Games Store ({slug or sb_id}) · каталог + ручные отметки",
        }]

    gql = """
    query searchStoreAch($keywords: String!, $locale: String, $country: String!) {
      Catalog {
        searchStore(keywords: $keywords, locale: $locale, country: $country, count: 10, category: "games/edition/base|games") {
          elements {
            title
            namespace
            productSlug
            urlSlug
            offerMappings { pageSlug }
            keyImages { type url }
          }
        }
      }
    }
    """
    resp = _http_post_json(
        "https://store.epicgames.com/graphql",
        {"query": gql, "variables": {"keywords": q, "locale": "ru", "country": "US"}},
        headers={"Origin": "https://store.epicgames.com", "Referer": "https://store.epicgames.com/"},
        timeout=8.0,
    )
    elements = (((resp or {}).get("data") or {}).get("Catalog") or {}).get("searchStore", {}).get("elements") or []
    out: List[Dict] = []
    seen = set()
    for el in elements:
        if not isinstance(el, dict):
            continue
        ns = str(el.get("namespace") or "").strip()
        title = str(el.get("title") or "").strip()
        if not ns or not title or ns in seen:
            continue
        seen.add(ns)
        pslug = ""
        om = el.get("offerMappings")
        if isinstance(om, list) and om and isinstance(om[0], dict):
            pslug = str(om[0].get("pageSlug") or "").strip()
        if not pslug:
            pslug = str(el.get("productSlug") or el.get("urlSlug") or "").split("/")[0].strip()
        icon = ""
        for im in (el.get("keyImages") or []):
            if isinstance(im, dict) and im.get("url") and im.get("type") in ("DieselGameBoxWide", "OfferImageWide", "Thumbnail", "DieselGameBox"):
                icon = str(im["url"])
                break
        out.append({
            "source": "epic_web",
            "app_id": ns,
            "slug": pslug,
            "title": title,
            "icon": icon,
            "hint": f"Epic Games Store ({pslug or ns[:10]}) · каталог + ручные отметки",
        })
    return out[:10]


def _parse_epic_achievements_ssr_html(html_text: str) -> List[Dict]:
    """Резервный парсер встроенного JSON-состояния со страницы store.epicgames.com/achievements/<slug>."""
    m = re.search(r'"achievements"\s*:\s*(\[\s*\{"achievement"\s*:.*?\]\s*)', html_text, re.DOTALL)
    if m:
        raw_arr = m.group(1)
        depth = 0
        end_idx = -1
        in_str = False
        esc_next = False
        for i, ch in enumerate(raw_arr):
            if esc_next:
                esc_next = False
                continue
            if ch == "\\" and in_str:
                esc_next = True
                continue
            if ch == '"':
                in_str = not in_str
                continue
            if not in_str:
                if ch == "[":
                    depth += 1
                elif ch == "]":
                    depth -= 1
                    if depth == 0:
                        end_idx = i + 1
                        break
        if end_idx > 0:
            try:
                parsed = json.loads(raw_arr[:end_idx])
                if isinstance(parsed, list):
                    return _parse_epic_achievements_list(parsed)
            except (json.JSONDecodeError, ValueError):
                pass
    return []


def fetch_epic_web_achievements(sandbox_or_slug: str, slug_hint: str = "") -> Tuple[List[Dict], str]:
    """
    Загружает публичный каталог ачивок из Epic Games Store (без авторизации):
    1) через Epic Store GraphQL `Achievement.productAchievementsRecordBySandbox`,
    2) резервно — со страницы https://store.epicgames.com/ru/achievements/<slug>.
    """
    if is_offline_mode() or not is_source_enabled("epic"):
        return [], "Epic Games отключён в настройках сети или включён офлайн-режим."

    raw_in = str(sandbox_or_slug or "").strip()
    sb_id, parsed_slug = _parse_epic_ach_slug_or_sandbox(raw_in)
    slug = str(slug_hint or parsed_slug or ("" if sb_id else raw_in)).strip().strip("/")
    if not sb_id and slug:
        sb_id = _resolve_epic_sandbox_by_slug(slug)

    # 1. GraphQL productAchievementsRecordBySandbox
    if sb_id:
        gql = """
        query Achievement($sandboxId: String!, $locale: String!) {
          Achievement {
            productAchievementsRecordBySandbox(sandboxId: $sandboxId, locale: $locale) {
              productId
              sandboxId
              totalAchievements
              achievements {
                achievement {
                  name
                  unlockedDisplayName
                  unlockedDescription
                  lockedDisplayName
                  lockedDescription
                  unlockedIconLink
                  lockedIconLink
                  hidden
                  XP
                  rarity { percent }
                }
              }
            }
          }
        }
        """
        for loc in ("ru", "en-US"):
            resp = _http_post_json(
                "https://store.epicgames.com/graphql",
                {"query": gql, "variables": {"sandboxId": sb_id, "locale": loc}},
                headers={"Origin": "https://store.epicgames.com", "Referer": "https://store.epicgames.com/"},
                timeout=9.0,
            )
            if isinstance(resp, dict) and isinstance(resp.get("errors"), list) and resp["errors"]:
                err_txt = str((resp["errors"][0] or {}).get("message") or resp["errors"][0])[:220]
                INTEGRATION_HEALTH.record_error(
                    "epic_graphql",
                    "schema_changed",
                    f"Epic GraphQL вернул ошибку: {err_txt}",
                    context=f"sandboxId={sb_id}",
                )
            rec = (((resp or {}).get("data") or {}).get("Achievement") or {}).get("productAchievementsRecordBySandbox")
            if isinstance(rec, dict) and isinstance(rec.get("achievements"), list) and rec["achievements"]:
                items = _parse_epic_achievements_list(rec["achievements"])
                if items:
                    return items, "Каталог загружен из Epic Games Store. Отмечайте полученные вручную."

    # 2. Резервный парсинг публичной страницы /achievements/<slug>
    if slug:
        for loc in ("ru", "en-US"):
            url = f"https://store.epicgames.com/{loc}/achievements/{urllib.parse.quote(slug)}"
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": _HTTP_HEADERS["User-Agent"],
                    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8",
                },
            )
            raw, status, _, _ = _monitored_urlopen(req, timeout=10.0)
            if raw and status == 200:
                ssr_html = raw.decode("utf-8", errors="replace")
                items = _parse_epic_achievements_ssr_html(ssr_html)
                if items:
                    return items, "Каталог загружен из Epic Games Store. Отмечайте полученные вручную."
                if len(ssr_html) > 4000 and "achievement" in ssr_html.lower():
                    INTEGRATION_HEALTH.record_error(
                        "epic_ach_web",
                        "schema_changed",
                        "Страница Epic Games ответила 200 OK, но ачивки не распарсились — возможно изменилась SSR-разметка",
                        context=url,
                    )

    return [], f"В Epic Games Store не найдены достижения для «{slug or sb_id or raw_in}»."


def search_achievement_sources(meta: GameMeta, query: str = "", provider: str = "steam_web") -> Dict:
    """
    Возвращает список доступных источников ачивок для модалки «Выбрать источник»:
    - локальные источники с автопрогрессом (Steam local, GOG Galaxy local),
    - кандидаты Steam Community Web / Epic Games Store / RetroAchievements по названию или ID.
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
    if prov == "retroachievements":
        web_candidates = search_retroachievements_games(q)
        if not web_candidates:
            last_err = _get_last_ra_search_error()
            if last_err:
                web_error = last_err
    elif prov == "epic_web":
        if not is_offline_mode() and not is_source_enabled("epic"):
            web_error = "Источник Epic Games отключён в настройках сети."
        else:
            web_candidates = search_epic_achievement_games(q)
    elif not is_offline_mode():
        if not is_source_enabled("steam"):
            web_error = "Источник Steam отключён в настройках сети."
        elif q.isdigit():
            web_candidates.append({
                "source": "steam_web",
                "app_id": q,
                "title": f"Steam AppID {q}",
                "icon": "",
                "hint": "Прямой выбор по Steam AppID",
            })
        elif q:
            url = f"https://store.steampowered.com/api/storesearch/?term={urllib.parse.quote(q)}&l=russian&cc=US"
            data = _http_get_json(url, timeout=8.0)
            for it in (data or {}).get("items", [])[:12]:
                aid = str(it.get("id") or "").strip()
                if not aid:
                    continue
                web_candidates.append({
                    "source": "steam_web",
                    "app_id": aid,
                    "title": str(it.get("name") or f"AppID {aid}"),
                    "icon": str(it.get("tiny_image") or ""),
                    "hint": f"Steam Community (AppID {aid}) · каталог + ручные отметки",
                })

    return {
        "ok": True,
        "query": q,
        "local_sources": local_sources,
        "web_candidates": web_candidates,
        "web_error": web_error,
    }


def cache_achievement_icons(game_dir: Path, items: List[Dict]) -> int:
    """
    Скачивает и кэширует иконки ачивок локально в games/<slug>/assets/achievements/,
    чтобы они работали полностью офлайн. Возвращает число скачанных файлов.
    Проверяет политику сети, безопасность URL (защита от SSRF) и границы пути icon_local.
    """
    if is_offline_mode() or not items:
        return 0

    gdir_resolved = Path(game_dir).resolve()
    ach_dir = gdir_resolved / "assets" / "achievements"
    ach_dir_resolved = ach_dir.resolve()
    tasks: List[Tuple[Dict, str, Path]] = []

    for it in items:
        if not isinstance(it, dict):
            continue
        loc = str(it.get("icon_local") or "").strip()
        if loc:
            try:
                cand_loc = (gdir_resolved / loc).resolve()
                cand_loc.relative_to(ach_dir_resolved)
                if cand_loc.is_file():
                    continue
            except (ValueError, OSError):
                it["icon_local"] = ""
        url = str(it.get("icon") or it.get("icon_gray") or "").strip()
        if not is_safe_remote_image_url(url):
            continue
        policy_src = _policy_source_for_url(url)
        if policy_src and not is_source_enabled(policy_src):
            continue
        h = hashlib.md5(url.encode("utf-8", errors="ignore")).hexdigest()[:12]
        existing = None
        if ach_dir.is_dir():
            for ext in (".png", ".jpg", ".webp"):
                cand = ach_dir / f"{h}{ext}"
                if cand.is_file() and cand.stat().st_size > 64:
                    existing = cand
                    break
        if existing:
            it["icon_local"] = f"assets/achievements/{existing.name}"
            continue
        tasks.append((it, url, ach_dir / h))

    if not tasks:
        return 0
    ach_dir.mkdir(parents=True, exist_ok=True)

    preferred_mirror_lock = threading.Lock()
    preferred_mirror = [0]

    def _candidate_urls(url: str) -> List[str]:
        m = _STEAM_ACH_URL_RE.match(url)
        if not m:
            return [url]
        aid, fname = m.group(1), m.group(2)
        with preferred_mirror_lock:
            start_idx = preferred_mirror[0]
        ordered = list(_STEAM_ACH_CDN_MIRRORS[start_idx:]) + list(_STEAM_ACH_CDN_MIRRORS[:start_idx])
        return [f"{base}/{aid}/{fname}" for base in ordered]

    failed_icons: List[Tuple[str, str]] = []
    failed_lock = threading.Lock()

    def _dl(task: Tuple[Dict, str, Path]) -> int:
        it, url, stem_path = task
        last_err = ""
        try:
            cands = _candidate_urls(url)
            for c_url in cands:
                if not is_safe_remote_image_url(c_url):
                    continue
                policy_src = _policy_source_for_url(c_url)
                if policy_src and not is_source_enabled(policy_src):
                    continue
                req = urllib.request.Request(c_url, headers={"User-Agent": _APP_USER_AGENT})
                raw, status, _, err_s = _monitored_urlopen(req, timeout=8.0, suppress_health_error=True)
                if not raw or status != 200 or len(raw) < 64:
                    last_err = err_s or f"HTTP {status}"
                    continue
                ext = _detect_image_ext(raw, strict=True)
                if not ext:
                    last_err = "невалидный формат изображения"
                    continue
                dest = stem_path.with_suffix(ext)
                atomic_write_bytes(dest, raw)
                it["icon_local"] = f"assets/achievements/{dest.name}"
                if c_url != url:
                    it["icon"] = c_url
                    for idx_m, base_m in enumerate(_STEAM_ACH_CDN_MIRRORS):
                        if c_url.startswith(base_m):
                            with preferred_mirror_lock:
                                preferred_mirror[0] = idx_m
                            break
                INTEGRATION_HEALTH.record_ok(_infer_integration_from_url(c_url), c_url)
                return 1
            with failed_lock:
                failed_icons.append((url, last_err or "не удалось скачать"))
            return 0
        except OSError as e:
            with failed_lock:
                failed_icons.append((url, f"{type(e).__name__}: {e}"))
            return 0

    downloaded = 0
    with ThreadPoolExecutor(max_workers=6) as pool:
        for res in pool.map(_dl, tasks):
            downloaded += res
    if failed_icons:
        sample_url, sample_err = failed_icons[0]
        INTEGRATION_HEALTH.record_error(
            _infer_integration_from_url(sample_url),
            "http_error",
            f"Не удалось скачать {len(failed_icons)} из {len(tasks)} иконок ачивок ({sample_err})",
            context=sample_url,
        )
    return downloaded

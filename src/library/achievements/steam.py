"""Провайдер достижений Steam (локальный binary VDF + веб-страница сообщества, слой library)."""

from __future__ import annotations

import html as _html
import re
import struct
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from tracker.io_utils import read_bytes_bounded
from ..models import GameMeta, make_achievement_item, slugify
from ..network import (
    INTEGRATION_HEALTH,
    _http_get_json,
    _http_get_text,
    is_source_enabled,
)
from ..scanners import find_steam_roots
from ..metadata import _find_steam_appid_by_title
from .base import _STEAM_ACH_CDN

__all__ = [
    "SteamAchievementSource",
    "search_steam_web_achievement_candidates",
    "resolve_steam_app_id",
    "_parse_binary_vdf",
    "_vdf_pick_localized",
    "_steam_icon_url",
    "_fetch_steam_global_percentages",
    "load_steam_local_achievements",
    "_parse_steam_community_achievements_html",
    "fetch_steam_web_achievements",
]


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
        if schema_file.is_symlink():
            return [], False, "Символические ссылки не поддерживаются."
        schema_vdf = _parse_binary_vdf(read_bytes_bounded(schema_file, max_bytes=16 * 1024 * 1024))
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
            if not stats_file.is_symlink():
                user_vdf = _parse_binary_vdf(read_bytes_bounded(stats_file, max_bytes=16 * 1024 * 1024))
            else:
                user_vdf = {}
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
    INTEGRATION_HEALTH.record_ok("steam_local", str(schema_file))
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
        decoded, status, _, _ = _http_get_text(
            url,
            profile="browser",
            accept_language="ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
            timeout=10.0,
            retries=2,
        )
        if decoded and status == 200:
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




def search_steam_web_achievement_candidates(query: str, *, limit: int = 12) -> List[Dict]:
    """Ищет кандидатов игр Steam Store для выбора каталога ачивок."""
    q = str(query or "").strip()
    if not q or not is_source_enabled("steam"):
        return []
    if q.isdigit():
        return [{
            "source": "steam_web",
            "app_id": q,
            "title": f"Steam AppID {q}",
            "icon": "",
            "hint": "Прямой выбор по Steam AppID",
        }]
    url = f"https://store.steampowered.com/api/storesearch/?term={urllib.parse.quote(q)}&l=russian&cc=US"
    data = _http_get_json(url, timeout=8.0)
    out: List[Dict] = []
    for it in (data or {}).get("items", [])[:limit]:
        aid = str(it.get("id") or "").strip()
        if not aid:
            continue
        out.append({
            "source": "steam_web",
            "app_id": aid,
            "title": str(it.get("name") or f"AppID {aid}"),
            "icon": str(it.get("tiny_image") or ""),
            "hint": f"Steam Community (AppID {aid}) · каталог + ручные отметки",
        })
    return out


class SteamAchievementSource:
    source_id: str = "steam"

    def search(self, query: str, *, limit: int = 12) -> List[Dict]:
        return search_steam_web_achievement_candidates(query, limit=limit)

    def fetch(self, source_ref: str) -> Tuple[List[Dict], str]:
        return fetch_steam_web_achievements(source_ref)

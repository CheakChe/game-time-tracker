"""Провайдер достижений Epic Games Store (GraphQL + SSR HTML fallback, слой library)."""

from __future__ import annotations

import json
import re
import urllib.parse
from typing import Dict, List, Optional, Tuple

from tracker.io_utils import loads_json_bounded

from ..models import make_achievement_item, slugify
from ..network import (
    INTEGRATION_HEALTH,
    _http_post_json,
    _http_get_text,
    is_offline_mode,
    is_source_enabled,
)

__all__ = [
    "EpicAchievementSource",
    "_parse_epic_ach_slug_or_sandbox",
    "_parse_epic_achievements_list",
    "_resolve_epic_sandbox_by_slug",
    "search_epic_achievement_games",
    "_parse_epic_achievements_ssr_html",
    "fetch_epic_web_achievements",
]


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
                parsed = loads_json_bounded(raw_arr[:end_idx], max_bytes=16 * 1024 * 1024, max_depth=32)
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
            ssr_html, status, _, _ = _http_get_text(
                url,
                profile="browser",
                accept_language="ru-RU,ru;q=0.9,en-US;q=0.8",
                timeout=10.0,
                retries=2,
            )
            if ssr_html and status == 200:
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



class EpicAchievementSource:
    source_id: str = "epic"

    def search(self, query: str) -> List[Dict]:
        return search_epic_achievement_games(query)

    def fetch(self, source_ref: str, *, slug_hint: str = "") -> Tuple[List[Dict], str]:
        return fetch_epic_web_achievements(source_ref, slug_hint=slug_hint)

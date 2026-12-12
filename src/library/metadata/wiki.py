"""Провайдеры энциклопедических метаданных Wikidata / Wikipedia / PCGamingWiki (слой library)."""

from __future__ import annotations

import re
import urllib.parse
from typing import Dict, List, Optional

from ..models import GameMeta
from ..network import _http_get_json, is_source_enabled
from .base import _clean_title_and_year, _title_match_score

__all__ = [
    "WikipediaMetadataProvider",
    "search_wikipedia_metadata_candidates",
    "fetch_wikipedia_page_summary",
    "PCGamingWikiMetadataProvider",
    "_fetch_wikidata_entity",
    "_find_wikipedia_with_wikidata",
    "_fetch_pcgamingwiki_source",
    "_fetch_wikipedia_source",
]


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




def search_wikipedia_metadata_candidates(title: str, limit_per_lang: int = 4) -> List[Dict]:
    """Ищет кандидатов игры в Wikipedia (EN/RU) для ручного выбора источника метаданных."""
    q_raw = str(title or "").strip()
    if not q_raw or not is_source_enabled("wikipedia"):
        return []
    out: List[Dict] = []
    seen: set = set()
    for lang in ("en", "ru"):
        wq = urllib.parse.quote(f"{q_raw} video game" if lang == "en" else f"{q_raw} игра")
        wdata = _http_get_json(
            f"https://{lang}.wikipedia.org/w/api.php?action=query&list=search&srsearch={wq}&srlimit={limit_per_lang}&format=json",
            timeout=6.0,
        )
        for h in (((wdata or {}).get("query") or {}).get("search") or [])[:limit_per_lang]:
            pt = str(h.get("title") or "").strip()
            if not pt or (lang, pt.lower()) in seen:
                continue
            seen.add((lang, pt.lower()))
            snip = re.sub(r"<[^>]+>", "", str(h.get("snippet") or "")).strip()
            m_yr = re.search(r"\b(19[89]\d|20[0-2]\d)\b", f"{pt} {snip}")
            yr = m_yr.group(1) if m_yr else ""
            sub = f"Wikipedia ({lang.upper()})" + (f" · {yr}" if yr else "") + (f" — {snip[:90]}" if snip else "")
            out.append({
                "source": "wikipedia",
                "source_label": f"Wikipedia ({lang.upper()})",
                "id": f"{lang}:{pt}",
                "title": pt,
                "subtitle": sub,
                "year": yr,
            })
    return out


def fetch_wikipedia_page_summary(lang: str, page_title: str, year: str = "") -> Optional[Dict]:
    """Загружает краткую сводку и обложку конкретной страницы Wikipedia."""
    if not is_source_enabled("wikipedia"):
        return None
    norm_lang = "ru" if lang == "ru" else "en"
    summary = _http_get_json(
        f"https://{norm_lang}.wikipedia.org/api/rest_v1/page/summary/{urllib.parse.quote(page_title.replace(' ', '_'))}",
        timeout=6.0,
    )
    if not isinstance(summary, dict) or not summary.get("extract"):
        return None
    src_data: Dict = {
        "source": f"Wikipedia ({norm_lang.upper()})",
        "description": str(summary["extract"]).strip()[:600],
        "wikibase_item": str(summary.get("wikibase_item") or "").strip(),
        "hero_urls": [],
        "icon_urls": [],
    }
    if year:
        src_data["release_date"] = str(year)
    orig = (summary.get("originalimage") or {}).get("source")
    thumb = (summary.get("thumbnail") or {}).get("source")
    if orig:
        src_data["hero_urls"].append(str(orig))
        src_data["icon_urls"].append(str(thumb or orig))
    return src_data


class WikipediaMetadataProvider:
    source_id: str = "wikipedia"

    def fetch(self, title: str, *, store_app_id: str = "", year: str = "") -> Optional[Dict]:
        return _fetch_wikipedia_source(title)

    def search_candidates(self, query: str, limit: int = 4) -> List[Dict]:
        return search_wikipedia_metadata_candidates(query, limit_per_lang=limit)

    def resolve_candidate(self, meta: GameMeta, candidate: Dict) -> Optional[Dict]:
        cid = str(candidate.get("id") or "")
        if ":" not in cid:
            return None
        lang, page_title = cid.split(":", 1)
        return fetch_wikipedia_page_summary(lang, page_title, year=str(candidate.get("year") or ""))


class PCGamingWikiMetadataProvider:
    source_id: str = "pcgamingwiki"

    def fetch(self, title: str, *, store_app_id: str = "", year: str = "") -> Optional[Dict]:
        return _fetch_pcgamingwiki_source(title, preferred_year=year)

    def search_candidates(self, query: str, limit: int = 5) -> List[Dict]:
        return []

    def resolve_candidate(self, meta: GameMeta, candidate: Dict) -> Optional[Dict]:
        return _fetch_pcgamingwiki_source(
            str(candidate.get("title") or meta.title),
            preferred_year=str(candidate.get("year") or ""),
        )

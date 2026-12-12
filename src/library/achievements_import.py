"""Импорт ачивок из файлов и буфера: JSON, TrueAchievements HTML, HTML-таблицы, CSV/TSV и текст (слой library)."""

from __future__ import annotations

import csv
import hashlib
import html as _html
import io
import json
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from tracker.io_utils import loads_json_bounded

from .models import _clamp_ach_progress, make_achievement_item
from .network import looks_like_cloudflare_html

__all__ = [
    "ACH_IMPORT_MAX_BYTES",
    "ACH_IMPORT_MAX_DEPTH",
    "ACH_IMPORT_MAX_ITEMS",
    "ACH_IMPORT_MAX_NAME_LEN",
    "ACH_IMPORT_MAX_DESC_LEN",
    "ACH_IMPORT_MAX_NOTE_LEN",
    "_map_achievement_flags_to_type",
    "_normalize_imported_type",
    "_normalize_imported_confidence",
    "_parse_bool_flag",
    "_build_imported_ach_item",
    "_looks_like_cloudflare_html",
    "_parse_ta_or_generic_html",
    "parse_achievements_import",
]

ACH_IMPORT_MAX_BYTES: int = 10 * 1024 * 1024  # 10 MiB
ACH_IMPORT_MAX_DEPTH: int = 16
ACH_IMPORT_MAX_ITEMS: int = 5000
ACH_IMPORT_MAX_NAME_LEN: int = 200
ACH_IMPORT_MAX_DESC_LEN: int = 1000
ACH_IMPORT_MAX_NOTE_LEN: int = 300

_looks_like_cloudflare_html = looks_like_cloudflare_html


def _import_limit_error(fmt: str, detail: str) -> Dict:
    return {
        "ok": False,
        "code": "import_limit_exceeded",
        "items": [],
        "warnings": [],
        "format": fmt,
        "error": detail,
    }


def _map_achievement_flags_to_type(flags: List[str]) -> str:
    """Маппит флаги TrueAchievements / TrueSteamAchievements / TrueTrophies в наш ach_type."""
    if not flags:
        return ""
    joined = " ".join(str(f or "").strip().lower() for f in flags if f)
    if not joined:
        return ""
    constraint_keys = (
        "missable", "difficulty", "unobtainable", "discontinued", "buggy",
        "time consuming", "speedrun", "permadeath", "no damage", "without",
        "ограничен", "пропускаем", "сложност", "без урона", "на время",
    )
    if any(k in joined for k in constraint_keys):
        return "constraint"
    cumulative_keys = (
        "cumulative", "collectable", "collectible", "grind", "shop",
        "накопительн", "собирательн", "коллекц",
    )
    if any(k in joined for k in cumulative_keys):
        return "cumulative"
    event_keys = (
        "main storyline", "storyline", "story", "level", "boss", "one-time", "event",
        "сюжет", "разов", "босс",
    )
    if any(k in joined for k in event_keys):
        return "event"
    return ""


def _normalize_imported_type(val: str, flags: Optional[List[str]] = None) -> str:
    low = str(val or "").strip().lower()
    if low in ("event", "разовая", "разовое", "событие", "story", "сюжетная"):
        return "event"
    if low in ("cumulative", "накопительная", "накопительное", "counter", "счётчик", "счетчик"):
        return "cumulative"
    if low in ("constraint", "ограничение", "условие", "условие-ограничение", "missable"):
        return "constraint"
    return _map_achievement_flags_to_type(flags or [])


def _normalize_imported_confidence(val: str) -> str:
    low = str(val or "").strip().lower()
    if low in ("certain", "точно", "high", "yes", "да", "100%"):
        return "certain"
    if low in ("likely", "вероятно", "medium", "probably"):
        return "likely"
    if low in ("unsure", "не уверен", "неуверен", "low", "doubt", "?"):
        return "unsure"
    return ""


def _parse_bool_flag(val) -> bool:
    if isinstance(val, bool):
        return val
    low = str(val or "").strip().lower()
    if not low or low in ("0", "false", "no", "нет", "locked", "none", "null", "-"):
        return False
    return low in ("1", "true", "yes", "да", "unlocked", "won", "achieved", "done", "выполнено", "получено") or bool(
        re.match(r"^\d{4}-\d{2}-\d{2}", low) or re.match(r"^\d{1,2}\s+[a-zа-я]{3,}\s+\d{2,4}", low)
    )


def _build_imported_ach_item(
    name: str,
    description: str = "",
    ach_id: str = "",
    ach_type: str = "",
    confidence: str = "",
    progress_current: int = 0,
    progress_target: int = 0,
    user_note: str = "",
    unlocked: bool = False,
    unlocked_at: str = "",
    icon: str = "",
    percent: Optional[float] = None,
    flags: Optional[List[str]] = None,
) -> Dict:
    clean_name = re.sub(r"\s+", " ", _html.unescape(str(name or ""))).strip()[:ACH_IMPORT_MAX_NAME_LEN]
    clean_desc = re.sub(r"\s+", " ", _html.unescape(str(description or ""))).strip()[:ACH_IMPORT_MAX_DESC_LEN]
    clean_flags = [
        re.sub(r"\s+", " ", _html.unescape(str(f))).strip()[:60]
        for f in (flags or [])[:16]
        if str(f or "").strip()
    ]
    resolved_type = _normalize_imported_type(ach_type, clean_flags)
    resolved_conf = _normalize_imported_confidence(confidence)
    note_clean = re.sub(r"\s+", " ", str(user_note or "")).strip()
    if clean_flags and not note_clean:
        note_clean = "Флаги: " + ", ".join(clean_flags[:6])
    iid = str(ach_id or "").strip()[:120]
    if not iid:
        iid = "imp_" + hashlib.md5(clean_name.lower().encode("utf-8", errors="ignore")).hexdigest()[:10]
    return make_achievement_item(
        ach_id=iid,
        name=clean_name,
        description=clean_desc,
        icon=icon,
        percent=percent,
        unlocked=bool(unlocked),
        unlocked_at=unlocked_at,
        auto_unlocked=False,
        manual_unlocked=bool(unlocked),
        custom=False,
        imported=True,
        ach_type=resolved_type,
        confidence=resolved_conf,
        progress_current=_clamp_ach_progress(progress_current),
        progress_target=_clamp_ach_progress(progress_target),
        user_note=note_clean[:ACH_IMPORT_MAX_NOTE_LEN],
    )


def _parse_ta_or_generic_html(
    raw_text: str,
    *,
    max_items: int = ACH_IMPORT_MAX_ITEMS,
) -> Tuple[List[Dict], List[str], str]:
    """Парсит сохранённую HTML-страницу или фрагмент с TrueAchievements / TrueSteamAchievements / HTML-таблицы."""
    warnings: List[str] = []
    if _looks_like_cloudflare_html(raw_text):
        return (
            [],
            ["Страница содержит экран защиты Cloudflare («Just a moment...»), а не список ачивок. Сохраните страницу после полной загрузки в браузере."],
            "HTML (Cloudflare)",
        )

    items: List[Dict] = []
    seen_names: set = set()
    is_ta = bool(re.search(r"trueachievements|truesteamachievements|truetrophies|ach-panels|href=[\"']/a\d+", raw_text, re.I))

    def _strip_tags(s: str) -> str:
        return re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()

    # 1. Панели TrueAchievements / TrueSteamAchievements (<li ...> с <a class="title" href="/a...">)
    for m_li in re.finditer(r"<li\b([^>]*)>(.*?)</li>", raw_text, flags=re.I | re.S):
        li_attrs, blk = m_li.group(1), m_li.group(2)
        m_title = re.search(
            r"""<a\b[^>]*class=["'][^"']*\btitle\b[^"']*["'][^>]*>(.*?)</a>""",
            blk,
            flags=re.I | re.S,
        )
        if not m_title:
            m_title = re.search(
                r"""<a\b[^>]*href=["'](?:https?://[^"']+)?/a\d+/[^"']*["'][^>]*>(.*?)</a>""",
                blk,
                flags=re.I | re.S,
            )
        if not m_title:
            continue
        name = _strip_tags(m_title.group(1))
        if not name or len(name) < 2 or name.lower() in seen_names:
            continue
        if len(items) >= max_items:
            raise ValueError(f"Превышен лимит импорта ачивок из HTML (максимум {max_items} записей).")
        m_desc = re.search(r"<p\b[^>]*>(.*?)</p>", blk, flags=re.I | re.S)
        desc = _strip_tags(m_desc.group(1)) if m_desc else ""
        flags: List[str] = []
        for fm in re.finditer(r"""(?:data-af|title|alt)=["']([^"']+)["']""", blk, flags=re.I):
            fv = _html.unescape(fm.group(1)).strip()
            if fv and fv.lower() != name.lower() and len(fv) <= 60:
                if any(k in fv.lower() for k in (
                    "missable", "cumulative", "storyline", "story", "difficulty", "collectable", "collectible",
                    "time consuming", "unobtainable", "buggy", "online", "co-op", "coop", "multiplayer",
                    "speedrun", "permadeath", "grind", "shop", "level", "single player",
                )):
                    if fv not in flags:
                        flags.append(fv)
        m_img = re.search(r"""<img\b[^>]*src=["'](https?://[^"']+)["']""", blk, flags=re.I)
        icon_url = m_img.group(1).strip() if m_img else ""
        m_aid = re.search(r"/a(\d+)/", blk, flags=re.I)
        ach_id = f"ta_{m_aid.group(1)}" if m_aid else ""
        unlocked = bool(re.search(r"""\bclass=["'][^"']*\b(?:won|unlocked|achieved)\b""", li_attrs + " " + blk, flags=re.I))
        seen_names.add(name.lower())
        items.append(_build_imported_ach_item(
            name=name, description=desc, ach_id=ach_id, unlocked=unlocked, icon=icon_url, flags=flags,
        ))

    if items:
        fmt = "TrueAchievements HTML" if is_ta else "HTML"
        return items, warnings, fmt

    # 2. Резервный вариант: HTML-таблица (<tr> с <td>)
    skipped_rows = 0
    for m_tr in re.finditer(r"<tr\b[^>]*>(.*?)</tr>", raw_text, flags=re.I | re.S):
        r_html = m_tr.group(1)
        if re.search(r"<th\b", r_html, flags=re.I):
            continue
        cells = [_strip_tags(c) for c in re.findall(r"<td\b[^>]*>(.*?)</td>", r_html, flags=re.I | re.S)]
        cells = [c for c in cells if c]
        if len(cells) < 1:
            continue
        name = cells[0]
        if not name or name.lower() in ("achievement", "name", "название", "ачивка") or name.lower() in seen_names:
            skipped_rows += 1
            continue
        if len(items) >= max_items:
            raise ValueError(f"Превышен лимит импорта ачивок из HTML (максимум {max_items} записей).")
        desc = cells[1] if len(cells) >= 2 else ""
        extra_flags = [cells[2]] if len(cells) >= 3 else []
        seen_names.add(name.lower())
        items.append(_build_imported_ach_item(name=name, description=desc, flags=extra_flags))
    if items:
        if skipped_rows:
            warnings.append(f"Пропущено служебных или дублирующихся строк таблицы: {skipped_rows}")
        return items, warnings, ("TrueAchievements HTML" if is_ta else "HTML-таблица")

    return [], [
        'В HTML не найдено карточек ачивок (ожидались панели TrueAchievements <li ...><a class="title"> или строки таблицы <tr><td>).'
    ], "HTML"


def _parse_json_achievements(text: str, *, max_items: int = ACH_IMPORT_MAX_ITEMS) -> Dict:
    try:
        obj = loads_json_bounded(text, max_bytes=ACH_IMPORT_MAX_BYTES, max_depth=ACH_IMPORT_MAX_DEPTH)
    except json.JSONDecodeError as e:
        return {
            "ok": False, "code": "invalid_json", "items": [], "warnings": [], "format": "JSON",
            "error": f"Ошибка синтаксиса JSON (строка {e.lineno}, столбец {e.colno}): {e.msg}",
        }
    except ValueError as e:
        return _import_limit_error("JSON", str(e))

    raw_list = None
    if isinstance(obj, list):
        raw_list = obj
    elif isinstance(obj, dict):
        for k in ("items", "achievements", "Achievements", "data", "list"):
            if isinstance(obj.get(k), list):
                raw_list = obj[k]
                break
    if not isinstance(raw_list, list):
        return {
            "ok": False, "items": [], "warnings": [], "format": "JSON",
            "error": 'В JSON не найден список ачивок (ожидался массив [...] или объект с полем "items" / "achievements").',
        }
    if len(raw_list) > max_items:
        return _import_limit_error(
            "JSON",
            f"Слишком много записей в JSON ({len(raw_list)}). Лимит импорта — {max_items} ачивок.",
        )

    warnings: List[str] = []
    items: List[Dict] = []
    skipped = 0
    seen: set = set()
    for entry in raw_list:
        if not isinstance(entry, dict):
            skipped += 1
            continue
        nm = (
            entry.get("name") or entry.get("title") or entry.get("Title")
            or entry.get("Achievement") or entry.get("achievement") or entry.get("название") or ""
        )
        nm = str(nm).strip()
        if not nm or nm.lower() in seen:
            skipped += 1
            continue
        seen.add(nm.lower())
        desc = entry.get("description") or entry.get("Description") or entry.get("desc") or entry.get("описание") or ""
        fl = entry.get("flags") or entry.get("tags") or entry.get("Flags") or []
        if isinstance(fl, str):
            fl = [x.strip() for x in re.split(r"[,;|]", fl) if x.strip()]
        elif not isinstance(fl, list):
            fl = []
        pct_raw = entry.get("percent") if entry.get("percent") is not None else entry.get("ratio")
        pct_val = None
        if pct_raw is not None and str(pct_raw).strip() != "":
            try:
                pct_val = float(str(pct_raw).replace("%", "").replace(",", ".").strip())
            except ValueError:
                pct_val = None
        items.append(_build_imported_ach_item(
            name=nm,
            description=str(desc),
            ach_id=str(entry.get("id") or entry.get("ID") or ""),
            ach_type=str(entry.get("ach_type") or entry.get("type") or entry.get("тип") or ""),
            confidence=str(entry.get("confidence") or entry.get("уверенность") or ""),
            progress_current=entry.get("progress_current") or entry.get("current") or 0,
            progress_target=entry.get("progress_target") or entry.get("target") or 0,
            user_note=str(entry.get("user_note") or entry.get("note") or entry.get("заметка") or ""),
            unlocked=_parse_bool_flag(entry.get("unlocked") if "unlocked" in entry else (entry.get("won") or entry.get("achieved") or entry.get("date_won") or False)),
            unlocked_at=str(entry.get("unlocked_at") or entry.get("date_won") or ""),
            icon=str(entry.get("icon") or entry.get("BadgeName") or ""),
            percent=pct_val,
            flags=fl,
        ))
    if skipped:
        warnings.append(f"Пропущено записей без названия или дублей: {skipped}")
    if not items:
        return {
            "ok": False, "items": [], "warnings": warnings, "format": "JSON",
            "error": "JSON прочитан, но не найдено ни одной ачивки с полем name / title / Achievement.",
        }
    return {"ok": True, "items": items, "warnings": warnings, "format": "JSON", "error": ""}


def _parse_csv_achievements(text: str, first_line: str, *, max_items: int = ACH_IMPORT_MAX_ITEMS) -> Dict:
    delim = "\t" if "\t" in first_line else (";" if first_line.count(";") > first_line.count(",") else ",")
    fmt = "TSV" if delim == "\t" else "CSV"
    reader: List[List[str]] = []
    try:
        for row in csv.reader(io.StringIO(text), delimiter=delim):
            if not any(str(c).strip() for c in row):
                continue
            reader.append(row)
            if len(reader) > max_items + 1:
                return _import_limit_error(
                    fmt,
                    f"Слишком много строк в {fmt} (превышен лимит {max_items} ачивок).",
                )
    except csv.Error as e:
        return {"ok": False, "items": [], "warnings": [], "format": fmt, "error": f"Ошибка чтения CSV: {e}"}

    if not reader:
        return {"ok": False, "items": [], "warnings": [], "format": fmt, "error": "CSV-файл не содержит строк."}

    hdr_raw = [str(c).strip().lower() for c in reader[0]]
    col_aliases = {
        "name": ("name", "title", "achievement", "achievement name", "название", "ачивка", "достижение"),
        "description": ("description", "desc", "details", "описание", "условие"),
        "ach_type": ("type", "ach_type", "category", "тип"),
        "flags": ("flags", "flag", "tags", "флаги", "теги"),
        "confidence": ("confidence", "уверенность"),
        "progress_current": ("current", "progress_current", "progress", "прогресс", "текущее"),
        "progress_target": ("target", "progress_target", "goal", "max", "цель"),
        "unlocked": ("unlocked", "won", "achieved", "completed", "date won", "выполнено", "получено"),
        "user_note": ("note", "notes", "user_note", "заметка", "комментарий"),
    }
    col_idx: Dict[str, int] = {}
    for field, aliases in col_aliases.items():
        for idx, h in enumerate(hdr_raw):
            if h in aliases and field not in col_idx:
                col_idx[field] = idx
                break
    has_header = "name" in col_idx
    data_rows = reader[1:] if has_header else reader
    if len(data_rows) > max_items:
        return _import_limit_error(
            fmt,
            f"Слишком много строк в {fmt} ({len(data_rows)}). Лимит импорта — {max_items} ачивок.",
        )
    if not has_header:
        col_idx = {"name": 0}
        if max(len(r) for r in reader) >= 2:
            col_idx["description"] = 1
        if max(len(r) for r in reader) >= 3:
            col_idx["flags"] = 2

    warnings: List[str] = []
    items: List[Dict] = []
    seen: set = set()
    skipped = 0
    for row in data_rows:
        def _cell(key: str) -> str:
            i = col_idx.get(key)
            return str(row[i]).strip() if (i is not None and i < len(row)) else ""

        nm = _cell("name")
        if not nm or nm.lower() in seen:
            skipped += 1
            continue
        seen.add(nm.lower())
        flags_str = _cell("flags")
        flags_list = [x.strip() for x in re.split(r"[,;|/]", flags_str) if x.strip()] if flags_str else []
        items.append(_build_imported_ach_item(
            name=nm,
            description=_cell("description"),
            ach_type=_cell("ach_type"),
            confidence=_cell("confidence"),
            progress_current=_cell("progress_current") or 0,
            progress_target=_cell("progress_target") or 0,
            user_note=_cell("user_note"),
            unlocked=_parse_bool_flag(_cell("unlocked")),
            flags=flags_list,
        ))
    if skipped:
        warnings.append(f"Пропущено пустых или дублирующихся строк: {skipped}")
    if not has_header and items:
        warnings.append("Заголовки столбцов не распознаны — использован порядок: Название, Описание, Флаги.")
    if not items:
        return {
            "ok": False, "items": [], "warnings": warnings, "format": fmt,
            "error": "В CSV/TSV не удалось найти ни одной ачивки. Проверьте, что есть столбец Name / Achievement / Название.",
        }
    return {"ok": True, "items": items, "warnings": warnings, "format": fmt, "error": ""}


def _parse_text_achievements(lines_nonempty: List[str], *, max_items: int = ACH_IMPORT_MAX_ITEMS) -> Dict:
    if len(lines_nonempty) > max_items:
        return _import_limit_error(
            "Текст",
            f"Слишком много строк в текстовом списке ({len(lines_nonempty)}). Лимит импорта — {max_items} ачивок.",
        )
    items: List[Dict] = []
    seen: set = set()
    for ln in lines_nonempty:
        parts = re.split(r"\s+[—–-]\s+", ln, maxsplit=1)
        nm = parts[0].strip(" •*-—–\t")
        desc = parts[1].strip() if len(parts) > 1 else ""
        if not nm or len(nm) < 2 or nm.lower() in seen:
            continue
        seen.add(nm.lower())
        items.append(_build_imported_ach_item(name=nm, description=desc))
    if not items:
        return {
            "ok": False, "items": [], "warnings": [], "format": "Текст",
            "error": "Формат не распознан. Поддерживаются JSON, CSV/TSV, сохранённый HTML со страницы TrueAchievements или строки «Название — Описание».",
        }
    return {
        "ok": True,
        "items": items,
        "warnings": ["Импортировано как простой текстовый список («Название — Описание»)."],
        "format": "Текст",
        "error": "",
    }


def parse_achievements_import(raw_text: str, filename: str = "") -> Dict:
    """
    Универсальный парсер импорта ачивок из буфера или файла (JSON / CSV / TSV / HTML / текст).
    Никогда не глотает ошибки молча: всегда возвращает ok, items, warnings, format, error.
    """
    if raw_text is None:
        return {"ok": False, "items": [], "warnings": [], "format": "", "error": "Передан пустой текст для импорта."}
    if not isinstance(raw_text, str):
        return {"ok": False, "items": [], "warnings": [], "format": "", "error": "Ожидался текст для импорта."}
    if len(raw_text) > ACH_IMPORT_MAX_BYTES:
        return _import_limit_error(
            "",
            f"Файл слишком большой. Лимит импорта — {ACH_IMPORT_MAX_BYTES // (1024 * 1024)} МБ.",
        )
    raw_bytes = raw_text.encode("utf-8", errors="ignore")
    if len(raw_bytes) > ACH_IMPORT_MAX_BYTES:
        return _import_limit_error(
            "",
            f"Файл слишком большой ({len(raw_bytes) // (1024 * 1024)} МБ). Лимит импорта — {ACH_IMPORT_MAX_BYTES // (1024 * 1024)} МБ.",
        )
    text = raw_text.lstrip("\ufeff").strip()
    if not text:
        return {"ok": False, "items": [], "warnings": [], "format": "", "error": "Пустой текст или файл — нечего импортировать."}

    ext = Path(filename).suffix.lower() if filename else ""

    # 1. JSON
    if ext == ".json" or text[0] in ("{", "["):
        return _parse_json_achievements(text, max_items=ACH_IMPORT_MAX_ITEMS)

    # 2. HTML (TrueAchievements / TrueSteamAchievements / таблица)
    if ext in (".html", ".htm") or re.search(r"<(?:!doctype|html|body|ul|li|table|tr|div)\b", text[:4000], re.I):
        try:
            items, html_warns, fmt = _parse_ta_or_generic_html(text, max_items=ACH_IMPORT_MAX_ITEMS)
        except ValueError as e:
            return _import_limit_error("HTML", str(e))
        if not items:
            err = html_warns[0] if html_warns else "Не удалось извлечь ачивки из HTML."
            return {"ok": False, "items": [], "warnings": html_warns, "format": fmt, "error": err}
        return {"ok": True, "items": items, "warnings": html_warns, "format": fmt, "error": ""}

    # 3. CSV / TSV
    lines_nonempty = [ln for ln in text.splitlines() if ln.strip()]
    first_line = lines_nonempty[0] if lines_nonempty else ""
    looks_delimited = ext in (".csv", ".tsv") or any(d in first_line for d in (",", ";", "\t"))
    if looks_delimited:
        return _parse_csv_achievements(text, first_line, max_items=ACH_IMPORT_MAX_ITEMS)

    # 4. Простой текстовый список
    return _parse_text_achievements(lines_nonempty, max_items=ACH_IMPORT_MAX_ITEMS)

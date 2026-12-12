"""Отчёты по периодам, сравнение вложенных аннотаций и экспорт (CSV / Markdown) — слой tracker."""

from __future__ import annotations

import csv
import io
from collections import defaultdict
from datetime import datetime
from typing import Dict, List, Optional

from .timeline_crud import parse_iso_safe

__all__ = [
    "PLAY_STATUS_LABELS_RU",
    "sanitize_csv_cell",
    "format_duration_hms",
    "build_period_summary",
    "build_nested_annotations_comparison",
    "export_sessions_csv",
    "export_game_markdown_card",
]

PLAY_STATUS_LABELS_RU: Dict[str, str] = {
    "": "Без статуса",
    "backlog": "Бэклог",
    "playing": "Играю",
    "completed": "Пройдено",
    "perfect": "100%",
    "paused": "На паузе",
    "dropped": "Брошено",
}

_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def sanitize_csv_cell(value: object) -> str:
    """Нейтрализует CSV-инъекции формул в строковых ячейках."""
    text = str(value if value is not None else "")
    if text and text[0] in _CSV_FORMULA_PREFIXES:
        return "'" + text
    return text


def format_duration_hms(seconds: float) -> str:
    """Форматирует длительность в человекочитаемый вид (например '12ч 34м' или '45м')."""
    total = max(0, int(round(float(seconds or 0.0))))
    hours = total // 3600
    minutes = (total % 3600) // 60
    if hours > 0:
        return f"{hours}ч {minutes:02d}м"
    if minutes > 0:
        return f"{minutes}м"
    return f"{total}с"


def build_period_summary(
    games_analytics: List[Dict],
    *,
    period: str = "month",
    year: int = 0,
    month: int = 0,
) -> Dict:
    """
    Строит сводку «Итоги месяца / года» по всем играм библиотеки.
    Элемент games_analytics: {"slug", "name", "play_status", "tags", "sessions": [...]}.
    """
    norm_period = "year" if str(period or "").strip().lower() == "year" else "month"
    now = datetime.now()
    target_year = int(year) if int(year or 0) >= 2000 else now.year
    target_month = int(month) if 1 <= int(month or 0) <= 12 else now.month

    years_set: set[int] = set()
    months_set: set[str] = set()
    per_game: Dict[str, Dict] = {}
    daily_map: Dict[str, Dict] = defaultdict(lambda: {"play_sec": 0.0, "wall_sec": 0.0, "sessions": 0, "deaths": 0})

    total_play = 0.0
    total_wall = 0.0
    total_sessions = 0
    total_deaths = 0

    for g in games_analytics:
        slug = str(g.get("slug") or "")
        name = str(g.get("name") or slug)
        play_status = str(g.get("play_status") or "")
        tags = list(g.get("tags") or [])
        sessions = g.get("sessions") or []

        for s in sessions:
            dt = parse_iso_safe(str(s.get("start") or ""))
            if dt is None:
                continue
            years_set.add(dt.year)
            months_set.add(f"{dt.year:04d}-{dt.month:02d}")
            if dt.year != target_year:
                continue
            if norm_period == "month" and dt.month != target_month:
                continue

            play_s = float(s.get("play_sec") or 0.0)
            wall_s = float(s.get("wall_sec") or 0.0)
            deaths = int(s.get("deaths") or 0)

            total_play += play_s
            total_wall += wall_s
            total_sessions += 1
            total_deaths += deaths

            day_key = dt.strftime("%Y-%m-%d")
            daily_map[day_key]["play_sec"] += play_s
            daily_map[day_key]["wall_sec"] += wall_s
            daily_map[day_key]["sessions"] += 1
            daily_map[day_key]["deaths"] += deaths

            entry = per_game.get(slug)
            if entry is None:
                entry = {
                    "slug": slug,
                    "name": name,
                    "play_status": play_status,
                    "tags": tags,
                    "play_sec": 0.0,
                    "wall_sec": 0.0,
                    "sessions": 0,
                    "deaths": 0,
                }
                per_game[slug] = entry
            entry["play_sec"] += play_s
            entry["wall_sec"] += wall_s
            entry["sessions"] += 1
            entry["deaths"] += deaths

    top_games = sorted(per_game.values(), key=lambda x: (-x["play_sec"], x["name"].lower()))
    for item in top_games:
        item["play_sec"] = round(item["play_sec"], 1)
        item["wall_sec"] = round(item["wall_sec"], 1)
        item["share_pct"] = round((item["play_sec"] / total_play) * 100.0, 1) if total_play > 0 else 0.0

    daily_list = [
        {
            "date": day_k,
            "play_sec": round(v["play_sec"], 1),
            "wall_sec": round(v["wall_sec"], 1),
            "sessions": int(v["sessions"]),
            "deaths": int(v["deaths"]),
        }
        for day_k, v in sorted(daily_map.items())
    ]

    best_day = max(daily_list, key=lambda d: d["play_sec"]) if daily_list else None
    years_set.add(target_year)
    months_set.add(f"{target_year:04d}-{target_month:02d}")

    label = f"{target_year:04d}-{target_month:02d}" if norm_period == "month" else f"{target_year:04d}"
    return {
        "period": norm_period,
        "year": target_year,
        "month": target_month if norm_period == "month" else 0,
        "label": label,
        "total_play_sec": round(total_play, 1),
        "total_wall_sec": round(total_wall, 1),
        "total_sessions": total_sessions,
        "total_deaths": total_deaths,
        "games_played_count": len(top_games),
        "active_days_count": len(daily_list),
        "avg_session_sec": round(total_play / total_sessions, 1) if total_sessions > 0 else 0.0,
        "focus_pct": round((total_play / total_wall) * 100.0, 1) if total_wall > 0 else 0.0,
        "best_day": best_day,
        "top_games": top_games,
        "daily": daily_list,
        "available_years": sorted(years_set, reverse=True),
        "available_months": sorted(months_set, reverse=True),
    }


def build_nested_annotations_comparison(analytics_data: Dict) -> Dict:
    """
    Строит сравнение попыток, смертей и времени по вложенным аннотациям (главы -> боссы / этапы).
    """
    raw_anns = list((analytics_data or {}).get("annotations") or [])
    by_id: Dict[str, Dict] = {}
    for ann in raw_anns:
        aid = str(ann.get("id") or "")
        if aid:
            by_id[aid] = ann

    children_map: Dict[str, List[Dict]] = defaultdict(list)
    roots: List[Dict] = []
    for ann in raw_anns:
        aid = str(ann.get("id") or "")
        pid = str(ann.get("parent_id") or "")
        if pid and pid in by_id and pid != aid:
            children_map[pid].append(ann)
        else:
            roots.append(ann)

    def _row(ann: Dict, depth: int, parent_title: str) -> Dict:
        play_s = float(ann.get("play_sec") or 0.0)
        wall_s = float(ann.get("wall_sec") or 0.0)
        deaths = int(ann.get("deaths") or 0)
        sess_cnt = int(ann.get("session_count") or 0)
        attempts = max(1, deaths + 1) if (deaths > 0 or play_s > 0) else 0
        deaths_per_hour = round((deaths / (play_s / 3600.0)), 2) if play_s >= 60.0 else float(deaths)
        aid = str(ann.get("id") or "")
        return {
            "id": aid,
            "parent_id": str(ann.get("parent_id") or ""),
            "parent_title": parent_title,
            "title": str(ann.get("title") or "Без названия"),
            "type": str(ann.get("type") or "custom"),
            "play_sec": round(play_s, 1),
            "wall_sec": round(wall_s, 1),
            "deaths": deaths,
            "attempts": attempts,
            "deaths_per_hour": deaths_per_hour,
            "session_count": sess_cnt,
            "depth": depth,
            "children_count": len(children_map.get(aid, [])),
        }

    items: List[Dict] = []
    groups: List[Dict] = []
    visited: set[str] = set()
    max_depth = 8

    def _walk(node: Dict, depth: int, parent_title: str) -> None:
        aid = str(node.get("id") or "")
        if aid and aid in visited:
            return
        if aid:
            visited.add(aid)
        r = _row(node, depth, parent_title)
        items.append(r)
        if depth >= max_depth:
            return
        kids = [k for k in children_map.get(aid, []) if str(k.get("id") or "") not in visited]
        if kids:
            kid_rows = [_row(k, depth + 1, r["title"]) for k in kids]
            kid_rows_sorted = sorted(kid_rows, key=lambda x: (-x["deaths"], -x["play_sec"], x["title"].lower()))
            groups.append({
                "parent": r,
                "children": kid_rows_sorted,
                "children_total_deaths": sum(x["deaths"] for x in kid_rows),
                "children_total_attempts": sum(x["attempts"] for x in kid_rows),
                "children_total_play_sec": round(sum(x["play_sec"] for x in kid_rows), 1),
                "hardest_child": kid_rows_sorted[0] if kid_rows_sorted else None,
            })
            for k in kids:
                _walk(k, depth + 1, r["title"])

    for root in roots:
        _walk(root, 0, "")
    for ann in raw_anns:
        aid = str(ann.get("id") or "")
        if aid and aid not in visited:
            _walk(ann, 0, "")

    nested_items = [x for x in items if x["depth"] > 0]
    ranked_by_deaths = sorted(
        nested_items if nested_items else items,
        key=lambda x: (-x["deaths"], -x["play_sec"], x["title"].lower()),
    )
    return {
        "total_annotations": len(items),
        "nested_count": len(nested_items),
        "groups": groups,
        "ranked": ranked_by_deaths[:50],
    }


def export_sessions_csv(analytics_data: Dict, *, game_name: str = "") -> str:
    """Экспортирует список сессий игры в безопасный CSV (с защитой от формул)."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow([
        "session_id",
        "game",
        "start",
        "end",
        "wall_sec",
        "play_sec",
        "afk_sec",
        "menu_sec",
        "pause_sec",
        "loading_sec",
        "cutscene_sec",
        "inventory_sec",
        "deaths",
        "focus_pct",
    ])
    for s in (analytics_data or {}).get("sessions") or []:
        states = s.get("states") or {}
        wall_s = float(s.get("wall_sec") or 0.0)
        play_s = float(s.get("play_sec") or 0.0)
        focus_pct = round((play_s / wall_s) * 100.0, 1) if wall_s > 0 else 0.0
        writer.writerow([
            sanitize_csv_cell(s.get("session_id") or ""),
            sanitize_csv_cell(game_name),
            sanitize_csv_cell(s.get("start") or ""),
            sanitize_csv_cell(s.get("end") or ""),
            round(wall_s, 1),
            round(play_s, 1),
            round(float(states.get("AFK") or 0.0), 1),
            round(float(states.get("MENU") or 0.0), 1),
            round(float(states.get("PAUSE") or 0.0), 1),
            round(float(states.get("LOADING") or 0.0), 1),
            round(float(states.get("CUTSCENE") or 0.0), 1),
            round(float(states.get("INVENTORY") or 0.0), 1),
            int(s.get("deaths") or 0),
            focus_pct,
        ])
    return buf.getvalue()


def export_game_markdown_card(
    game_meta: Dict,
    analytics_data: Dict,
    *,
    achievements_summary: Optional[Dict] = None,
) -> str:
    """Формирует Markdown-карточку пройденной/отслеживаемой игры для экспорта."""
    meta = game_meta or {}
    an = analytics_data or {}
    name = str(meta.get("title") or meta.get("name") or meta.get("slug") or "Игра")
    status_key = str(meta.get("play_status") or ("completed" if meta.get("completed") else ""))
    status_label = PLAY_STATUS_LABELS_RU.get(status_key, status_key or "Без статуса")
    tags = [str(t) for t in (meta.get("tags") or []) if str(t).strip()]

    play_s = float(an.get("total_play_sec") or 0.0)
    wall_s = float(an.get("total_wall_sec") or 0.0)
    focus_pct = round((play_s / wall_s) * 100.0, 1) if wall_s > 0 else 0.0
    sessions = list(an.get("sessions") or [])
    deaths = int(an.get("total_deaths") or 0)

    lines = [
        f"# {name}",
        "",
        f"- **Статус:** {status_label}",
    ]
    if tags:
        lines.append(f"- **Теги:** {', '.join(f'`{t}`' for t in tags)}")
    store_src = meta.get("store") or meta.get("store_source")
    if store_src:
        lines.append(f"- **Источник:** {store_src}")
    lines.extend([
        f"- **Чистое время игры:** {format_duration_hms(play_s)}",
        f"- **Общее время в окне:** {format_duration_hms(wall_s)} (фокус {focus_pct}%)",
        f"- **Сессий:** {len(sessions)}",
        f"- **Смертей:** {deaths}",
    ])

    if achievements_summary and int(achievements_summary.get("total") or 0) > 0:
        unlocked = int(achievements_summary.get("unlocked") or 0)
        total_ach = int(achievements_summary.get("total") or 0)
        pct = round((unlocked / total_ach) * 100.0, 1)
        lines.append(f"- **Достижения:** {unlocked} / {total_ach} ({pct}%)")

    anns = list(an.get("annotations") or [])
    if anns:
        lines.extend(["", "## Главы и отметки", ""])
        for ann in sorted(anns, key=lambda x: (-int(x.get("deaths") or 0), -float(x.get("play_sec") or 0.0)))[:15]:
            title = str(ann.get("title") or "Без названия")
            a_play = format_duration_hms(float(ann.get("play_sec") or 0.0))
            a_deaths = int(ann.get("deaths") or 0)
            lines.append(f"- **{title}** — {a_play}, смертей: {a_deaths}")

    if sessions:
        lines.extend(["", "## Последние сессии", ""])
        for s in sessions[-10:][::-1]:
            st = str(s.get("start") or "")[:16].replace("T", " ")
            sp = format_duration_hms(float(s.get("play_sec") or 0.0))
            sd = int(s.get("deaths") or 0)
            lines.append(f"- `{st}` — {sp} (смертей: {sd})")

    return "\n".join(lines) + "\n"

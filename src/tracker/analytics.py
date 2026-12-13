"""Агрегация аналитики по timeline.jsonl, детали сессий и пользовательских меток (слой tracker)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .analytics_segments import (
    _compact_segments,
    _compute_death_offsets_pct,
    _build_heatmap_meta,
    _compute_streaks_and_heatmap,
    _compute_tilt_bursts,
    _format_duration_short,
    _is_real_state,
    _iter_unique_existing_paths,
    _load_smoothed_records,
    _merge_adjacent_recent_records,
    _merged_overlap_seconds,
    _normalize_state_maps,
    _prepare_parsed_annotations,
    _smooth_cutscene_intervals,
    _split_interval_by_hour,
)
from .state import GameState
from .timeline_crud import death_event_id, parse_iso_safe

__all__ = [
    "_normalize_state_maps",
    "_is_real_state",
    "_format_duration_short",
    "_compact_segments",
    "_compute_death_offsets_pct",
    "_iter_unique_existing_paths",
    "_merged_overlap_seconds",
    "_split_interval_by_hour",
    "_smooth_cutscene_intervals",
    "_load_smoothed_records",
    "_prepare_parsed_annotations",
    "_merge_adjacent_recent_records",
    "_compute_tilt_bursts",
    "_compute_streaks_and_heatmap",
    "_aggregate_sessions_summary",
    "_build_extended_analytics",
    "load_jsonl_analytics",
    "load_session_detail",
    "load_annotation_detail",
]


def _aggregate_sessions_summary(sess_map: Dict[Tuple[str, str], Dict]) -> Dict:
    """Формирует сводку сессий (средняя, медиана, марафон, распределение длительности, ленты)."""
    sess_list: List[Dict] = []
    real_durs: List[float] = []
    short_cnt = med_cnt = long_cnt = 0
    longest_sess = None
    for sb in sess_map.values():
        if sb["launched_sec"] < 5.0 and sb["deaths"] == 0:
            continue
        rsec = sb["real_play_sec"]
        lsec = sb["launched_sec"]
        real_durs.append(rsec)
        if rsec < 1800:
            short_cnt += 1
        elif rsec <= 7200:
            med_cnt += 1
        else:
            long_cnt += 1
        if longest_sess is None or rsec > longest_sess["real_play_sec"]:
            longest_sess = sb

        compact_segs, tot_seg = _compact_segments(sb["segments"], max_segments=100)
        s_start_dt = parse_iso_safe(sb["start"])
        s_end_dt = parse_iso_safe(sb["end"])
        death_pcts = _compute_death_offsets_pct(s_start_dt, s_end_dt, sb["death_times"], tot_seg)

        sess_list.append({
            "session_id": sb["session_id"],
            "process": sb["process"],
            "day": sb["day"],
            "start": sb["start"],
            "end": sb["end"],
            "launched_sec": round(lsec, 1),
            "real_play_sec": round(rsec, 1),
            "deaths": sb["deaths"],
            "segments": compact_segs,
            "death_offsets_pct": death_pcts,
        })
    sess_list.sort(key=lambda x: x["start"], reverse=True)

    real_durs_sorted = sorted(real_durs)
    n_sess = len(real_durs_sorted)
    avg_sess_real = (sum(real_durs_sorted) / n_sess) if n_sess else 0.0
    med_sess_real = (
        real_durs_sorted[n_sess // 2]
        if n_sess % 2 == 1
        else ((real_durs_sorted[n_sess // 2 - 1] + real_durs_sorted[n_sess // 2]) / 2.0 if n_sess else 0.0)
    )
    return {
        "count": n_sess,
        "avg_real_sec": round(avg_sess_real, 1),
        "median_real_sec": round(med_sess_real, 1),
        "longest_real_sec": round(longest_sess["real_play_sec"], 1) if longest_sess else 0.0,
        "longest_day": longest_sess["day"] if longest_sess else "",
        "short_count": short_cnt,
        "medium_count": med_cnt,
        "long_count": long_cnt,
        "list": sess_list[:50],
    }


def _build_extended_analytics(
    recent_records: List[Dict],
    by_day: Dict[str, Dict],
    breakdown: Dict[str, float],
    total_launched: float,
    total_focused: float,
    total_real: float,
    total_deaths: int,
    inv_map: Dict[str, bool],
    cut_map: Dict[str, bool],
    cs_map: Dict[str, Dict[str, bool]],
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    heatmap_color: str = "real_play",
) -> Tuple[Dict, Dict, Dict, Dict]:
    """Вычисляет расширенную аналитику: efficiency, sessions_summary, deaths_analytics, habits."""
    sorted_chron = sorted(recent_records, key=lambda x: x["sort_key"])

    loading_count = unfocused_count = pause_count = 0
    gameplay_blocks: List[float] = []
    cur_gp_block = 0.0
    last_gp_end_dt: Optional[datetime] = None
    sess_map: Dict[Tuple[str, str], Dict] = {}

    death_phrases: Dict[str, int] = {}
    death_events_chron: List[Dict] = []
    cur_deathless_sec = longest_deathless_sec = 0.0
    pending_death_dt: Optional[datetime] = None
    recovery_secs: List[float] = []

    weekday_names = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
    by_weekday = [
        {"day_idx": i, "label": weekday_names[i], "real_play_sec": 0.0, "launched_sec": 0.0, "deaths": 0}
        for i in range(7)
    ]
    by_hour = [
        {"hour": h, "real_play_sec": 0.0, "launched_sec": 0.0, "deaths": 0}
        for h in range(24)
    ]

    for rec in sorted_chron:
        proc = rec["process"]
        proc_low = proc.lower()
        gkey_low = str(rec.get("slug") or "").lower()
        sess_scope = gkey_low or proc_low
        sid = rec.get("session_id") or rec["day"]
        sb = sess_map.setdefault((sess_scope, sid), {
            "session_id": sid,
            "process": proc,
            "day": rec["day"],
            "start": rec["sort_key"],
            "end": rec["end_iso"],
            "launched_sec": 0.0,
            "real_play_sec": 0.0,
            "deaths": 0,
            "segments": [],
            "death_times": [],
        })
        if rec["sort_key"] < sb["start"]:
            sb["start"] = rec["sort_key"]
        if rec["end_iso"] > sb["end"]:
            sb["end"] = rec["end_iso"]

        st_dt = parse_iso_safe(rec["sort_key"])
        if rec.get("is_interval"):
            st = rec["kind"]
            dur = float(rec.get("duration_sec") or 0.0)
            is_real = _is_real_state(st, proc_low, inv_map, cut_map, cs_map, game_key_low=gkey_low)
            end_dt = parse_iso_safe(rec["end_iso"])
            if st != GameState.NOT_RUNNING.value:
                sb["launched_sec"] += dur
            if is_real:
                sb["real_play_sec"] += dur
            sb["segments"].append({"state": st, "duration_sec": dur})

            if st == GameState.LOADING.value:
                loading_count += 1
            elif st == GameState.UNFOCUSED.value:
                unfocused_count += 1
            elif st == GameState.PAUSE.value:
                pause_count += 1

            if st == GameState.GAMEPLAY.value:
                if pending_death_dt is not None and st_dt is not None:
                    rec_gap = (st_dt - pending_death_dt).total_seconds()
                    if 0.0 <= rec_gap <= 180.0:
                        recovery_secs.append(rec_gap)
                    pending_death_dt = None
                if last_gp_end_dt is not None and st_dt is not None and abs((st_dt - last_gp_end_dt).total_seconds()) <= 5.0:
                    cur_gp_block += dur
                else:
                    if cur_gp_block > 0:
                        gameplay_blocks.append(cur_gp_block)
                    cur_gp_block = dur
                last_gp_end_dt = end_dt
            else:
                if cur_gp_block > 0:
                    gameplay_blocks.append(cur_gp_block)
                    cur_gp_block = 0.0
                last_gp_end_dt = None

            if is_real:
                cur_deathless_sec += dur
                if cur_deathless_sec > longest_deathless_sec:
                    longest_deathless_sec = cur_deathless_sec

            if st_dt is not None:
                for _sl_day, wd, hr, sl_dur in _split_interval_by_hour(st_dt, end_dt, dur, rec["day"]):
                    if st != GameState.NOT_RUNNING.value:
                        by_weekday[wd]["launched_sec"] += sl_dur
                        by_hour[hr]["launched_sec"] += sl_dur
                    if is_real:
                        by_weekday[wd]["real_play_sec"] += sl_dur
                        by_hour[hr]["real_play_sec"] += sl_dur
        else:
            sb["deaths"] += 1
            if st_dt is not None:
                sb["death_times"].append(st_dt)
                by_weekday[st_dt.weekday()]["deaths"] += 1
                by_hour[st_dt.hour]["deaths"] += 1
                pending_death_dt = st_dt
                death_events_chron.append({
                    "dt": st_dt,
                    "event_id": rec.get("event_id", ""),
                    "at": rec["sort_key"],
                    "day": rec["day"],
                    "time": rec["time_range"],
                    "session_id": rec.get("session_id", ""),
                    "process": proc,
                    "matched": rec.get("matched", "смерть"),
                    "note": rec.get("note", ""),
                    "manual": bool(rec.get("manual", False)),
                    "label": rec.get("label", ""),
                })
            cur_deathless_sec = 0.0
            phrase = str(rec.get("matched") or "").strip() or "смерть"
            death_phrases[phrase] = death_phrases.get(phrase, 0) + 1

    if cur_gp_block > 0:
        gameplay_blocks.append(cur_gp_block)

    sessions_summary = _aggregate_sessions_summary(sess_map)
    tilt_bursts = _compute_tilt_bursts(death_events_chron)
    current_streak, longest_streak, best_day_entry, heatmap = _compute_streaks_and_heatmap(
        by_day,
        datetime.now().date(),
        date_from=date_from,
        date_to=date_to,
        color_by=heatmap_color,
    )
    real_hours = total_real / 3600.0
    loading_sec = float(breakdown.get(GameState.LOADING.value, 0.0))

    efficiency = {
        "focus_pct": round(total_focused / total_launched * 100.0, 1) if total_launched > 0 else 0.0,
        "real_pct": round(total_real / total_launched * 100.0, 1) if total_launched > 0 else 0.0,
        "real_of_focused_pct": round(total_real / total_focused * 100.0, 1) if total_focused > 0 else 0.0,
        "loading_sec": round(loading_sec, 1),
        "loading_count": loading_count,
        "avg_loading_sec": round(loading_sec / loading_count, 1) if loading_count else 0.0,
        "unfocused_sec": round(float(breakdown.get(GameState.UNFOCUSED.value, 0.0)), 1),
        "unfocused_count": unfocused_count,
        "alttabs_per_hour": round(unfocused_count / (total_launched / 3600.0), 1) if total_launched >= 180.0 else float(unfocused_count),
        "pause_sec": round(float(breakdown.get(GameState.PAUSE.value, 0.0)), 1),
        "pause_count": pause_count,
        "afk_sec": round(float(breakdown.get(GameState.AFK.value, 0.0)), 1),
        "menu_sec": round(float(breakdown.get(GameState.MENU.value, 0.0)) + float(breakdown.get(GameState.SETTINGS.value, 0.0)), 1),
        "longest_gameplay_block_sec": round(max(gameplay_blocks), 1) if gameplay_blocks else 0.0,
        "avg_gameplay_block_sec": round(sum(gameplay_blocks) / len(gameplay_blocks), 1) if gameplay_blocks else 0.0,
    }
    deaths_analytics = {
        "total": total_deaths,
        "deaths_per_hour": round(total_deaths / real_hours, 2) if real_hours >= 0.05 else 0.0,
        "avg_survival_sec": round(total_real / total_deaths, 1) if total_deaths > 0 else round(total_real, 1),
        "longest_deathless_sec": round(longest_deathless_sec, 1),
        "avg_recovery_sec": round(sum(recovery_secs) / len(recovery_secs), 1) if recovery_secs else 0.0,
        "by_matched": [
            {"phrase": k, "count": v}
            for k, v in sorted(death_phrases.items(), key=lambda kv: kv[1], reverse=True)[:10]
        ],
        "tilt_bursts": tilt_bursts[:8],
        "events": [
            {k: d[k] for k in ("event_id", "at", "day", "time", "session_id", "process", "matched", "note", "manual", "label")}
            for d in reversed(death_events_chron[-100:])
        ],
    }
    habits = {
        "by_weekday": [
            {**w, "real_play_sec": round(w["real_play_sec"], 1), "launched_sec": round(w["launched_sec"], 1)}
            for w in by_weekday
        ],
        "by_hour": [
            {**h, "real_play_sec": round(h["real_play_sec"], 1), "launched_sec": round(h["launched_sec"], 1)}
            for h in by_hour
        ],
        "current_streak_days": current_streak,
        "longest_streak_days": longest_streak,
        "avg_day_real_sec": round(total_real / len(by_day), 1) if by_day else 0.0,
        "best_day": best_day_entry,
        "heatmap": heatmap,
        "heatmap_meta": _build_heatmap_meta(heatmap),
        "heatmap_color": "launched" if heatmap_color == "launched" else "real_play",
    }
    return efficiency, sessions_summary, deaths_analytics, habits


def _build_annotation_summary(
    parsed_anns: List[Dict],
    game_filter_low: Optional[str],
    date_from: Optional[str],
    date_to: Optional[str],
    exclude_tests: bool,
) -> List[Dict]:
    """Собирает отфильтрованную сводку пользовательских меток для результата аналитики."""
    by_annotation_list: List[Dict] = []
    for ann in parsed_anns:
        if game_filter_low and ann["process_low"] and ann["process_low"] != game_filter_low:
            continue
        ann_start_day = ann["start"][:10]
        ann_end_day = ann["end_effective"][:10]
        if date_from and ann_end_day < date_from:
            continue
        if date_to and ann_start_day > date_to:
            continue
        if exclude_tests and ann["is_test"]:
            continue
        by_annotation_list.append({
            "id": ann["id"],
            "label": ann["label"],
            "parent_id": ann["parent_id"],
            "active": ann["active"],
            "segments": ann["segments"],
            "segments_count": len(ann["segments"]),
            "process": ann["process"] or "Все",
            "start": ann["start"],
            "end": ann["end"],
            "is_test": ann["is_test"],
            "real_play_sec": round(ann["real_play_sec"], 1),
            "launched_sec": round(ann["launched_sec"], 1),
            "deaths": int(ann["deaths"]),
        })
    by_annotation_list.sort(key=lambda x: x["start"], reverse=True)
    return by_annotation_list


def load_jsonl_analytics(
    jsonl_paths: List[Path],
    game_filter: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    count_inventory_map: Optional[Dict[str, bool]] = None,
    count_cutscenes_map: Optional[Dict[str, bool]] = None,
    annotations: Optional[List[Dict]] = None,
    exclude_tests: bool = False,
    exclude_session_ids: Optional[set[str]] = None,
    custom_states_map: Optional[Dict[str, Dict[str, bool]]] = None,
    game_key_by_path: Optional[Dict[Path, str]] = None,
    *,
    heatmap_color: str = "real_play",
) -> Dict:
    inv_map, cut_map, cs_map = _normalize_state_maps(
        count_inventory_map, count_cutscenes_map, custom_states_map
    )
    game_filter_low = game_filter.lower() if game_filter else None
    parsed_anns = _prepare_parsed_annotations(annotations, datetime.now())
    test_anns = [a for a in parsed_anns if a["is_test"]]

    def _ann_matches(ann: Dict, proc_low: str, gkey_low: str) -> bool:
        if ann["slug_low"] and gkey_low:
            return ann["slug_low"] == gkey_low
        return not ann["process_low"] or ann["process_low"] == proc_low

    def _point_in_ann(ann: Dict, ts_dt: datetime) -> bool:
        return any(s <= ts_dt <= e for s, e in ann["intervals"])

    def _is_point_in_test(proc_low: str, gkey_low: str, ts_dt: Optional[datetime]) -> bool:
        if not exclude_tests or not ts_dt:
            return False
        return any(_ann_matches(a, proc_low, gkey_low) and _point_in_ann(a, ts_dt) for a in test_anns)

    def _test_overlap_sec(proc_low: str, gkey_low: str, st_dt: Optional[datetime], en_dt: Optional[datetime]) -> float:
        if not exclude_tests or not st_dt or not en_dt or en_dt <= st_dt:
            return 0.0
        matching: List[Tuple[datetime, datetime]] = []
        for a in test_anns:
            if _ann_matches(a, proc_low, gkey_low):
                matching.extend(a["intervals"])
        return _merged_overlap_seconds(st_dt, en_dt, matching)

    def _find_labels(proc_low: str, gkey_low: str, ts_dt: Optional[datetime]) -> str:
        if not ts_dt:
            return ""
        labels = [
            a["label"]
            for a in parsed_anns
            if _ann_matches(a, proc_low, gkey_low) and _point_in_ann(a, ts_dt)
        ]
        return ", ".join(dict.fromkeys(labels))

    breakdown: Dict[str, float] = {}
    by_day: Dict[str, Dict[str, float]] = {}
    by_game: Dict[str, Dict] = {}
    sessions_seen = set()
    all_games_seen = set()
    recent_records: List[Dict] = []

    for proc, rec in _load_smoothed_records(
        jsonl_paths, exclude_session_ids=exclude_session_ids, game_key_by_path=game_key_by_path
    ):
        all_games_seen.add(proc)
        proc_low = proc.lower()
        gkey = str(rec.get("_game_key") or "")
        gkey_low = gkey.lower()
        bucket_key = gkey or proc
        sess_scope = gkey_low or proc_low
        if game_filter_low and proc_low != game_filter_low:
            continue

        rec_type = rec.get("type")
        ts_str = rec.get("start") or rec.get("at") or ""
        day = ts_str[:10] if len(ts_str) >= 10 else ""
        if not day or (date_from and day < date_from) or (date_to and day > date_to):
            continue

        ts_dt = parse_iso_safe(ts_str)
        if rec_type == "interval":
            state = str(rec.get("state") or "UNKNOWN")
            dur = float(rec.get("duration_sec") or 0.0)
            if dur <= 0:
                continue
            end_str = str(rec.get("end") or ts_str)
            end_dt = parse_iso_safe(end_str)
            is_real = _is_real_state(state, proc_low, inv_map, cut_map, cs_map, game_key_low=gkey_low)

            if ts_dt and end_dt:
                for ann in parsed_anns:
                    if not _ann_matches(ann, proc_low, gkey_low):
                        continue
                    ov_sec = _merged_overlap_seconds(ts_dt, end_dt, ann["intervals"])
                    if ov_sec > 0:
                        if state != GameState.NOT_RUNNING.value:
                            ann["launched_sec"] += ov_sec
                        if state not in (GameState.NOT_RUNNING.value, GameState.UNFOCUSED.value):
                            ann["focused_sec"] += ov_sec
                        if is_real:
                            ann["real_play_sec"] += ov_sec

            test_ov = _test_overlap_sec(proc_low, gkey_low, ts_dt, end_dt)
            if test_ov > 0:
                dur = max(0.0, dur - test_ov)
                if dur <= 0.05:
                    continue

            sid = rec.get("session_id")
            if sid:
                sessions_seen.add((sess_scope, sid))

            game_bucket = by_game.setdefault(bucket_key, {
                "slug": gkey, "process": proc, "launched_sec": 0.0, "focused_sec": 0.0,
                "real_play_sec": 0.0, "deaths": 0, "sessions": set(),
            })
            if sid:
                game_bucket["sessions"].add(sid)

            breakdown[state] = breakdown.get(state, 0.0) + dur
            if state != GameState.NOT_RUNNING.value:
                game_bucket["launched_sec"] += dur
            if state not in (GameState.NOT_RUNNING.value, GameState.UNFOCUSED.value):
                game_bucket["focused_sec"] += dur
            if is_real:
                game_bucket["real_play_sec"] += dur

            for sl_day, _sl_wd, _sl_hr, sl_dur in _split_interval_by_hour(ts_dt, end_dt, dur, day):
                day_bucket = by_day.setdefault(sl_day, {"launched_sec": 0.0, "focused_sec": 0.0, "real_play_sec": 0.0, "deaths": 0})
                if state != GameState.NOT_RUNNING.value:
                    day_bucket["launched_sec"] += sl_dur
                if state not in (GameState.NOT_RUNNING.value, GameState.UNFOCUSED.value):
                    day_bucket["focused_sec"] += sl_dur
                if is_real:
                    day_bucket["real_play_sec"] += sl_dur

            lbl = _find_labels(proc_low, gkey_low, ts_dt)
            recent_records.append({
                "sort_key": ts_str, "end_iso": end_str, "session_id": sid or "",
                "day": day, "time_range": f"{ts_str[11:19]}–{end_str[11:19]}",
                "slug": gkey, "process": proc, "kind": state, "duration_sec": dur,
                "is_interval": True, "label": lbl,
                "detail": f"{round(dur, 1)} с" + (f"  [{lbl}]" if lbl else ""),
            })
        elif rec_type == "event" and str(rec.get("event") or "").lower() == "death":
            if ts_dt:
                for ann in parsed_anns:
                    if _ann_matches(ann, proc_low, gkey_low) and _point_in_ann(ann, ts_dt):
                        ann["deaths"] += 1
            if _is_point_in_test(proc_low, gkey_low, ts_dt):
                continue

            sid = rec.get("session_id")
            if sid:
                sessions_seen.add((sess_scope, sid))
            day_bucket = by_day.setdefault(day, {"launched_sec": 0.0, "focused_sec": 0.0, "real_play_sec": 0.0, "deaths": 0})
            game_bucket = by_game.setdefault(bucket_key, {
                "slug": gkey, "process": proc, "launched_sec": 0.0, "focused_sec": 0.0,
                "real_play_sec": 0.0, "deaths": 0, "sessions": set(),
            })
            if sid:
                game_bucket["sessions"].add(sid)
            day_bucket["deaths"] += 1
            game_bucket["deaths"] += 1

            lbl = _find_labels(proc_low, gkey_low, ts_dt)
            matched = str(rec.get("matched") or "смерть")
            note = str(rec.get("note") or "").strip()
            recent_records.append({
                "sort_key": ts_str, "end_iso": ts_str, "event_id": death_event_id(rec),
                "session_id": sid or "", "day": day, "time_range": ts_str[11:19],
                "slug": gkey, "process": proc, "kind": "DEATH (событие)", "is_interval": False,
                "label": lbl, "matched": matched, "note": note,
                "manual": bool(rec.get("manual", False)),
                "detail": matched + (f" — {note}" if note else "") + (f"  [{lbl}]" if lbl else ""),
            })

    total_launched = sum(v["launched_sec"] for v in by_day.values())
    total_focused = sum(v["focused_sec"] for v in by_day.values())
    total_real = sum(v["real_play_sec"] for v in by_day.values())
    total_deaths = sum(int(v["deaths"]) for v in by_day.values())

    by_game_list = sorted(
        [
            {
                "slug": g["slug"],
                "process": g["process"],
                "launched_sec": round(g["launched_sec"], 1),
                "focused_sec": round(g["focused_sec"], 1),
                "real_play_sec": round(g["real_play_sec"], 1),
                "deaths": int(g["deaths"]),
                "sessions": len(g["sessions"]),
            }
            for g in by_game.values()
        ],
        key=lambda x: x["real_play_sec"],
        reverse=True,
    )
    by_annotation_list = _build_annotation_summary(parsed_anns, game_filter_low, date_from, date_to, exclude_tests)
    merged_records = _merge_adjacent_recent_records(recent_records)
    efficiency, sessions_summary, deaths_analytics, habits = _build_extended_analytics(
        recent_records, by_day, breakdown, total_launched, total_focused, total_real, total_deaths,
        inv_map, cut_map, cs_map, date_from=date_from, date_to=date_to, heatmap_color=heatmap_color,
    )
    return {
        "totals": {
            "launched_sec": round(total_launched, 1),
            "focused_sec": round(total_focused, 1),
            "real_play_sec": round(total_real, 1),
            "deaths": total_deaths,
            "sessions_count": len(sessions_seen),
            "days_count": len(by_day),
        },
        "breakdown_sec": {k: round(v, 1) for k, v in sorted(breakdown.items(), key=lambda kv: kv[1], reverse=True)},
        "by_day": {k: by_day[k] for k in sorted(by_day.keys())},
        "all_games": sorted(all_games_seen, key=str.lower),
        "by_game": by_game_list,
        "by_annotation": by_annotation_list,
        "recent_records": merged_records[:200],
        "efficiency": efficiency,
        "sessions": sessions_summary,
        "deaths_analytics": deaths_analytics,
        "habits": habits,
    }


def load_session_detail(
    jsonl_paths: List[Path],
    session_id: str,
    process_filter: Optional[str] = None,
    count_inventory_map: Optional[Dict[str, bool]] = None,
    count_cutscenes_map: Optional[Dict[str, bool]] = None,
    custom_states_map: Optional[Dict[str, Dict[str, bool]]] = None,
    process_names: Optional[List[str]] = None,
) -> Optional[Dict]:
    """
    Возвращает детальную сводку по одной конкретной игровой сессии:
    KPI, распределение по состояниям, ленту сегментов, список смертей и полную хронологию интервалов.
    """
    target_sid = str(session_id or "").strip()
    if not target_sid:
        return None
    proc_filters_low: Optional[set[str]] = None
    if process_names:
        norm_set = {str(p or "").strip().lower() for p in process_names if str(p or "").strip()}
        if norm_set:
            proc_filters_low = norm_set
    proc_filter_low = str(process_filter or "").strip().lower()
    inv_map, cut_map, cs_map = _normalize_state_maps(
        count_inventory_map, count_cutscenes_map, custom_states_map
    )

    smoothed = _load_smoothed_records(
        jsonl_paths,
        session_id_filter=target_sid,
        process_filter_low="" if proc_filters_low is not None else proc_filter_low,
        process_filters_low=proc_filters_low,
    )
    if not smoothed:
        return None

    proc_name = ""
    start_iso = ""
    end_iso = ""
    launched_sec = 0.0
    focused_sec = 0.0
    real_play_sec = 0.0
    longest_gp_sec = 0.0
    breakdown: Dict[str, float] = {}
    raw_segs: List[Dict] = []
    death_events: List[Dict] = []
    death_dts: List[datetime] = []
    timeline_rows: List[Dict] = []

    for proc, rec in smoothed:
        rtype = rec.get("type")
        if proc and not proc_name:
            proc_name = proc
        proc_low = proc.lower()

        if rtype == "interval":
            st = str(rec.get("state") or "UNKNOWN")
            dur = float(rec.get("duration_sec") or 0.0)
            if dur <= 0:
                continue
            s_iso = str(rec.get("start") or "")
            e_iso = str(rec.get("end") or s_iso)
            if s_iso and (not start_iso or s_iso < start_iso):
                start_iso = s_iso
            if e_iso and (not end_iso or e_iso > end_iso):
                end_iso = e_iso

            breakdown[st] = breakdown.get(st, 0.0) + dur
            if st != GameState.NOT_RUNNING.value:
                launched_sec += dur
            if st not in (GameState.NOT_RUNNING.value, GameState.UNFOCUSED.value):
                focused_sec += dur
            if _is_real_state(st, proc_low, inv_map, cut_map, cs_map):
                real_play_sec += dur
            if st == GameState.GAMEPLAY.value and dur > longest_gp_sec:
                longest_gp_sec = dur

            raw_segs.append({"state": st, "duration_sec": dur})
            t_range = f"{s_iso[11:19]}–{e_iso[11:19]}" if len(s_iso) >= 19 and len(e_iso) >= 19 else s_iso[11:19]
            timeline_rows.append({
                "type": "interval",
                "state": st,
                "start": s_iso,
                "end": e_iso,
                "time_range": t_range,
                "duration_sec": round(dur, 1),
                "detail": _format_duration_short(dur),
            })
        elif rtype == "event" and str(rec.get("event") or "").lower() == "death":
            at_iso = str(rec.get("at") or "")
            matched = str(rec.get("matched") or "").strip()
            note = str(rec.get("note") or "").strip()
            ev_id = death_event_id(rec)
            at_dt = parse_iso_safe(at_iso)
            if at_dt:
                death_dts.append(at_dt)
            if at_iso and (not start_iso or at_iso < start_iso):
                start_iso = at_iso
            if at_iso and (not end_iso or at_iso > end_iso):
                end_iso = at_iso
            death_events.append({
                "event_id": ev_id,
                "at": at_iso,
                "time": at_iso[11:19] if len(at_iso) >= 19 else at_iso,
                "matched": matched,
                "note": note,
                "manual": bool(rec.get("manual", False)),
            })
            det_parts = [p for p in [matched, note] if p]
            timeline_rows.append({
                "type": "death",
                "event_id": ev_id,
                "state": "DEATH",
                "start": at_iso,
                "end": at_iso,
                "time_range": at_iso[11:19] if len(at_iso) >= 19 else at_iso,
                "duration_sec": 0.0,
                "matched": matched,
                "note": note,
                "manual": bool(rec.get("manual", False)),
                "detail": f"Смерть{(': ' + ' — '.join(det_parts)) if det_parts else ''}",
            })

    timeline_rows.sort(key=lambda r: r.get("start") or "")
    compact_segs, tot_seg = _compact_segments(raw_segs)
    s_start_dt = parse_iso_safe(start_iso)
    s_end_dt = parse_iso_safe(end_iso)
    death_pcts = _compute_death_offsets_pct(s_start_dt, s_end_dt, death_dts, tot_seg)

    return {
        "session_id": target_sid,
        "process": proc_name,
        "day": start_iso[:10] if len(start_iso) >= 10 else "",
        "start": start_iso,
        "end": end_iso,
        "launched_sec": round(launched_sec, 1),
        "focused_sec": round(focused_sec, 1),
        "real_play_sec": round(real_play_sec, 1),
        "efficiency_pct": round(real_play_sec / launched_sec * 100.0, 1) if launched_sec > 0 else 0.0,
        "focus_pct": round(focused_sec / launched_sec * 100.0, 1) if launched_sec > 0 else 0.0,
        "longest_gameplay_block_sec": round(longest_gp_sec, 1),
        "deaths": len(death_events),
        "death_events": death_events,
        "death_offsets_pct": death_pcts,
        "breakdown_sec": {k: round(v, 1) for k, v in sorted(breakdown.items(), key=lambda kv: kv[1], reverse=True)},
        "segments": compact_segs,
        "intervals": timeline_rows,
    }


def load_annotation_detail(
    jsonl_paths: List[Path],
    annotation: Dict,
    process_filter: Optional[str] = None,
    count_inventory_map: Optional[Dict[str, bool]] = None,
    count_cutscenes_map: Optional[Dict[str, bool]] = None,
    custom_states_map: Optional[Dict[str, Dict[str, bool]]] = None,
    process_names: Optional[List[str]] = None,
) -> Optional[Dict]:
    """
    Возвращает детальную сводку по одной метке периода (включая многосегментные и активные метки):
    KPI, распределение по состояниям, ленту сегментов, смерти и хронологию всех интервалов внутри метки.
    """
    if not isinstance(annotation, dict):
        return None
    now_dt = datetime.now()
    is_active = bool(annotation.get("active", False))
    raw_segs = annotation.get("segments")
    windows: List[Tuple[datetime, datetime]] = []
    if isinstance(raw_segs, list) and raw_segs:
        for sg in raw_segs:
            if not isinstance(sg, dict):
                continue
            sdt = parse_iso_safe(str(sg.get("start") or ""))
            edt = parse_iso_safe(str(sg.get("end") or ""))
            if sdt and not edt and is_active:
                edt = now_dt
            if sdt and edt and edt > sdt:
                windows.append((sdt, edt))
    else:
        sdt = parse_iso_safe(str(annotation.get("start") or ""))
        edt = parse_iso_safe(str(annotation.get("end") or ""))
        if sdt and not edt and is_active:
            edt = now_dt
        if sdt and edt and edt > sdt:
            windows.append((sdt, edt))

    if not windows:
        return None
    windows.sort(key=lambda w: w[0])

    proc_filters_low: Optional[set[str]] = None
    if process_names:
        norm_set = {str(p or "").strip().lower() for p in process_names if str(p or "").strip()}
        if norm_set:
            proc_filters_low = norm_set
    proc_filter_low = str(process_filter or annotation.get("process") or "").strip().lower()
    inv_map, cut_map, cs_map = _normalize_state_maps(
        count_inventory_map, count_cutscenes_map, custom_states_map
    )

    smoothed = _load_smoothed_records(
        jsonl_paths,
        process_filter_low="" if proc_filters_low is not None else proc_filter_low,
        process_filters_low=proc_filters_low,
    )

    proc_name = str(annotation.get("process") or "")
    launched_sec = 0.0
    focused_sec = 0.0
    real_play_sec = 0.0
    longest_gp_sec = 0.0
    breakdown: Dict[str, float] = {}
    raw_segs_out: List[Dict] = []
    death_events: List[Dict] = []
    death_dts: List[datetime] = []
    timeline_rows: List[Dict] = []

    for proc, rec in smoothed:
        rtype = rec.get("type")
        if proc and not proc_name:
            proc_name = proc
        proc_low = proc.lower()

        if rtype == "interval":
            st = str(rec.get("state") or "UNKNOWN")
            dur = float(rec.get("duration_sec") or 0.0)
            if dur <= 0:
                continue
            s_iso = str(rec.get("start") or "")
            e_iso = str(rec.get("end") or s_iso)
            sdt = parse_iso_safe(s_iso)
            edt = parse_iso_safe(e_iso)
            if not sdt or not edt or edt <= sdt:
                continue

            for w_start, w_end in windows:
                ov_s = max(sdt, w_start)
                ov_e = min(edt, w_end)
                if ov_e <= ov_s:
                    continue
                ov_sec = (ov_e - ov_s).total_seconds()
                if ov_sec <= 0:
                    continue
                breakdown[st] = breakdown.get(st, 0.0) + ov_sec
                if st != GameState.NOT_RUNNING.value:
                    launched_sec += ov_sec
                if st not in (GameState.NOT_RUNNING.value, GameState.UNFOCUSED.value):
                    focused_sec += ov_sec
                if _is_real_state(st, proc_low, inv_map, cut_map, cs_map):
                    real_play_sec += ov_sec
                if st == GameState.GAMEPLAY.value and ov_sec > longest_gp_sec:
                    longest_gp_sec = ov_sec

                ov_s_iso = ov_s.isoformat(timespec="seconds")
                ov_e_iso = ov_e.isoformat(timespec="seconds")
                raw_segs_out.append({"state": st, "duration_sec": ov_sec, "start": ov_s_iso})
                timeline_rows.append({
                    "type": "interval",
                    "state": st,
                    "start": ov_s_iso,
                    "end": ov_e_iso,
                    "day": ov_s_iso[:10],
                    "time_range": f"{ov_s_iso[:10]} {ov_s_iso[11:19]}–{ov_e_iso[11:19]}",
                    "duration_sec": round(ov_sec, 1),
                    "detail": _format_duration_short(ov_sec),
                })
        elif rtype == "event" and str(rec.get("event") or "").lower() == "death":
            at_iso = str(rec.get("at") or "")
            at_dt = parse_iso_safe(at_iso)
            if not at_dt:
                continue
            if not any(w_s <= at_dt <= w_e for w_s, w_e in windows):
                continue
            matched = str(rec.get("matched") or "").strip()
            note = str(rec.get("note") or "").strip()
            ev_id = death_event_id(rec)
            death_dts.append(at_dt)
            death_events.append({
                "event_id": ev_id,
                "at": at_iso,
                "time": at_iso[11:19] if len(at_iso) >= 19 else at_iso,
                "matched": matched,
                "note": note,
                "manual": bool(rec.get("manual", False)),
            })
            det_parts = [p for p in [matched, note] if p]
            timeline_rows.append({
                "type": "death",
                "event_id": ev_id,
                "state": "DEATH",
                "start": at_iso,
                "end": at_iso,
                "day": at_iso[:10],
                "time_range": f"{at_iso[:10]} {at_iso[11:19]}" if len(at_iso) >= 19 else at_iso,
                "duration_sec": 0.0,
                "matched": matched,
                "note": note,
                "manual": bool(rec.get("manual", False)),
                "detail": f"Смерть{(': ' + ' — '.join(det_parts)) if det_parts else ''}",
            })

    timeline_rows.sort(key=lambda r: r.get("start") or "")
    raw_segs_out.sort(key=lambda s: s.get("start") or "")
    compact_segs, tot_seg = _compact_segments(raw_segs_out)

    first_dt = windows[0][0]
    last_dt = windows[-1][1]
    death_pcts = _compute_death_offsets_pct(first_dt, last_dt, death_dts, tot_seg)

    start_iso = first_dt.isoformat(timespec="seconds")
    end_iso = "" if is_active else last_dt.isoformat(timespec="seconds")
    return {
        "kind": "annotation",
        "annotation_id": str(annotation.get("id") or ""),
        "label": str(annotation.get("label") or "Метка"),
        "is_test": bool(annotation.get("is_test", False)),
        "active": is_active,
        "segments_count": len(windows),
        "process": proc_name,
        "day": start_iso[:10],
        "start": start_iso,
        "end": end_iso,
        "launched_sec": round(launched_sec, 1),
        "focused_sec": round(focused_sec, 1),
        "real_play_sec": round(real_play_sec, 1),
        "efficiency_pct": round(real_play_sec / launched_sec * 100.0, 1) if launched_sec > 0 else 0.0,
        "focus_pct": round(focused_sec / launched_sec * 100.0, 1) if launched_sec > 0 else 0.0,
        "longest_gameplay_block_sec": round(longest_gp_sec, 1),
        "deaths": len(death_events),
        "death_events": death_events,
        "death_offsets_pct": death_pcts,
        "breakdown_sec": {k: round(v, 1) for k, v in sorted(breakdown.items(), key=lambda kv: kv[1], reverse=True)},
        "segments": compact_segs,
        "intervals": timeline_rows,
    }

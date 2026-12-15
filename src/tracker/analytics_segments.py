"""Низкоуровневые расчёты интервалов, сглаживания, аннотаций и привычек для аналитики (слой tracker)."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .io_utils import iter_jsonl_records
from .state import GameState
from .timeline_crud import parse_iso_safe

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
    "HEATMAP_MAX_DAYS",
    "_build_heatmap_meta",
    "_compute_streaks_and_heatmap",
]


def _normalize_state_maps(
    count_inventory_map: Optional[Dict[str, bool]],
    count_cutscenes_map: Optional[Dict[str, bool]],
    custom_states_map: Optional[Dict[str, Dict[str, bool]]],
) -> Tuple[Dict[str, bool], Dict[str, bool], Dict[str, Dict[str, bool]]]:
    inv_map = {k.lower(): v for k, v in (count_inventory_map or {}).items()}
    cut_map = {k.lower(): v for k, v in (count_cutscenes_map or {}).items()}
    cs_map = {
        k.lower(): {str(sk).lower(): bool(sv) for sk, sv in (v or {}).items()}
        for k, v in (custom_states_map or {}).items()
    }
    return inv_map, cut_map, cs_map


def _is_real_state(
    state: str,
    proc_low: str,
    inv_map: Dict[str, bool],
    cut_map: Dict[str, bool],
    cs_map: Dict[str, Dict[str, bool]],
    game_key_low: str = "",
) -> bool:
    inv_val = inv_map[game_key_low] if (game_key_low and game_key_low in inv_map) else inv_map.get(proc_low, True)
    cut_val = cut_map[game_key_low] if (game_key_low and game_key_low in cut_map) else cut_map.get(proc_low, True)
    cs_entry = cs_map[game_key_low] if (game_key_low and game_key_low in cs_map) else cs_map.get(proc_low, {})
    if state == GameState.FOCUSED.value:
        state = GameState.GAMEPLAY.value
    return (
        state == GameState.GAMEPLAY.value
        or (state == GameState.INVENTORY.value and inv_val)
        or (state == GameState.CUTSCENE.value and cut_val)
        or bool(cs_entry.get(state.lower(), False))
    )


def _format_duration_short(sec: float) -> str:
    if sec >= 3600:
        return f"{int(sec // 3600)}ч {int((sec % 3600) // 60)}м"
    if sec >= 60:
        return f"{int(sec // 60)}м {int(sec % 60)}с"
    return f"{round(sec, 1)}с"


def _compact_segments(raw_segs: List[Dict], max_segments: Optional[int] = None) -> Tuple[List[Dict], float]:
    """Склеивает подряд идущие одинаковые сегменты, опционально сжимает до max_segments и считает проценты."""
    merged_segs: List[Dict] = []
    for seg in raw_segs:
        if merged_segs and merged_segs[-1]["state"] == seg["state"]:
            merged_segs[-1]["duration_sec"] += seg["duration_sec"]
        else:
            merged_segs.append({"state": seg["state"], "duration_sec": seg["duration_sec"]})

    if max_segments is not None and max_segments > 0:
        while len(merged_segs) > max_segments:
            min_idx = min(range(len(merged_segs)), key=lambda i: merged_segs[i]["duration_sec"])
            seg_min = merged_segs.pop(min_idx)
            if min_idx == 0:
                merged_segs[0]["duration_sec"] += seg_min["duration_sec"]
            elif min_idx >= len(merged_segs):
                merged_segs[-1]["duration_sec"] += seg_min["duration_sec"]
            else:
                left = merged_segs[min_idx - 1]
                right = merged_segs[min_idx]
                if left["duration_sec"] >= right["duration_sec"]:
                    left["duration_sec"] += seg_min["duration_sec"]
                else:
                    right["duration_sec"] += seg_min["duration_sec"]
                if left["state"] == right["state"]:
                    left["duration_sec"] += right["duration_sec"]
                    merged_segs.pop(min_idx)

    tot_seg = sum(s["duration_sec"] for s in merged_segs) or 1.0
    compact_segs: List[Dict] = []
    pct_acc = 0.0
    for idx_s, s in enumerate(merged_segs):
        if idx_s == len(merged_segs) - 1:
            pct_val = round(max(0.0, 100.0 - pct_acc), 2)
        else:
            pct_val = round(s["duration_sec"] / tot_seg * 100.0, 2)
            pct_acc += pct_val
        compact_segs.append({
            "state": s["state"],
            "duration_sec": round(s["duration_sec"], 1),
            "pct": pct_val,
        })
    return compact_segs, tot_seg


def _compute_death_offsets_pct(
    start_dt: Optional[datetime],
    end_dt: Optional[datetime],
    death_dts: List[datetime],
    fallback_span: float,
) -> List[float]:
    span_sec = max(1.0, (end_dt - start_dt).total_seconds()) if (start_dt and end_dt) else fallback_span
    death_pcts: List[float] = []
    if start_dt:
        for ddt in death_dts:
            pct = max(0.0, min(100.0, (ddt - start_dt).total_seconds() / span_sec * 100.0))
            death_pcts.append(round(pct, 1))
    return death_pcts


def _iter_unique_existing_paths(jsonl_paths: Iterable[Path]) -> List[Path]:
    out: List[Path] = []
    seen: set[str] = set()
    for raw_path in jsonl_paths:
        path = Path(raw_path)
        try:
            resolved = str(path.resolve())
        except OSError:
            resolved = str(path)
        if resolved in seen or not path.exists():
            continue
        seen.add(resolved)
        out.append(path)
    return out


def _merged_overlap_seconds(
    iv_start: datetime,
    iv_end: datetime,
    ranges: List[Tuple[datetime, datetime]],
) -> float:
    """Возвращает суммарное время пересечения [iv_start, iv_end] с объединением интервалов ranges."""
    clipped: List[Tuple[datetime, datetime]] = []
    for r_start, r_end in ranges:
        s = max(iv_start, r_start)
        e = min(iv_end, r_end)
        if e > s:
            clipped.append((s, e))
    if not clipped:
        return 0.0
    clipped.sort(key=lambda pair: pair[0])
    merged = [clipped[0]]
    for s, e in clipped[1:]:
        prev_s, prev_e = merged[-1]
        if s <= prev_e:
            merged[-1] = (prev_s, max(prev_e, e))
        else:
            merged.append((s, e))
    return sum((e - s).total_seconds() for s, e in merged)


def _split_interval_by_hour(
    start_dt: Optional[datetime],
    end_dt: Optional[datetime],
    dur_sec: float,
    fallback_day: str,
) -> List[Tuple[str, int, int, float]]:
    """
    Нарезает интервал [start_dt, end_dt] по границам часов (и суток 00:00).
    Возвращает список (day_str, weekday, hour, slice_dur_sec), сумма slice_dur_sec == dur_sec.
    """
    if dur_sec <= 0:
        return []
    if start_dt is None:
        return [(fallback_day, 0, 0, dur_sec)]
    if end_dt is None or end_dt <= start_dt:
        end_dt = start_dt + timedelta(seconds=dur_sec)
    span = (end_dt - start_dt).total_seconds()
    if span <= 0:
        return [(start_dt.strftime("%Y-%m-%d"), start_dt.weekday(), start_dt.hour, dur_sec)]

    scale = dur_sec / span
    slices: List[Tuple[str, int, int, float]] = []
    cur = start_dt
    guard = 0
    while cur < end_dt and guard < 2000:
        guard += 1
        next_hour = cur.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        seg_end = next_hour if next_hour < end_dt else end_dt
        seg_sec = (seg_end - cur).total_seconds() * scale
        if seg_sec > 0:
            slices.append((cur.strftime("%Y-%m-%d"), cur.weekday(), cur.hour, seg_sec))
        cur = seg_end
    return slices or [(start_dt.strftime("%Y-%m-%d"), start_dt.weekday(), start_dt.hour, dur_sec)]


def _smooth_cutscene_intervals(
    iv_pairs: List[Tuple[str, Dict]],
    max_bridge_sec: float = 4.0,
) -> List[Tuple[str, Dict]]:
    """
    Склеивает микро-разрывы катсцен (CUTSCENE -> короткий <=4с LOADING/AFK/GAMEPLAY -> CUTSCENE)
    внутри одной сессии без изменения исходного JSONL на диске.
    """
    bridge_states = {GameState.LOADING.value, GameState.AFK.value, GameState.GAMEPLAY.value}
    groups: Dict[Tuple[str, str], List[Tuple[str, Dict]]] = {}
    for proc, rec in iv_pairs:
        key = (proc.lower(), str(rec.get("session_id") or ""))
        groups.setdefault(key, []).append((proc, rec))

    out: List[Tuple[str, Dict]] = []
    for _, grp in groups.items():
        grp.sort(key=lambda pair: str(pair[1].get("start") or ""))
        merged: List[Tuple[str, Dict]] = []
        i = 0
        n = len(grp)
        while i < n:
            proc, rec = grp[i]
            cur = dict(rec)
            if str(cur.get("state") or "") == GameState.CUTSCENE.value:
                while True:
                    cur_end_dt = parse_iso_safe(str(cur.get("end") or cur.get("start") or ""))
                    # 1) Прямо соседний CUTSCENE
                    if i + 1 < n and str(grp[i + 1][1].get("state") or "") == GameState.CUTSCENE.value:
                        nxt = grp[i + 1][1]
                        nxt_st_dt = parse_iso_safe(str(nxt.get("start") or ""))
                        gap = abs((nxt_st_dt - cur_end_dt).total_seconds()) if (cur_end_dt and nxt_st_dt) else 0.0
                        if gap <= 2.0:
                            cur["end"] = nxt.get("end") or cur.get("end")
                            cur["duration_sec"] = round(
                                float(cur.get("duration_sec") or 0.0) + float(nxt.get("duration_sec") or 0.0), 1
                            )
                            i += 1
                            continue
                    # 2) CUTSCENE -> короткий (<=max_bridge_sec) шум -> CUTSCENE
                    if (
                        i + 2 < n
                        and str(grp[i + 1][1].get("state") or "") in bridge_states
                        and float(grp[i + 1][1].get("duration_sec") or 0.0) <= max_bridge_sec
                        and str(grp[i + 2][1].get("state") or "") == GameState.CUTSCENE.value
                    ):
                        mid = grp[i + 1][1]
                        nxt = grp[i + 2][1]
                        mid_st = parse_iso_safe(str(mid.get("start") or ""))
                        mid_en = parse_iso_safe(str(mid.get("end") or mid.get("start") or ""))
                        nxt_st = parse_iso_safe(str(nxt.get("start") or ""))
                        gap1 = abs((mid_st - cur_end_dt).total_seconds()) if (cur_end_dt and mid_st) else 0.0
                        gap2 = abs((nxt_st - mid_en).total_seconds()) if (mid_en and nxt_st) else 0.0
                        if gap1 <= 2.0 and gap2 <= 2.0:
                            cur["end"] = nxt.get("end") or cur.get("end")
                            cur["duration_sec"] = round(
                                float(cur.get("duration_sec") or 0.0)
                                + float(mid.get("duration_sec") or 0.0)
                                + float(nxt.get("duration_sec") or 0.0),
                                1,
                            )
                            i += 2
                            continue
                    break
            merged.append((proc, cur))
            i += 1
        out.extend(merged)
    return out


def _load_smoothed_records(
    jsonl_paths: List[Path],
    *,
    session_id_filter: Optional[str] = None,
    process_filter_low: str = "",
    process_filters_low: Optional[set[str]] = None,
    exclude_session_ids: Optional[set[str]] = None,
    game_key_by_path: Optional[Dict[Path, str]] = None,
) -> List[Tuple[str, Dict]]:
    """
    Потоково читает JSONL-файлы, дедуплицирует интервалы (по interval_id или legacy-ключу,
    сохраняя максимальную duration_sec) и события (по event_id), затем сглаживает катсцены.
    """
    dedup_intervals: Dict[Tuple, Tuple[str, Dict]] = {}
    other_records: List[Tuple[str, Dict]] = []
    seen_event_ids: set[Tuple[str, str]] = set()
    resolved_key_map: Dict[Path, str] = {}
    if game_key_by_path:
        for k_path, g_val in game_key_by_path.items():
            try:
                resolved_key_map[Path(k_path).resolve()] = str(g_val or "")
            except OSError:
                resolved_key_map[Path(k_path)] = str(g_val or "")

    for path in _iter_unique_existing_paths(jsonl_paths):
        gkey = ""
        if resolved_key_map:
            try:
                gkey = resolved_key_map.get(path.resolve(), resolved_key_map.get(path, ""))
            except OSError:
                gkey = resolved_key_map.get(path, "")
        for rec in iter_jsonl_records(path):
            sid = str(rec.get("session_id") or "")
            if exclude_session_ids and sid in exclude_session_ids:
                continue
            if session_id_filter is not None and sid != session_id_filter:
                continue
            proc = str(rec.get("process") or path.stem)
            proc_low = proc.lower()
            if process_filters_low is not None:
                if process_filters_low and proc_low not in process_filters_low:
                    continue
            elif process_filter_low and proc_low != process_filter_low:
                continue

            if gkey or (
                rec.get("type") == "interval"
                and str(rec.get("state") or "") == GameState.FOCUSED.value
            ):
                rec = dict(rec)
                if gkey:
                    rec["_game_key"] = gkey
                if str(rec.get("state") or "") == GameState.FOCUSED.value:
                    rec["state"] = GameState.GAMEPLAY.value
            dedup_scope = gkey.lower() if gkey else proc_low

            if rec.get("type") == "interval":
                iv_id = rec.get("interval_id")
                dedup_key = (
                    ("id", dedup_scope, sid, str(iv_id))
                    if iv_id
                    else ("legacy", dedup_scope, sid, str(rec.get("state") or ""), str(rec.get("start") or ""))
                )
                prev = dedup_intervals.get(dedup_key)
                if prev is None or float(rec.get("duration_sec") or 0.0) >= float(prev[1].get("duration_sec") or 0.0):
                    dedup_intervals[dedup_key] = (proc, rec)
            else:
                ev_id = rec.get("event_id")
                if ev_id:
                    ev_key = (dedup_scope, str(ev_id))
                    if ev_key in seen_event_ids:
                        continue
                    seen_event_ids.add(ev_key)
                other_records.append((proc, rec))

    return _smooth_cutscene_intervals(list(dedup_intervals.values())) + other_records


def _prepare_parsed_annotations(annotations: Optional[List[Dict]], now_dt_local: datetime) -> List[Dict]:
    """Нормализует пользовательские метки периодов (segments, active, is_test, parent_id)."""
    parsed_anns: List[Dict] = []
    for idx, ann in enumerate(annotations or []):
        raw_segs = ann.get("segments")
        is_active = bool(ann.get("active", False))
        intervals: List[Tuple[datetime, datetime]] = []
        norm_segs: List[Dict] = []
        if isinstance(raw_segs, list) and raw_segs:
            for seg in raw_segs:
                if not isinstance(seg, dict):
                    continue
                s_str = str(seg.get("start") or "")
                e_str = str(seg.get("end") or "") if seg.get("end") else ""
                s_dt = parse_iso_safe(s_str)
                if not s_dt:
                    continue
                if e_str:
                    e_dt = parse_iso_safe(e_str)
                else:
                    e_dt = now_dt_local
                    is_active = True
                if e_dt and e_dt > s_dt:
                    intervals.append((s_dt, e_dt))
                    norm_segs.append({"start": s_str, "end": e_str or None})
        else:
            s_str = str(ann.get("start") or "")
            e_str = str(ann.get("end") or "") if ann.get("end") else ""
            s_dt = parse_iso_safe(s_str)
            if s_dt:
                if e_str:
                    e_dt = parse_iso_safe(e_str)
                elif is_active:
                    e_dt = now_dt_local
                else:
                    e_dt = None
                if e_dt and e_dt > s_dt:
                    intervals.append((s_dt, e_dt))
                    norm_segs.append({"start": s_str, "end": e_str or None})
        if not intervals:
            continue
        first_start_str = norm_segs[0]["start"]
        last_end_str = norm_segs[-1]["end"] or now_dt_local.isoformat(timespec="seconds")
        parsed_anns.append({
            "id": str(ann.get("id") or f"ann_{idx}"),
            "process": str(ann.get("process") or ""),
            "process_low": str(ann.get("process") or "").lower(),
            "slug_low": str(ann.get("slug") or "").lower(),
            "label": str(ann.get("label") or "Без названия"),
            "parent_id": str(ann.get("parent_id") or "") or None,
            "active": is_active,
            "start": first_start_str,
            "end": "" if is_active else last_end_str,
            "end_effective": last_end_str,
            "start_dt": min(iv[0] for iv in intervals),
            "end_dt": max(iv[1] for iv in intervals),
            "intervals": intervals,
            "segments": norm_segs,
            "is_test": bool(ann.get("is_test", False)),
            "launched_sec": 0.0,
            "focused_sec": 0.0,
            "real_play_sec": 0.0,
            "deaths": 0,
        })

    return parsed_anns


def _merge_adjacent_recent_records(recent_records: List[Dict]) -> List[Dict]:
    """Склеивает соседние интервалы одной сессии с одинаковым состоянием и меткой (зазор <= 3 с)."""
    recent_records.sort(key=lambda x: x["sort_key"])
    merged_records: List[Dict] = []
    for rec in recent_records:
        if (
            rec.get("is_interval")
            and merged_records
            and merged_records[-1].get("is_interval")
            and merged_records[-1]["process"] == rec["process"]
            and merged_records[-1]["session_id"] == rec["session_id"]
            and merged_records[-1]["kind"] == rec["kind"]
            and merged_records[-1]["day"] == rec["day"]
            and merged_records[-1].get("label", "") == rec.get("label", "")
        ):
            prev_end = parse_iso_safe(merged_records[-1]["end_iso"])
            curr_start = parse_iso_safe(rec["sort_key"])
            gap = abs((curr_start - prev_end).total_seconds()) if (prev_end and curr_start) else 999.0
            if gap <= 3.0:
                merged_records[-1]["end_iso"] = rec["end_iso"]
                merged_records[-1]["duration_sec"] += rec["duration_sec"]
                st_t = merged_records[-1]["sort_key"][11:19]
                en_t = rec["end_iso"][11:19]
                lbl = merged_records[-1].get("label", "")
                merged_records[-1]["time_range"] = f"{st_t}–{en_t}"
                merged_records[-1]["detail"] = (
                    f"{round(merged_records[-1]['duration_sec'], 1)} с" + (f"  [{lbl}]" if lbl else "")
                )
                continue
        merged_records.append(dict(rec))

    merged_records.sort(key=lambda x: x["sort_key"], reverse=True)
    return merged_records


def _compute_tilt_bursts(death_events_chron: List[Dict]) -> List[Dict]:
    """Находит всплески смертей ("стены": >= 3 смерти в скользящем окне 15 минут)."""
    tilt_bursts: List[Dict] = []
    i_d = 0
    while i_d < len(death_events_chron):
        j_d = i_d
        while (
            j_d + 1 < len(death_events_chron)
            and (death_events_chron[j_d + 1]["dt"] - death_events_chron[i_d]["dt"]).total_seconds() <= 900.0
            and death_events_chron[j_d + 1]["process"] == death_events_chron[i_d]["process"]
        ):
            j_d += 1
        cnt_burst = j_d - i_d + 1
        if cnt_burst >= 3:
            first_ev = death_events_chron[i_d]
            last_ev = death_events_chron[j_d]
            lbls = [e["label"] for e in death_events_chron[i_d:j_d + 1] if e["label"]]
            tilt_bursts.append({
                "day": first_ev["day"],
                "time_range": f"{first_ev['dt'].strftime('%H:%M')}–{last_ev['dt'].strftime('%H:%M')}",
                "process": first_ev["process"],
                "count": cnt_burst,
                "label": lbls[0] if lbls else "",
            })
            i_d = j_d + 1
        else:
            i_d += 1
    tilt_bursts.sort(key=lambda x: (x["count"], x["day"]), reverse=True)
    return tilt_bursts


HEATMAP_MAX_DAYS = 730


def _parse_iso_day(value: Optional[str]) -> Optional[date]:
    raw = str(value or "").strip()[:10]
    if not raw:
        return None
    try:
        return datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        return None


def _build_heatmap_meta(heatmap: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Возвращает метаданные диапазона календаря активности."""
    in_range_days = [c["day"] for c in heatmap if c.get("in_range", True)]
    return {
        "start": in_range_days[0] if in_range_days else "",
        "end": in_range_days[-1] if in_range_days else "",
        "days_count": len(in_range_days),
        "weeks_count": len(heatmap) // 7,
    }


def _compute_streaks_and_heatmap(
    by_day: Dict[str, Dict],
    today_date: date,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    color_by: str = "real_play",
) -> Tuple[int, int, Optional[Dict], List[Dict]]:
    """Считает стрики, лучший день и календарь по неделям (Пн–Вс).

    color_by="real_play" — интенсивность клеток по чистой игре (Windows).
    color_by="launched" — по времени, пока процесс был запущен (macOS).
    """
    active_days = sorted(d for d, v in by_day.items() if v["real_play_sec"] >= 60.0 or v["launched_sec"] >= 60.0)
    longest_streak = 0
    cur_streak = 0
    prev_d_obj = None
    for d_str in active_days:
        d_obj = _parse_iso_day(d_str)
        if d_obj is None:
            continue
        if prev_d_obj is not None and (d_obj - prev_d_obj).days == 1:
            cur_streak += 1
        else:
            cur_streak = 1
        if cur_streak > longest_streak:
            longest_streak = cur_streak
        prev_d_obj = d_obj

    # Текущий стрик (считаем активным, если последняя игра была сегодня или вчера)
    if prev_d_obj is None or (today_date - prev_d_obj).days > 1:
        current_streak = 0
    else:
        current_streak = cur_streak

    best_day_entry = None
    if by_day:
        best_metric = "launched_sec" if color_by == "launched" else "real_play_sec"
        bd_k, bd_v = max(by_day.items(), key=lambda kv: float(kv[1].get(best_metric, 0.0)))
        best_day_entry = {
            "day": bd_k,
            "real_play_sec": round(float(bd_v.get("real_play_sec", 0.0)), 1),
            "launched_sec": round(float(bd_v.get("launched_sec", 0.0)), 1),
            "deaths": int(bd_v["deaths"]),
        }

    parsed_from = _parse_iso_day(date_from)
    parsed_to = _parse_iso_day(date_to)
    range_end = parsed_to or today_date
    if parsed_from is not None:
        range_start = parsed_from
    else:
        valid_days = [d_obj for d_str in by_day.keys() if (d_obj := _parse_iso_day(d_str)) is not None]
        if valid_days:
            range_start = min(min(valid_days), range_end)
        else:
            range_start = range_end - timedelta(days=89)

    if range_start > range_end:
        range_start, range_end = range_end, range_start
    if (range_end - range_start).days + 1 > HEATMAP_MAX_DAYS:
        range_start = range_end - timedelta(days=HEATMAP_MAX_DAYS - 1)

    grid_start = range_start - timedelta(days=range_start.weekday())
    grid_end = range_end + timedelta(days=(6 - range_end.weekday()))

    start_iso = range_start.strftime("%Y-%m-%d")
    end_iso = range_end.strftime("%Y-%m-%d")
    color_launched = color_by == "launched"
    metric_key = "launched_sec" if color_launched else "real_play_sec"
    max_day_metric = max(
        (
            float(v.get(metric_key, 0.0) if color_launched else v["real_play_sec"])
            for d_k, v in by_day.items()
            if start_iso <= d_k <= end_iso
        ),
        default=0.0,
    )
    heatmap: List[Dict] = []
    total_grid_days = (grid_end - grid_start).days + 1
    for offset in range(total_grid_days):
        cur_d = grid_start + timedelta(days=offset)
        in_range = range_start <= cur_d <= range_end
        d_str = cur_d.strftime("%Y-%m-%d")
        if in_range:
            dv = by_day.get(d_str)
            rsec = float(dv["real_play_sec"]) if dv else 0.0
            lsec = float(dv.get("launched_sec", 0.0)) if dv else 0.0
            dths = int(dv["deaths"]) if dv else 0
            shown = lsec if color_launched else rsec
            if shown <= 0:
                lvl = 0
            elif max_day_metric <= 0:
                lvl = 1
            else:
                ratio = shown / max_day_metric
                lvl = 1 if ratio < 0.25 else (2 if ratio < 0.5 else (3 if ratio < 0.8 else 4))
        else:
            rsec = 0.0
            lsec = 0.0
            dths = 0
            lvl = 0
        cell = {
            "day": d_str,
            "real_play_sec": round(rsec, 1),
            "deaths": dths,
            "level": lvl,
            "in_range": in_range,
        }
        if color_launched:
            cell["launched_sec"] = round(lsec, 1)
        heatmap.append(cell)

    return current_streak, longest_streak, best_day_entry, heatmap


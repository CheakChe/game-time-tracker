"""Аналитика по потоковым JSONL-логам (слой tracker)."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

from .io_utils import iter_jsonl_records
from .state import GameState
from .timeline_crud import death_event_id, parse_iso_safe

__all__ = [
    "load_jsonl_analytics",
    "load_session_detail",
    "load_annotation_detail",
    "_merged_overlap_seconds",
    "_split_interval_by_hour",
    "_smooth_cutscene_intervals",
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
) -> bool:
    return (
        state == GameState.GAMEPLAY.value
        or (state == GameState.INVENTORY.value and inv_map.get(proc_low, True))
        or (state == GameState.CUTSCENE.value and cut_map.get(proc_low, True))
        or bool(cs_map.get(proc_low, {}).get(state.lower(), False))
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
    exclude_session_ids: Optional[set[str]] = None,
) -> List[Tuple[str, Dict]]:
    """
    Потоково читает JSONL-файлы, дедуплицирует интервалы (по interval_id или legacy-ключу,
    сохраняя максимальную duration_sec) и события (по event_id), затем сглаживает катсцены.
    """
    dedup_intervals: Dict[Tuple, Tuple[str, Dict]] = {}
    other_records: List[Tuple[str, Dict]] = []
    seen_event_ids: set[str] = set()

    for path in _iter_unique_existing_paths(jsonl_paths):
        for rec in iter_jsonl_records(path):
            sid = str(rec.get("session_id") or "")
            if exclude_session_ids and sid in exclude_session_ids:
                continue
            if session_id_filter is not None and sid != session_id_filter:
                continue
            proc = str(rec.get("process") or path.stem)
            if process_filter_low and proc.lower() != process_filter_low:
                continue

            if rec.get("type") == "interval":
                iv_id = rec.get("interval_id")
                dedup_key = (
                    ("id", proc.lower(), sid, str(iv_id))
                    if iv_id
                    else ("legacy", proc.lower(), sid, str(rec.get("state") or ""), str(rec.get("start") or ""))
                )
                prev = dedup_intervals.get(dedup_key)
                if prev is None or float(rec.get("duration_sec") or 0.0) >= float(prev[1].get("duration_sec") or 0.0):
                    dedup_intervals[dedup_key] = (proc, rec)
            else:
                ev_id = rec.get("event_id")
                if ev_id:
                    ev_key = str(ev_id)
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


def _compute_streaks_and_heatmap(by_day: Dict[str, Dict], today_date) -> Tuple[int, int, Optional[Dict], List[Dict]]:
    """Считает текущий/максимальный стрик по дням, лучший день и 90-дневную тепловую карту."""
    active_days = sorted(d for d, v in by_day.items() if v["real_play_sec"] >= 60.0 or v["launched_sec"] >= 60.0)
    longest_streak = 0
    cur_streak = 0
    prev_d_obj = None
    for d_str in active_days:
        try:
            d_obj = datetime.strptime(d_str, "%Y-%m-%d").date()
        except ValueError:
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
        bd_k, bd_v = max(by_day.items(), key=lambda kv: kv[1]["real_play_sec"])
        best_day_entry = {"day": bd_k, "real_play_sec": round(bd_v["real_play_sec"], 1), "deaths": int(bd_v["deaths"])}

    max_day_real = max((v["real_play_sec"] for v in by_day.values()), default=0.0)
    heatmap: List[Dict] = []
    for offset in range(89, -1, -1):
        d_str = (today_date - timedelta(days=offset)).strftime("%Y-%m-%d")
        dv = by_day.get(d_str)
        rsec = float(dv["real_play_sec"]) if dv else 0.0
        dths = int(dv["deaths"]) if dv else 0
        if rsec <= 0:
            lvl = 0
        elif max_day_real <= 0:
            lvl = 1
        else:
            ratio = rsec / max_day_real
            lvl = 1 if ratio < 0.25 else (2 if ratio < 0.5 else (3 if ratio < 0.8 else 4))
        heatmap.append({"day": d_str, "real_play_sec": round(rsec, 1), "deaths": dths, "level": lvl})

    return current_streak, longest_streak, best_day_entry, heatmap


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
) -> Tuple[Dict, Dict, Dict, Dict]:
    """Вычисляет расширенную аналитику: efficiency, sessions_summary, deaths_analytics, habits."""
    sorted_chron = sorted(recent_records, key=lambda x: x["sort_key"])

    # 1. Счётчики переходов / утечек и непрерывного геймплея
    loading_count = 0
    unfocused_count = 0
    pause_count = 0
    gameplay_blocks: List[float] = []
    cur_gp_block = 0.0
    last_gp_end_dt: Optional[datetime] = None

    # 2. Сессии (для медианы, марафона и визуальных лент)
    sess_map: Dict[Tuple[str, str], Dict] = {}

    # 3. Смерти: выживание, возврат в игру, фразы OCR, всплески ("стены")
    death_phrases: Dict[str, int] = {}
    death_events_chron: List[Dict] = []
    cur_deathless_sec = 0.0
    longest_deathless_sec = 0.0
    pending_death_dt: Optional[datetime] = None
    recovery_secs: List[float] = []

    # 4. Привычки: дни недели (0=Пн..6=Вс) и часы суток (0..23)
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
        sid = rec.get("session_id") or rec["day"]
        skey = (proc_low, sid)
        sb = sess_map.setdefault(skey, {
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
            is_real = _is_real_state(st, proc_low, inv_map, cut_map, cs_map)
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

            # Непрерывные блоки GAMEPLAY и восстановление после смерти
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
            # Событие смерти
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

    # Агрегация сессий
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

    tilt_bursts = _compute_tilt_bursts(death_events_chron)
    current_streak, longest_streak, best_day_entry, heatmap = _compute_streaks_and_heatmap(by_day, datetime.now().date())
    real_hours = total_real / 3600.0
    deaths_per_hour = round(total_deaths / real_hours, 2) if real_hours >= 0.05 else 0.0
    avg_survival_sec = round(total_real / total_deaths, 1) if total_deaths > 0 else round(total_real, 1)
    avg_recovery_sec = round(sum(recovery_secs) / len(recovery_secs), 1) if recovery_secs else 0.0
    alttabs_per_hour = round(unfocused_count / (total_launched / 3600.0), 1) if total_launched >= 180.0 else float(unfocused_count)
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
        "alttabs_per_hour": alttabs_per_hour,
        "pause_sec": round(float(breakdown.get(GameState.PAUSE.value, 0.0)), 1),
        "pause_count": pause_count,
        "afk_sec": round(float(breakdown.get(GameState.AFK.value, 0.0)), 1),
        "menu_sec": round(float(breakdown.get(GameState.MENU.value, 0.0)) + float(breakdown.get(GameState.SETTINGS.value, 0.0)), 1),
        "longest_gameplay_block_sec": round(max(gameplay_blocks), 1) if gameplay_blocks else 0.0,
        "avg_gameplay_block_sec": round(sum(gameplay_blocks) / len(gameplay_blocks), 1) if gameplay_blocks else 0.0,
    }

    sessions_summary = {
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

    deaths_analytics = {
        "total": total_deaths,
        "deaths_per_hour": deaths_per_hour,
        "avg_survival_sec": avg_survival_sec,
        "longest_deathless_sec": round(longest_deathless_sec, 1),
        "avg_recovery_sec": avg_recovery_sec,
        "by_matched": [
            {"phrase": k, "count": v}
            for k, v in sorted(death_phrases.items(), key=lambda kv: kv[1], reverse=True)[:10]
        ],
        "tilt_bursts": tilt_bursts[:8],
        "events": [
            {
                "event_id": d["event_id"],
                "at": d["at"],
                "day": d["day"],
                "time": d["time"],
                "session_id": d["session_id"],
                "process": d["process"],
                "matched": d["matched"],
                "note": d["note"],
                "manual": d["manual"],
                "label": d["label"],
            }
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
    }

    return efficiency, sessions_summary, deaths_analytics, habits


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
) -> Dict:
    inv_map, cut_map, cs_map = _normalize_state_maps(
        count_inventory_map, count_cutscenes_map, custom_states_map
    )
    game_filter_low = game_filter.lower() if game_filter else None


    now_dt_local = datetime.now()
    parsed_anns = _prepare_parsed_annotations(annotations, now_dt_local)
    test_anns = [a for a in parsed_anns if a["is_test"]]

    def _point_in_ann(ann: Dict, ts_dt: datetime) -> bool:
        return any(s <= ts_dt <= e for s, e in ann["intervals"])

    def _is_point_in_test(proc_low: str, ts_dt: Optional[datetime]) -> bool:
        if not exclude_tests or not ts_dt:
            return False
        for a in test_anns:
            if (not a["process_low"] or a["process_low"] == proc_low) and _point_in_ann(a, ts_dt):
                return True
        return False

    def _test_overlap_sec(proc_low: str, st_dt: Optional[datetime], en_dt: Optional[datetime]) -> float:
        if not exclude_tests or not st_dt or not en_dt or en_dt <= st_dt:
            return 0.0
        matching: List[Tuple[datetime, datetime]] = []
        for a in test_anns:
            if not a["process_low"] or a["process_low"] == proc_low:
                matching.extend(a["intervals"])
        return _merged_overlap_seconds(st_dt, en_dt, matching)

    def _find_labels(proc_low: str, ts_dt: Optional[datetime]) -> str:
        if not ts_dt:
            return ""
        labels = [
            a["label"]
            for a in parsed_anns
            if (not a["process_low"] or a["process_low"] == proc_low) and _point_in_ann(a, ts_dt)
        ]
        return ", ".join(dict.fromkeys(labels))

    breakdown: Dict[str, float] = {}
    by_day: Dict[str, Dict[str, float]] = {}
    by_game: Dict[str, Dict] = {}
    sessions_seen = set()
    all_games_seen = set()
    recent_records: List[Dict] = []

    all_clean_records = _load_smoothed_records(
        jsonl_paths,
        exclude_session_ids=exclude_session_ids,
    )

    for proc, rec in all_clean_records:
        all_games_seen.add(proc)
        proc_low = proc.lower()
        if game_filter_low and proc_low != game_filter_low:
            continue

        rec_type = rec.get("type")
        ts_str = rec.get("start") or rec.get("at") or ""
        day = ts_str[:10] if len(ts_str) >= 10 else ""
        if not day:
            continue
        if date_from and day < date_from:
            continue
        if date_to and day > date_to:
            continue

        ts_dt = parse_iso_safe(ts_str)

        if rec_type == "interval":
            state = str(rec.get("state") or "UNKNOWN")
            dur = float(rec.get("duration_sec") or 0.0)
            if dur <= 0:
                continue
            end_str = str(rec.get("end") or ts_str)
            end_dt = parse_iso_safe(end_str)

            is_real = _is_real_state(state, proc_low, inv_map, cut_map, cs_map)

            # Всегда считаем пересечение с пользовательскими метками (включая многосегментные и активные)
            if ts_dt and end_dt:
                for ann in parsed_anns:
                    if ann["process_low"] and ann["process_low"] != proc_low:
                        continue
                    ov_sec = _merged_overlap_seconds(ts_dt, end_dt, ann["intervals"])
                    if ov_sec > 0:
                        if state != GameState.NOT_RUNNING.value:
                            ann["launched_sec"] += ov_sec
                        if state not in (GameState.NOT_RUNNING.value, GameState.UNFOCUSED.value):
                            ann["focused_sec"] += ov_sec
                        if is_real:
                            ann["real_play_sec"] += ov_sec

            test_ov = _test_overlap_sec(proc_low, ts_dt, end_dt)
            if test_ov > 0:
                dur = max(0.0, dur - test_ov)
                if dur <= 0.05:
                    continue

            sid = rec.get("session_id")
            if sid:
                sessions_seen.add((proc_low, sid))

            game_bucket = by_game.setdefault(proc, {
                "process": proc,
                "launched_sec": 0.0,
                "focused_sec": 0.0,
                "real_play_sec": 0.0,
                "deaths": 0,
                "sessions": set(),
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
                day_bucket = by_day.setdefault(sl_day, {
                    "launched_sec": 0.0,
                    "focused_sec": 0.0,
                    "real_play_sec": 0.0,
                    "deaths": 0,
                })
                if state != GameState.NOT_RUNNING.value:
                    day_bucket["launched_sec"] += sl_dur
                if state not in (GameState.NOT_RUNNING.value, GameState.UNFOCUSED.value):
                    day_bucket["focused_sec"] += sl_dur
                if is_real:
                    day_bucket["real_play_sec"] += sl_dur

            lbl = _find_labels(proc_low, ts_dt)
            detail_str = f"{round(dur, 1)} с" + (f"  [{lbl}]" if lbl else "")
            recent_records.append({
                "sort_key": ts_str,
                "end_iso": end_str,
                "session_id": sid or "",
                "day": day,
                "time_range": f"{ts_str[11:19]}–{end_str[11:19]}",
                "process": proc,
                "kind": state,
                "duration_sec": dur,
                "is_interval": True,
                "label": lbl,
                "detail": detail_str,
            })

        elif rec_type == "event" and str(rec.get("event") or "").lower() == "death":
            if ts_dt:
                for ann in parsed_anns:
                    if (not ann["process_low"] or ann["process_low"] == proc_low) and _point_in_ann(ann, ts_dt):
                        ann["deaths"] += 1

            if _is_point_in_test(proc_low, ts_dt):
                continue

            sid = rec.get("session_id")
            if sid:
                sessions_seen.add((proc_low, sid))

            day_bucket = by_day.setdefault(day, {
                "launched_sec": 0.0,
                "focused_sec": 0.0,
                "real_play_sec": 0.0,
                "deaths": 0,
            })
            game_bucket = by_game.setdefault(proc, {
                "process": proc,
                "launched_sec": 0.0,
                "focused_sec": 0.0,
                "real_play_sec": 0.0,
                "deaths": 0,
                "sessions": set(),
            })
            if sid:
                game_bucket["sessions"].add(sid)

            day_bucket["deaths"] += 1
            game_bucket["deaths"] += 1
            lbl = _find_labels(proc_low, ts_dt)
            matched = str(rec.get("matched") or "смерть")
            note = str(rec.get("note") or "").strip()
            ev_id = death_event_id(rec)
            det_text = matched + (f" — {note}" if note else "") + (f"  [{lbl}]" if lbl else "")
            recent_records.append({
                "sort_key": ts_str,
                "end_iso": ts_str,
                "event_id": ev_id,
                "session_id": sid or "",
                "day": day,
                "time_range": ts_str[11:19],
                "process": proc,
                "kind": "DEATH (событие)",
                "is_interval": False,
                "label": lbl,
                "matched": matched,
                "note": note,
                "manual": bool(rec.get("manual", False)),
                "detail": det_text,
            })

    total_launched = sum(v["launched_sec"] for v in by_day.values())
    total_focused = sum(v["focused_sec"] for v in by_day.values())
    total_real = sum(v["real_play_sec"] for v in by_day.values())
    total_deaths = sum(int(v["deaths"]) for v in by_day.values())

    by_game_list = []
    for g in by_game.values():
        by_game_list.append({
            "process": g["process"],
            "launched_sec": round(g["launched_sec"], 1),
            "focused_sec": round(g["focused_sec"], 1),
            "real_play_sec": round(g["real_play_sec"], 1),
            "deaths": int(g["deaths"]),
            "sessions": len(g["sessions"]),
        })
    by_game_list.sort(key=lambda x: x["real_play_sec"], reverse=True)

    # Сводка по пользовательским меткам (с учётом фильтра игры и дат)
    by_annotation_list = []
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


    merged_records = _merge_adjacent_recent_records(recent_records)
    efficiency, sessions_summary, deaths_analytics, habits = _build_extended_analytics(
        recent_records, by_day, breakdown, total_launched, total_focused, total_real, total_deaths, inv_map, cut_map, cs_map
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
) -> Optional[Dict]:
    """
    Возвращает детальную сводку по одной конкретной игровой сессии:
    KPI, распределение по состояниям, ленту сегментов, список смертей и полную хронологию интервалов.
    """
    target_sid = str(session_id or "").strip()
    if not target_sid:
        return None
    proc_filter_low = str(process_filter or "").strip().lower()
    inv_map, cut_map, cs_map = _normalize_state_maps(
        count_inventory_map, count_cutscenes_map, custom_states_map
    )

    smoothed = _load_smoothed_records(
        jsonl_paths,
        session_id_filter=target_sid,
        process_filter_low=proc_filter_low,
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

    proc_filter_low = str(process_filter or annotation.get("process") or "").strip().lower()
    inv_map, cut_map, cs_map = _normalize_state_maps(
        count_inventory_map, count_cutscenes_map, custom_states_map
    )

    smoothed = _load_smoothed_records(
        jsonl_paths,
        process_filter_low=proc_filter_low,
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

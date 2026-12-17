"""Детали одной сессии и одной пользовательской метки по timeline.jsonl (слой tracker)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .analytics_segments import (
    _compact_segments,
    _compute_death_offsets_pct,
    _format_duration_short,
    _is_real_state,
    _load_smoothed_records,
    _normalize_state_maps,
)
from .state import GameState
from .timeline_crud import death_event_id, parse_iso_safe

__all__ = [
    "load_annotation_detail",
    "load_session_detail",
]


def load_session_detail(
    jsonl_paths: List[Path],
    session_id: str,
    process_filter: Optional[str] = None,
    count_inventory_map: Optional[Dict[str, bool]] = None,
    count_cutscenes_map: Optional[Dict[str, bool]] = None,
    custom_states_map: Optional[Dict[str, Dict[str, bool]]] = None,
    process_names: Optional[List[str]] = None,
    game_key_by_path: Optional[Dict[Path, str]] = None,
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
        game_key_by_path=game_key_by_path,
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
        gkey_low = str(rec.get("_game_key") or "").lower()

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
            if _is_real_state(st, proc_low, inv_map, cut_map, cs_map, game_key_low=gkey_low):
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
    game_key_by_path: Optional[Dict[Path, str]] = None,
    *,
    filter_by_process: bool = True,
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
    proc_filter_low = ""
    if filter_by_process:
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
        game_key_by_path=game_key_by_path,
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
        gkey_low = str(rec.get("_game_key") or "").lower()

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
                if _is_real_state(st, proc_low, inv_map, cut_map, cs_map, game_key_low=gkey_low):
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

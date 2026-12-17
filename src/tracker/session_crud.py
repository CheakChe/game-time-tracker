"""CRUD-операции по сессиям в timeline.jsonl: удаление, объединение и обновление сегментов (слой tracker)."""

from __future__ import annotations

import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .io_utils import read_jsonl_records_strict, write_jsonl_records_atomic
from .state import GameState, _BUILTIN_STATE_VALUES
from .timeline_crud import normalize_iso_timestamp, parse_iso_safe

__all__ = [
    "MAX_SESSION_EDIT_SEGMENTS",
    "ALLOWED_MERGE_GAP_STATES",
    "delete_session",
    "merge_sessions",
    "update_session_segments",
]

MAX_SESSION_EDIT_SEGMENTS: int = 5000
ALLOWED_MERGE_GAP_STATES: Set[str] = {
    GameState.UNFOCUSED.value,
    GameState.AFK.value,
    GameState.GAMEPLAY.value,
    GameState.MENU.value,
    GameState.PAUSE.value,
}
_FORBIDDEN_EDIT_STATES_LOW: Set[str] = {GameState.NOT_RUNNING.value.lower(), GameState.FOCUSED.value.lower()}
_EDITABLE_BUILTIN_STATES: Set[str] = _BUILTIN_STATE_VALUES - {GameState.NOT_RUNNING.value, GameState.FOCUSED.value}
_LIFECYCLE_EVENTS: Set[str] = {"game_launched", "game_exited", "tracking_stopped"}


def _record_sort_key(rec: Dict[str, Any]) -> Tuple[str, int]:
    """Канонический ключ сортировки записей timeline.jsonl по времени и типу."""
    rtype = str(rec.get("type") or "")
    if rtype == "event":
        ev = str(rec.get("event") or "").lower()
        ts = str(rec.get("at") or "")
        order = 0 if ev == "game_launched" else (3 if ev in ("game_exited", "tracking_stopped") else 2)
        return (ts, order)
    if rtype == "interval":
        return (str(rec.get("start") or ""), 1)
    if rtype == "session_summary":
        return (str(rec.get("at") or ""), 4)
    return (str(rec.get("at") or rec.get("start") or ""), 5)


def _record_ts_str(rec: Dict[str, Any]) -> str:
    return str(rec.get("start") or rec.get("at") or rec.get("end") or "")


def _build_session_summary(
    session_id: str,
    process_name: str,
    intervals: Sequence[Dict[str, Any]],
    death_count: int,
    started_at: str,
    ended_at: str,
    end_reason: str = "edited",
) -> Dict[str, Any]:
    by_state: Dict[str, float] = {}
    total_sec = 0.0
    for iv in intervals:
        st = str(iv.get("state") or "")
        dur = max(0.0, float(iv.get("duration_sec") or 0.0))
        if st:
            by_state[st] = round(by_state.get(st, 0.0) + dur, 1)
        total_sec += dur
    return {
        "type": "session_summary",
        "session_id": session_id,
        "process": process_name,
        "at": ended_at or started_at,
        "end_reason": end_reason,
        "summary": {
            "started_at": started_at,
            "ended_at": ended_at,
            "launched_sec": round(total_sec, 1),
            "by_state": by_state,
            "deaths": int(death_count),
        },
    }


def _collect_other_session_bounds(
    records: Sequence[Dict[str, Any]],
    exclude_sid: str,
) -> List[Tuple[str, datetime, datetime]]:
    bounds: Dict[str, Tuple[datetime, datetime]] = {}
    for rec in records:
        if rec.get("type") != "interval":
            continue
        sid = str(rec.get("session_id") or "").strip()
        if not sid or sid == exclude_sid:
            continue
        s_dt = parse_iso_safe(str(rec.get("start") or ""))
        e_dt = parse_iso_safe(str(rec.get("end") or ""))
        if s_dt is None or e_dt is None or e_dt <= s_dt:
            continue
        prev = bounds.get(sid)
        if prev is None:
            bounds[sid] = (s_dt, e_dt)
        else:
            bounds[sid] = (min(prev[0], s_dt), max(prev[1], e_dt))
    return [(sid, s_dt, e_dt) for sid, (s_dt, e_dt) in bounds.items()]


def delete_session(jsonl_path: Path, session_id: str) -> Dict[str, Any]:
    """Удаляет все записи указанной сессии из timeline.jsonl атомарно."""
    sid = str(session_id or "").strip()
    if not sid:
        return {"ok": False, "error": "Не указан идентификатор сессии."}
    path = Path(jsonl_path)
    if not path.is_file():
        return {"ok": False, "error": "Журнал сессий не найден."}

    records = read_jsonl_records_strict(path)
    kept: List[Dict[str, Any]] = []
    removed = 0
    for rec in records:
        if str(rec.get("session_id") or "").strip() == sid:
            removed += 1
        else:
            kept.append(rec)

    if removed == 0:
        return {"ok": False, "error": "Сессия не найдена в журнале."}

    write_jsonl_records_atomic(path, kept)
    return {"ok": True, "session_id": sid, "removed_records": removed}


def merge_sessions(
    jsonl_path: Path,
    session_ids: Sequence[str],
    *,
    bridge_gap_state: Optional[str] = None,
) -> Dict[str, Any]:
    """Объединяет две и более сессии одной игры в один session_id атомарно."""
    unique_sids: List[str] = []
    seen_sids: Set[str] = set()
    for raw in session_ids:
        s = str(raw or "").strip()
        if s and s not in seen_sids:
            seen_sids.add(s)
            unique_sids.append(s)

    if len(unique_sids) < 2:
        return {"ok": False, "error": "Для объединения выберите минимум 2 сессии."}

    gap_state = str(bridge_gap_state or "").strip()
    if gap_state and gap_state not in ALLOWED_MERGE_GAP_STATES:
        return {"ok": False, "error": f"Недопустимое состояние для заполнения паузы: {gap_state}"}

    path = Path(jsonl_path)
    if not path.is_file():
        return {"ok": False, "error": "Журнал сессий не найден."}

    records = read_jsonl_records_strict(path)
    other_records: List[Dict[str, Any]] = []
    per_sid_records: Dict[str, List[Dict[str, Any]]] = {sid: [] for sid in unique_sids}

    for rec in records:
        rec_sid = str(rec.get("session_id") or "").strip()
        if rec_sid in per_sid_records:
            per_sid_records[rec_sid].append(rec)
        else:
            other_records.append(rec)

    missing = [sid for sid, recs in per_sid_records.items() if not recs]
    if missing:
        return {"ok": False, "error": f"Не найдены сессии в журнале: {', '.join(missing[:3])}"}

    # Целевой session_id — самая ранняя сессия по временной метке
    def _sid_earliest(sid: str) -> str:
        ts_list = [_record_ts_str(r) for r in per_sid_records[sid] if _record_ts_str(r)]
        return min(ts_list) if ts_list else "9999"

    ordered_sids = sorted(unique_sids, key=_sid_earliest)
    target_sid = ordered_sids[0]

    merged_raw: List[Dict[str, Any]] = []
    for sid in ordered_sids:
        merged_raw.extend(per_sid_records[sid])

    process_name = ""
    for r in per_sid_records[target_sid]:
        p = str(r.get("process") or "").strip()
        if p:
            process_name = p
            break
    if not process_name:
        for r in merged_raw:
            p = str(r.get("process") or "").strip()
            if p:
                process_name = p
                break

    intervals: List[Dict[str, Any]] = []
    extra_events: List[Dict[str, Any]] = []
    launch_events: List[Dict[str, Any]] = []
    exit_events: List[Dict[str, Any]] = []

    for rec in merged_raw:
        rtype = str(rec.get("type") or "")
        if rtype == "session_summary":
            continue
        item = dict(rec)
        item["session_id"] = target_sid
        if process_name:
            item["process"] = process_name
        if rtype == "interval":
            intervals.append(item)
        elif rtype == "event":
            ev = str(item.get("event") or "").lower()
            if ev == "game_launched":
                launch_events.append(item)
            elif ev in ("game_exited", "tracking_stopped"):
                exit_events.append(item)
            else:
                extra_events.append(item)
        else:
            extra_events.append(item)

    intervals.sort(key=lambda r: (str(r.get("start") or ""), str(r.get("end") or "")))

    final_intervals: List[Dict[str, Any]] = []
    bridge_added = 0
    for iv in intervals:
        if gap_state and final_intervals:
            prev_end_s = str(final_intervals[-1].get("end") or "")
            cur_start_s = str(iv.get("start") or "")
            prev_end_dt = parse_iso_safe(prev_end_s)
            cur_start_dt = parse_iso_safe(cur_start_s)
            if prev_end_dt is not None and cur_start_dt is not None:
                gap_sec = (cur_start_dt - prev_end_dt).total_seconds()
                if gap_sec >= 1.0:
                    final_intervals.append({
                        "type": "interval",
                        "interval_id": uuid.uuid4().hex[:10],
                        "session_id": target_sid,
                        "process": process_name,
                        "state": gap_state,
                        "start": prev_end_s,
                        "end": cur_start_s,
                        "duration_sec": round(gap_sec, 1),
                    })
                    bridge_added += 1
        final_intervals.append(iv)

    started_at = str(final_intervals[0].get("start") or "") if final_intervals else ""
    ended_at = str(final_intervals[-1].get("end") or "") if final_intervals else ""

    merged_start_dt = parse_iso_safe(started_at)
    merged_end_dt = parse_iso_safe(ended_at)
    if merged_start_dt is not None and merged_end_dt is not None:
        for other_sid, o_start, o_end in _collect_other_session_bounds(other_records, target_sid):
            if merged_start_dt < o_end and o_start < merged_end_dt:
                return {
                    "ok": False,
                    "error": f"Нельзя объединить несмежные сессии: между ними находится другая сессия ({other_sid}).",
                }

    merged_out: List[Dict[str, Any]] = []
    if launch_events:
        launch_events.sort(key=lambda r: str(r.get("at") or ""))
        merged_out.append(launch_events[0])
        if not started_at:
            started_at = str(launch_events[0].get("at") or "")
    elif started_at:
        merged_out.append({
            "type": "event",
            "event_id": uuid.uuid4().hex[:10],
            "session_id": target_sid,
            "process": process_name,
            "event": "game_launched",
            "at": started_at,
        })

    merged_out.extend(final_intervals)
    merged_out.extend(extra_events)

    if exit_events:
        exit_events.sort(key=lambda r: str(r.get("at") or ""))
        merged_out.append(exit_events[-1])
        if not ended_at:
            ended_at = str(exit_events[-1].get("at") or "")
    elif ended_at:
        merged_out.append({
            "type": "event",
            "event_id": uuid.uuid4().hex[:10],
            "session_id": target_sid,
            "process": process_name,
            "event": "game_exited",
            "at": ended_at,
        })

    death_count = sum(
        1 for ev in extra_events
        if str(ev.get("type") or "") == "event" and str(ev.get("event") or "").lower() == "death"
    )
    merged_out.append(
        _build_session_summary(
            target_sid,
            process_name,
            final_intervals,
            death_count,
            started_at,
            ended_at,
            end_reason="merged",
        )
    )

    all_records = other_records + merged_out
    all_records.sort(key=_record_sort_key)
    write_jsonl_records_atomic(path, all_records)
    return {
        "ok": True,
        "session_id": target_sid,
        "merged_session_ids": ordered_sids,
        "intervals_count": len(final_intervals),
        "bridge_intervals_added": bridge_added,
    }


def _build_allowed_states_map(
    allowed_custom_states: Optional[Iterable[str]],
    session_records: Sequence[Dict[str, Any]],
) -> Dict[str, str]:
    """Собирает регистронезависимую карту допустимых состояний: lower -> каноническое имя."""
    allowed_map: Dict[str, str] = {st.lower(): st for st in _EDITABLE_BUILTIN_STATES}
    if allowed_custom_states is not None:
        for cs in allowed_custom_states:
            name = str(cs or "").strip()
            low = name.lower()
            if name and low not in _FORBIDDEN_EDIT_STATES_LOW and low not in allowed_map:
                allowed_map[low] = name
    for rec in session_records:
        if rec.get("type") != "interval":
            continue
        hist_st = str(rec.get("state") or "").strip()
        low = hist_st.lower()
        if hist_st and low not in _FORBIDDEN_EDIT_STATES_LOW and low not in allowed_map:
            allowed_map[low] = hist_st
    return allowed_map


def _validate_and_normalize_segments(
    segments: Sequence[Dict[str, Any]],
    allowed_states_map: Dict[str, str],
) -> Tuple[Optional[List[Tuple[datetime, datetime, str, str, str]]], str]:
    if not isinstance(segments, (list, tuple)) or not segments:
        return None, "Список сегментов сессии не может быть пустым."
    if len(segments) > MAX_SESSION_EDIT_SEGMENTS:
        return None, f"Слишком много сегментов (максимум {MAX_SESSION_EDIT_SEGMENTS})."

    parsed: List[Tuple[datetime, datetime, str, str, str]] = []
    for idx, seg in enumerate(segments):
        if not isinstance(seg, dict):
            return None, f"Некорректный формат сегмента #{idx + 1}."
        st_raw = str(seg.get("state") or "").strip()
        canon_st = allowed_states_map.get(st_raw.lower()) if st_raw else None
        if not canon_st:
            return None, f"Недопустимое состояние в сегменте #{idx + 1}: {st_raw or '(пусто)'}."
        s_iso = normalize_iso_timestamp(str(seg.get("start") or ""))
        e_iso = normalize_iso_timestamp(str(seg.get("end") or ""))
        if not s_iso or not e_iso:
            return None, f"Некорректная дата/время в сегменте #{idx + 1}."
        s_dt = parse_iso_safe(s_iso)
        e_dt = parse_iso_safe(e_iso)
        if s_dt is None or e_dt is None or e_dt <= s_dt:
            return None, f"Конец сегмента #{idx + 1} должен быть позже его начала."
        parsed.append((s_dt, e_dt, s_iso, e_iso, canon_st))

    parsed.sort(key=lambda item: (item[0], item[1]))
    merged: List[Tuple[datetime, datetime, str, str, str]] = []
    for s_dt, e_dt, s_iso, e_iso, st in parsed:
        if merged:
            prev_s_dt, prev_e_dt, prev_s_iso, _prev_e_iso, prev_st = merged[-1]
            if s_dt < prev_e_dt:
                return None, "Сегменты сессии не должны перекрываться по времени."
            if s_dt == prev_e_dt and st == prev_st:
                merged[-1] = (prev_s_dt, e_dt, prev_s_iso, e_iso, prev_st)
                continue
        merged.append((s_dt, e_dt, s_iso, e_iso, st))
    return merged, ""


def update_session_segments(
    jsonl_path: Path,
    session_id: str,
    segments: Sequence[Dict[str, Any]],
    *,
    allowed_custom_states: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """Полностью заменяет интервалы указанной сессии нормализованным списком сегментов."""
    sid = str(session_id or "").strip()
    if not sid:
        return {"ok": False, "error": "Не указан идентификатор сессии."}
    if not isinstance(segments, (list, tuple)) or not segments:
        return {"ok": False, "error": "Список сегментов сессии не может быть пустым."}
    if len(segments) > MAX_SESSION_EDIT_SEGMENTS:
        return {"ok": False, "error": f"Слишком много сегментов (максимум {MAX_SESSION_EDIT_SEGMENTS})."}

    path = Path(jsonl_path)
    if not path.is_file():
        return {"ok": False, "error": "Журнал сессий не найден."}

    records = read_jsonl_records_strict(path)
    other_records: List[Dict[str, Any]] = []
    session_records: List[Dict[str, Any]] = []
    for rec in records:
        if str(rec.get("session_id") or "").strip() == sid:
            session_records.append(rec)
        else:
            other_records.append(rec)

    if not session_records:
        return {"ok": False, "error": "Сессия не найдена в журнале."}

    allowed_states_map = _build_allowed_states_map(allowed_custom_states, session_records)
    norm_segs, seg_err = _validate_and_normalize_segments(segments, allowed_states_map)
    if seg_err or norm_segs is None:
        return {"ok": False, "error": seg_err or "Некорректные сегменты сессии."}

    new_start_dt = norm_segs[0][0]
    new_end_dt = norm_segs[-1][1]
    new_start_iso = norm_segs[0][2]
    new_end_iso = norm_segs[-1][3]

    for other_sid, o_start, o_end in _collect_other_session_bounds(other_records, sid):
        if new_start_dt < o_end and o_start < new_end_dt:
            return {
                "ok": False,
                "error": f"Новый диапазон пересекается с другой сессией ({other_sid}).",
            }

    process_name = ""
    for r in session_records:
        p = str(r.get("process") or "").strip()
        if p:
            process_name = p
            break

    preserved_events: List[Dict[str, Any]] = []
    for r in session_records:
        if r.get("type") == "event":
            ev = str(r.get("event") or "").lower()
            if ev not in _LIFECYCLE_EVENTS:
                preserved_events.append(dict(r))

    new_intervals: List[Dict[str, Any]] = []
    for s_dt, e_dt, s_iso, e_iso, st in norm_segs:
        dur = round((e_dt - s_dt).total_seconds(), 1)
        new_intervals.append({
            "type": "interval",
            "interval_id": uuid.uuid4().hex[:10],
            "session_id": sid,
            "process": process_name,
            "state": st,
            "start": s_iso,
            "end": e_iso,
            "duration_sec": dur,
        })

    death_count = sum(
        1 for ev in preserved_events
        if str(ev.get("event") or "").lower() == "death"
    )

    updated_session_records: List[Dict[str, Any]] = [
        {
            "type": "event",
            "event_id": uuid.uuid4().hex[:10],
            "session_id": sid,
            "process": process_name,
            "event": "game_launched",
            "at": new_start_iso,
        },
        *new_intervals,
        *preserved_events,
        {
            "type": "event",
            "event_id": uuid.uuid4().hex[:10],
            "session_id": sid,
            "process": process_name,
            "event": "game_exited",
            "at": new_end_iso,
        },
        _build_session_summary(
            sid,
            process_name,
            new_intervals,
            death_count,
            new_start_iso,
            new_end_iso,
            end_reason="edited",
        ),
    ]

    all_records = other_records + updated_session_records
    all_records.sort(key=_record_sort_key)
    write_jsonl_records_atomic(path, all_records)
    return {
        "ok": True,
        "session_id": sid,
        "start": new_start_iso,
        "end": new_end_iso,
        "intervals_count": len(new_intervals),
    }

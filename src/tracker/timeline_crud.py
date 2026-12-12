"""CRUD-операции по событиям в timeline.jsonl и работа с ISO-метками времени (слой tracker)."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .io_utils import (
    TIMELINE_LINE_MAX_BYTES,
    append_jsonl_record,
    invalidate_timeline_cache,
    iter_jsonl_records,
    loads_json_bounded,
    write_jsonl_lines_atomic,
)

__all__ = [
    "TIMELINE_LINE_MAX_BYTES",
    "now_iso",
    "parse_iso_safe",
    "normalize_iso_timestamp",
    "death_event_id",
    "add_death_event",
    "update_death_event",
    "delete_death_event",
    "compact_timeline_jsonl",
    "_parse_iso_safe",
    "_normalize_iso_timestamp",
    "_write_jsonl_lines_atomic",
    "_find_session_for_timestamp",
]


def now_iso() -> str:
    """Возвращает текущее локальное время в ISO-формате YYYY-MM-DDTHH:MM:SS."""
    return datetime.now().isoformat(timespec="seconds")


def parse_iso_safe(ts: str) -> Optional[datetime]:
    """Безопасно разбирает ISO-строку даты/времени в локальный naive datetime."""
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        return dt
    except ValueError:
        return None


def death_event_id(rec: Dict) -> str:
    """Возвращает стабильный ID события смерти (event_id или детерминированный ключ для старых записей)."""
    eid = str(rec.get("event_id") or "").strip()
    if eid:
        return eid
    raw_key = "|".join([
        str(rec.get("session_id") or ""),
        str(rec.get("process") or "").lower(),
        str(rec.get("at") or ""),
        str(rec.get("matched") or ""),
        str(rec.get("death_number") or ""),
    ])
    return "legacy_" + hashlib.sha1(raw_key.encode("utf-8", errors="replace")).hexdigest()[:12]


def normalize_iso_timestamp(ts: str) -> Optional[str]:
    """Нормализует пользовательскую дату/время в ISO-формат YYYY-MM-DDTHH:MM:SS."""
    raw = str(ts or "").strip().replace(" ", "T")
    if not raw:
        return None
    if len(raw) == 16 and raw[10] == "T":
        raw = raw + ":00"
    dt = parse_iso_safe(raw)
    if dt is None:
        return None
    return dt.isoformat(timespec="seconds")


def _find_session_for_timestamp(jsonl_path: Path, process_name: str, at_dt: datetime) -> str:
    """Ищет session_id в timeline.jsonl, покрывающий момент времени at_dt (±60 с)."""
    if not jsonl_path.exists():
        return ""
    proc_low = str(process_name or "").strip().lower()
    sessions: Dict[str, Tuple[datetime, datetime]] = {}
    for rec in iter_jsonl_records(jsonl_path):
        if rec.get("type") != "interval":
            continue
        sid = str(rec.get("session_id") or "").strip()
        if not sid:
            continue
        if proc_low and str(rec.get("process") or "").strip().lower() != proc_low:
            continue
        sdt = parse_iso_safe(str(rec.get("start") or ""))
        edt = parse_iso_safe(str(rec.get("end") or rec.get("start") or ""))
        if not sdt or not edt:
            continue
        prev = sessions.get(sid)
        if prev is None:
            sessions[sid] = (sdt, edt)
        else:
            sessions[sid] = (min(prev[0], sdt), max(prev[1], edt))

    best_sid = ""
    best_dist = 61.0
    for sid, (s_dt, e_dt) in sessions.items():
        if s_dt <= at_dt <= e_dt:
            return sid
        dist = min(abs((at_dt - s_dt).total_seconds()), abs((at_dt - e_dt).total_seconds()))
        if dist < best_dist:
            best_dist = dist
            best_sid = sid
    return best_sid


def add_death_event(
    jsonl_path: Path,
    process_name: str,
    at_iso: str,
    matched: str = "",
    session_id: str = "",
    note: str = "",
) -> Dict:
    """Добавляет ручное событие смерти в timeline.jsonl и возвращает созданную запись."""
    norm_at = normalize_iso_timestamp(at_iso)
    if not norm_at:
        raise ValueError("Некорректный формат даты/времени (ожидается YYYY-MM-DDTHH:MM:SS)")
    at_dt = parse_iso_safe(norm_at)
    sid = str(session_id or "").strip()
    if not sid and at_dt is not None:
        sid = _find_session_for_timestamp(jsonl_path, process_name, at_dt)
    if not sid:
        sid = f"manual_{norm_at[:10].replace('-', '')}"

    ev_id = uuid.uuid4().hex[:10]
    rec: Dict = {
        "type": "event",
        "event_id": ev_id,
        "session_id": sid,
        "process": str(process_name or "").strip(),
        "event": "death",
        "at": norm_at,
        "matched": str(matched or "").strip() or "Ручная запись",
        "manual": True,
    }
    clean_note = str(note or "").strip()
    if clean_note:
        rec["note"] = clean_note

    append_jsonl_record(jsonl_path, rec)
    invalidate_timeline_cache(jsonl_path)
    return rec


def update_death_event(
    jsonl_path: Path,
    event_id: str,
    at_iso: Optional[str] = None,
    matched: Optional[str] = None,
    note: Optional[str] = None,
) -> Optional[Dict]:
    """Редактирует существующее событие смерти в timeline.jsonl (включая старые записи без event_id)."""
    target_id = str(event_id or "").strip()
    if not target_id or not jsonl_path.exists():
        return None

    norm_at: Optional[str] = None
    if at_iso is not None:
        norm_at = normalize_iso_timestamp(at_iso)
        if not norm_at:
            raise ValueError("Некорректный формат даты/времени (ожидается YYYY-MM-DDTHH:MM:SS)")

    out_lines: List[str] = []
    updated_rec: Optional[Dict] = None

    with jsonl_path.open("r", encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            line = raw_line.rstrip("\r\n")
            s_line = line.strip()
            if not s_line:
                continue
            if updated_rec is None:
                try:
                    rec = loads_json_bounded(s_line, max_bytes=TIMELINE_LINE_MAX_BYTES, max_depth=16)
                except (json.JSONDecodeError, ValueError):
                    out_lines.append(line)
                    continue
                if (
                    isinstance(rec, dict)
                    and rec.get("type") == "event"
                    and str(rec.get("event") or "").lower() == "death"
                    and death_event_id(rec) == target_id
                ):
                    if not rec.get("event_id"):
                        rec["event_id"] = target_id
                    if norm_at is not None:
                        rec["at"] = norm_at
                        if str(rec.get("session_id") or "").startswith("manual_"):
                            at_dt = parse_iso_safe(norm_at)
                            found_sid = (
                                _find_session_for_timestamp(jsonl_path, str(rec.get("process") or ""), at_dt)
                                if at_dt
                                else ""
                            )
                            rec["session_id"] = found_sid or f"manual_{norm_at[:10].replace('-', '')}"
                    if matched is not None:
                        rec["matched"] = str(matched).strip() or "Ручная запись"
                    if note is not None:
                        clean_note = str(note).strip()
                        if clean_note:
                            rec["note"] = clean_note
                        else:
                            rec.pop("note", None)
                    rec["edited"] = True
                    updated_rec = rec
                    out_lines.append(json.dumps(rec, ensure_ascii=False))
                    continue
            out_lines.append(line)

    if updated_rec is None:
        return None
    write_jsonl_lines_atomic(jsonl_path, out_lines)
    invalidate_timeline_cache(jsonl_path)
    return updated_rec


def delete_death_event(jsonl_path: Path, event_id: str) -> Optional[Dict]:
    """Удаляет событие смерти из timeline.jsonl по event_id (или legacy-ключу)."""
    target_id = str(event_id or "").strip()
    if not target_id or not jsonl_path.exists():
        return None

    out_lines: List[str] = []
    deleted_rec: Optional[Dict] = None

    with jsonl_path.open("r", encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            line = raw_line.rstrip("\r\n")
            s_line = line.strip()
            if not s_line:
                continue
            if deleted_rec is None:
                try:
                    rec = loads_json_bounded(s_line, max_bytes=TIMELINE_LINE_MAX_BYTES, max_depth=16)
                except (json.JSONDecodeError, ValueError):
                    out_lines.append(line)
                    continue
                if (
                    isinstance(rec, dict)
                    and rec.get("type") == "event"
                    and str(rec.get("event") or "").lower() == "death"
                    and death_event_id(rec) == target_id
                ):
                    deleted_rec = rec
                    continue
            out_lines.append(line)

    if deleted_rec is None:
        return None
    write_jsonl_lines_atomic(jsonl_path, out_lines)
    invalidate_timeline_cache(jsonl_path)
    return deleted_rec



def compact_timeline_jsonl(
    jsonl_path: Path,
    *,
    exclude_session_ids: Optional[set[str]] = None,
    max_gap_sec: float = 1.0,
    dry_run: bool = False,
) -> Dict[str, int]:
    """
    Безопасно склеивает подряд идущие одинаковые интервалы в архивных сессиях `timeline.jsonl`.

    Инварианты:
    - Не трогает сессии из `exclude_session_ids` (активные живые сессии);
    - Не склеивает через границы событий (`death`, `session_summary`) и повреждённые строки;
    - Склеивает только при совпадении `(session_id, process.lower(), state)` и зазоре `0 <= gap <= max_gap_sec`;
    - Перезаписывает файл атомарно через `write_jsonl_lines_atomic()` только при `dry_run=False` и наличии изменений.
    """
    path = Path(jsonl_path)
    if not path.is_file():
        return {
            "before_lines": 0,
            "after_lines": 0,
            "merged_intervals": 0,
            "before_bytes": 0,
            "after_bytes": 0,
            "saved_bytes": 0,
        }

    before_bytes = int(path.stat().st_size)
    before_lines = 0
    excluded = exclude_session_ids or set()
    max_gap = max(0.0, float(max_gap_sec))

    out_lines: List[str] = []
    pending_rec: Optional[Dict] = None
    pending_raw: str = ""
    pending_end_dt: Optional[datetime] = None
    pending_dirty: bool = False
    merged_intervals = 0

    def _flush_pending() -> None:
        nonlocal pending_rec, pending_raw, pending_end_dt, pending_dirty
        if pending_rec is None:
            return
        if pending_dirty:
            out_lines.append(json.dumps(pending_rec, ensure_ascii=False))
        else:
            out_lines.append(pending_raw)
        pending_rec = None
        pending_raw = ""
        pending_end_dt = None
        pending_dirty = False

    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            line = raw_line.rstrip("\r\n")
            if not line.strip():
                continue
            before_lines += 1
            try:
                rec = loads_json_bounded(line, max_bytes=TIMELINE_LINE_MAX_BYTES, max_depth=16)
            except (json.JSONDecodeError, ValueError):
                _flush_pending()
                out_lines.append(line)
                continue

            if not isinstance(rec, dict) or rec.get("type") != "interval":
                _flush_pending()
                out_lines.append(line)
                continue

            sid = str(rec.get("session_id") or "").strip()
            start_str = str(rec.get("start") or "")
            end_str = str(rec.get("end") or "")
            state = str(rec.get("state") or "")
            proc = str(rec.get("process") or "")
            start_dt = parse_iso_safe(start_str)
            end_dt = parse_iso_safe(end_str)

            if not sid or sid in excluded or not state or start_dt is None or end_dt is None or end_dt < start_dt:
                _flush_pending()
                out_lines.append(line)
                continue

            if pending_rec is not None:
                same_key = (
                    str(pending_rec.get("session_id") or "") == sid
                    and str(pending_rec.get("process") or "").lower() == proc.lower()
                    and str(pending_rec.get("state") or "") == state
                )
                gap_ok = (
                    pending_end_dt is not None
                    and 0.0 <= (start_dt - pending_end_dt).total_seconds() <= max_gap
                )
                if same_key and gap_ok:
                    prev_dur = float(pending_rec.get("duration_sec") or 0.0)
                    cur_dur = float(rec.get("duration_sec") or 0.0)
                    pending_rec["end"] = end_str
                    pending_rec["duration_sec"] = round(prev_dur + cur_dur, 1)
                    pending_end_dt = end_dt
                    pending_dirty = True
                    merged_intervals += 1
                    continue

            _flush_pending()
            pending_rec = dict(rec)
            pending_raw = line
            pending_end_dt = end_dt
            pending_dirty = False

    _flush_pending()

    after_lines = len(out_lines)
    if merged_intervals > 0:
        new_payload = ("\n".join(out_lines) + ("\n" if out_lines else "")).encode("utf-8")
        after_bytes = len(new_payload)
        saved_bytes = max(0, before_bytes - after_bytes)
    else:
        after_bytes = before_bytes
        saved_bytes = 0

    if not dry_run and merged_intervals > 0:
        write_jsonl_lines_atomic(path, out_lines)
        invalidate_timeline_cache(path)

    return {
        "before_lines": before_lines,
        "after_lines": after_lines,
        "merged_intervals": merged_intervals,
        "before_bytes": before_bytes,
        "after_bytes": after_bytes,
        "saved_bytes": saved_bytes,
    }

# Алиасы для обратной совместимости с существующими вызовами
_parse_iso_safe = parse_iso_safe
_normalize_iso_timestamp = normalize_iso_timestamp
_write_jsonl_lines_atomic = write_jsonl_lines_atomic

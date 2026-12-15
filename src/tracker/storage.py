"""Потоковый логгер JSONL и аккумулятор времени игровой сессии (слой tracker)."""

from __future__ import annotations

import json
import os
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from .io_utils import append_jsonl_record
from .models import GameProfile
from .state import GameState, state_str
from .timeline_crud import now_iso

__all__ = [
    "JsonlSessionLogger",
    "TimeAccumulator",
]


class JsonlSessionLogger:
    """
    Потоковый логгер в формате JSON Lines (.jsonl).
    Пишет с flush() + os.fsync(), а checkpoint-обновления одного и того же
    непрерывного интервала перезаписывает на месте, не плодя лишние строки.
    """

    def __init__(
        self,
        path: Optional[Path],
        process_name: str,
        session_id: Optional[str] = None,
        error_callback: Optional[Callable[[str], None]] = None,
    ):
        self.path = path
        self.process_name = process_name
        self.session_id = session_id or f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        self._error_cb = error_callback
        self.io_lock: threading.RLock = threading.RLock()
        self._open_interval_key: Optional[Tuple[str, str]] = None
        self._open_interval_offset: Optional[int] = None
        self._open_interval_end_offset: Optional[int] = None

    def _write_record(self, record: Dict) -> None:
        with self.io_lock:
            self.close_in_place_interval()
            if not self.path:
                return
            try:
                append_jsonl_record(self.path, record)
            except OSError as e:
                if self._error_cb:
                    self._error_cb(f"[!] Ошибка записи JSONL ({self.path}): {e}")

    def log_event(self, event_name: str, at: Optional[str] = None, **extra) -> Dict:
        ev_id = str(extra.pop("event_id", "") or "").strip() or uuid.uuid4().hex[:10]
        rec = {
            "type": "event",
            "event_id": ev_id,
            "session_id": self.session_id,
            "process": self.process_name,
            "event": event_name,
            "at": at or now_iso(),
            **extra,
        }
        self._write_record(rec)
        return rec

    def log_interval(
        self,
        state: GameState,
        start_iso: str,
        end_iso: str,
        duration_sec: float,
        in_place: bool = False,
        interval_id: Optional[str] = None,
    ) -> Dict:
        rec = {
            "type": "interval",
            "interval_id": interval_id or uuid.uuid4().hex[:10],
            "session_id": self.session_id,
            "process": self.process_name,
            "state": state_str(state),
            "start": start_iso,
            "end": end_iso,
            "duration_sec": round(duration_sec, 1),
        }
        if not self.path:
            return rec

        key = (state_str(state), start_iso)
        line_bytes = (json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8")
        with self.io_lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                can_overwrite_in_place = (
                    in_place
                    and self._open_interval_key == key
                    and self._open_interval_offset is not None
                    and self.path.exists()
                )
                if can_overwrite_in_place and self._open_interval_end_offset is not None:
                    # Защита от внешней дозаписи: если размер файла изменился, не обрезаем хвост через truncate()
                    if self.path.stat().st_size != self._open_interval_end_offset:
                        can_overwrite_in_place = False

                if can_overwrite_in_place:
                    with self.path.open("r+b") as f:
                        f.seek(self._open_interval_offset)
                        f.write(line_bytes)
                        f.truncate()
                        f.flush()
                        os.fsync(f.fileno())
                        self._open_interval_end_offset = f.tell()
                else:
                    with self.path.open("ab") as f:
                        offset = f.tell()
                        f.write(line_bytes)
                        f.flush()
                        os.fsync(f.fileno())
                        end_offset = f.tell()
                    if in_place:
                        self._open_interval_key = key
                        self._open_interval_offset = offset
                        self._open_interval_end_offset = end_offset
                    else:
                        self.close_in_place_interval()
            except OSError as e:
                self.close_in_place_interval()
                if self._error_cb:
                    self._error_cb(f"[!] Ошибка записи JSONL ({self.path}): {e}")
        return rec

    def close_in_place_interval(self) -> None:
        with self.io_lock:
            self._open_interval_key = None
            self._open_interval_offset = None
            self._open_interval_end_offset = None

    def log_summary(self, summary: Dict, end_reason: str = "tracking_stopped") -> Dict:
        rec = {
            "type": "session_summary",
            "session_id": self.session_id,
            "process": self.process_name,
            "at": now_iso(),
            "end_reason": end_reason,
            "summary": summary,
        }
        self._write_record(rec)
        return rec


class TimeAccumulator:
    """Копит время по состояниям, таймлайн интервалов и счётчик смертей (потокобезопасно)."""

    def __init__(self, profile: GameProfile):
        self._lock: threading.RLock = threading.RLock()
        self.profile = profile
        self.started_at: str = now_iso()
        self.ended_at: Optional[str] = None
        self.seconds: Dict[str, float] = {state.value: 0.0 for state in GameState}
        self.activity_seconds: Dict[str, float] = {}
        self.deaths: int = 0
        self.death_events: List[Dict] = []
        self.timeline: List[Dict] = []

    def add(self, state: GameState | str, dt: float) -> None:
        if dt > 0:
            st_k = state_str(state)
            with self._lock:
                self.seconds[st_k] = self.seconds.get(st_k, 0.0) + dt

    def add_activity(self, activity_mode: str, dt: float) -> None:
        if dt > 0 and activity_mode and activity_mode != "unknown":
            with self._lock:
                self.activity_seconds[activity_mode] = self.activity_seconds.get(activity_mode, 0.0) + dt

    def record_interval(self, interval: Dict) -> None:
        with self._lock:
            if (
                self.timeline
                and self.timeline[-1].get("state") == interval.get("state")
                and self.timeline[-1].get("start") == interval.get("start")
            ):
                self.timeline[-1] = interval
            else:
                self.timeline.append(interval)

    def record_death(self, at: str, matched: str = "", event_id: str = "", note: str = "", manual: bool = False) -> Dict:
        with self._lock:
            self.deaths += 1
            ev = {
                "event_id": str(event_id or "").strip() or uuid.uuid4().hex[:10],
                "death_number": self.deaths,
                "at": at,
                "matched": matched,
            }
            if note:
                ev["note"] = note
            if manual:
                ev["manual"] = True
            self.death_events.append(ev)
            return ev

    def update_death(
        self,
        event_id: str,
        *,
        at: str,
        matched: str,
        note: str = "",
    ) -> bool:
        """Потокобезопасно обновляет запись о смерти в активном аккумуляторе."""
        eid = str(event_id or "").strip()
        if not eid:
            return False
        with self._lock:
            for ev in self.death_events:
                if str(ev.get("event_id") or "") == eid:
                    ev["at"] = at
                    ev["matched"] = matched
                    if note:
                        ev["note"] = note
                    else:
                        ev.pop("note", None)
                    return True
        return False

    def delete_death(
        self,
        event_id: str,
        *,
        session_id: str = "",
        active_session_id: str = "",
    ) -> bool:
        """Потокобезопасно удаляет запись о смерти из активного аккумулятора."""
        eid = str(event_id or "").strip()
        if not eid:
            return False
        with self._lock:
            before_n = len(self.death_events)
            self.death_events = [
                ev for ev in self.death_events
                if str(ev.get("event_id") or "") != eid
            ]
            if len(self.death_events) != before_n:
                self.deaths = len(self.death_events)
                return True
            if session_id and active_session_id and session_id == active_session_id and self.deaths > 0:
                self.deaths -= 1
                return True
        return False

    def _launched_time_unlocked(self) -> float:
        return sum(v for k, v in self.seconds.items() if k != GameState.NOT_RUNNING.value)

    def _focused_time_unlocked(self) -> float:
        excluded = {GameState.NOT_RUNNING.value, GameState.UNFOCUSED.value}
        return sum(v for k, v in self.seconds.items() if k not in excluded)

    def _real_play_time_unlocked(self) -> float:
        total = self.seconds.get(GameState.GAMEPLAY.value, 0.0)
        total += self.seconds.get(GameState.FOCUSED.value, 0.0)
        if self.profile.count_inventory_as_play:
            total += self.seconds.get(GameState.INVENTORY.value, 0.0)
        if self.profile.count_cutscenes_as_play:
            total += self.seconds.get(GameState.CUTSCENE.value, 0.0)
        custom_play_keys = {
            str(cs.get("name") or "").strip().lower()
            for cs in (getattr(self.profile, "custom_states", []) or [])
            if cs.get("count_as_play") and str(cs.get("name") or "").strip()
        }
        if custom_play_keys:
            for st_k, sec_v in self.seconds.items():
                if st_k.lower() in custom_play_keys:
                    total += sec_v
        return total

    @property
    def launched_time(self) -> float:
        with self._lock:
            return self._launched_time_unlocked()

    @property
    def focused_time(self) -> float:
        with self._lock:
            return self._focused_time_unlocked()

    @property
    def real_play_time(self) -> float:
        with self._lock:
            return self._real_play_time_unlocked()

    def snapshot(self) -> Dict:
        """Возвращает потокобезопасный согласованный срез состояния аккумулятора для UI."""
        with self._lock:
            return {
                "started_at": self.started_at,
                "seconds": dict(self.seconds),
                "deaths": int(self.deaths),
                "death_events": [dict(ev) for ev in self.death_events],
                "timeline": list(self.timeline),
                "launched_time": self._launched_time_unlocked(),
                "focused_time": self._focused_time_unlocked(),
                "real_play_time": self._real_play_time_unlocked(),
            }

    def summary(self) -> Dict:
        with self._lock:
            out = {
                "process": self.profile.process_name,
                "started_at": self.started_at,
                "ended_at": self.ended_at or now_iso(),
                "launched_sec": round(self._launched_time_unlocked(), 1),
                "focused_sec": round(self._focused_time_unlocked(), 1),
                "real_play_sec": round(self._real_play_time_unlocked(), 1),
                "deaths": self.deaths,
                "death_events": list(self.death_events),
                "breakdown_sec": {k: round(v, 1) for k, v in self.seconds.items() if v > 0},
                "intervals_count": len(self.timeline),
            }
            act_map = {k: round(v, 1) for k, v in self.activity_seconds.items() if v > 0.5}
            if act_map:
                out["activity_breakdown_sec"] = act_map
            return out

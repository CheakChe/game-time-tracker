"""Производный дисковый индекс-кэш поверх timeline.jsonl (слой tracker).

Хранит state-agnostic агрегаты по сессиям (`launched_sec`, `focused_sec`, `deaths`,
`by_state`) в `timeline_cache.json` рядом с `timeline.jsonl` и валидирует их по
`(st_size, st_mtime_ns)` исходного журнала.

Инварианты:
- `timeline.jsonl` остаётся единственным source of truth;
- повреждённый, устаревший или отсутствующий кэш прозрачно пересобирается;
- смена настроек профиля (`count_inventory_as_play`, `count_cutscenes_as_play`,
  `custom_states`) не требует повторного чтения `timeline.jsonl`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set

from .analytics import _is_real_state, _load_smoothed_records, _normalize_state_maps
from .io_utils import (
    TIMELINE_CACHE_FILENAME,
    atomic_write_json,
    file_stat_sig,
    invalidate_timeline_cache,
    read_json_file_bounded,
)
from .state import GameState

__all__ = [
    "TIMELINE_CACHE_FILENAME",
    "TIMELINE_CACHE_VERSION",
    "timeline_cache_path",
    "build_timeline_index",
    "load_or_build_timeline_index",
    "invalidate_timeline_cache",
    "load_timeline_totals_cached",
]

TIMELINE_CACHE_VERSION = 1


def timeline_cache_path(jsonl_path: Path) -> Path:
    """Возвращает путь производного файла кэша рядом с `timeline.jsonl`."""
    return Path(jsonl_path).with_name(TIMELINE_CACHE_FILENAME)


def build_timeline_index(jsonl_path: Path) -> Dict[str, Any]:
    """Строит state-agnostic индекс по сессиям из `timeline.jsonl`."""
    path = Path(jsonl_path)
    sig = list(file_stat_sig(path))
    sessions: Dict[str, Dict[str, Any]] = {}
    if sig[0] < 0:
        return {
            "version": TIMELINE_CACHE_VERSION,
            "timeline_sig": sig,
            "sessions": sessions,
        }

    all_clean_records = _load_smoothed_records([path])
    for proc, rec in all_clean_records:
        rec_type = rec.get("type")
        ts_str = str(rec.get("start") or rec.get("at") or "")
        if len(ts_str) < 10:
            continue

        sid = str(rec.get("session_id") or "")
        bucket_key = f"{proc.lower()}|{sid}"
        bucket = sessions.get(bucket_key)
        if bucket is None:
            bucket = {
                "session_id": sid,
                "process": proc,
                "launched_sec": 0.0,
                "focused_sec": 0.0,
                "deaths": 0,
                "by_state": {},
            }
            sessions[bucket_key] = bucket

        if rec_type == "interval":
            state = str(rec.get("state") or "UNKNOWN")
            dur = float(rec.get("duration_sec") or 0.0)
            if dur <= 0:
                continue
            by_state = bucket["by_state"]
            by_state[state] = by_state.get(state, 0.0) + dur
            if state != GameState.NOT_RUNNING.value:
                bucket["launched_sec"] += dur
            if state not in (GameState.NOT_RUNNING.value, GameState.UNFOCUSED.value):
                bucket["focused_sec"] += dur
        elif rec_type == "event" and str(rec.get("event") or "").lower() == "death":
            bucket["deaths"] += 1

    # Округляем накопленные значения для компактности и детерминизма JSON
    for bucket in sessions.values():
        bucket["launched_sec"] = round(float(bucket["launched_sec"]), 3)
        bucket["focused_sec"] = round(float(bucket["focused_sec"]), 3)
        bucket["by_state"] = {
            st: round(float(sec), 3)
            for st, sec in bucket["by_state"].items()
            if sec > 0
        }

    return {
        "version": TIMELINE_CACHE_VERSION,
        "timeline_sig": sig,
        "sessions": sessions,
    }


def _is_valid_index_doc(doc: Any, expected_sig: List[int]) -> bool:
    if not isinstance(doc, dict):
        return False
    if doc.get("version") != TIMELINE_CACHE_VERSION:
        return False
    if doc.get("timeline_sig") != expected_sig:
        return False
    sessions = doc.get("sessions")
    if not isinstance(sessions, dict):
        return False
    for entry in sessions.values():
        if not isinstance(entry, dict) or not isinstance(entry.get("by_state"), dict):
            return False
    return True


def load_or_build_timeline_index(jsonl_path: Path, *, persist: bool = True) -> Dict[str, Any]:
    """Читает актуальный `timeline_cache.json` или пересобирает его из `timeline.jsonl`."""
    path = Path(jsonl_path)
    sig = list(file_stat_sig(path))
    if sig[0] < 0:
        return {
            "version": TIMELINE_CACHE_VERSION,
            "timeline_sig": sig,
            "sessions": {},
        }

    cache_path = timeline_cache_path(path)
    if not cache_path.is_symlink() and cache_path.is_file():
        try:
            raw = read_json_file_bounded(cache_path, max_bytes=32 * 1024 * 1024, max_depth=16)
            if _is_valid_index_doc(raw, sig):
                return raw
        except (OSError, json.JSONDecodeError, ValueError, TypeError):
            pass

    doc = build_timeline_index(path)
    if persist and not cache_path.is_symlink():
        try:
            atomic_write_json(cache_path, doc, indent=None)
        except OSError:
            pass
    return doc


def load_timeline_totals_cached(
    jsonl_path: Path,
    *,
    process_name: str = "",
    process_names: Optional[Iterable[str]] = None,
    count_inventory: bool = True,
    count_cutscenes: bool = True,
    custom_states: Optional[List[Dict[str, Any]]] = None,
    exclude_session_ids: Optional[set[str]] = None,
    filter_by_process: bool = True,
) -> Dict[str, Any]:
    """
    Быстро возвращает накопленные итоги (`launched_sec`, `real_play_sec`, `deaths`)
    для игры с использованием `timeline_cache.json` и учётом `custom_states` профиля.
    """
    path = Path(jsonl_path)
    if not path.is_file():
        return {"launched_sec": 0.0, "real_play_sec": 0.0, "deaths": 0}

    index = load_or_build_timeline_index(path)
    sessions = index.get("sessions") or {}
    if not sessions:
        return {"launched_sec": 0.0, "real_play_sec": 0.0, "deaths": 0}

    excluded = exclude_session_ids or set()
    cs_play_dict = {
        str(cs.get("name") or "").strip(): bool(cs.get("count_as_play", True))
        for cs in (custom_states or [])
        if isinstance(cs, dict) and str(cs.get("name") or "").strip()
    }

    total_launched = 0.0
    total_real = 0.0
    total_deaths = 0
    proc_filters: Set[str] = set()
    if process_names is not None:
        for pn in process_names:
            low = str(pn or "").strip().lower()
            if low:
                proc_filters.add(low)
    if not proc_filters:
        pf = str(process_name or "").strip().lower()
        if pf:
            proc_filters.add(pf)

    # Собираем агрегаты; если в файле несколько имён процессов, применяем настройки текущего профиля к каждому
    per_proc: Dict[str, Dict[str, Any]] = {}
    for entry in sessions.values():
        sid = str(entry.get("session_id") or "")
        if excluded and sid in excluded:
            continue
        proc = str(entry.get("process") or process_name or "")
        proc_low = proc.lower()
        inv_map, cut_map, cs_map = _normalize_state_maps(
            {proc: bool(count_inventory)},
            {proc: bool(count_cutscenes)},
            {proc: cs_play_dict} if cs_play_dict else None,
        )
        launched = float(entry.get("launched_sec") or 0.0)
        deaths = int(entry.get("deaths") or 0)
        real_sec = 0.0
        for st, sec in (entry.get("by_state") or {}).items():
            sec_f = float(sec or 0.0)
            if sec_f > 0 and _is_real_state(str(st), proc_low, inv_map, cut_map, cs_map):
                real_sec += sec_f

        bucket = per_proc.setdefault(proc_low, {"launched_sec": 0.0, "real_play_sec": 0.0, "deaths": 0})
        bucket["launched_sec"] += launched
        bucket["real_play_sec"] += real_sec
        bucket["deaths"] += deaths

    if not per_proc:
        return {"launched_sec": 0.0, "real_play_sec": 0.0, "deaths": 0}

    # Если в журнале есть записи процессов текущего профиля — суммируем все совпадающие процессы
    matched_procs = [per_proc[k] for k in proc_filters if k in per_proc] if (filter_by_process and proc_filters) else []
    if filter_by_process and proc_filters and len(per_proc) > 1 and matched_procs:
        for chosen in matched_procs:
            total_launched += chosen["launched_sec"]
            total_real += chosen["real_play_sec"]
            total_deaths += chosen["deaths"]
    else:
        for bucket in per_proc.values():
            total_launched += bucket["launched_sec"]
            total_real += bucket["real_play_sec"]
            total_deaths += bucket["deaths"]

    return {
        "launched_sec": round(total_launched, 1),
        "real_play_sec": round(total_real, 1),
        "deaths": int(total_deaths),
    }

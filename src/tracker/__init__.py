"""Пакет доменного слоя трекинга и аналитики (Game Time Tracker)."""

from __future__ import annotations

from .analytics import (
    _merged_overlap_seconds,
    _smooth_cutscene_intervals,
    _split_interval_by_hour,
    load_annotation_detail,
    load_jsonl_analytics,
    load_session_detail,
)
from .capture import (
    IS_WINDOWS,
    ScreenAnalyzer,
    WindowsSystemProbe,
    _report_dxgi_ocr_health,
    clamp_region,
    find_monitor_for_bounds,
    get_health_reporter,
    is_gamepad_active_sample,
    set_health_reporter,
)
from .classifier import StateDebouncer, TextStateClassifier
from .engine import GameTimeTracker, main, parse_args
from .io_utils import (
    append_jsonl_record,
    atomic_write_bytes,
    atomic_write_json,
    atomic_write_text,
    iter_jsonl_records,
    write_jsonl_lines_atomic,
)
from .models import (
    GameProfile,
    _extract_json_object_text,
    _is_safe_template_path,
    default_keywords,
    normalize_custom_states,
    parse_imported_profile_json,
)
from .state import GameState, _BUILTIN_STATE_VALUES, state_str
from .storage import JsonlSessionLogger, TimeAccumulator
from .timeline_crud import (
    _find_session_for_timestamp,
    _normalize_iso_timestamp,
    _parse_iso_safe,
    _write_jsonl_lines_atomic,
    add_death_event,
    death_event_id,
    delete_death_event,
    normalize_iso_timestamp,
    now_iso,
    parse_iso_safe,
    update_death_event,
)

__all__ = [
    "IS_WINDOWS",
    "GameState",
    "_BUILTIN_STATE_VALUES",
    "state_str",
    "GameProfile",
    "default_keywords",
    "normalize_custom_states",
    "parse_imported_profile_json",
    "_extract_json_object_text",
    "_is_safe_template_path",
    "StateDebouncer",
    "TextStateClassifier",
    "JsonlSessionLogger",
    "TimeAccumulator",
    "clamp_region",
    "find_monitor_for_bounds",
    "is_gamepad_active_sample",
    "WindowsSystemProbe",
    "set_health_reporter",
    "get_health_reporter",
    "_report_dxgi_ocr_health",
    "ScreenAnalyzer",
    "GameTimeTracker",
    "parse_args",
    "main",
    "atomic_write_bytes",
    "atomic_write_text",
    "atomic_write_json",
    "write_jsonl_lines_atomic",
    "append_jsonl_record",
    "iter_jsonl_records",
    "now_iso",
    "parse_iso_safe",
    "normalize_iso_timestamp",
    "death_event_id",
    "add_death_event",
    "update_death_event",
    "delete_death_event",
    "load_jsonl_analytics",
    "load_session_detail",
    "load_annotation_detail",
    "_parse_iso_safe",
    "_normalize_iso_timestamp",
    "_write_jsonl_lines_atomic",
    "_find_session_for_timestamp",
    "_merged_overlap_seconds",
    "_split_interval_by_hour",
    "_smooth_cutscene_intervals",
]


def __getattr__(name: str):
    if name == "_HEALTH_REPORTER":
        from . import capture as _cap
        return _cap._HEALTH_REPORTER
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

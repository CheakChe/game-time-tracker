"""
JS-API мост `LauncherApi` для pywebview (слой launcher).

Собирает доменные миксины:
- `LibraryApiMixin` (`launcher/api_library.py`)
- `TimelineApiMixin` (`launcher/api_timeline.py`)
- `AchievementsApiMixin` (`launcher/api_achievements.py`)
- `SystemApiMixin` (`launcher/api_system.py`)

Инварианты:
- Все внутренние атрибуты и служебные методы начинаются с `_`.
- Все публичные методы (без `_`) — только API-методы для фронтенда, возвращающие
  JSON-сериализуемый `dict` с обязательным ключом `"ok": bool`.
"""

from __future__ import annotations

import json
import queue
import threading
import time
import urllib.parse
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from launcher.api_achievements import AchievementsApiMixin
from launcher.api_helpers import (
    api_ok,
    compute_live_game_status,
    effective_store_playtime_sec,
)
from launcher.api_library import LibraryApiMixin
from launcher.api_system import SystemApiMixin
from launcher.api_timeline import TimelineApiMixin
from launcher.config import load_network_policy, load_ui_prefs
from launcher.runtime import boot_log
from launcher.tracking_loop import TrackingController, build_live_session_payload
from library.manager import GameLibraryManager
from library.models import GameMeta, format_size_bytes
from library.network import (
    ALL_ONLINE_SOURCES,
    INTEGRATION_HEALTH,
    NET_MONITOR,
    get_network_policy,
)
from library.scanners import is_game_installed
from tracker.analytics import load_annotation_detail, load_jsonl_analytics
from tracker.capture import IS_WINDOWS
from tracker.engine import GameTimeTracker
from tracker.models import GameProfile
from tracker.state import GameState, state_str
from tracker.timeline_crud import _parse_iso_safe

__all__ = ["LauncherApi"]


class LauncherApi(LibraryApiMixin, TimelineApiMixin, AchievementsApiMixin, SystemApiMixin):
    """JS ↔ Python мост для pywebview."""

    def __init__(self, base_dir: Path, asset_port: int, webview_mod: Any = None) -> None:
        self._base_dir = base_dir
        self._asset_port = asset_port
        self._lib = GameLibraryManager(base_dir)
        self._window = None
        self._webview = webview_mod

        self._lock = threading.Lock()
        self._log_queue: queue.Queue = queue.Queue(maxsize=1000)
        self._log_history: deque = deque(maxlen=300)
        self._history_totals: Dict[str, Dict[str, Any]] = {}
        self._live_mark: Optional[Dict[str, Any]] = None
        self._available_ocr: List[str] = []
        self._active_ann_base_cache: Dict[str, Tuple[int, str, float]] = {}
        self._annotations_cache: Dict[str, Tuple[int, List[Dict[str, Any]]]] = {}
        self._analytics_cache: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
        self._scan_job: Dict[str, Any] = {
            "active": False,
            "phase": "idle",
            "current": 0,
            "total": 0,
            "percent": 0,
            "message": "",
            "detail": "",
            "result": None,
        }

        self._tracker_ctrl = TrackingController(
            lib=self._lib,
            lock=self._lock,
            push_log=self._push_log,
            on_history_changed=self._reload_history_totals,
        )

        threading.Thread(target=self._probe_ocr_languages, daemon=True).start()
        load_network_policy()
        self._reload_history_totals()

    @property
    def _trackers(self) -> Dict[str, GameTimeTracker]:
        return self._tracker_ctrl.trackers

    @property
    def _tracking_running(self) -> bool:
        return self._tracker_ctrl.running

    @property
    def _tracking_auto_started(self) -> bool:
        return self._tracker_ctrl.auto_started

    @property
    def _debug_enabled(self) -> bool:
        return self._tracker_ctrl.debug_enabled

    @_debug_enabled.setter
    def _debug_enabled(self, val: bool) -> None:
        self._tracker_ctrl.debug_enabled = bool(val)

    @property
    def _games_dirty(self) -> bool:
        return self._tracker_ctrl.games_dirty

    @_games_dirty.setter
    def _games_dirty(self, val: bool) -> None:
        self._tracker_ctrl.games_dirty = bool(val)

    def _probe_ocr_languages(self) -> None:
        if not IS_WINDOWS:
            self._available_ocr = []
            return
        try:
            from winrt.windows.media.ocr import OcrEngine
            self._available_ocr = [lang.language_tag for lang in OcrEngine.available_recognizer_languages]
        except (ImportError, OSError, RuntimeError):
            self._available_ocr = []

    def _push_log(self, msg: str) -> None:
        self._log_history.append(msg)
        try:
            self._log_queue.put_nowait(msg)
        except queue.Full:
            try:
                self._log_queue.get_nowait()
                self._log_queue.put_nowait(msg)
            except queue.Empty:
                pass

    def _asset_url(self, slug: str, rel_path: str) -> str:
        if not rel_path:
            return ""
        full = self._lib.game_dir(slug) / rel_path
        if not full.exists():
            return ""
        mtime = int(full.stat().st_mtime)
        return f"http://127.0.0.1:{self._asset_port}/games/{urllib.parse.quote(slug)}/{rel_path}?v={mtime}"

    def _load_annotations_cached(self, slug: str) -> List[Dict[str, Any]]:
        """Читает annotations.json с кэшированием по mtime_ns (для частого get_live_state)."""
        ann_path = self._lib.game_dir(slug) / "annotations.json"
        try:
            mtime_ns = ann_path.stat().st_mtime_ns if ann_path.is_file() else 0
        except OSError:
            mtime_ns = 0
        cached = self._annotations_cache.get(slug)
        if cached is not None and cached[0] == mtime_ns:
            return cached[1]
        anns = self._lib.load_annotations(slug) if mtime_ns > 0 else []
        self._annotations_cache[slug] = (mtime_ns, anns)
        return anns

    def _compute_single_history_total(
        self,
        meta: GameMeta,
        prof: GameProfile,
        live_sids: set[str],
    ) -> Dict[str, Any]:
        p = Path(prof.jsonl_log_file)
        if not p.exists():
            return {"launched_sec": 0.0, "real_play_sec": 0.0, "deaths": 0}
        anns = self._load_annotations_cached(meta.slug)
        data = load_jsonl_analytics(
            [p],
            count_inventory_map={prof.process_name: prof.count_inventory_as_play},
            count_cutscenes_map={prof.process_name: prof.count_cutscenes_as_play},
            annotations=anns,
            exclude_tests=False,
            exclude_session_ids=live_sids or None,
        )
        by_g = data.get("by_game", [])
        if by_g:
            return {
                "launched_sec": float(by_g[0].get("launched_sec", 0.0)),
                "real_play_sec": float(by_g[0].get("real_play_sec", 0.0)),
                "deaths": int(by_g[0].get("deaths", 0)),
            }
        return {"launched_sec": 0.0, "real_play_sec": 0.0, "deaths": 0}

    def _reload_history_totals(self, slug: Optional[str] = None) -> None:
        """Пересчитывает накопленную историю из timeline.jsonl (всей библиотеки или одной игры)."""
        with self._lock:
            live_sids = (
                {tr.jsonl_logger.session_id for tr in self._trackers.values()}
                if self._tracking_running
                else set()
            )
        if slug:
            pair = self._lib.get_game(slug)
            if not pair:
                with self._lock:
                    self._history_totals.pop(slug, None)
                self._annotations_cache.pop(slug, None)
                with self._lock:
                    for k in [k for k in self._analytics_cache if k[0] in (slug, "__global__")]:
                        self._analytics_cache.pop(k, None)
                return
            meta, prof = pair
            total_one = self._compute_single_history_total(meta, prof, live_sids)
            with self._lock:
                self._history_totals[slug] = total_one
            return

        games = self._lib.list_games()
        new_totals: Dict[str, Dict[str, Any]] = {}
        for meta, prof in games:
            new_totals[meta.slug] = self._compute_single_history_total(meta, prof, live_sids)
        with self._lock:
            self._history_totals = new_totals

    def _combined_totals(self, slug: str) -> Dict[str, Any]:
        with self._lock:
            base = dict(self._history_totals.get(slug, {"launched_sec": 0.0, "real_play_sec": 0.0, "deaths": 0}))
            tr = self._tracker_ctrl.get_tracker(slug)
        if tr is not None:
            base["launched_sec"] += tr.accumulator.launched_time
            base["real_play_sec"] += tr.accumulator.real_play_time
            base["deaths"] += tr.accumulator.deaths
        return base

    def _active_annotation_play_sec(
        self,
        slug: str,
        prof: GameProfile,
        ann: Dict[str, Any],
        open_start_str: str,
        tr: Optional[GameTimeTracker],
        is_run: bool,
        now_dt: datetime,
        now_mono: float,
    ) -> float:
        """Возвращает реальное игровое время по активной метке (на паузе, если игра не запущена)."""
        jl = Path(prof.jsonl_log_file) if prof.jsonl_log_file else (self._lib.game_dir(slug) / "timeline.jsonl")
        try:
            mtime_ns = jl.stat().st_mtime_ns if jl.is_file() else 0
        except OSError:
            mtime_ns = 0
        aid = str(ann.get("id") or "")
        segs_sig = json.dumps(ann.get("segments") or ann.get("start") or "", ensure_ascii=False)
        cache_key = f"{slug}:{aid}"
        cached = self._active_ann_base_cache.get(cache_key)
        if cached and cached[0] == mtime_ns and cached[1] == segs_sig:
            base_sec = cached[2]
        else:
            base_sec = 0.0
            if mtime_ns > 0:
                try:
                    inv_map = {prof.process_name: prof.count_inventory_as_play}
                    cut_map = {prof.process_name: prof.count_cutscenes_as_play}
                    cs_map = {
                        prof.process_name: {
                            cs["name"]: bool(cs.get("count_as_play", True))
                            for cs in (prof.custom_states or [])
                            if cs.get("name")
                        }
                    }
                    det = load_annotation_detail(
                        [jl],
                        ann,
                        process_filter=prof.process_name,
                        count_inventory_map=inv_map,
                        count_cutscenes_map=cut_map,
                        custom_states_map=cs_map,
                    )
                    if isinstance(det, dict):
                        base_sec = float(det.get("real_play_sec") or 0.0)
                except (OSError, ValueError, TypeError) as e:
                    boot_log(f"[ANN] Failed to compute active annotation play_sec for {slug}:{aid}: {e}")
                    base_sec = 0.0
            self._active_ann_base_cache[cache_key] = (mtime_ns, segs_sig, base_sec)

        live_add = 0.0
        if is_run and tr is not None and tr.current_state != GameState.NOT_RUNNING:
            st_val = state_str(tr.current_state)
            is_play_state = (
                tr.current_state == GameState.GAMEPLAY
                or (tr.current_state == GameState.INVENTORY and prof.count_inventory_as_play)
                or (tr.current_state == GameState.CUTSCENE and prof.count_cutscenes_as_play)
                or any(
                    cs.get("name") == st_val and bool(cs.get("count_as_play", True))
                    for cs in (prof.custom_states or [])
                )
            )
            if is_play_state and tr._interval_start_mono is not None:
                open_dt = max(0.0, now_mono - tr._interval_start_mono)
                s_dt = _parse_iso_safe(open_start_str)
                if s_dt:
                    ann_open_sec = max(0.0, (now_dt - s_dt).total_seconds())
                    live_add = min(open_dt, ann_open_sec)
                else:
                    live_add = open_dt
        return max(0.0, base_sec + live_add)

    def _start_tracking_internal(self, auto_started: bool = False) -> Dict[str, Any]:
        ok, msg = self._tracker_ctrl.start(auto_started=auto_started)
        return {"ok": ok, "message": msg}

    def _shutdown(self) -> None:
        """Внутренний метод завершения рабочего потока при закрытии окна."""
        self._tracker_ctrl.shutdown()

    def get_bootstrap(self) -> Dict[str, Any]:
        running_procs = self._tracker_ctrl.get_running_procs_fast()
        games_payload = []
        for meta, prof in self._lib.list_games():
            with self._lock:
                tr = self._tracker_ctrl.get_tracker(meta.slug)
            live_st, is_run = compute_live_game_status(prof, tr, self._tracking_running, running_procs)
            comb = self._combined_totals(meta.slug)
            comb["store_playtime_sec"] = effective_store_playtime_sec(meta, comb.get("launched_sec", 0.0))
            games_payload.append({
                "meta": meta.to_dict(),
                "profile": prof.to_dict(),
                "totals": comb,
                "live_state": live_st,
                "is_running": is_run,
                "is_installed": bool(is_run or is_game_installed(meta)),
                "achievements_summary": self._lib.get_achievements_summary(meta.slug),
                "size_label": format_size_bytes(meta.size_bytes),
                "hero_url": self._asset_url(meta.slug, meta.hero_image),
                "icon_url": self._asset_url(meta.slug, meta.icon_image or meta.hero_image),
            })
        return api_ok(
            games=games_payload,
            tracking_running=self._tracking_running,
            tracking_auto_started=self._tracking_auto_started,
            debug_enabled=self._debug_enabled,
            debug_lines=list(self._log_history),
            available_ocr=self._available_ocr,
            live_mark=self._live_mark,
            ui_prefs=load_ui_prefs(),
            network_policy=get_network_policy(),
        )

    def get_live_state(self) -> Dict[str, Any]:
        running_procs = self._tracker_ctrl.get_running_procs_fast()
        states: Dict[str, str] = {}
        totals: Dict[str, Dict[str, Any]] = {}
        running: Dict[str, bool] = {}
        live_sessions: List[Dict[str, Any]] = []
        active_labels: List[Dict[str, Any]] = []
        now_dt = datetime.now()
        now_mono = time.monotonic()

        for meta, prof in self._lib.list_games():
            with self._lock:
                tr = self._tracker_ctrl.get_tracker(meta.slug)
            st_str, is_run = compute_live_game_status(prof, tr, self._tracking_running, running_procs)
            states[meta.slug] = st_str

            comb = self._combined_totals(meta.slug)
            comb["store_playtime_sec"] = effective_store_playtime_sec(meta, comb.get("launched_sec", 0.0))
            totals[meta.slug] = comb
            running[meta.slug] = is_run

            if is_run or (tr is not None and tr.accumulator.launched_time > 0):
                live_sessions.append(build_live_session_payload(meta, prof, tr, is_run, st_str, now_mono))

            for ann in self._load_annotations_cached(meta.slug):
                segs = ann.get("segments")
                is_act = bool(ann.get("active", False))
                open_start_str = ""
                if isinstance(segs, list) and segs:
                    if not segs[-1].get("end"):
                        is_act = True
                        open_start_str = str(segs[-1].get("start") or "")
                elif is_act:
                    open_start_str = str(ann.get("start") or "")
                if is_act:
                    el_sec = self._active_annotation_play_sec(
                        meta.slug, prof, ann, open_start_str, tr, is_run, now_dt, now_mono
                    )
                    active_labels.append({
                        "slug": meta.slug,
                        "game_title": meta.title,
                        "id": str(ann.get("id") or ""),
                        "label": str(ann.get("label") or ""),
                        "parent_id": ann.get("parent_id") or None,
                        "is_test": bool(ann.get("is_test", False)),
                        "is_running": bool(is_run),
                        "start": str(ann.get("start") or open_start_str),
                        "open_start": open_start_str,
                        "segments_count": len(segs) if isinstance(segs, list) and segs else 1,
                        "elapsed_sec": round(el_sec, 1),
                    })

        h_errs, h_overall = INTEGRATION_HEALTH.quick_counts()
        logs: List[str] = []
        while len(logs) < 120:
            try:
                logs.append(self._log_queue.get_nowait())
            except queue.Empty:
                break
        return api_ok(
            tracking_running=self._tracking_running,
            tracking_auto_started=self._tracking_auto_started,
            live_mark=self._live_mark,
            active_labels=active_labels,
            live_sessions=live_sessions,
            states=states,
            totals=totals,
            running=running,
            logs=logs,
            health_error_count=h_errs,
            health_overall=h_overall,
        )


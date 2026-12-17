"""
JS-API мост `LauncherApi` для pywebview (слой launcher).

Собирает доменные миксины:
- `LibraryApiMixin` (`launcher/api_library.py`)
- `LibraryScanApiMixin` (`launcher/api_library_scan.py`)
- `TimelineApiMixin` (`launcher/api_timeline.py`)
- `SessionsApiMixin` (`launcher/api_sessions.py`)
- `AchievementsApiMixin` (`launcher/api_achievements.py`)
- `SystemApiMixin` (`launcher/api_system.py`)

Инварианты:
- Все внутренние атрибуты и служебные методы начинаются с `_`.
- Все публичные методы (без `_`) — только API-методы для фронтенда, возвращающие
  JSON-сериализуемый `dict` с обязательным ключом `"ok": bool`.
"""

from __future__ import annotations

import contextlib
import copy
import json
import queue
import threading
import time
import urllib.parse
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from launcher.api_achievements import AchievementsApiMixin
from launcher.api_helpers import (
    api_err,
    api_from_result,
    api_ok,
    compute_live_game_status,
    effective_store_playtime_sec,
)
from launcher.api_library import LibraryApiMixin
from launcher.api_library_scan import LibraryScanApiMixin
from launcher.api_system import SystemApiMixin
from launcher.api_sessions import SessionsApiMixin
from launcher.api_timeline import TimelineApiMixin
from launcher.config import (
    get_public_network_policy,
    load_network_policy,
    load_ui_prefs,
)
from launcher.process_match import clear_resolve_cache
from launcher.runtime import boot_log
from launcher.status_controller import tracking_action_label
from launcher.tracking_loop import TrackingController, build_live_session_payload
from library.manager import GameLibraryManager
from library.models import GameMeta, format_size_bytes
from library.network import (
    INTEGRATION_HEALTH,
)
from library.scanners import is_game_installed
from tracker.analytics import load_annotation_detail
from tracker.timeline_cache import load_timeline_totals_cached
from tracker.platform_gate import IS_WINDOWS, platform_capabilities
from tracker.engine import GameTimeTracker
from tracker.io_utils import BoundedStatCache, file_stat_sig, has_symlink_in_path, is_unc_or_control_path
from tracker.models import GameProfile
from tracker.state import GameState, state_str
from tracker.timeline_crud import _parse_iso_safe

__all__ = ["LauncherApi"]


class LauncherApi(LibraryApiMixin, LibraryScanApiMixin, TimelineApiMixin, SessionsApiMixin, AchievementsApiMixin, SystemApiMixin):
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
        self._maintenance_active: bool = False
        self._available_ocr: List[str] = []
        self._active_ann_base_cache: BoundedStatCache[str, float] = BoundedStatCache(maxsize=256)
        self._annotations_cache: BoundedStatCache[str, List[Dict[str, Any]]] = BoundedStatCache(
            maxsize=256,
            copy_fn=copy.deepcopy,
        )
        self._analytics_cache: BoundedStatCache[Tuple[Any, ...], Dict[str, Any]] = BoundedStatCache(
            maxsize=32,
            copy_fn=dict,
        )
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

        self._live_games_cache: Optional[List[Tuple[GameMeta, GameProfile]]] = None
        self._live_games_cache_ts: float = 0.0
        self._live_games_dir_sig: Tuple[int, int] = (-1, -1)

        self._tracker_ctrl = TrackingController(
            lib=self._lib,
            lock=self._lock,
            push_log=self._push_log,
            on_history_changed=self._reload_history_totals,
        )

        threading.Thread(target=self._probe_ocr_languages, daemon=True).start()
        threading.Thread(target=self._maybe_run_auto_backup_bg, daemon=True).start()
        load_network_policy(config_path=self._config_path)
        self._reload_history_totals()

    @contextlib.contextmanager
    def _maintenance_guard(
        self,
        *,
        reject_if_tracking: bool = False,
        tracking_msg: str = "Остановите трекинг перед выполнением операции.",
        busy_msg: str = "Другая операция обслуживания уже выполняется.",
        on_acquire: Optional[Callable[[], Any]] = None,
    ):
        """Потокобезопасно резервирует флаг `_maintenance_active` под `self._lock`."""
        acquired = False
        err: Optional[Dict[str, Any]] = None
        acquired_data: Any = None
        with self._lock:
            if reject_if_tracking and (self._tracking_running or self._tracker_ctrl.is_worker_alive()):
                err = api_err(tracking_msg, code="tracking_active")
            elif self._maintenance_active:
                err = api_err(busy_msg, code="maintenance_active")
            elif self._scan_job.get("active") and self._scan_job.get("phase") == "importing":
                err = api_err("Дождитесь завершения импорта игр из сканера.", code="maintenance_active")
            else:
                self._maintenance_active = True
                acquired = True
                if on_acquire is not None:
                    acquired_data = on_acquire()
        try:
            yield acquired, err, acquired_data
        finally:
            if acquired:
                with self._lock:
                    self._maintenance_active = False

    def _maintenance_err_locked(self, **extra_err: Any) -> Optional[Dict[str, Any]]:
        """Проверяет `_maintenance_active` и фазу `importing` (вызывать строго под `self._lock`)."""
        if self._maintenance_active:
            return api_err(
                "Дождитесь завершения обслуживания хранилища или восстановления бэкапа.",
                code="maintenance_active",
                **extra_err,
            )
        if self._scan_job.get("active") and self._scan_job.get("phase") == "importing":
            return api_err(
                "Дождитесь завершения импорта игр из сканера.",
                code="maintenance_active",
                **extra_err,
            )
        return None

    def _reject_if_maintenance(self, **extra_err: Any) -> Optional[Dict[str, Any]]:
        """Возвращает ошибку API, если сейчас выполняется операция обслуживания или бэкапа."""
        with self._lock:
            return self._maintenance_err_locked(**extra_err)

    @contextlib.contextmanager
    def _timeline_write_lock(
        self,
        slug: str,
        *,
        forbid_session_ids: Iterable[str] = (),
    ):
        """Захватывает `self._lock` -> `tr.jsonl_logger.io_lock` и закрывает открытый in-place интервал."""
        forbidden = {str(s or "").strip() for s in forbid_session_ids if str(s or "").strip()}
        with self._lock:
            if (maint_err := self._maintenance_err_locked()):
                yield None, maint_err
                return
            tr = self._tracker_ctrl.get_tracker(slug)
            if tr is not None and forbidden:
                live_sid = str(getattr(tr.jsonl_logger, "session_id", "") or "").strip()
                if live_sid and live_sid in forbidden:
                    yield None, api_err(
                        "Нельзя изменять или удалять активную сессию во время работы игры.",
                        code="session_active",
                    )
                    return
            io_ctx = tr.jsonl_logger.io_lock if tr is not None else contextlib.nullcontext()
            with io_ctx:
                if tr is not None:
                    tr.jsonl_logger.close_in_place_interval()
                yield tr, None

    @property
    def _config_path(self) -> Path:
        return self._lib.app_config_path

    def _require_window(
        self,
        msg: str = "Окно лаунчера недоступно.",
        **extra_err: Any,
    ) -> Optional[Dict[str, Any]]:
        """Единообразно проверяет доступность окна pywebview перед открытием системного диалога."""
        if not self._window or self._webview is None:
            return api_err(msg, **extra_err)
        return None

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
        if val:
            clear_resolve_cache()
            with self._lock:
                self._live_games_cache = None
                self._live_games_cache_ts = 0.0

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
        raw_rel = str(rel_path or "").strip()
        if not raw_rel or is_unc_or_control_path(raw_rel):
            return ""
        gdir = self._lib.game_dir(slug)
        rel_p = Path(raw_rel.replace("\\", "/"))
        if rel_p.is_absolute() or has_symlink_in_path(rel_p, stop_at=gdir):
            return ""
        full = gdir / rel_p
        try:
            full.resolve().relative_to(gdir.resolve())
        except (OSError, ValueError):
            return ""
        if full.is_symlink() or not full.is_file():
            return ""
        try:
            mtime = int(full.stat().st_mtime_ns)
        except OSError:
            return ""
        safe_rel = urllib.parse.quote(raw_rel.replace("\\", "/"), safe="/")
        return f"http://127.0.0.1:{self._asset_port}/games/{urllib.parse.quote(slug)}/{safe_rel}?v={mtime}"

    def _require_game(
        self,
        slug: str,
        not_found_msg: str = "Игра не найдена.",
    ) -> Tuple[Optional[Tuple[Any, Any]], Optional[Dict[str, Any]]]:
        """Единообразно загружает (meta, prof) по slug или возвращает стандартную ошибку API."""
        pair = self._lib.get_game(slug)
        if not pair:
            return None, api_err(not_found_msg)
        return pair, None

    def _invalidate_game_caches(self, slug: Optional[str] = None) -> None:
        """Единообразно сбрасывает кэши меток, активных меток и аналитики (для одной игры или целиком)."""
        with self._lock:
            self._live_games_cache = None
            self._live_games_cache_ts = 0.0
        if slug is None:
            self._annotations_cache.clear()
            self._active_ann_base_cache.clear()
            self._analytics_cache.clear()
            return
        self._annotations_cache.invalidate(slug)
        prefix = f"{slug}:"
        self._active_ann_base_cache.invalidate_where(lambda k: k.startswith(prefix))
        self._analytics_cache.invalidate_where(lambda k: isinstance(k, tuple) and len(k) > 0 and k[0] in (slug, "__global__"))

    def _load_annotations_cached(self, slug: str, *, readonly: bool = False) -> List[Dict[str, Any]]:
        """Читает annotations.json через потокобезопасный BoundedStatCache по (size, mtime_ns)."""
        ann_path = self._lib.game_dir(slug) / "annotations.json"
        sig = file_stat_sig(ann_path)
        return self._annotations_cache.get_or_load(
            slug,
            sig,
            lambda: self._lib.load_annotations(slug) if sig[0] >= 0 else [],
            copy_result=not readonly,
        )

    def _compute_single_history_total(
        self,
        meta: GameMeta,
        prof: GameProfile,
        live_sids: set[str],
    ) -> Dict[str, Any]:
        p = Path(prof.jsonl_log_file)
        if not p.exists():
            return {"launched_sec": 0.0, "real_play_sec": 0.0, "deaths": 0}
        return load_timeline_totals_cached(
            p,
            process_name=prof.process_name,
            process_names=prof.all_process_names(),
            count_inventory=bool(prof.count_inventory_as_play),
            count_cutscenes=bool(prof.count_cutscenes_as_play),
            custom_states=prof.custom_states or [],
            exclude_session_ids=live_sids or None,
            filter_by_process=False,
        )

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
                self._invalidate_game_caches(slug)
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
            acc = tr.accumulator
            if hasattr(acc, "snapshot"):
                snap = acc.snapshot()
                base["launched_sec"] += snap["launched_time"]
                base["real_play_sec"] += snap["real_play_time"]
                base["deaths"] += snap["deaths"]
            else:
                base["launched_sec"] += acc.launched_time
                base["real_play_sec"] += acc.real_play_time
                base["deaths"] += acc.deaths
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
        jl_sig = file_stat_sig(jl)
        aid = str(ann.get("id") or "")
        segs_sig = json.dumps(ann.get("segments") or ann.get("start") or "", ensure_ascii=False)
        cs_sig = tuple(
            sorted((str(c.get("name", "")), bool(c.get("count_as_play", True))) for c in (prof.custom_states or []))
        )
        all_procs = tuple(prof.all_process_names())
        prof_sig = (all_procs, bool(prof.count_inventory_as_play), bool(prof.count_cutscenes_as_play), cs_sig)
        cache_key = f"{slug}:{aid}"
        cache_sig = (jl_sig, segs_sig, prof_sig)

        def _compute_base() -> float:
            if jl_sig[0] < 0:
                return 0.0
            try:
                cs_entry = {
                    cs["name"]: bool(cs.get("count_as_play", True))
                    for cs in (prof.custom_states or [])
                    if cs.get("name")
                }
                inv_map = {slug: prof.count_inventory_as_play, **{pn: prof.count_inventory_as_play for pn in all_procs}}
                cut_map = {slug: prof.count_cutscenes_as_play, **{pn: prof.count_cutscenes_as_play for pn in all_procs}}
                cs_map = {slug: cs_entry, **{pn: cs_entry for pn in all_procs}}
                det = load_annotation_detail(
                    [jl],
                    ann,
                    process_filter=prof.process_name,
                    count_inventory_map=inv_map,
                    count_cutscenes_map=cut_map,
                    custom_states_map=cs_map,
                    process_names=list(all_procs),
                    game_key_by_path={jl: slug},
                    filter_by_process=False,
                )
                if isinstance(det, dict):
                    return float(det.get("real_play_sec") or 0.0)
            except (OSError, ValueError, TypeError) as e:
                boot_log(f"[ANN] Failed to compute active annotation play_sec for {slug}:{aid}: {e}")
            return 0.0

        base_sec = self._active_ann_base_cache.get_or_load(cache_key, cache_sig, _compute_base)

        live_add = 0.0
        if is_run and tr is not None and tr.current_state != GameState.NOT_RUNNING:
            st_val = state_str(tr.current_state)
            is_play_state = (
                tr.current_state == GameState.GAMEPLAY
                or (tr.current_state == GameState.INVENTORY and prof.count_inventory_as_play)
                or (tr.current_state == GameState.CUTSCENE and prof.count_cutscenes_as_play)
                or any(
                    str(cs.get("name") or "").lower() == st_val.lower() and bool(cs.get("count_as_play", True))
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
        with self._lock:
            if (maint_err := self._maintenance_err_locked()):
                return maint_err
            ok, msg = self._tracker_ctrl.start(auto_started=auto_started)
        return api_from_result(ok, msg)

    def _restore_manual_tracking(self) -> Dict[str, Any]:
        """Восстанавливает ручной трекинг при старте приложения без перезаписи app_config.json."""
        return self._start_tracking_internal(auto_started=False)

    def _shutdown(self) -> None:
        """Внутренний метод завершения рабочего потока при закрытии окна."""
        self._tracker_ctrl.shutdown()

    def get_bootstrap(self) -> Dict[str, Any]:
        running_procs = self._tracker_ctrl.get_running_procs_fast()
        games_payload = []
        for meta, prof in self._lib.list_games():
            with self._lock:
                tr = self._tracker_ctrl.get_tracker(meta.slug)
            live_st, is_run = compute_live_game_status(prof, tr, self._tracking_running, running_procs, meta)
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
            tracking_toggle_label=tracking_action_label(
                self._tracking_running,
                auto_started=self._tracking_auto_started,
            ),
            debug_enabled=self._debug_enabled,
            debug_lines=list(self._log_history),
            available_ocr=self._available_ocr,
            ui_prefs=load_ui_prefs(config_path=self._config_path),
            network_policy=get_public_network_policy(),
            platform=platform_capabilities(),
        )

    def _list_games_for_live_state(self, now_mono: float) -> List[Tuple[GameMeta, GameProfile]]:
        """Возвращает список игр для частого опроса get_live_state() без лишних stat()-вызовов на каждый тик."""
        dir_sig = file_stat_sig(self._lib.games_dir)
        with self._lock:
            if (
                self._live_games_cache is not None
                and dir_sig == self._live_games_dir_sig
                and (now_mono - self._live_games_cache_ts) < 5.0
            ):
                return list(self._live_games_cache)
        games = self._lib.list_games()
        with self._lock:
            self._live_games_cache = games
            self._live_games_cache_ts = now_mono
            self._live_games_dir_sig = dir_sig
        return list(games)

    def get_live_state(self) -> Dict[str, Any]:
        running_procs = self._tracker_ctrl.get_running_procs_fast()
        states: Dict[str, str] = {}
        totals: Dict[str, Dict[str, Any]] = {}
        running: Dict[str, bool] = {}
        live_sessions: List[Dict[str, Any]] = []
        active_labels: List[Dict[str, Any]] = []
        now_dt = datetime.now()
        now_mono = time.monotonic()

        for meta, prof in self._list_games_for_live_state(now_mono):
            with self._lock:
                tr = self._tracker_ctrl.get_tracker(meta.slug)
            st_str, is_run = compute_live_game_status(prof, tr, self._tracking_running, running_procs, meta)
            states[meta.slug] = st_str

            comb = self._combined_totals(meta.slug)
            comb["store_playtime_sec"] = effective_store_playtime_sec(meta, comb.get("launched_sec", 0.0))
            totals[meta.slug] = comb
            running[meta.slug] = is_run

            if meta.hidden:
                continue

            tr_launched = 0.0
            if tr is not None:
                acc = tr.accumulator
                tr_launched = float(acc.snapshot()["launched_time"]) if hasattr(acc, "snapshot") else float(acc.launched_time)
            if is_run or tr_launched > 0:
                live_sessions.append(build_live_session_payload(meta, prof, tr, is_run, st_str, now_mono))

            for ann in self._load_annotations_cached(meta.slug, readonly=True):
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
            tracking_toggle_label=tracking_action_label(
                self._tracking_running,
                auto_started=self._tracking_auto_started,
            ),
            active_labels=active_labels,
            live_sessions=live_sessions,
            states=states,
            totals=totals,
            running=running,
            logs=logs,
            health_error_count=h_errs,
            health_overall=h_overall,
        )


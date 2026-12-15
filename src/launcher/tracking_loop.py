"""
Фоновый цикл трекинга игровых процессов для лаунчера (слой launcher).

TrackingController управляет:
- ленивым созданием и финализацией `GameTimeTracker` только для реально запущенных игр;
- ленивой инициализацией DXGI/OCR (`ScreenAnalyzer`) строго в фоновом потоке (инвариант COM STA/MTA);
- автовыключением трекинга после закрытия игр (при автозапуске по кнопке «Играть»);
- кэшированием списка запущенных процессов и сборкой снапшота живой сессии для UI.
"""

from __future__ import annotations

import asyncio
import copy
import threading
import time
import traceback
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from launcher.game_loop import apply_tick_sample, finalize_tracker, run_game_loop
from launcher.launched_time import run_launched_time_loop
from launcher.macos_presence import release_gamepad_monitor
from launcher.process_match import snapshot_running_process_names
from launcher.runtime import boot_log
from library.manager import GameLibraryManager
from library.models import GameMeta
from tracker.capture import ScreenAnalyzer, WindowsSystemProbe
from tracker.platform_gate import SUPPORTS_LIVE_TRACKING
from tracker.debug_log import SESSION_DEBUG_LOG_FILENAME
from tracker.input_patterns import sleep_with_toggle_poll
from tracker.engine import GameTimeTracker
from tracker.models import GameProfile
from tracker.state import GameState, as_play_state, state_str

__all__ = [
    "TrackingController",
    "build_live_session_payload",
    "is_process_freshly_started",
]


def is_process_freshly_started(process_name: str, max_age_sec: float = 35.0) -> bool:
    """Проверяет, был ли процесс запущен не позднее max_age_sec секунд назад."""
    target = (process_name or "").lower()
    if not target or max_age_sec <= 0:
        return False
    now_ts = time.time()
    try:
        import psutil
        for p in psutil.process_iter(["name", "create_time"]):
            nm = (p.info.get("name") or "").lower()
            if nm == target:
                ct = p.info.get("create_time")
                if ct and (now_ts - float(ct)) <= max_age_sec:
                    return True
    except (ImportError, OSError, ValueError):
        pass
    return False


def build_live_session_payload(
    meta: GameMeta,
    prof: GameProfile,
    tr: Optional[GameTimeTracker],
    is_run: bool,
    st_str: str,
    now_mono: float,
) -> Dict[str, Any]:
    """Формирует JSON-словарь живой сессии для раздела «Текущая сессия»."""
    st_str = as_play_state(st_str)
    acc = tr.accumulator if tr is not None else None
    snap = acc.snapshot() if (acc is not None and hasattr(acc, "snapshot")) else None
    if snap is not None:
        sec_map = snap["seconds"]
        timeline_list = snap["timeline"]
        started_at = snap["started_at"]
        deaths_count = snap["deaths"]
        death_events_tail = snap["death_events"][-10:]
    elif acc is not None:
        sec_map = dict(acc.seconds)
        timeline_list = list(acc.timeline)
        started_at = acc.started_at
        deaths_count = int(acc.deaths)
        death_events_tail = list(acc.death_events[-10:])
    else:
        sec_map = {}
        timeline_list = []
        started_at = ""
        deaths_count = 0
        death_events_tail = []

    open_dt = 0.0
    open_state = ""
    open_start_iso = ""
    if (
        tr is not None
        and tr._interval_state not in (None, GameState.NOT_RUNNING)
        and tr._interval_start_mono is not None
    ):
        open_dt = max(0.0, now_mono - tr._interval_start_mono)
        open_state = as_play_state(state_str(tr._interval_state))
        open_start_iso = str(getattr(tr, "_interval_start_iso", "") or "")
        # acc.seconds уже обновляется на каждом тике через tr.accumulator.add(st, dt);
        # не прибавляем open_dt повторно, чтобы не удваивать длительность открытого интервала.

    launched_s = sum(v for k, v in sec_map.items() if k != GameState.NOT_RUNNING.value)
    focused_s = sum(
        v for k, v in sec_map.items()
        if k not in (GameState.NOT_RUNNING.value, GameState.UNFOCUSED.value)
    )
    cs_play_set = {
        str(cs.get("name") or "").strip().lower()
        for cs in (prof.custom_states or [])
        if cs.get("count_as_play") and str(cs.get("name") or "").strip()
    }
    real_s = sec_map.get(GameState.GAMEPLAY.value, 0.0) + sec_map.get(GameState.FOCUSED.value, 0.0)
    if prof.count_inventory_as_play:
        real_s += sec_map.get(GameState.INVENTORY.value, 0.0)
    if prof.count_cutscenes_as_play:
        real_s += sec_map.get(GameState.CUTSCENE.value, 0.0)
    if cs_play_set:
        for st_k, sec_v in sec_map.items():
            if st_k.lower() in cs_play_set:
                real_s += sec_v

    raw_segs: List[Dict[str, Any]] = []
    last_iv_is_open = bool(
        timeline_list
        and open_state
        and open_start_iso
        and str(timeline_list[-1].get("state") or "") == open_state
        and str(timeline_list[-1].get("start") or "") == open_start_iso
    )
    last_idx = len(timeline_list) - 1
    for idx_iv, iv in enumerate(timeline_list):
        st_iv = as_play_state(str(iv.get("state") or ""))
        d_iv = float(iv.get("duration_sec") or 0.0)
        if last_iv_is_open and idx_iv == last_idx:
            d_iv = max(d_iv, open_dt)
        if st_iv and st_iv != GameState.NOT_RUNNING.value and d_iv > 0:
            if raw_segs and raw_segs[-1]["state"] == st_iv:
                raw_segs[-1]["duration_sec"] += d_iv
            else:
                raw_segs.append({"state": st_iv, "duration_sec": d_iv})
    if (not last_iv_is_open) and open_state and open_dt > 0:
        if raw_segs and raw_segs[-1]["state"] == open_state:
            raw_segs[-1]["duration_sec"] += open_dt
        else:
            raw_segs.append({"state": open_state, "duration_sec": open_dt})

    tail = raw_segs[-100:]
    tot_seg = sum(s["duration_sec"] for s in tail) or 1.0
    live_segs: List[Dict[str, Any]] = []
    pct_acc = 0.0
    for idx_s, s in enumerate(tail):
        if idx_s == len(tail) - 1:
            pv = round(max(0.0, 100.0 - pct_acc), 2)
        else:
            pv = round(s["duration_sec"] / tot_seg * 100.0, 2)
            pct_acc += pv
        live_segs.append({"state": s["state"], "duration_sec": round(s["duration_sec"], 1), "pct": pv})

    recent_ivs = []
    for iv in reversed(timeline_list[-12:]):
        row = dict(iv)
        row["state"] = as_play_state(str(row.get("state") or ""))
        recent_ivs.append(row)
    return {
        "slug": meta.slug,
        "title": meta.title,
        "process_name": prof.process_name,
        "session_id": tr.jsonl_logger.session_id if tr is not None else "",
        "is_running": is_run,
        "state": st_str,
        "started_at": started_at,
        "launched_sec": round(launched_s, 1),
        "focused_sec": round(focused_s, 1),
        "real_play_sec": round(real_s, 1),
        "efficiency_pct": round(real_s / launched_s * 100.0, 1) if launched_s > 0 else 0.0,
        "deaths": deaths_count,
        "death_events": death_events_tail,
        "breakdown_sec": {
            k: round(v, 1) for k, v in sec_map.items()
            if v > 0.1 and k != GameState.NOT_RUNNING.value
        },
        "segments": live_segs,
        "recent_intervals": recent_ivs,
        "current_interval_sec": round(open_dt, 1),
        "activity_mode": str(getattr(tr, "current_activity", "unknown") or "unknown") if tr is not None else "unknown",
        "activity_label": str(getattr(tr, "current_activity_label", "") or "") if tr is not None else "",
        "signal_source": str(getattr(tr, "last_signal_source", "") or "") if tr is not None else "",
        "custom_states": list(prof.custom_states or []),
    }


class _WindowsLivePlatform:
    """Тик живого трекинга Windows: фокус окна, DXGI и OCR."""

    def __init__(self, host: TrackingController) -> None:
        self._host = host
        self._probe = WindowsSystemProbe()
        self._screen: Optional[ScreenAnalyzer] = None
        self._seen_any = False
        self._prev_running: Set[str] = set()
        self._fg_proc = ""
        self._bounds: Any = (0, 0, 0, 0)
        self._running_procs: Set[str] = set()
        self._fg_low = ""
        self._fg_title: Optional[str] = None

    def now(self) -> float:
        return time.monotonic()

    def load_games(self) -> Dict[str, GameProfile]:
        dedup: Dict[str, GameProfile] = {}
        seen: Set[Tuple[str, str]] = set()
        for meta, prof in self._host._lib.list_games():
            if not prof.enabled:
                continue
            window_filter = str(getattr(prof, "window_title_filter", "") or "").strip().lower()
            key = (prof.process_name.lower(), window_filter)
            if key in seen:
                continue
            seen.add(key)
            dedup[meta.slug] = prof
        return dedup

    def observe(self, now_m: float) -> None:
        self._fg_proc, self._bounds = self._probe.get_foreground_info()
        running = self._probe.get_running_process_names()
        self._host._last_running_procs = running
        self._host._last_procs_ts = now_m
        self._running_procs = running
        self._fg_low = (self._fg_proc or "").lower()
        self._fg_title = None

    def _foreground_title(self) -> str:
        if self._fg_title is None:
            win_meta = (
                self._probe.get_foreground_window_meta()
                if hasattr(self._probe, "get_foreground_window_meta")
                else {}
            )
            self._fg_title = str(win_meta.get("title") or "") if isinstance(win_meta, dict) else ""
        return self._fg_title

    def running_slugs(self, games: Dict[str, GameProfile]) -> Set[str]:
        with self._host._lock:
            existing = set(self._host.trackers.keys())
        found: Set[str] = set()
        for slug, prof in games.items():
            names = prof.all_process_names()
            if not any(name in self._running_procs or name == self._fg_low for name in names):
                continue
            has_filter = bool(str(getattr(prof, "window_title_filter", "") or "").strip())
            if has_filter and slug not in existing and not prof.matches_window(self._fg_proc, self._foreground_title()):
                continue
            found.add(slug)
        return found

    def prepare(self, running: Set[str]) -> None:
        if not running or self._screen is not None:
            return
        self._screen = ScreenAnalyzer(debug=self._host.debug_enabled, log_callback=self._host._push_log)
        if self._screen._camera_error:
            self._host._push_log(f"[!] DXGI: {self._screen._camera_error}")
        if self._screen._ocr_error:
            self._host._push_log(f"[!] WinRT OCR: {self._screen._ocr_error}")

    def create_tracker(self, slug: str, prof: GameProfile) -> GameTimeTracker:
        fresh_age = max(15.0, float(getattr(prof, "startup_grace_sec", 35.0) or 0.0))
        is_fresh = (
            self._host.auto_started
            or (self._seen_any and slug not in self._prev_running)
            or any(is_process_freshly_started(name, max_age_sec=fresh_age) for name in prof.all_process_names())
        )
        return GameTimeTracker(
            copy.deepcopy(prof),
            debug=self._host.debug_enabled,
            log_callback=self._host._push_log,
            probe=self._probe,
            screen=self._screen,
            fresh_launch=is_fresh,
            session_log_path=self._host._lib.game_dir(slug) / SESSION_DEBUG_LOG_FILENAME,
        )

    async def tick(
        self,
        active: List[Tuple[str, GameTimeTracker]],
        last_states: Dict[str, GameState],
        last_tick_mono: Dict[str, float],
        stop_evt: threading.Event,
    ) -> List[str]:
        if not active:
            return []
        monitors_named = self._probe.get_monitors_with_names()
        if self._screen is not None:
            self._screen.debug = self._host.debug_enabled
        finished: List[str] = []
        for slug, tracker in active:
            if stop_evt.is_set():
                break
            tracker.debug = self._host.debug_enabled
            state = await tracker.step(
                fg_proc=self._fg_proc,
                bounds=self._bounds,
                running_procs=self._running_procs,
                monitors_named=monitors_named,
            )
            dt = apply_tick_sample(
                self._host,
                tracker,
                slug,
                state,
                now_m=self.now(),
                last_states=last_states,
                last_tick_mono=last_tick_mono,
            )
            tracker.accumulator.add_activity(getattr(tracker, "current_activity", "unknown"), dt)
            if state == GameState.NOT_RUNNING:
                finished.append(slug)
        return finished

    def finalize(self, tracker: GameTimeTracker, *, cleanup: bool = False) -> None:
        finalize_tracker(tracker, cleanup=cleanup, errors=(Exception,))

    async def idle(self, running: Set[str]) -> None:
        with self._host._lock:
            probe_intervals = [
                tracker.profile.death_probe_interval_sec
                for tracker in self._host.trackers.values()
                if tracker.is_fast_probe_active
            ]
            tokens: List[str] = []
            for tracker in self._host.trackers.values():
                if hasattr(tracker, "active_toggle_tokens"):
                    for token in tracker.active_toggle_tokens():
                        if token not in tokens:
                            tokens.append(token)
        self._seen_any = True
        self._prev_running = set(running)
        sleep_sec = min(probe_intervals) if probe_intervals else 1.0
        await sleep_with_toggle_poll(
            self._probe,
            max(0.1, min(1.0, sleep_sec)),
            tuple(tokens),
        )


class TrackingController:
    """Управляет фоновым циклом трекинга и активными инстансами GameTimeTracker."""

    def __init__(
        self,
        lib: GameLibraryManager,
        lock: threading.Lock,
        push_log: Callable[[str], None],
        on_history_changed: Callable[[], None],
    ) -> None:
        self._lib = lib
        self._lock = lock
        self._push_log = push_log
        self._on_history_changed = on_history_changed

        self.running: bool = False
        self.auto_started: bool = False
        self.auto_start_ts: float = 0.0
        self.auto_seen_any_game: bool = False
        self.debug_enabled: bool = False
        self.games_dirty: bool = True

        self._stop_event: Optional[threading.Event] = None
        self._worker_thread: Optional[threading.Thread] = None
        self.trackers: Dict[str, GameTimeTracker] = {}

        self._last_running_procs: Set[str] = set()
        self._last_procs_ts: float = 0.0

    def get_running_procs_fast(self) -> Set[str]:
        """Возвращает множество запущенных имён процессов (lower) с кэшем 1.5 с.

        Снимок тот же, что у учёта запуска: на macOS и Linux в нём есть .jar/.dll.
        """
        now = time.monotonic()
        if (now - self._last_procs_ts) < 1.5:
            return self._last_running_procs
        procs = snapshot_running_process_names()
        self._last_running_procs = procs
        self._last_procs_ts = now
        return procs

    def invalidate_procs_cache(self) -> None:
        self._last_procs_ts = 0.0

    def get_tracker(self, slug: str) -> Optional[GameTimeTracker]:
        """Возвращает активный трекер игры (вызывать под self._lock или с учётом состояния)."""
        return self.trackers.get(slug) if self.running else None

    def flush_live_trackers_for_analytics(self) -> None:
        """Сбрасывает открытые интервалы активных трекеров на диск перед чтением аналитики."""
        if not self.running:
            return
        with self._lock:
            active = list(self.trackers.values())
        for tr in active:
            if tr.current_state != GameState.NOT_RUNNING:
                try:
                    tr.flush_open_interval(reopen_same_state=True)
                except OSError as e:
                    boot_log(f"[TRACKER] Failed to flush open interval for {tr.profile.process_name}: {e}")

    def start(self, auto_started: bool = False) -> Tuple[bool, str]:
        """Запускает фоновый поток трекинга."""
        if self.running:
            if not auto_started and self.auto_started:
                self.auto_started = False
                return True, "Трекинг переведён в ручной режим."
            return True, "Трекинг уже запущен."
        games = [(m, p) for m, p in self._lib.list_games() if p.enabled]
        if not games:
            return False, "Нет включённых игр для отслеживания."

        stop_evt = threading.Event()
        self._stop_event = stop_evt
        self.running = True
        self.auto_started = bool(auto_started)
        self.auto_start_ts = time.monotonic()
        self.auto_seen_any_game = False
        self._worker_thread = threading.Thread(
            target=self._run_worker,
            args=(stop_evt,),
            daemon=False,
        )
        self._worker_thread.start()
        if SUPPORTS_LIVE_TRACKING:
            return True, "Трекинг запущен."
        return True, "Учёт времени запуска включён."

    def is_worker_alive(self) -> bool:
        """Возвращает True, если фоновый поток трекинга ещё не завершился."""
        return bool(self._worker_thread is not None and self._worker_thread.is_alive())

    def stop(self) -> Tuple[bool, str]:
        """Останавливает фоновый поток трекинга и дожидается сохранения данных."""
        if not self.running and not self.is_worker_alive():
            return True, "Трекинг остановлен."
        self.shutdown()
        if self.is_worker_alive():
            return False, "Рабочий поток трекинга ещё завершает сохранение данных — повторите попытку через пару секунд."
        with self._lock:
            self.running = False
            self.auto_started = False
            self.auto_seen_any_game = False
        self._on_history_changed()
        return True, "Трекинг остановлен, данные сохранены."

    def shutdown(self) -> None:
        """Сигнализирует рабочему потоку о завершении и ждёт до 3 секунд."""
        if self._stop_event:
            self._stop_event.set()
        if self._worker_thread and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=3.0)

    def _run_worker(self, stop_evt: threading.Event) -> None:
        try:
            if SUPPORTS_LIVE_TRACKING:
                asyncio.run(self._async_loop(stop_evt))
            else:
                asyncio.run(run_launched_time_loop(self, stop_evt))
        except Exception as e:
            tb = traceback.format_exc()
            boot_log(f"WORKER ERROR:\n{tb}")
            self._push_log(f"[!] Ошибка рабочего потока: {e}")
        finally:
            release_gamepad_monitor()
            if self._stop_event is stop_evt:
                self.running = False
                self.auto_started = False
                self.auto_seen_any_game = False
            self._on_history_changed()

    async def _async_loop(self, stop_evt: threading.Event) -> None:
        """Живой трекинг Windows через общий цикл. На остальных ОС worker вызывает run_launched_time_loop."""
        if not SUPPORTS_LIVE_TRACKING:
            return
        await run_game_loop(self, stop_evt, _WindowsLivePlatform(self))

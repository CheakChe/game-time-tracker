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

from launcher.runtime import boot_log
from library.manager import GameLibraryManager
from library.models import GameMeta
from tracker.capture import IS_WINDOWS, ScreenAnalyzer, WindowsSystemProbe
from tracker.engine import GameTimeTracker
from tracker.models import GameProfile
from tracker.state import GameState, state_str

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
    acc = tr.accumulator if tr is not None else None
    sec_map = dict(acc.seconds) if acc is not None else {}
    open_dt = 0.0
    open_state = ""
    if (
        tr is not None
        and tr._interval_state not in (None, GameState.NOT_RUNNING)
        and tr._interval_start_mono is not None
    ):
        open_dt = max(0.0, now_mono - tr._interval_start_mono)
        open_state = state_str(tr._interval_state)
        if open_state:
            sec_map[open_state] = sec_map.get(open_state, 0.0) + open_dt

    launched_s = sum(v for k, v in sec_map.items() if k != GameState.NOT_RUNNING.value)
    focused_s = sum(
        v for k, v in sec_map.items()
        if k not in (GameState.NOT_RUNNING.value, GameState.UNFOCUSED.value)
    )
    cs_play_set = {cs["name"] for cs in (prof.custom_states or []) if cs.get("count_as_play")}
    real_s = sec_map.get(GameState.GAMEPLAY.value, 0.0)
    if prof.count_inventory_as_play:
        real_s += sec_map.get(GameState.INVENTORY.value, 0.0)
    if prof.count_cutscenes_as_play:
        real_s += sec_map.get(GameState.CUTSCENE.value, 0.0)
    for cname in cs_play_set:
        real_s += sec_map.get(cname, 0.0)

    raw_segs: List[Dict[str, Any]] = []
    if acc is not None:
        for iv in acc.timeline:
            st_iv = str(iv.get("state") or "")
            d_iv = float(iv.get("duration_sec") or 0.0)
            if st_iv and st_iv != GameState.NOT_RUNNING.value and d_iv > 0:
                if raw_segs and raw_segs[-1]["state"] == st_iv:
                    raw_segs[-1]["duration_sec"] += d_iv
                else:
                    raw_segs.append({"state": st_iv, "duration_sec": d_iv})
    if open_state and open_dt > 0:
        if raw_segs and raw_segs[-1]["state"] == open_state:
            raw_segs[-1]["duration_sec"] += open_dt
        else:
            raw_segs.append({"state": open_state, "duration_sec": open_dt})

    tot_seg = sum(s["duration_sec"] for s in raw_segs) or 1.0
    tail = raw_segs[-100:]
    live_segs: List[Dict[str, Any]] = []
    pct_acc = 0.0
    for idx_s, s in enumerate(tail):
        if idx_s == len(tail) - 1:
            pv = round(max(0.0, 100.0 - pct_acc), 2)
        else:
            pv = round(s["duration_sec"] / tot_seg * 100.0, 2)
            pct_acc += pv
        live_segs.append({"state": s["state"], "duration_sec": round(s["duration_sec"], 1), "pct": pv})

    recent_ivs = list(acc.timeline[-12:]) if acc is not None else []
    recent_ivs.reverse()
    return {
        "slug": meta.slug,
        "title": meta.title,
        "process_name": prof.process_name,
        "session_id": tr.jsonl_logger.session_id if tr is not None else "",
        "is_running": is_run,
        "state": st_str,
        "started_at": acc.started_at if acc is not None else "",
        "launched_sec": round(launched_s, 1),
        "focused_sec": round(focused_s, 1),
        "real_play_sec": round(real_s, 1),
        "efficiency_pct": round(real_s / launched_s * 100.0, 1) if launched_s > 0 else 0.0,
        "deaths": int(acc.deaths) if acc is not None else 0,
        "death_events": list(acc.death_events[-10:]) if acc is not None else [],
        "breakdown_sec": {
            k: round(v, 1) for k, v in sec_map.items()
            if v > 0.1 and k != GameState.NOT_RUNNING.value
        },
        "segments": live_segs,
        "recent_intervals": recent_ivs,
        "current_interval_sec": round(open_dt, 1),
        "custom_states": list(prof.custom_states or []),
    }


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
        """Возвращает множество запущенных имён процессов (lower) с кэшем 1.5 с."""
        now = time.monotonic()
        if (now - self._last_procs_ts) < 1.5:
            return self._last_running_procs
        procs: Set[str] = set()
        try:
            import psutil
            for p in psutil.process_iter(["name"]):
                nm = p.info.get("name")
                if nm:
                    procs.add(nm.lower())
        except (ImportError, OSError):
            pass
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
        if not IS_WINDOWS:
            return False, "Живой трекинг поддерживается только на Windows."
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
        return True, "Трекинг запущен."

    def stop(self) -> Tuple[bool, str]:
        """Останавливает фоновый поток трекинга и дожидается сохранения данных."""
        if not self.running:
            return True, "Трекинг остановлен."
        self.shutdown()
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
            asyncio.run(self._async_loop(stop_evt))
        except Exception as e:
            tb = traceback.format_exc()
            boot_log(f"WORKER ERROR:\n{tb}")
            self._push_log(f"[!] Ошибка рабочего потока: {e}")
        finally:
            if self._stop_event is stop_evt:
                self.running = False
                self.auto_started = False
                self.auto_seen_any_game = False
            self._on_history_changed()

    async def _async_loop(self, stop_evt: threading.Event) -> None:
        """
        Оптимизированный цикл трекинга:
        - Не читает диск на каждом тике (кэш профилей обновляется по флагу games_dirty или раз в 10 с).
        - Создаёт GameTimeTracker и инициализирует DXGI/OCR лениво только при появлении процесса игры.
        - На каждом тике обновляет tr.accumulator.add(st, dt) для живого счётчика секунд.
        """
        probe = WindowsSystemProbe()
        screen: Optional[ScreenAnalyzer] = None

        cached_games: Dict[str, GameProfile] = {}
        last_lib_refresh = 0.0
        last_states: Dict[str, GameState] = {}
        last_tick_mono: Dict[str, float] = {}
        auto_empty_since: float = 0.0
        seen_any_tick: bool = False
        prev_running_slugs: Set[str] = set()

        try:
            while not stop_evt.is_set():
                now_m = time.monotonic()
                if self.games_dirty or (now_m - last_lib_refresh) >= 10.0:
                    dedup_cached: Dict[str, GameProfile] = {}
                    seen_procs: Set[str] = set()
                    for m, p in self._lib.list_games():
                        if not p.enabled:
                            continue
                        pk = p.process_name.lower()
                        if pk in seen_procs:
                            continue
                        seen_procs.add(pk)
                        dedup_cached[m.slug] = p
                    cached_games = dedup_cached
                    self.games_dirty = False
                    last_lib_refresh = now_m

                fg_proc, bounds = probe.get_foreground_info()
                running_procs = probe.get_running_process_names()
                self._last_running_procs = running_procs
                self._last_procs_ts = now_m
                fg_low = (fg_proc or "").lower()

                running_slugs = {
                    sl for sl, prof in cached_games.items()
                    if prof.process_name.lower() in running_procs or prof.process_name.lower() == fg_low
                }

                if running_slugs and screen is None:
                    screen = ScreenAnalyzer(debug=self.debug_enabled, log_callback=self._push_log)
                    if screen._camera_error:
                        self._push_log(f"[!] DXGI: {screen._camera_error}")
                    if screen._ocr_error:
                        self._push_log(f"[!] WinRT OCR: {screen._ocr_error}")

                removed_any = False
                with self._lock:
                    for sl in list(self.trackers.keys()):
                        if sl not in cached_games:
                            old_tr = self.trackers.pop(sl)
                            old_tr.finalize()
                            last_tick_mono.pop(sl, None)
                            last_states.pop(sl, None)
                            removed_any = True
                    for sl in running_slugs:
                        if sl not in self.trackers:
                            prof = cached_games[sl]
                            fresh_age = max(15.0, float(getattr(prof, "startup_grace_sec", 35.0) or 0.0))
                            is_fresh = (
                                self.auto_started
                                or (seen_any_tick and sl not in prev_running_slugs)
                                or is_process_freshly_started(prof.process_name, max_age_sec=fresh_age)
                            )
                            self.trackers[sl] = GameTimeTracker(
                                copy.deepcopy(prof),
                                debug=self.debug_enabled,
                                log_callback=self._push_log,
                                probe=probe,
                                screen=screen,
                                fresh_launch=is_fresh,
                            )
                            last_tick_mono[sl] = now_m
                    active_items = list(self.trackers.items())

                if active_items:
                    monitors_named = probe.get_monitors_with_names()
                    if screen is not None:
                        screen.debug = self.debug_enabled

                    finished_slugs: List[str] = []
                    for sl, tr in active_items:
                        if stop_evt.is_set():
                            break
                        tr.debug = self.debug_enabled
                        st = await tr.step(
                            fg_proc=fg_proc,
                            bounds=bounds,
                            running_procs=running_procs,
                            monitors_named=monitors_named,
                        )
                        tick_now = time.monotonic()
                        dt = max(0.0, min(5.0, tick_now - last_tick_mono.get(sl, tick_now)))
                        last_tick_mono[sl] = tick_now
                        tr.accumulator.add(st, dt)

                        if last_states.get(sl) != st:
                            last_states[sl] = st
                            self._push_log(f"[{time.strftime('%H:%M:%S')}] {tr.profile.process_name}: {state_str(st)}")

                        if st == GameState.NOT_RUNNING:
                            finished_slugs.append(sl)

                    if finished_slugs:
                        with self._lock:
                            to_close = [self.trackers.pop(sl, None) for sl in finished_slugs]
                        for old_tr in to_close:
                            if old_tr is not None:
                                try:
                                    old_tr.finalize()
                                except Exception as e:
                                    boot_log(f"[TRACKER] finalize error for {old_tr.profile.process_name}: {e}")
                        for sl in finished_slugs:
                            last_tick_mono.pop(sl, None)
                        removed_any = True

                if removed_any:
                    self._on_history_changed()

                if self.auto_started:
                    with self._lock:
                        has_active_trackers = bool(self.trackers)
                    if running_slugs or has_active_trackers:
                        self.auto_seen_any_game = True
                        auto_empty_since = 0.0
                    else:
                        if self.auto_seen_any_game:
                            if auto_empty_since == 0.0:
                                auto_empty_since = now_m
                            elif (now_m - auto_empty_since) >= 3.0:
                                self._push_log(f"[{time.strftime('%H:%M:%S')}] Все игры закрыты — автотрекинг остановлен.")
                                boot_log("[TRACKER] Auto-stopped: all games closed")
                                break
                        elif (now_m - self.auto_start_ts) >= 90.0:
                            self._push_log(f"[{time.strftime('%H:%M:%S')}] Игра не запустилась за 90с — автотрекинг остановлен.")
                            boot_log("[TRACKER] Auto-stopped: game did not appear within 90s")
                            break

                with self._lock:
                    probe_intervals = [
                        tr.profile.death_probe_interval_sec
                        for tr in self.trackers.values()
                        if tr.is_fast_probe_active
                    ]
                seen_any_tick = True
                prev_running_slugs = set(running_slugs)
                sleep_sec = min(probe_intervals) if probe_intervals else 1.0
                await asyncio.sleep(max(0.1, min(1.0, sleep_sec)))
        finally:
            with self._lock:
                to_fin = list(self.trackers.values())
                self.trackers.clear()
            for tr in to_fin:
                try:
                    tr.finalize()
                except Exception as e:
                    boot_log(f"[TRACKER] final cleanup error for {tr.profile.process_name}: {e}")

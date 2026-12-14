"""Учёт времени запуска процесса на macOS и Linux.

Цикл не снимает экран и не вызывает OCR. Живой трекинг Windows остаётся
в TrackingController._async_loop. На macOS дополнительно отмечается передний
план и простой: это «в фокусе», без чистой игры.

Автозапуск по кнопке «Играть» останавливается сам: 90 с, если процесс так и
не появился, и 3 с после закрытия всех игр. Ручной учёт крутится, пока его
не остановят. Тем же правилом пользуется Windows-цикл.
"""

from __future__ import annotations

import asyncio
import copy
import threading
import time
from typing import Dict, List, Optional, Protocol, Set, Tuple

from launcher.macos_presence import current_presence
from launcher.process_match import runtime_match_profile
from launcher.runtime import boot_log
from library.manager import GameLibraryManager
from tracker.debug_log import SESSION_DEBUG_LOG_FILENAME
from tracker.engine import GameTimeTracker
from tracker.models import GameProfile
from tracker.state import GameState, state_str
from tracker.system_probe import PosixProcessProbe

__all__ = ["advance_auto_stop", "run_launched_time_loop"]

# Пауза после закрытия всех игр и ожидание первого процесса при автозапуске.
_AUTO_EMPTY_GRACE_SEC = 3.0
_AUTO_START_TIMEOUT_SEC = 90.0


class _NoScreenCapture:
    """Заглушка захвата: учёт запуска не читает кадр и не поднимает DXGI."""

    def __init__(self) -> None:
        self._log_cb: Optional[object] = None
        self.debug = False


class _LaunchedHost(Protocol):
    """Поля TrackingController, которые нужны учёту запуска."""

    games_dirty: bool
    debug_enabled: bool
    trackers: Dict[str, GameTimeTracker]
    _lock: threading.Lock
    _lib: GameLibraryManager
    _last_running_procs: Set[str]
    _last_procs_ts: float
    auto_started: bool
    auto_seen_any_game: bool
    auto_start_ts: float

    def _push_log(self, message: str) -> None:
        """Пишет строку в журнал лаунчера."""

    def _on_history_changed(self) -> None:
        """Сообщает UI, что журнал сессий изменился."""


def _enabled_games(host: _LaunchedHost) -> Dict[str, GameProfile]:
    """Включённые профили с именами для матчинга. Одна игра — один slug.

    Общий рантайм (две версии Minecraft с client.jar) не выкидывает вторую игру.
    """
    cached: Dict[str, GameProfile] = {}
    for meta, prof in host._lib.list_games():
        if not prof.enabled:
            continue
        slug = str(getattr(meta, "slug", "") or "").strip()
        if not slug or slug in cached:
            continue
        cached[slug] = runtime_match_profile(meta, prof)
    return cached


def advance_auto_stop(
    host: _LaunchedHost,
    *,
    now_m: float,
    running_slugs: Set[str],
    empty_since: float,
) -> Tuple[float, bool]:
    """Шаг автоостановки. Второй элемент True — выйти из цикла учёта.

    Пока виден процесс или живой трекер, таймер сбрасывается. После этого
    3 с без игр останавливают учёт. Если с автозапуска так и не появилась
    ни одна игра, остановка через 90 с. Ручной режим ничего не меняет.
    """
    if not host.auto_started:
        return empty_since, False
    with host._lock:
        has_games = bool(running_slugs or host.trackers)
    if has_games:
        host.auto_seen_any_game = True
        return 0.0, False
    if host.auto_seen_any_game:
        if empty_since == 0.0:
            return now_m, False
        if (now_m - empty_since) >= _AUTO_EMPTY_GRACE_SEC:
            host._push_log(f"[{time.strftime('%H:%M:%S')}] Все игры закрыты — автотрекинг остановлен.")
            boot_log("[TRACKER] Auto-stopped: all games closed")
            return empty_since, True
        return empty_since, False
    if (now_m - host.auto_start_ts) >= _AUTO_START_TIMEOUT_SEC:
        host._push_log(f"[{time.strftime('%H:%M:%S')}] Игра не запустилась за 90с — автотрекинг остановлен.")
        boot_log("[TRACKER] Auto-stopped: game did not appear within 90s")
        return empty_since, True
    return empty_since, False


async def run_launched_time_loop(host: _LaunchedHost, stop_evt: threading.Event) -> None:
    """Пишет интервалы, пока процесс включённой игры есть в списке процессов."""
    probe = PosixProcessProbe()
    screen = _NoScreenCapture()
    cached_games: Dict[str, GameProfile] = {}
    last_lib_refresh = 0.0
    last_states: Dict[str, GameState] = {}
    last_tick_mono: Dict[str, float] = {}
    auto_empty_since = 0.0

    try:
        while not stop_evt.is_set():
            now_m = time.monotonic()
            if host.games_dirty or (now_m - last_lib_refresh) >= 10.0:
                cached_games = _enabled_games(host)
                host.games_dirty = False
                last_lib_refresh = now_m

            running_procs = probe.get_running_process_names()
            host._last_running_procs = running_procs
            host._last_procs_ts = now_m

            running_slugs = {
                slug
                for slug, prof in cached_games.items()
                if any(name in running_procs for name in prof.all_process_names())
            }
            removed_any = _sync_launched_trackers(
                host, cached_games, running_slugs, probe, screen, last_states, last_tick_mono, now_m
            )
            if await _tick_launched_trackers(host, stop_evt, running_procs, last_states, last_tick_mono):
                removed_any = True
            if removed_any:
                host._on_history_changed()
            auto_empty_since, auto_stop = advance_auto_stop(
                host,
                now_m=now_m,
                running_slugs=running_slugs,
                empty_since=auto_empty_since,
            )
            if auto_stop:
                break
            await asyncio.sleep(1.0)
    finally:
        with host._lock:
            to_fin = list(host.trackers.values())
            host.trackers.clear()
        for tracker in to_fin:
            _finalize_tracker(tracker)


def _sync_launched_trackers(
    host: _LaunchedHost,
    cached_games: Dict[str, GameProfile],
    running_slugs: Set[str],
    probe: PosixProcessProbe,
    screen: _NoScreenCapture,
    last_states: Dict[str, GameState],
    last_tick_mono: Dict[str, float],
    now_m: float,
) -> bool:
    """Создаёт трекеры запущенных игр и закрывает удалённые из библиотеки."""
    removed_any = False
    removed: List[GameTimeTracker] = []
    with host._lock:
        for slug in list(host.trackers.keys()):
            if slug not in cached_games:
                removed.append(host.trackers.pop(slug))
                last_tick_mono.pop(slug, None)
                last_states.pop(slug, None)
                removed_any = True
        for slug in running_slugs:
            if slug in host.trackers:
                continue
            prof = copy.deepcopy(cached_games[slug])
            prof.window_title_filter = ""
            prof.checkpoint_interval_sec = 15.0
            host.trackers[slug] = GameTimeTracker(
                prof,
                debug=host.debug_enabled,
                log_callback=host._push_log,
                probe=probe,  # type: ignore[arg-type]
                screen=screen,  # type: ignore[arg-type]
                session_log_path=host._lib.game_dir(slug) / SESSION_DEBUG_LOG_FILENAME,
            )
            last_tick_mono[slug] = now_m
    for old_tracker in removed:
        _finalize_tracker(old_tracker)
    return removed_any


async def _tick_launched_trackers(
    host: _LaunchedHost,
    stop_evt: threading.Event,
    running_procs: Set[str],
    last_states: Dict[str, GameState],
    last_tick_mono: Dict[str, float],
) -> bool:
    """Один тик. На macOS метка фокуса передаётся в step и не пишет поле на трекер."""
    with host._lock:
        active: List[Tuple[str, GameTimeTracker]] = list(host.trackers.items())
    finished: List[str] = []
    for slug, tracker in active:
        if stop_evt.is_set():
            break
        tracker.debug = host.debug_enabled
        state = await tracker.step(
            fg_proc="",
            bounds=(0, 0, 0, 0),
            running_procs=running_procs,
            presence=current_presence(
                tracker.profile.all_process_names(),
                running_procs,
                float(tracker.profile.idle_timeout_sec),
            ),
        )
        tick_now = time.monotonic()
        dt = max(0.0, min(5.0, tick_now - last_tick_mono.get(slug, tick_now)))
        last_tick_mono[slug] = tick_now
        tracker.accumulator.add(state, dt)
        if last_states.get(slug) != state:
            last_states[slug] = state
            host._push_log(f"[{time.strftime('%H:%M:%S')}] {tracker.profile.process_name}: {state_str(state)}")
        if state == GameState.NOT_RUNNING:
            finished.append(slug)
    if not finished:
        return False
    with host._lock:
        to_close = [host.trackers.pop(slug, None) for slug in finished]
    for old_tracker in to_close:
        if old_tracker is not None:
            _finalize_tracker(old_tracker)
    for slug in finished:
        last_tick_mono.pop(slug, None)
    return True


def _finalize_tracker(tracker: GameTimeTracker) -> None:
    """Закрывает интервал. Ошибка записи не останавливает учёт остальных игр."""
    try:
        tracker.finalize()
    except OSError as exc:
        boot_log(f"[TRACKER] finalize error for {tracker.profile.process_name}: {exc}")

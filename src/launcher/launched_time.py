"""Учёт времени запуска процесса на macOS и Linux.

Цикл не снимает экран и не вызывает OCR. Живой трекинг Windows остаётся
в TrackingController._async_loop. На macOS дополнительно отмечается передний
план и простой: это «в фокусе», без чистой игры.
"""

from __future__ import annotations

import asyncio
import copy
import threading
import time
from typing import Dict, List, Optional, Protocol, Set, Tuple

from launcher.macos_presence import current_presence
from launcher.runtime import boot_log
from library.manager import GameLibraryManager
from library.scanners.fs_probe import macos_launch_process_names
from tracker.debug_log import SESSION_DEBUG_LOG_FILENAME
from tracker.engine import GameTimeTracker
from tracker.models import GameProfile
from tracker.platform_gate import IS_MACOS
from tracker.state import GameState, state_str
from tracker.system_probe import PosixProcessProbe

__all__ = ["run_launched_time_loop"]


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

    def _push_log(self, message: str) -> None:
        """Пишет строку в журнал лаунчера."""

    def _on_history_changed(self) -> None:
        """Сообщает UI, что журнал сессий изменился."""


def _drop_stored_process_name(name: str) -> bool:
    """Старое имя .exe/.app или лаунчера не должно совпадать с чужим процессом."""
    low = str(name or "").strip().lower()
    if low.endswith((".exe", ".app", ".bat", ".cmd")):
        return True
    return low in {"launcher", "java", "javaw"} or low.endswith("-launcher") or low.endswith(" launcher")


def _profile_with_macos_names(meta: object, prof: GameProfile) -> GameProfile:
    """Подменяет .exe / имя .app / лаунчер на процесс игры. Файл профиля не меняется."""
    names = macos_launch_process_names(
        str(getattr(meta, "install_dir", "") or ""),
        str(getattr(meta, "executable_path", "") or ""),
        prof.process_name,
    )
    if not names:
        return prof
    updated = copy.copy(prof)
    updated.process_names = list(prof.process_names or [])
    old = str(prof.process_name or "").strip()
    primary = names[0]
    if primary.lower() != old.lower():
        updated.process_name = primary
        if old and not _drop_stored_process_name(old) and old.lower() not in {n.lower() for n in updated.process_names}:
            updated.process_names.insert(0, old)
    known = {n.lower() for n in updated.all_process_names()}
    for name in names:
        if name.lower() not in known:
            updated.process_names.append(name)
            known.add(name.lower())
    return updated


def _enabled_games(host: _LaunchedHost) -> Dict[str, GameProfile]:
    """Возвращает включённые профили. Один process_name — одна игра."""
    cached: Dict[str, GameProfile] = {}
    seen_proc: Set[str] = set()
    for meta, prof in host._lib.list_games():
        if not prof.enabled:
            continue
        if IS_MACOS:
            prof = _profile_with_macos_names(meta, prof)
        key = str(prof.process_name or "").strip().lower()
        if not key or key in seen_proc:
            continue
        seen_proc.add(key)
        cached[meta.slug] = prof
    return cached


async def run_launched_time_loop(host: _LaunchedHost, stop_evt: threading.Event) -> None:
    """Пишет интервалы, пока процесс включённой игры есть в списке процессов."""
    probe = PosixProcessProbe()
    screen = _NoScreenCapture()
    cached_games: Dict[str, GameProfile] = {}
    last_lib_refresh = 0.0
    last_states: Dict[str, GameState] = {}
    last_tick_mono: Dict[str, float] = {}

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
    """Один тик. На macOS метка фокуса ставится до step, без входа в захват экрана."""
    with host._lock:
        active: List[Tuple[str, GameTimeTracker]] = list(host.trackers.items())
    finished: List[str] = []
    for slug, tracker in active:
        if stop_evt.is_set():
            break
        tracker.debug = host.debug_enabled
        tracker._presence = current_presence(
            tracker.profile.all_process_names(),
            running_procs,
            float(tracker.profile.idle_timeout_sec),
        )
        state = await tracker.step(fg_proc="", bounds=(0, 0, 0, 0), running_procs=running_procs)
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

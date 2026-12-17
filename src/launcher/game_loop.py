"""Общий каркас цикла трекинга (слой launcher).

Windows снимает фокус, DXGI и OCR. macOS и Linux учитывают запущенный процесс.
Платформенный тик передаётся в run_game_loop: выбор игр, шаг трекера и пауза.
"""

from __future__ import annotations

import threading
import time
from typing import Dict, List, Protocol, Set, Tuple, Type

from launcher.runtime import boot_log
from library.manager import GameLibraryManager
from tracker.engine import GameTimeTracker
from tracker.models import GameProfile
from tracker.state import GameState, state_str

__all__ = [
    "GameLoopHost",
    "advance_auto_stop",
    "apply_tick_sample",
    "finalize_tracker",
    "run_game_loop",
]

# Пауза после закрытия всех игр и ожидание первого процесса при автозапуске.
_AUTO_EMPTY_GRACE_SEC = 3.0
_AUTO_START_TIMEOUT_SEC = 90.0


class GameLoopHost(Protocol):
    """Поля контроллера, которые нужны общему циклу и обоим платформенным тикам."""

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


class GameLoopPlatform(Protocol):
    """Платформенный тик: Windows live или учёт запуска POSIX."""

    def now(self) -> float:
        """Монотонные часы этого тика."""

    def load_games(self) -> Dict[str, GameProfile]:
        """Включённые профили. Ключ — slug."""

    def observe(self, now_m: float) -> None:
        """Снимает процессы и фокус и кладёт снимок на хост."""

    def running_slugs(self, games: Dict[str, GameProfile]) -> Set[str]:
        """Slug игр, которые сейчас запущены."""

    def prepare(self, running: Set[str]) -> None:
        """Готовит захват экрана, если платформе он нужен."""

    def create_tracker(self, slug: str, prof: GameProfile) -> GameTimeTracker:
        """Создаёт трекер для только что появившейся игры."""

    async def tick(
        self,
        active: List[Tuple[str, GameTimeTracker]],
        last_states: Dict[str, GameState],
        last_tick_mono: Dict[str, float],
        stop_evt: threading.Event,
    ) -> List[str]:
        """Шаг по активным трекерам. Возвращает slug, которые уже не запущены."""

    def finalize(self, tracker: GameTimeTracker, *, cleanup: bool = False) -> None:
        """Закрывает интервал. Ошибка записи не останавливает остальные игры."""

    async def idle(self, running: Set[str]) -> None:
        """Пауза до следующего тика."""


def advance_auto_stop(
    host: GameLoopHost,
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


def apply_tick_sample(
    host: GameLoopHost,
    tracker: GameTimeTracker,
    slug: str,
    state: GameState,
    *,
    now_m: float,
    last_states: Dict[str, GameState],
    last_tick_mono: Dict[str, float],
) -> float:
    """Добавляет dt в аккумулятор и пишет в журнал смену состояния."""
    dt = max(0.0, min(5.0, now_m - last_tick_mono.get(slug, now_m)))
    last_tick_mono[slug] = now_m
    tracker.accumulator.add(state, dt)
    if last_states.get(slug) != state:
        last_states[slug] = state
        host._push_log(f"[{time.strftime('%H:%M:%S')}] {tracker.profile.process_name}: {state_str(state)}")
    return dt


def finalize_tracker(
    tracker: GameTimeTracker,
    *,
    cleanup: bool,
    errors: Tuple[Type[BaseException], ...],
) -> None:
    """Закрывает интервал. Ошибка записи не останавливает учёт остальных игр."""
    try:
        tracker.finalize()
    except errors as exc:
        kind = "final cleanup error" if cleanup else "finalize error"
        boot_log(f"[TRACKER] {kind} for {tracker.profile.process_name}: {exc}")


async def run_game_loop(
    host: GameLoopHost,
    stop_evt: threading.Event,
    platform: GameLoopPlatform,
) -> None:
    """Один цикл: кэш игр раз в 10 с, синхронизация трекеров, тик, автоостановка."""
    cached_games: Dict[str, GameProfile] = {}
    last_lib_refresh = 0.0
    last_states: Dict[str, GameState] = {}
    last_tick_mono: Dict[str, float] = {}
    auto_empty_since = 0.0
    try:
        while not stop_evt.is_set():
            now_m = platform.now()
            if host.games_dirty or (now_m - last_lib_refresh) >= 10.0:
                cached_games = platform.load_games()
                host.games_dirty = False
                last_lib_refresh = now_m

            platform.observe(now_m)
            running_slugs = platform.running_slugs(cached_games)
            platform.prepare(running_slugs)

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
                    host.trackers[slug] = platform.create_tracker(slug, cached_games[slug])
                    last_tick_mono[slug] = now_m
                active = list(host.trackers.items())

            for old in removed:
                platform.finalize(old)
            finished = await platform.tick(active, last_states, last_tick_mono, stop_evt)
            if finished:
                with host._lock:
                    to_close = [host.trackers.pop(slug, None) for slug in finished]
                for old in to_close:
                    if old is not None:
                        platform.finalize(old)
                for slug in finished:
                    last_tick_mono.pop(slug, None)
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
            await platform.idle(running_slugs)
    finally:
        with host._lock:
            to_fin = list(host.trackers.values())
            host.trackers.clear()
        for tracker in to_fin:
            platform.finalize(tracker, cleanup=True)

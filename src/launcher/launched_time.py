"""Учёт времени запуска процесса на macOS и Linux.

Каркас цикла общий с живым трекингом Windows (`game_loop.run_game_loop`).
Здесь только платформенный тик: без захвата экрана и без OCR. На macOS
передний план пишется как GAMEPLAY, простой клавиатуры, мыши и геймпада — как AFK.
Снимок переднего плана один на тик. Quartz и HID читаются только у игры
на переднем плане, поэтому свёрнутая игра чужой геймпад в AFK не берёт.

Автозапуск по кнопке «Играть» останавливается сам: 90 с, если процесс так и
не появился, и 3 с после закрытия всех игр. Ручной учёт крутится, пока его
не остановят. Тем же правилом пользуется Windows-цикл.
"""

from __future__ import annotations

import asyncio
import copy
import threading
import time
from typing import Dict, List, Optional, Set, Tuple

from launcher.game_loop import (
    GameLoopHost,
    advance_auto_stop,
    apply_tick_sample,
    finalize_tracker,
    run_game_loop,
)
from launcher.macos_presence import current_presence, frontmost_snapshot
from launcher.process_match import runtime_match_profile
from tracker.debug_log import SESSION_DEBUG_LOG_FILENAME
from tracker.engine import GameTimeTracker
from tracker.models import GameProfile
from tracker.state import GameState
from tracker.system_probe import PosixProcessProbe, process_names_match

__all__ = ["advance_auto_stop", "run_launched_time_loop"]


class _NoScreenCapture:
    """Заглушка захвата: учёт запуска не читает кадр и не поднимает DXGI."""

    def __init__(self) -> None:
        self._log_cb: Optional[object] = None
        self.debug = False


def _enabled_games(host: GameLoopHost) -> Dict[str, GameProfile]:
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


class _LaunchedTimePlatform:
    """Тик учёта запуска: список процессов и метка фокуса, без DXGI."""

    def __init__(self, host: GameLoopHost) -> None:
        self._host = host
        self._probe = PosixProcessProbe()
        self._screen = _NoScreenCapture()
        self._running: Set[str] = set()
        self._front_name = ""
        self._front_markers: Set[str] = set()

    def now(self) -> float:
        return time.monotonic()

    def load_games(self) -> Dict[str, GameProfile]:
        return _enabled_games(self._host)

    def observe(self, now_m: float) -> None:
        """Процессы и передний план. AppKit и cmdline читаются один раз на тик."""
        running = self._probe.get_running_process_names()
        self._running = running
        self._host._last_running_procs = running
        self._host._last_procs_ts = now_m
        self._front_name, self._front_markers = frontmost_snapshot()

    def running_slugs(self, games: Dict[str, GameProfile]) -> Set[str]:
        """Slug игр, чей процесс или jar/dll сейчас запущен.

        Хвост пути важнее общего basename: вторая версия с тем же client.jar
        трекер не получает.
        """
        return {
            slug
            for slug, prof in games.items()
            if process_names_match(prof.all_process_names(), self._running)
        }

    def prepare(self, _running: Set[str]) -> None:
        """Захват экрана учёту запуска не нужен."""

    def create_tracker(self, slug: str, prof: GameProfile) -> GameTimeTracker:
        fresh = copy.deepcopy(prof)
        fresh.window_title_filter = ""
        fresh.checkpoint_interval_sec = 15.0
        return GameTimeTracker(
            fresh,
            debug=self._host.debug_enabled,
            log_callback=self._host._push_log,
            probe=self._probe,  # type: ignore[arg-type]
            screen=self._screen,  # type: ignore[arg-type]
            session_log_path=self._host._lib.game_dir(slug) / SESSION_DEBUG_LOG_FILENAME,
        )

    async def tick(
        self,
        active: List[Tuple[str, GameTimeTracker]],
        last_states: Dict[str, GameState],
        last_tick_mono: Dict[str, float],
        stop_evt: threading.Event,
    ) -> List[str]:
        finished: List[str] = []
        front = (self._front_name, self._front_markers)
        for slug, tracker in active:
            if stop_evt.is_set():
                break
            tracker.debug = self._host.debug_enabled
            state = await tracker.step(
                fg_proc="",
                bounds=(0, 0, 0, 0),
                running_procs=self._running,
                presence=current_presence(
                    tracker.profile.all_process_names(),
                    self._running,
                    float(tracker.profile.idle_timeout_sec),
                    stick_deadzone=int(tracker.profile.gamepad_stick_deadzone),
                    trigger_deadzone=int(tracker.profile.gamepad_trigger_deadzone),
                    front=front,
                ),
            )
            apply_tick_sample(
                self._host,
                tracker,
                slug,
                state,
                now_m=self.now(),
                last_states=last_states,
                last_tick_mono=last_tick_mono,
            )
            if state == GameState.NOT_RUNNING:
                finished.append(slug)
        return finished

    def finalize(self, tracker: GameTimeTracker, *, cleanup: bool = False) -> None:
        finalize_tracker(tracker, cleanup=cleanup, errors=(OSError,))

    async def idle(self, _running: Set[str]) -> None:
        await asyncio.sleep(1.0)


async def run_launched_time_loop(host: GameLoopHost, stop_evt: threading.Event) -> None:
    """Пишет интервалы, пока процесс включённой игры есть в списке процессов."""
    await run_game_loop(host, stop_evt, _LaunchedTimePlatform(host))

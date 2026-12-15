"""Движок трекинга игровой сессии GameTimeTracker и CLI-точка входа (слой tracker)."""

from __future__ import annotations

import argparse
import asyncio
import json
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .capture import ScreenAnalyzer, WindowsSystemProbe
from .classifier import StateDebouncer, TextStateClassifier
from .debug_log import SessionDebugLogger
from .engine_tick import EngineTickMixin
from .input_patterns import InputPatternClassifier, sleep_with_toggle_poll
from .io_utils import atomic_write_json
from .models import GameProfile
from .presence import presence_reason, presence_state
from .system_probe import process_names_match
from .signals import GameLogTailer
from .state import GameState, state_str
from .storage import JsonlSessionLogger, TimeAccumulator
from .timeline_crud import now_iso

__all__ = [
    "GameTimeTracker",
    "parse_args",
    "main",
]


class GameTimeTracker(EngineTickMixin):
    """Трекер одной игры (используется и в CLI, и внутри лаунчера).

    Сбор сигналов тика, OCR и выбор итогового состояния — EngineTickMixin.
    """

    def __init__(
        self,
        profile: GameProfile,
        debug: bool = False,
        probe: Optional[WindowsSystemProbe] = None,
        screen: Optional[ScreenAnalyzer] = None,
        log_callback: Optional[Callable[[str], None]] = None,
        fresh_launch: bool = False,
        session_log_path: Optional[Path] = None,
    ):
        self.profile = profile
        self.debug = debug
        self._log_cb = log_callback
        self.session_debug_logger = SessionDebugLogger(session_log_path)
        self.probe = probe or WindowsSystemProbe(
            stick_deadzone=profile.gamepad_stick_deadzone,
            trigger_deadzone=profile.gamepad_trigger_deadzone,
        )
        self.screen = screen or ScreenAnalyzer(debug=debug, log_callback=self._log_cb)
        if self._log_cb is not None and getattr(self.screen, "_log_cb", None) is None:
            self.screen._log_cb = self._log_cb
        self.classifier = TextStateClassifier(
            profile.keywords,
            death_enabled=profile.death_tracking_enabled,
            custom_states=profile.custom_states,
        )
        self.input_classifier = InputPatternClassifier(profile.input_profile)
        self.log_tailer = GameLogTailer(profile.log_watch)

        self.visual_debouncer = StateDebouncer(initial=None, required_ticks=profile.debounce_ticks)
        self.state_debouncer = StateDebouncer(initial=GameState.NOT_RUNNING, required_ticks=profile.debounce_ticks)
        self.accumulator = TimeAccumulator(profile)

        jsonl_path = self._resolve_jsonl_path(profile)
        self.jsonl_logger = JsonlSessionLogger(
            jsonl_path,
            profile.process_name,
            error_callback=self._log,
        )
        self.jsonl_logger.log_event("tracking_started")

        self._last_ocr_ts: float = 0.0
        self._prev_cursor_visible: Optional[bool] = None
        self._prev_dark_screen: bool = False
        self._dark_since: Optional[float] = None
        self._motion_window: deque = deque(maxlen=12)
        self._letterbox_window: deque = deque(maxlen=4)
        self._cutscene_latched: bool = False
        self._cutscene_latch_ts: float = -1e9
        self._last_cutscene_ts: float = -1e9
        self._cutscene_active_input_since: Optional[float] = None
        self._last_ocr_has_text: bool = False
        self._death_probe_until: float = 0.0
        self._death_probe_bright_since: Optional[float] = None
        self._just_focused: bool = True
        self._prev_cursor_clipped: Optional[bool] = None
        self._last_ocr_phash: Optional[int] = None
        self._phash_skip_streak: int = 0
        self.current_state: GameState = GameState.NOT_RUNNING
        self.current_activity: str = "unknown"
        self.current_activity_label: str = ""
        self.last_signal_source: str = ""
        self.last_decision_reason: str = ""
        self._uipi_checked_pid: int = 0
        self._uipi_blocked: bool = False
        self._last_ocr_diag: Dict[str, Any] = {
            "status": "idle",
            "trigger": "",
            "raw": None,
            "stable": None,
            "matched": "",
            "preview": "",
        }
        self._last_debug_trace_sig: Any = None
        self._last_debug_trace_ts: float = -1e9

        # Таймлайн текущего открытого интервала
        self._interval_id: Optional[str] = None
        self._interval_state: Optional[GameState] = None
        self._interval_start_iso: Optional[str] = None
        self._interval_start_mono: Optional[float] = None
        self._last_checkpoint_mono: float = 0.0
        self._was_game_running: bool = False
        self._saw_not_running: bool = bool(fresh_launch)
        self._awaiting_first_menu: bool = False
        self._startup_ts: float = 0.0

        # Учёт смертей (edge-trigger + cooldown, сохраняется при Alt-Tab)
        self._last_death_ts: float = -1e9
        self._last_death_match: str = ""
        self._in_death_screen: bool = False
        self._finalized: bool = False
        self._last_debug_skip_ts: float = -1e9
        self._last_debug_skip_reason: str = ""

    @staticmethod
    def _resolve_jsonl_path(profile: GameProfile) -> Optional[Path]:
        if profile.jsonl_log_file:
            return Path(profile.jsonl_log_file)
        if profile.output_file:
            return Path(profile.output_file).with_suffix(".jsonl")
        return None

    def _log(self, msg: str) -> None:
        self.session_debug_logger.write_line(msg)
        if self._log_cb:
            try:
                self._log_cb(msg)
                return
            except Exception:
                # Фолбэк на print, чтобы сбой колбэка не прерывал тик трекера
                pass
        print(msg)

    def _log_debug_skip(self, reason: str, min_interval: float = 5.0) -> None:
        if not self.debug:
            return
        now_m = time.monotonic()
        if reason != self._last_debug_skip_reason or (now_m - self._last_debug_skip_ts) >= min_interval:
            self._last_debug_skip_reason = reason
            self._last_debug_skip_ts = now_m
            self._log(f"[{time.strftime('%H:%M:%S')}] [DEBUG] {self.profile.process_name}: {reason}")

    def update_profile(self, new_profile: GameProfile) -> None:
        self.profile = new_profile
        self.classifier = TextStateClassifier(
            new_profile.keywords,
            death_enabled=new_profile.death_tracking_enabled,
            custom_states=new_profile.custom_states,
        )
        self.input_classifier.update_profile(new_profile.input_profile)
        self.log_tailer.update_config(new_profile.log_watch)
        self._last_ocr_phash = None
        self._phash_skip_streak = 0
        self.accumulator.profile = new_profile
        self.visual_debouncer.required_ticks = max(1, new_profile.debounce_ticks)
        self.state_debouncer.required_ticks = max(1, new_profile.debounce_ticks)
        new_path = self._resolve_jsonl_path(new_profile)
        with self.jsonl_logger.io_lock:
            if new_path != self.jsonl_logger.path or new_profile.process_name != self.jsonl_logger.process_name:
                self.jsonl_logger.close_in_place_interval()
            self.jsonl_logger.process_name = new_profile.process_name
            self.jsonl_logger.path = new_path

    def active_toggle_tokens(self) -> Tuple[str, ...]:
        """Возвращает toggle-клавиши профиля для быстрого опроса, только пока игра в фокусе."""
        if (
            not self.input_classifier.enabled
            or self._uipi_blocked
            or self.current_state in (GameState.NOT_RUNNING, GameState.UNFOCUSED)
        ):
            return ()
        return self.input_classifier.toggle_tokens

    @property
    def is_fast_probe_active(self) -> bool:
        """True в течение короткого окна после затемнения экрана (для учащённого опроса 0.4 с)."""
        return time.monotonic() < self._death_probe_until

    def flush_open_interval(self, reopen_same_state: bool = False) -> None:
        """Записывает или обновляет на месте текущий открытый интервал в JSONL."""
        with self.jsonl_logger.io_lock:
            now_m = time.monotonic()
            now_s = now_iso()
            if (
                self._interval_state is not None
                and self._interval_state != GameState.NOT_RUNNING
                and self._interval_start_mono is not None
                and self._interval_start_iso is not None
            ):
                dur = now_m - self._interval_start_mono
                if dur >= 0.2:
                    rec = self.jsonl_logger.log_interval(
                        self._interval_state,
                        self._interval_start_iso,
                        now_s,
                        dur,
                        in_place=True,
                        interval_id=self._interval_id,
                    )
                    self.accumulator.record_interval(rec)

            if reopen_same_state and self._interval_state is not None:
                # Не сбрасываем start_iso/start_mono — следующий checkpoint обновит ту же строку в JSONL
                self._last_checkpoint_mono = now_m
            else:
                self.jsonl_logger.close_in_place_interval()
                self._interval_id = None
                self._interval_state = None
                self._interval_start_iso = None
                self._interval_start_mono = None
                self._last_checkpoint_mono = now_m

    def _handle_state_transition(self, new_state: GameState) -> None:
        with self.jsonl_logger.io_lock:
            now_m = time.monotonic()
            now_s = now_iso()

            # 1. Сначала закрываем предыдущий интервал (если состояние сменилось),
            # чтобы события game_exited / death не сбрасывали in_place-позицию до его финализации!
            prev_state = self._interval_state
            state_changed = new_state != prev_state
            if state_changed:
                self.flush_open_interval(reopen_same_state=False)

            # 2. Фиксируем события запуска / закрытия игры и смерти (строго в хронологическом порядке)
            is_running_now = new_state != GameState.NOT_RUNNING
            if not is_running_now:
                self._saw_not_running = True
                self._awaiting_first_menu = False
            if is_running_now and not self._was_game_running:
                self.session_debug_logger.reset_for_new_session([
                    f"=== Сессия трекинга: {self.profile.process_name} (session_id={self.jsonl_logger.session_id}, started={now_s}) ===",
                    (
                        f"Профиль: ocr={int(self.profile.ocr_enabled)} "
                        f"cursor_only={int(self.profile.ocr_only_when_cursor_visible)} "
                        f"input={int(self.input_classifier.enabled)} "
                        f"audio={int(self.profile.audio_signal_enabled)} "
                        f"io={int(self.profile.io_loading_signal_enabled)} "
                        f"log_watch={int(self.log_tailer.enabled)} "
                        f"debounce={self.profile.debounce_ticks} debug={int(self.debug)}"
                    ),
                ])
                self.jsonl_logger.log_event("game_launched", at=now_s)
                self._was_game_running = True
                if (
                    not self._awaiting_first_menu
                    and self._saw_not_running
                    and self.profile.ocr_enabled
                    and self.profile.startup_grace_sec > 0
                ):
                    self._awaiting_first_menu = True
                    self._startup_ts = now_m
            elif not is_running_now and self._was_game_running:
                self.jsonl_logger.log_event("game_exited", at=now_s)
                self._was_game_running = False

            if new_state == GameState.DEATH:
                if (
                    self.profile.death_tracking_enabled
                    and not self._in_death_screen
                    and (now_m - self._last_death_ts) >= self.profile.death_cooldown_sec
                ):
                    self._last_death_ts = now_m
                    ev_id = uuid.uuid4().hex[:10]
                    ev = self.accumulator.record_death(at=now_s, matched=self._last_death_match, event_id=ev_id)
                    self.jsonl_logger.log_event(
                        "death",
                        at=now_s,
                        event_id=ev_id,
                        death_number=ev["death_number"],
                        matched=ev["matched"],
                    )
                    self._log(
                        f"[{time.strftime('%H:%M:%S')}] СМЕРТЬ #{ev['death_number']} "
                        f"({self.profile.process_name}) [{ev['matched']}]"
                    )
                self._in_death_screen = True
            elif new_state != GameState.UNFOCUSED:
                self._in_death_screen = False

            # 3. Открываем новый интервал или делаем checkpoint текущего
            if state_changed:
                self.session_debug_logger.write_line(
                    f"[{time.strftime('%H:%M:%S')}] [STATE] {self.profile.process_name}: "
                    f"{state_str(prev_state) or 'NONE'} -> {state_str(new_state)} "
                    f"(reason={self.last_decision_reason or 'init'}, src={self.last_signal_source or '-'})"
                )
                self._interval_id = uuid.uuid4().hex[:10]
                self._interval_state = new_state
                self._interval_start_iso = now_s
                self._interval_start_mono = now_m
                self._last_checkpoint_mono = now_m
            elif (
                self._interval_state not in (None, GameState.NOT_RUNNING)
                and self._interval_start_mono is not None
                and (now_m - self._last_checkpoint_mono) >= self.profile.checkpoint_interval_sec
            ):
                self.flush_open_interval(reopen_same_state=True)

    def _handle_unfocused_or_not_running(
        self,
        targets: set[str],
        fg_proc: Optional[str],
        running_procs: Optional[set[str]],
        presence: str = "",
    ) -> GameState:
        """Обрабатывает состояние, когда целевое окно не в фокусе или процесс не запущен."""
        self.visual_debouncer.reset(None)
        self._prev_dark_screen = False
        self._dark_since = None
        self._prev_cursor_visible = None
        self._prev_cursor_clipped = None
        self._last_ocr_phash = None
        self._phash_skip_streak = 0
        self.input_classifier.reset()
        if hasattr(self.probe, "clear_latched_tokens"):
            self.probe.clear_latched_tokens()
        self.log_tailer.reset()
        self.current_activity = "unknown"
        self.current_activity_label = ""
        self.last_signal_source = "tier0_focus"
        self._motion_window.clear()
        self._letterbox_window.clear()
        self._cutscene_latched = False
        self._cutscene_active_input_since = None
        self._last_ocr_has_text = False
        self._death_probe_until = 0.0
        self._death_probe_bright_since = None
        self._just_focused = True
        if running_procs is not None:
            is_running = process_names_match(targets, running_procs)
        else:
            is_running = any(self.probe.is_process_running(t) for t in targets)
        if self.profile.window_title_filter and not self._was_game_running:
            is_running = False
        if not is_running:
            self._uipi_checked_pid = 0
            self._uipi_blocked = False
        mark = str(presence or "")
        new_state = presence_state(is_running, mark)
        self.last_decision_reason = presence_reason(is_running, mark)
        self.current_state = self.state_debouncer.update(new_state, immediate=True) or new_state
        self._handle_state_transition(self.current_state)
        if is_running and self.debug and new_state == GameState.UNFOCUSED:
            self._log_debug_skip(f"окно не в фокусе (fg={fg_proc or '—'}) — OCR на паузе", min_interval=8.0)
        return self.current_state

    async def step(
        self,
        fg_proc: Optional[str] = None,
        bounds: Optional[Tuple[int, int, int, int]] = None,
        running_procs: Optional[set[str]] = None,
        monitors: Optional[List[Tuple[int, int, int, int]]] = None,
        monitors_named: Optional[List[Tuple[str, Tuple[int, int, int, int]]]] = None,
        presence: str = "",
    ) -> GameState:
        """Один тик. presence — метка macOS: front, idle или пусто. Пустая метка оставляет поведение Windows."""
        targets = set(self.profile.all_process_names())
        if fg_proc is None and bounds is None:
            fg_proc, bounds = self.probe.get_foreground_info()

        win_meta_early: Optional[Dict[str, object]] = None
        if not self.profile.matches_process(fg_proc):
            return self._handle_unfocused_or_not_running(targets, fg_proc, running_procs, presence)

        if self.profile.window_title_filter:
            win_meta_early = (
                self.probe.get_foreground_window_meta()
                if hasattr(self.probe, "get_foreground_window_meta")
                else {}
            )
            fg_title_early = str(win_meta_early.get("title") or "") if isinstance(win_meta_early, dict) else ""
            if not self.profile.matches_window(fg_proc, fg_title_early):
                return self._handle_unfocused_or_not_running(targets, fg_proc, running_procs, presence)

        if not self._awaiting_first_menu and self._saw_not_running and not self._was_game_running:
            if self.profile.ocr_enabled and self.profile.startup_grace_sec > 0:
                self._awaiting_first_menu = True
                self._startup_ts = time.monotonic()

        if hasattr(self.probe, "set_deadzones"):
            self.probe.set_deadzones(self.profile.gamepad_stick_deadzone, self.profile.gamepad_trigger_deadzone)

        idle_sec = self.probe.get_idle_seconds()
        is_idle = idle_sec > self.profile.idle_timeout_sec
        now = time.monotonic()
        cursor_visible = self.probe.is_cursor_visible()
        if monitors_named is None and hasattr(self.probe, "get_monitors_with_names"):
            monitors_named = self.probe.get_monitors_with_names()
        elif monitors is None and hasattr(self.probe, "get_monitor_rects"):
            monitors = self.probe.get_monitor_rects()

        in_death_state = self.current_state == GameState.DEATH or self.visual_debouncer.current == GameState.DEATH
        if self._awaiting_first_menu and (now - self._startup_ts) >= self.profile.startup_grace_sec:
            self._awaiting_first_menu = False

        need_capture = self.profile.ocr_enabled and (
            not self.profile.ocr_only_when_cursor_visible
            or cursor_visible
            or (self.profile.death_tracking_enabled and self.profile.death_visual_trigger)
            or (now < self._death_probe_until)
            or in_death_state
            or self._awaiting_first_menu
        )
        frame = (
            self.screen.capture(bounds, monitors=monitors, monitors_named=monitors_named)
            if need_capture
            else None
        )

        motion_mad, frame_std, death_visual_edge = (0.0, 99.0, False)
        if frame is not None:
            motion_mad, frame_std, death_visual_edge = self.screen.compute_frame_metrics(frame)
            self._motion_window.append(motion_mad)
            self._letterbox_window.append(bool(getattr(self.screen, "_last_letterbox", False)))

        is_dark_screen = frame is not None and frame_std < self.profile.black_screen_std_threshold
        self._update_death_probe_window(now, frame, frame_std, is_dark_screen, death_visual_edge, in_death_state, idle_sec)

        tier_signals, clip_changed = self._observe_tier_signals(
            frame,
            frame_std,
            motion_mad,
            idle_sec,
            is_idle,
            cursor_visible,
            death_visual_edge,
            win_meta_early,
        )

        cursor_changed = self._prev_cursor_visible is not None and cursor_visible != self._prev_cursor_visible
        self._prev_cursor_visible = cursor_visible
        trig_parts: List[str] = []
        input_cls = tier_signals.input_cls
        if input_cls is not None and input_cls.trigger_ocr:
            trig_parts.append("input")
        if clip_changed:
            trig_parts.append("clip")
        if tier_signals.blur_drop_edge:
            trig_parts.append("blur")
        extra_ocr_trigger = bool(trig_parts)

        await self._run_visual_ocr_step(
            now, frame, frame_std, motion_mad, idle_sec, cursor_visible, cursor_changed,
            is_dark_screen, in_death_state, need_capture,
            frame_phash=tier_signals.frame_phash,
            extra_trigger=extra_ocr_trigger,
            trigger_label="+".join(trig_parts),
        )

        stable_visual = self.visual_debouncer.current
        if stable_visual is not None:
            self.last_signal_source = "tier3_ocr"
        if self._awaiting_first_menu and stable_visual in (
            GameState.MENU, GameState.SETTINGS, GameState.PAUSE, GameState.INVENTORY, GameState.DEATH,
        ):
            self._awaiting_first_menu = False

        prev_state = self.current_state
        detected, immediate_switch = self._resolve_detected_state(
            now, frame, frame_std, motion_mad, idle_sec, is_idle, cursor_visible, is_dark_screen, stable_visual,
            tier_signals=tier_signals,
        )
        self.current_state = self.state_debouncer.update(detected, immediate=immediate_switch) or detected
        if self.current_state == GameState.CUTSCENE:
            self._last_cutscene_ts = now
        self._handle_state_transition(self.current_state)

        self._log_step_debug(
            now,
            fg_proc,
            idle_sec,
            tier_signals,
            is_dark_screen,
            detected,
            immediate_switch,
            prev_state,
            clip_changed,
            extra_ocr_trigger,
        )
        return self.current_state

    def finalize(self, end_reason: str = "tracking_stopped", output_path: Optional[Path] = None) -> Optional[Path]:
        """Закрывает открытый интервал, дописывает итоги в JSONL и сохраняет JSON-отчёт."""
        if self._finalized:
            return None
        self._finalized = True

        now_s = now_iso()
        self.accumulator.ended_at = now_s
        self.flush_open_interval(reopen_same_state=False)

        self.jsonl_logger.log_event("tracking_stopped", at=now_s, reason=end_reason)
        summary = self.accumulator.summary()
        self.jsonl_logger.log_summary(summary, end_reason=end_reason)
        self.session_debug_logger.write_line(
            f"=== Завершение сессии: {self.profile.process_name} (reason={end_reason}, ended={now_s}) ==="
        )
        return self.save_report(output_path)

    def save_report(self, output_path: Optional[Path] = None) -> Optional[Path]:
        target_path = output_path or (Path(self.profile.output_file) if self.profile.output_file else None)
        if not target_path:
            return None
        report = self.accumulator.summary()
        atomic_write_json(target_path, report)
        return target_path

    async def run(self, output_path: Optional[Path] = None) -> None:
        self._log(f"Трекер запущен для процесса: {self.profile.process_name}")
        self._log(
            f"WinRT OCR активен: {self.screen.ocr_available} {self.screen.available_ocr_tags} | "
            f"DXGI активен: {self.screen.camera_available}"
        )
        if self.jsonl_logger.path:
            self._log(f"Потоковый лог JSONL: {self.jsonl_logger.path}")
        if self.screen._camera_error:
            self._log(f"[!] DXGI: {self.screen._camera_error}")
        if self.screen._ocr_error:
            self._log(f"[!] WinRT OCR: {self.screen._ocr_error}")
        self._log("Нажмите Ctrl+C для остановки и вывода итоговой статистики.\n")

        prev_ts = time.monotonic()
        last_printed_state: Optional[GameState] = None

        try:
            while True:
                now = time.monotonic()
                dt = now - prev_ts
                prev_ts = now

                state = await self.step()
                self.accumulator.add(state, dt)
                self.accumulator.add_activity(self.current_activity, dt)

                if state != last_printed_state:
                    ts_str = time.strftime("%H:%M:%S")
                    self._log(f"[{ts_str}] Состояние: {state_str(state)}")
                    last_printed_state = state

                sleep_sec = (
                    self.profile.death_probe_interval_sec
                    if self.is_fast_probe_active
                    else self.profile.poll_interval_sec
                )
                await sleep_with_toggle_poll(self.probe, sleep_sec, self.active_toggle_tokens())
        except (KeyboardInterrupt, asyncio.CancelledError):
            pass
        finally:
            saved = self.finalize(end_reason="tracking_stopped", output_path=output_path)
            report = self.accumulator.summary()
            self._log("\n=== Итоги сессии ===")
            self._log(json.dumps(report, ensure_ascii=False, indent=2))
            if saved:
                self._log(f"Итоговый JSON сохранён в: {saved}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Внешний трекер реального времени в игре (Windows 10/11).")
    parser.add_argument("--process", required=True, help="Имя исполняемого файла игры, например EndOfAbyss.exe")
    parser.add_argument("--profile", type=Path, default=None, help="Путь к JSON-профилю игры (опционально)")
    parser.add_argument("--out", type=Path, default=None, help="Куда сохранить итоговый JSON-отчёт")
    parser.add_argument("--jsonl", type=Path, default=None, help="Куда потоково писать таймлайн и события (.jsonl)")
    parser.add_argument("--debug", action="store_true", help="Печатать отладочные данные (кадр, курсор, текст OCR)")
    return parser.parse_args()


def main() -> None:
    from .platform_gate import SUPPORTS_LIVE_TRACKING
    if not SUPPORTS_LIVE_TRACKING:
        raise SystemExit("Живой трекинг поддерживается только на Windows.")
    args = parse_args()
    if args.profile and args.profile.exists():
        profile = GameProfile.from_json(args.profile, process_override=args.process)
    else:
        profile = GameProfile(process_name=args.process)

    if args.out and not profile.output_file:
        profile.output_file = str(args.out)
    if args.jsonl:
        profile.jsonl_log_file = str(args.jsonl)

    tracker = GameTimeTracker(profile, debug=args.debug)
    try:
        asyncio.run(tracker.run(output_path=args.out))
    except KeyboardInterrupt:
        pass

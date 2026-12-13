"""Движок трекинга игровой сессии GameTimeTracker и CLI-точка входа (слой tracker)."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .capture import ScreenAnalyzer, WindowsSystemProbe, _report_dxgi_ocr_health
from .classifier import StateDebouncer, TextStateClassifier
from .debug_log import (
    SessionDebugLogger,
    build_debug_trace_signature,
    format_tier_debug_line,
)
from .input_patterns import ACTIVITY_LABELS, InputPatternClassifier, sleep_with_toggle_poll
from .io_utils import atomic_write_json
from .models import GameProfile
from .presence import presence_reason, presence_state
from .signals import (
    GameLogTailer,
    TierSignals,
    hamming_distance_64,
    resolve_tier_fallback_state,
)
from .state import GameState, state_str
from .storage import JsonlSessionLogger, TimeAccumulator
from .timeline_crud import now_iso

__all__ = [
    "GameTimeTracker",
    "parse_args",
    "main",
]


class GameTimeTracker:
    """Трекер одной игры (используется и в CLI, и внутри лаунчера)."""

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
            is_running = any(t in running_procs for t in targets)
        else:
            is_running = any(self.probe.is_process_running(t) for t in targets)
        if self.profile.window_title_filter and not self._was_game_running:
            is_running = False
        if not is_running:
            self._uipi_checked_pid = 0
            self._uipi_blocked = False
        presence = str(getattr(self, "_presence", ""))
        new_state = presence_state(is_running, presence)
        self.last_decision_reason = presence_reason(is_running, presence)
        self.current_state = self.state_debouncer.update(new_state, immediate=True) or new_state
        self._handle_state_transition(self.current_state)
        if is_running and self.debug and new_state == GameState.UNFOCUSED:
            self._log_debug_skip(f"окно не в фокусе (fg={fg_proc or '—'}) — OCR на паузе", min_interval=8.0)
        return self.current_state

    def _update_death_probe_window(
        self,
        now: float,
        frame,
        frame_std: float,
        is_dark_screen: bool,
        death_visual_edge: bool,
        in_death_state: bool,
        idle_sec: float,
    ) -> None:
        """Управляет 9-секундным окном быстрого опроса смерти и его досрочной отменой при активности игрока."""
        death_dark_threshold = max(self.profile.black_screen_std_threshold, 5.0)
        is_dim_for_death = frame is not None and frame_std < death_dark_threshold
        entered_dark_screen = is_dim_for_death and not self._prev_dark_screen
        self._prev_dark_screen = is_dim_for_death

        if self.profile.death_tracking_enabled and self.profile.death_visual_trigger:
            if death_visual_edge or entered_dark_screen:
                self._death_probe_until = max(self._death_probe_until, now + 9.0)
                self._death_probe_bright_since = None

        if now < self._death_probe_until and not in_death_state and frame is not None:
            bright_std_floor = max(12.0, self.profile.black_screen_std_threshold * 1.5)
            is_red_now = bool(getattr(self.screen, "_prev_red_tint", False))
            if is_dark_screen or is_dim_for_death or is_red_now or frame_std < bright_std_floor or idle_sec >= 1.5:
                self._death_probe_bright_since = None
            else:
                if self._death_probe_bright_since is None:
                    self._death_probe_bright_since = now
                elif (now - self._death_probe_bright_since) >= 2.0:
                    self._death_probe_until = 0.0
                    self._death_probe_bright_since = None
        else:
            self._death_probe_bright_since = None

    async def _run_visual_ocr_step(
        self,
        now: float,
        frame,
        frame_std: float,
        motion_mad: float,
        idle_sec: float,
        cursor_visible: bool,
        cursor_changed: bool,
        is_dark_screen: bool,
        in_death_state: bool,
        need_capture: bool,
        frame_phash: Optional[int] = None,
        extra_trigger: bool = False,
        trigger_label: str = "",
    ) -> None:
        """Выполняет Tier 3: сопоставление шаблонов и WinRT OCR с обновлением visual_debouncer."""
        def _set_diag(status: str, trigger: str = "", raw: Any = None, stable: Any = None, matched: str = "", preview: str = "") -> None:
            self._last_ocr_diag = {
                "status": status,
                "trigger": trigger,
                "raw": raw,
                "stable": stable if stable is not None else self.visual_debouncer.current,
                "matched": matched,
                "preview": preview,
            }

        if self.profile.ocr_enabled and frame is not None:
            allow_death_probe = (now < self._death_probe_until) or in_death_state or self._awaiting_first_menu
            if self.profile.ocr_only_when_cursor_visible and not cursor_visible and not allow_death_probe:
                self.visual_debouncer.reset(None)
                self._just_focused = False
                _set_diag("skip:cursor_hidden", stable=None)
                self._log_debug_skip(
                    "OCR пропущен (курсор скрыт, включена опция «OCR только при видимом курсоре»)",
                    min_interval=6.0,
                )
                return

            just_focused = self._just_focused
            trig = (
                "focus" if just_focused else
                (trigger_label or "extra") if extra_trigger else
                "cursor" if (self.profile.use_cursor_trigger and cursor_changed) else
                "death_probe" if (allow_death_probe and (now - self._last_ocr_ts) >= max(0.1, self.profile.death_probe_interval_sec - 0.05)) else
                "interval" if (now - self._last_ocr_ts) >= self.profile.ocr_interval_sec else
                ""
            )
            if not trig:
                _set_diag("skip:interval")
                return

            # Tier 2 оптимизация: пропуск повторного OCR на статичном кадре (до 2 циклов подряд, затем контрольный проход).
            # Не пропускаем OCR, пока visual_debouncer ждёт подтверждения кандидата (иначе статичная пауза застрянет на 1 тике).
            if (
                self.profile.phash_skip_ocr_enabled
                and frame_phash is not None
                and self._last_ocr_phash is not None
                and self._phash_skip_streak < 2
                and not self.visual_debouncer.has_pending
                and not (just_focused or cursor_changed or extra_trigger or allow_death_probe)
                and hamming_distance_64(frame_phash, self._last_ocr_phash) <= 2
            ):
                self._phash_skip_streak += 1
                self._last_ocr_ts = now
                _set_diag("skip:dhash")
                self._log_debug_skip("OCR пропущен (кадр статичен по dHash — экономия CPU)", min_interval=8.0)
                return

            self._phash_skip_streak = 0
            self._last_ocr_ts = now
            self._just_focused = False
            self._last_ocr_phash = frame_phash
            raw_visual = self.screen.match_templates(frame, self.profile)
            matched_phrase = "template" if raw_visual is not None else None
            ocr_text = ""
            used_tpl = raw_visual is not None
            if raw_visual is None:
                raw_visual, matched_phrase, ocr_text = await self.screen.recognize_and_classify(
                    frame, self.profile, self.classifier, enhance_dark=is_dark_screen
                )
            if raw_visual == GameState.DEATH and matched_phrase:
                self._last_death_match = matched_phrase
            self._last_ocr_has_text = bool(ocr_text.strip()) and (raw_visual != GameState.LOADING)

            immediate_visual = cursor_changed or just_focused or extra_trigger or (raw_visual == GameState.DEATH)
            stable_visual = self.visual_debouncer.update(raw_visual, immediate=immediate_visual)

            self._last_debug_skip_reason = ""
            preview = re.sub(r"\s+", " ", ocr_text).strip()[:120]
            _set_diag(
                "template" if used_tpl else "ran",
                trigger=trig,
                raw=raw_visual,
                stable=stable_visual,
                matched=str(matched_phrase or ""),
                preview=preview,
            )
        elif self.profile.ocr_enabled and frame is None:
            if need_capture:
                cam_err = getattr(self.screen, "_camera_error", None)
                detail = cam_err or "dxcam не вернул кадр (возможно, Exclusive Fullscreen)"
                _set_diag("skip:no_frame")
                self._log_debug_skip(
                    f"захват кадра вернул None ({detail})",
                    min_interval=max(3.0, float(self.profile.ocr_interval_sec)),
                )
            else:
                _set_diag("skip:cursor_hidden")
                self._log_debug_skip(
                    "OCR пропущен (курсор скрыт, включена опция «OCR только при видимом курсоре»)",
                    min_interval=6.0,
                )
        elif not self.profile.ocr_enabled:
            self.visual_debouncer.reset(None)
            _set_diag("off", stable=None)
            self._log_debug_skip("OCR отключён в настройках игры", min_interval=10.0)

    def _resolve_detected_state(
        self,
        now: float,
        frame,
        frame_std: float,
        motion_mad: float,
        idle_sec: float,
        is_idle: bool,
        cursor_visible: bool,
        is_dark_screen: bool,
        stable_visual,
        tier_signals: Optional[TierSignals] = None,
    ) -> Tuple[object, bool]:
        """Определяет итоговое состояние и флаг немедленного переключения по приоритету сигналов."""
        is_pitch_black = frame is not None and frame_std < min(self.profile.black_screen_std_threshold, 2.5)
        is_loading_dark = is_dark_screen and (
            is_pitch_black or (motion_mad < 1.0 and not self._last_ocr_has_text)
        )
        if is_loading_dark:
            if self._dark_since is None:
                self._dark_since = now
        else:
            self._dark_since = None

        has_letterbox = len(self._letterbox_window) >= 2 and sum(self._letterbox_window) >= 2
        within_cutscene_limit = idle_sec <= (self.profile.idle_timeout_sec + self.profile.max_cutscene_sec)

        if idle_sec < 1.5:
            if self._cutscene_active_input_since is None:
                self._cutscene_active_input_since = now
        else:
            self._cutscene_active_input_since = None
        sustained_input = (
            self._cutscene_active_input_since is not None
            and (now - self._cutscene_active_input_since) >= 2.5
        )
        if cursor_visible or sustained_input or not within_cutscene_limit:
            self._cutscene_latched = False

        if stable_visual in (
            GameState.DEATH, GameState.LOADING, GameState.MENU,
            GameState.SETTINGS, GameState.PAUSE, GameState.CUTSCENE,
        ):
            if stable_visual == GameState.CUTSCENE:
                self._cutscene_latched = True
                self._cutscene_latch_ts = now
                self._cutscene_active_input_since = None
            else:
                self._cutscene_latched = False
            self.last_decision_reason = f"tier3_visual({state_str(stable_visual)})"
            return stable_visual, True
        if stable_visual in (GameState.INVENTORY, GameState.GAMEPLAY):
            self._cutscene_latched = False
            self.last_decision_reason = "idle_afk_over_visual" if is_idle else f"tier3_visual({state_str(stable_visual)})"
            return (GameState.AFK if is_idle else stable_visual), (not is_idle)
        if isinstance(stable_visual, str) and not isinstance(stable_visual, GameState) and stable_visual:
            self._cutscene_latched = False
            self.last_decision_reason = "idle_afk_over_custom" if is_idle else f"tier3_custom({stable_visual})"
            return (GameState.AFK if is_idle else stable_visual), (not is_idle)
        if self._awaiting_first_menu:
            self.last_decision_reason = "startup_grace"
            return GameState.LOADING, True
        if is_loading_dark:
            in_cut = self.current_state == GameState.CUTSCENE or self._cutscene_latched
            if in_cut and self._dark_since is not None and (now - self._dark_since) < 5.0:
                self.last_decision_reason = "cutscene_dark_bridge"
                return GameState.CUTSCENE, False
            self.last_decision_reason = "tier2_dark_loading"
            return GameState.LOADING, False
        if has_letterbox and not cursor_visible and idle_sec >= 3.0 and within_cutscene_limit:
            self.last_decision_reason = "tier2_letterbox"
            return GameState.CUTSCENE, False
        if (
            (self._cutscene_latched or self.current_state == GameState.CUTSCENE)
            and not cursor_visible
            and not sustained_input
            and within_cutscene_limit
            and (
                has_letterbox
                or (now - self._cutscene_latch_ts) <= 15.0
                or (self._motion_window and max(self._motion_window) >= self.profile.motion_hold_threshold)
            )
        ):
            self.last_decision_reason = "cutscene_latch"
            return GameState.CUTSCENE, False
        # Tier 0–2 уточнение/fallback (только если сильный OCR/шаблон не сработал)
        tier_res = None
        if tier_signals is not None:
            tier_res = resolve_tier_fallback_state(
                tier_signals,
                is_idle=is_idle,
                within_cutscene_limit=within_cutscene_limit,
                audio_enabled=bool(self.profile.audio_signal_enabled),
                io_loading_enabled=bool(self.profile.io_loading_signal_enabled),
                input_fallback_enabled=bool(
                    self.input_classifier.enabled and self.input_classifier.use_as_state_fallback
                ),
            )
            if tier_res is not None and tier_res[0] in (GameState.LOADING, GameState.PAUSE, GameState.INVENTORY):
                self.last_signal_source = tier_res[2]
                self.last_decision_reason = tier_res[2]
                return tier_res[0], tier_res[1]

        if is_idle:
            if not cursor_visible and within_cutscene_limit and self._motion_window:
                recently_in_cutscene = (
                    self.current_state == GameState.CUTSCENE
                    or self._cutscene_latched
                    or (now - self._last_cutscene_ts) <= 8.0
                )
                if recently_in_cutscene:
                    is_cutscene = has_letterbox or (max(self._motion_window) >= self.profile.motion_hold_threshold)
                else:
                    entry_win = list(self._motion_window)[-6:]
                    is_cutscene = (
                        (sum(entry_win) / len(entry_win)) >= self.profile.motion_diff_threshold
                        or max(entry_win) >= self.profile.motion_diff_threshold * 1.4
                    )
            else:
                is_cutscene = False
            if not is_cutscene and tier_res is not None and tier_res[0] == GameState.CUTSCENE:
                self.last_signal_source = tier_res[2]
                self.last_decision_reason = tier_res[2]
                return GameState.CUTSCENE, False
            self.last_decision_reason = "tier2_cutscene_motion" if is_cutscene else "idle_afk"
            return (GameState.CUTSCENE if is_cutscene else GameState.AFK), False

        if tier_res is not None:
            self.last_signal_source = tier_res[2]
            self.last_decision_reason = tier_res[2]
        else:
            self.last_decision_reason = "default_gameplay"
        return GameState.GAMEPLAY, self.current_state in (GameState.UNFOCUSED, GameState.NOT_RUNNING, GameState.DEATH)

    async def step(
        self,
        fg_proc: Optional[str] = None,
        bounds: Optional[Tuple[int, int, int, int]] = None,
        running_procs: Optional[set[str]] = None,
        monitors: Optional[List[Tuple[int, int, int, int]]] = None,
        monitors_named: Optional[List[Tuple[str, Tuple[int, int, int, int]]]] = None,
    ) -> GameState:
        targets = set(self.profile.all_process_names())
        if fg_proc is None and bounds is None:
            fg_proc, bounds = self.probe.get_foreground_info()

        win_meta_early: Optional[Dict[str, object]] = None
        if not self.profile.matches_process(fg_proc):
            return self._handle_unfocused_or_not_running(targets, fg_proc, running_procs)

        if self.profile.window_title_filter:
            win_meta_early = (
                self.probe.get_foreground_window_meta()
                if hasattr(self.probe, "get_foreground_window_meta")
                else {}
            )
            fg_title_early = str(win_meta_early.get("title") or "") if isinstance(win_meta_early, dict) else ""
            if not self.profile.matches_window(fg_proc, fg_title_early):
                return self._handle_unfocused_or_not_running(targets, fg_proc, running_procs)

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

        # Tier 0: неинвазивные метаданные активного окна
        win_meta = win_meta_early if win_meta_early is not None else (self.probe.get_foreground_window_meta() if hasattr(self.probe, "get_foreground_window_meta") else {})
        fg_pid = int(win_meta.get("pid") or 0) if isinstance(win_meta, dict) else 0
        is_hung = bool(win_meta.get("is_hung", False)) if isinstance(win_meta, dict) else False
        cursor_clipped = bool(win_meta.get("cursor_clipped", False)) if isinstance(win_meta, dict) else False
        window_title = str(win_meta.get("title") or "") if isinstance(win_meta, dict) else ""

        clip_changed = self._prev_cursor_clipped is not None and cursor_clipped != self._prev_cursor_clipped
        self._prev_cursor_clipped = cursor_clipped

        # Tier 1: паттерн ввода (allowlist) + Disk Read I/O + WASAPI audio + read-only log tailer
        if (
            self.input_classifier.enabled
            and fg_pid > 0
            and fg_pid != self._uipi_checked_pid
            and hasattr(self.probe, "is_uipi_blocked_for_pid")
        ):
            self._uipi_checked_pid = fg_pid
            self._uipi_blocked = bool(self.probe.is_uipi_blocked_for_pid(fg_pid))
            if self._uipi_blocked:
                self._log(
                    f"[{time.strftime('%H:%M:%S')}] [!] {self.profile.process_name} запущен от имени "
                    f"администратора (UIPI) — опрос клавиш Tier 1 заблокирован Windows; DXGI и WinRT OCR "
                    f"работают штатно. Уберите запуск от админа у игры или запустите лаунчер от админа."
                )
                _report_dxgi_ocr_health(
                    False,
                    f"UIPI: {self.profile.process_name} запущен от администратора — опрос клавиш Tier 1 недоступен",
                    context=f"uipi:{self.profile.process_name}",
                )
            else:
                _report_dxgi_ocr_health(True, context=f"uipi:{self.profile.process_name}")

        input_cls = None
        if self.input_classifier.enabled and hasattr(self.probe, "poll_input_sample"):
            sample = self.probe.poll_input_sample(
                self.input_classifier.watched_tokens,
                cursor_visible=cursor_visible,
                cursor_clipped=cursor_clipped,
            )
            input_cls = self.input_classifier.update(sample, frame_motion_mad=motion_mad, is_idle=is_idle)
            self.current_activity = input_cls.activity_mode
            self.current_activity_label = input_cls.activity_label
        else:
            self.current_activity = "idle" if is_idle else "unknown"
            self.current_activity_label = ACTIVITY_LABELS.get(self.current_activity, "")

        disk_read_bps = (
            float(self.probe.get_process_disk_read_bps(fg_pid))
            if self.profile.io_loading_signal_enabled and fg_pid > 0 and hasattr(self.probe, "get_process_disk_read_bps")
            else 0.0
        )
        audio_peak = (
            self.probe.get_process_audio_peak(fg_pid)
            if self.profile.audio_signal_enabled and fg_pid > 0 and hasattr(self.probe, "get_process_audio_peak")
            else None
        )
        log_state_hint = self.log_tailer.poll() if self.log_tailer.enabled else None

        frame_phash = getattr(self.screen, "_last_phash", None) if frame is not None else None
        phash_changed = bool(getattr(self.screen, "_last_phash_changed", True)) if frame is not None else True
        is_loading_spinner = bool(getattr(self.screen, "_last_loading_spinner", False)) if frame is not None else False
        blur_drop_edge = bool(getattr(self.screen, "_last_blur_drop", False)) if frame is not None else False

        tier_signals = TierSignals(
            is_hung=is_hung,
            cursor_visible=cursor_visible,
            cursor_clipped=cursor_clipped,
            window_title=window_title,
            input_cls=input_cls,
            audio_peak=audio_peak,
            disk_read_bps=disk_read_bps,
            log_state_hint=log_state_hint,
            motion_mad=motion_mad,
            frame_std=frame_std,
            death_visual_edge=death_visual_edge,
            is_letterbox=bool(getattr(self.screen, "_last_letterbox", False)),
            frame_phash=frame_phash,
            phash_changed=phash_changed,
            is_loading_spinner=is_loading_spinner,
            blur_drop_edge=blur_drop_edge,
        )

        cursor_changed = self._prev_cursor_visible is not None and cursor_visible != self._prev_cursor_visible
        self._prev_cursor_visible = cursor_visible
        trig_parts: List[str] = []
        if input_cls is not None and input_cls.trigger_ocr:
            trig_parts.append("input")
        if clip_changed:
            trig_parts.append("clip")
        if blur_drop_edge:
            trig_parts.append("blur")
        extra_ocr_trigger = bool(trig_parts)

        await self._run_visual_ocr_step(
            now, frame, frame_std, motion_mad, idle_sec, cursor_visible, cursor_changed,
            is_dark_screen, in_death_state, need_capture,
            frame_phash=frame_phash,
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

        if self.debug:
            has_lb = len(self._letterbox_window) >= 2 and sum(self._letterbox_window) >= 2
            sig = build_debug_trace_signature(
                tier_signals=tier_signals,
                ocr_diag=self._last_ocr_diag,
                detected=detected,
                current_state=self.current_state,
                decision_reason=self.last_decision_reason,
                signal_source=self.last_signal_source,
                is_dark_screen=is_dark_screen,
                has_letterbox=has_lb,
                immediate_switch=immediate_switch,
            )
            ocr_ran = self._last_ocr_diag.get("status") in ("ran", "template")
            if (
                sig != self._last_debug_trace_sig
                or ocr_ran
                or extra_ocr_trigger
                or self.current_state != prev_state
                or (now - self._last_debug_trace_ts) >= 5.0
            ):
                self._last_debug_trace_sig = sig
                self._last_debug_trace_ts = now
                self._log(
                    format_tier_debug_line(
                        process_name=self.profile.process_name,
                        fg_proc=fg_proc,
                        idle_sec=idle_sec,
                        clip_changed=clip_changed,
                        tier_signals=tier_signals,
                        is_dark_screen=is_dark_screen,
                        has_letterbox=has_lb,
                        death_probe_rem=max(0.0, self._death_probe_until - now),
                        ocr_diag=self._last_ocr_diag,
                        detected=detected,
                        current_state=self.current_state,
                        decision_reason=self.last_decision_reason,
                        immediate_switch=immediate_switch,
                        debouncer_count=self.state_debouncer._count,
                        debouncer_required=self.state_debouncer.required_ticks,
                        signal_source=self.last_signal_source,
                    )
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

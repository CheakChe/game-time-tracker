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
from typing import Callable, List, Optional, Tuple

from .capture import ScreenAnalyzer, WindowsSystemProbe
from .classifier import StateDebouncer, TextStateClassifier
from .io_utils import atomic_write_json
from .models import GameProfile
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
    ):
        self.profile = profile
        self.debug = debug
        self._log_cb = log_callback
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
        self.current_state: GameState = GameState.NOT_RUNNING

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
        self.accumulator.profile = new_profile
        self.visual_debouncer.required_ticks = max(1, new_profile.debounce_ticks)
        self.state_debouncer.required_ticks = max(1, new_profile.debounce_ticks)
        self.jsonl_logger.path = self._resolve_jsonl_path(new_profile)

    @property
    def is_fast_probe_active(self) -> bool:
        """True в течение короткого окна после затемнения экрана (для учащённого опроса 0.4 с)."""
        return time.monotonic() < self._death_probe_until

    def flush_open_interval(self, reopen_same_state: bool = False) -> None:
        """Записывает или обновляет на месте текущий открытый интервал в JSONL."""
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
        now_m = time.monotonic()
        now_s = now_iso()

        # 1. Сначала закрываем предыдущий интервал (если состояние сменилось),
        # чтобы события game_exited / death не сбрасывали in_place-позицию до его финализации!
        state_changed = new_state != self._interval_state
        if state_changed:
            self.flush_open_interval(reopen_same_state=False)

        # 2. Фиксируем события запуска / закрытия игры и смерти (строго в хронологическом порядке)
        is_running_now = new_state != GameState.NOT_RUNNING
        if not is_running_now:
            self._saw_not_running = True
            self._awaiting_first_menu = False
        if is_running_now and not self._was_game_running:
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

    async def step(
        self,
        fg_proc: Optional[str] = None,
        bounds: Optional[Tuple[int, int, int, int]] = None,
        running_procs: Optional[set[str]] = None,
        monitors: Optional[List[Tuple[int, int, int, int]]] = None,
        monitors_named: Optional[List[Tuple[str, Tuple[int, int, int, int]]]] = None,
    ) -> GameState:
        target = self.profile.process_name.lower()

        if fg_proc is None and bounds is None:
            fg_proc, bounds = self.probe.get_foreground_info()

        # Tier 0: процесс и фокус окна
        if not fg_proc or fg_proc.lower() != target:
            self.visual_debouncer.reset(None)
            self._prev_dark_screen = False
            self._dark_since = None
            self._prev_cursor_visible = None
            self._motion_window.clear()
            self._letterbox_window.clear()
            self._cutscene_latched = False
            self._cutscene_active_input_since = None
            self._last_ocr_has_text = False
            self._death_probe_until = 0.0
            self._death_probe_bright_since = None
            self._just_focused = True
            is_running = (
                target in running_procs
                if running_procs is not None
                else self.probe.is_process_running(target)
            )
            new_state = GameState.UNFOCUSED if is_running else GameState.NOT_RUNNING
            self.current_state = self.state_debouncer.update(new_state, immediate=True) or new_state
            self._handle_state_transition(self.current_state)
            if is_running and self.debug:
                self._log_debug_skip(f"окно не в фокусе (fg={fg_proc or '—'}) — OCR на паузе", min_interval=8.0)
            return self.current_state

        # Если игра только что запустилась (ранее была NOT_RUNNING), включаем фазу старта ДО расчёта состояния
        if not self._awaiting_first_menu and self._saw_not_running and not self._was_game_running:
            if self.profile.ocr_enabled and self.profile.startup_grace_sec > 0:
                self._awaiting_first_menu = True
                self._startup_ts = time.monotonic()

        # Применяем мёртвые зоны профиля к общему probe
        if hasattr(self.probe, "set_deadzones"):
            self.probe.set_deadzones(self.profile.gamepad_stick_deadzone, self.profile.gamepad_trigger_deadzone)

        # Tier 1: ввод (клавиатура/мышь + геймпад)
        idle_sec = self.probe.get_idle_seconds()
        is_idle = idle_sec > self.profile.idle_timeout_sec

        # Tier 2: курсор и захват кадра (DXGI с учётом монитора)
        now = time.monotonic()
        cursor_visible = self.probe.is_cursor_visible()
        if monitors_named is None and hasattr(self.probe, "get_monitors_with_names"):
            monitors_named = self.probe.get_monitors_with_names()
        elif monitors is None and hasattr(self.probe, "get_monitor_rects"):
            monitors = self.probe.get_monitor_rects()

        in_death_state = (
            self.current_state == GameState.DEATH
            or self.visual_debouncer.current == GameState.DEATH
        )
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
        # Быстрый опрос смерти запускаем чуть раньше порога LOADING (не ниже std=5.0),
        # чтобы низкий порог чёрного экрана (3.0) в тёмных играх не задерживал старт детекции смерти
        death_dark_threshold = max(self.profile.black_screen_std_threshold, 5.0)
        is_dim_for_death = frame is not None and frame_std < death_dark_threshold
        entered_dark_screen = is_dim_for_death and not self._prev_dark_screen
        self._prev_dark_screen = is_dim_for_death

        # Заряжаем 9-секундное окно OCR при ВХОДЕ в тёмный экран / резком затемнении / красном экране
        if self.profile.death_tracking_enabled and self.profile.death_visual_trigger:
            if death_visual_edge or entered_dark_screen:
                self._death_probe_until = max(self._death_probe_until, now + 9.0)
                self._death_probe_bright_since = None

        # Досрочно гасим быстрый опрос, если экран стабильно светлый >= 2с И игрок активно вводит команды
        # (при светлой анимации смерти без ввода окно спокойно дождётся надписи полные 9с)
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

        # Tier 3: визуальный анализ (шаблоны + WinRT OCR)
        cursor_changed = (
            self._prev_cursor_visible is not None and cursor_visible != self._prev_cursor_visible
        )
        self._prev_cursor_visible = cursor_visible

        if self.profile.ocr_enabled and frame is not None:
            # Пока на экране DEATH, активно 9-секундное окно проверки или фаза старта — не выключаем OCR
            allow_death_probe = (now < self._death_probe_until) or in_death_state or self._awaiting_first_menu
            if self.profile.ocr_only_when_cursor_visible and not cursor_visible and not allow_death_probe:
                self.visual_debouncer.reset(None)
                self._just_focused = False
                self._log_debug_skip("OCR пропущен (курсор скрыт, включена опция «OCR только при видимом курсоре»)", min_interval=6.0)
            else:
                just_focused = self._just_focused
                should_check_visual = (
                    just_focused
                    or (now - self._last_ocr_ts) >= self.profile.ocr_interval_sec
                    or (self.profile.use_cursor_trigger and cursor_changed)
                    or (allow_death_probe and (now - self._last_ocr_ts) >= max(0.1, self.profile.death_probe_interval_sec - 0.05))
                )
                if should_check_visual:
                    self._last_ocr_ts = now
                    self._just_focused = False
                    raw_visual = self.screen.match_templates(frame, self.profile)
                    matched_phrase = "template" if raw_visual is not None else None
                    ocr_text = ""
                    if raw_visual is None:
                        raw_visual, matched_phrase, ocr_text = await self.screen.recognize_and_classify(
                            frame, self.profile, self.classifier, enhance_dark=is_dark_screen
                        )
                    if raw_visual == GameState.DEATH and matched_phrase:
                        self._last_death_match = matched_phrase
                    self._last_ocr_has_text = bool(ocr_text.strip()) and (raw_visual != GameState.LOADING)

                    immediate_visual = cursor_changed or just_focused or (raw_visual == GameState.DEATH)
                    stable_visual = self.visual_debouncer.update(raw_visual, immediate=immediate_visual)

                    self._last_debug_skip_reason = ""
                    if self.debug:
                        preview = re.sub(r"\s+", " ", ocr_text).strip()[:140]
                        self._log(
                            f"[{time.strftime('%H:%M:%S')}] [DEBUG] {self.profile.process_name}: std={frame_std:.1f} mad={motion_mad:.1f} "
                            f"cursor={cursor_visible} idle={idle_sec:.1f}s "
                            f"raw={state_str(raw_visual) or None} "
                            f"stable={state_str(stable_visual) or None} | ocr=\"{preview}\""
                        )
        elif self.profile.ocr_enabled and frame is None:
            if need_capture:
                cam_err = getattr(self.screen, "_camera_error", None)
                detail = cam_err or "dxcam не вернул кадр (возможно, Exclusive Fullscreen)"
                self._log_debug_skip(
                    f"захват кадра вернул None ({detail})",
                    min_interval=max(3.0, float(self.profile.ocr_interval_sec)),
                )
            else:
                self._log_debug_skip("OCR пропущен (курсор скрыт, включена опция «OCR только при видимом курсоре»)", min_interval=6.0)
        elif not self.profile.ocr_enabled:
            self.visual_debouncer.reset(None)
            self._log_debug_skip("OCR отключён в настройках игры", min_interval=10.0)

        stable_visual = self.visual_debouncer.current

        # Как только на старте увидели любое игровое меню — завершаем фазу ожидания стартовых заставок
        if self._awaiting_first_menu and stable_visual in (
            GameState.MENU,
            GameState.SETTINGS,
            GameState.PAUSE,
            GameState.INVENTORY,
            GameState.DEATH,
        ):
            self._awaiting_first_menu = False

        # Итоговое решение по приоритету сигналов
        # Тёмный кадр считаем LOADING только если он почти чисто чёрный (std < 2.5)
        # либо статичен без субтитров (защита тёмных катсцен с диалогами от ложного LOADING)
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

        # Отслеживаем устойчивый ввод игрока (>= 2.5с подряд), чтобы случайное шевеление мыши не сбивало CUTSCENE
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
            GameState.DEATH,
            GameState.LOADING,
            GameState.MENU,
            GameState.SETTINGS,
            GameState.PAUSE,
            GameState.CUTSCENE,
        ):
            detected = stable_visual
            immediate_switch = True
            if stable_visual == GameState.CUTSCENE:
                self._cutscene_latched = True
                self._cutscene_latch_ts = now
                self._cutscene_active_input_since = None
            else:
                self._cutscene_latched = False
        elif stable_visual == GameState.INVENTORY:
            self._cutscene_latched = False
            detected = GameState.AFK if is_idle else GameState.INVENTORY
            immediate_switch = not is_idle
        elif stable_visual == GameState.GAMEPLAY:
            self._cutscene_latched = False
            detected = GameState.AFK if is_idle else GameState.GAMEPLAY
            immediate_switch = not is_idle
        elif isinstance(stable_visual, str) and not isinstance(stable_visual, GameState) and stable_visual:
            self._cutscene_latched = False
            detected = GameState.AFK if is_idle else stable_visual
            immediate_switch = not is_idle
        elif self._awaiting_first_menu:
            detected = GameState.LOADING
            immediate_switch = True
        elif is_loading_dark:
            # Короткие кинематографические затемнения (<5с) внутри катсцены не разрывают её на LOADING
            in_cut = self.current_state == GameState.CUTSCENE or self._cutscene_latched
            if in_cut and self._dark_since is not None and (now - self._dark_since) < 5.0:
                detected = GameState.CUTSCENE
            else:
                detected = GameState.LOADING
            immediate_switch = False
        elif has_letterbox and not cursor_visible and idle_sec >= 3.0 and within_cutscene_limit:
            # Кинематографические полосы сверху/снизу + нет активного ввода >=3с -> сразу CUTSCENE
            detected = GameState.CUTSCENE
            immediate_switch = False
        elif (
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
            # Удерживаем активную катсцену при пропадании подсказки Skip и случайных коротких касаниях мыши/клавиш
            detected = GameState.CUTSCENE
            immediate_switch = False
        elif is_idle:
            if not cursor_visible and within_cutscene_limit and self._motion_window:
                recently_in_cutscene = (
                    self.current_state == GameState.CUTSCENE
                    or self._cutscene_latched
                    or (now - self._last_cutscene_ts) <= 8.0
                )
                if recently_in_cutscene:
                    # Удерживаем CUTSCENE в 12-сек окне (защита от долгих спокойных планов и затемнений)
                    recent_max = max(self._motion_window)
                    is_cutscene = has_letterbox or (recent_max >= self.profile.motion_hold_threshold)
                else:
                    # Входим в CUTSCENE по последним 6 тикам (уверенное движение или смена плана)
                    entry_win = list(self._motion_window)[-6:]
                    recent_max = max(entry_win)
                    recent_avg = sum(entry_win) / len(entry_win)
                    is_cutscene = (
                        recent_avg >= self.profile.motion_diff_threshold
                        or recent_max >= self.profile.motion_diff_threshold * 1.4
                    )
            else:
                is_cutscene = False
            detected = GameState.CUTSCENE if is_cutscene else GameState.AFK
            immediate_switch = False
        else:
            detected = GameState.GAMEPLAY
            immediate_switch = self.current_state in (GameState.UNFOCUSED, GameState.NOT_RUNNING, GameState.DEATH)

        self.current_state = (
            self.state_debouncer.update(detected, immediate=immediate_switch) or detected
        )
        if self.current_state == GameState.CUTSCENE:
            self._last_cutscene_ts = now
        self._handle_state_transition(self.current_state)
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

                if state != last_printed_state:
                    ts_str = time.strftime("%H:%M:%S")
                    self._log(f"[{ts_str}] Состояние: {state_str(state)}")
                    last_printed_state = state

                await asyncio.sleep(
                    self.profile.death_probe_interval_sec
                    if self.is_fast_probe_active
                    else self.profile.poll_interval_sec
                )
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

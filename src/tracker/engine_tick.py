"""Сбор сигналов одного тика, WinRT OCR и выбор итогового состояния (слой tracker).

Методы миксина вызываются из GameTimeTracker.step. Состояние сессии
по-прежнему лежит на экземпляре трекера, здесь только вспомогательный тик.
"""

from __future__ import annotations

import re
import time
from typing import Any, Dict, Optional, Tuple

from .capture import _report_dxgi_ocr_health
from .debug_log import build_debug_trace_signature, format_tier_debug_line
from .input_patterns import ACTIVITY_LABELS
from .signals import TierSignals, hamming_distance_64, resolve_tier_fallback_state
from .state import GameState, state_str

__all__ = [
    "EngineTickMixin",
]


class EngineTickMixin:
    """Вспомогательный тик: окно смерти, OCR, Tier 0–2 и итоговое состояние."""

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

    def _observe_tier_signals(
        self,
        frame,
        frame_std: float,
        motion_mad: float,
        idle_sec: float,
        is_idle: bool,
        cursor_visible: bool,
        death_visual_edge: bool,
        win_meta_early: Optional[Dict[str, object]],
    ) -> Tuple[TierSignals, bool]:
        """Собирает Tier 0–2 за тик. Возвращает сводку сигналов и флаг смены clip курсора."""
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
        return tier_signals, clip_changed

    def _log_step_debug(
        self,
        now: float,
        fg_proc: Optional[str],
        idle_sec: float,
        tier_signals: TierSignals,
        is_dark_screen: bool,
        detected: object,
        immediate_switch: bool,
        prev_state: object,
        clip_changed: bool,
        extra_ocr_trigger: bool,
    ) -> None:
        """Пишет отладочную строку тика, когда сигналы или состояние изменились."""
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


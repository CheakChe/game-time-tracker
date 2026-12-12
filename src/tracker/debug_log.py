"""
Подробный диагностический лог трекера (Tier 0–3 + решение) и файловый лог текущей игровой сессии.

Особенности:
- `SessionDebugLogger` хранит `session_debug.log` в каталоге игры на время текущей сессии:
  файл перезаписывается только при следующем запуске игры, переживает закрытие игры и
  перезапуск лаунчера, защищён от симлинков/UNC и ограничен по размеру (`SESSION_DEBUG_LOG_MAX_BYTES`).
- `format_tier_debug_line()` форматирует единую строку по всем тирам (Tier 0–3) и итоговому
  решению (`DEC[...]`) строго без сырых нажатий клавиш (Privacy by Design).
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional, Sequence, Tuple

from .io_utils import atomic_write_text, has_symlink_in_path, is_unc_or_control_path
from .signals import TierSignals
from .state import state_str

__all__ = [
    "SESSION_DEBUG_LOG_FILENAME",
    "SESSION_DEBUG_LOG_MAX_BYTES",
    "SessionDebugLogger",
    "build_debug_trace_signature",
    "format_tier_debug_line",
]

SESSION_DEBUG_LOG_FILENAME: str = "session_debug.log"
SESSION_DEBUG_LOG_MAX_BYTES: int = 5 * 1024 * 1024  # 5 МиБ лимит на одну сессию игры


class SessionDebugLogger:
    """Потокобезопасная запись диагностического лога текущей игровой сессии на диск."""

    def __init__(
        self,
        path: Optional[Path] = None,
        *,
        max_bytes: int = SESSION_DEBUG_LOG_MAX_BYTES,
    ) -> None:
        self._path: Optional[Path] = Path(path) if path is not None else None
        self._max_bytes: int = max(4096, int(max_bytes))
        self._lock = threading.Lock()
        self._bytes_written: int = 0
        self._capped: bool = False
        self._session_initialized: bool = False

    @property
    def path(self) -> Optional[Path]:
        return self._path

    def _is_safe_target(self) -> bool:
        if self._path is None:
            return False
        raw = str(self._path)
        if not raw or is_unc_or_control_path(raw):
            return False
        if has_symlink_in_path(self._path):
            return False
        return True

    def reset_for_new_session(self, header_lines: Sequence[str]) -> bool:
        """Пересоздаёт файл лога для новой игровой сессии с шапкой (атомарно)."""
        with self._lock:
            if not self._is_safe_target() or self._path is None:
                return False
            content = "\n".join(str(line) for line in header_lines) + "\n"
            encoded = content.encode("utf-8")
            try:
                atomic_write_text(self._path, content)
            except OSError:
                return False
            self._bytes_written = len(encoded)
            self._capped = self._bytes_written >= self._max_bytes
            self._session_initialized = True
            return True

    def write_line(self, line: str) -> bool:
        """Дописывает одну строку в лог текущей игровой сессии с контролем лимита размера."""
        with self._lock:
            if self._capped or not self._is_safe_target() or self._path is None:
                return False
            text = f"{line}\n"
            encoded = text.encode("utf-8")
            if self._bytes_written + len(encoded) > self._max_bytes:
                self._capped = True
                limit_mb = self._max_bytes / (1024 * 1024)
                notice = (
                    f"[{time.strftime('%H:%M:%S')}] [DEBUG] Достигнут лимит размера лога сессии "
                    f"({limit_mb:.1f} МБ); дальнейшая запись в файл остановлена.\n"
                )
                try:
                    self._path.parent.mkdir(parents=True, exist_ok=True)
                    with self._path.open("a", encoding="utf-8") as fh:
                        fh.write(notice)
                        fh.flush()
                except OSError:
                    pass
                return False
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                with self._path.open("a", encoding="utf-8") as fh:
                    fh.write(text)
                    fh.flush()
                self._bytes_written += len(encoded)
                return True
            except OSError:
                return False


def _fmt_opt_state(val: Any) -> str:
    s = state_str(val)
    return s if s else "None"


def build_debug_trace_signature(
    *,
    tier_signals: TierSignals,
    ocr_diag: Dict[str, Any],
    detected: Any,
    current_state: Any,
    decision_reason: str,
    signal_source: str,
    is_dark_screen: bool,
    has_letterbox: bool,
    immediate_switch: bool,
) -> Tuple[Any, ...]:
    """Строит дискретную сигнатуру тика для подавления дублей на неизменных кадрах."""
    in_cls = tier_signals.input_cls
    return (
        tier_signals.is_hung,
        tier_signals.cursor_visible,
        tier_signals.cursor_clipped,
        in_cls.activity_mode if in_cls is not None else None,
        _fmt_opt_state(in_cls.state_hint) if in_cls is not None else "None",
        _fmt_opt_state(tier_signals.log_state_hint),
        is_dark_screen,
        has_letterbox,
        tier_signals.is_loading_spinner,
        tier_signals.blur_drop_edge,
        str(ocr_diag.get("status") or ""),
        _fmt_opt_state(ocr_diag.get("raw")),
        _fmt_opt_state(ocr_diag.get("stable")),
        _fmt_opt_state(detected),
        _fmt_opt_state(current_state),
        decision_reason,
        signal_source,
        immediate_switch,
    )


def format_tier_debug_line(
    *,
    process_name: str,
    fg_proc: Optional[str],
    idle_sec: float,
    clip_changed: bool,
    tier_signals: TierSignals,
    is_dark_screen: bool,
    has_letterbox: bool,
    death_probe_rem: float,
    ocr_diag: Dict[str, Any],
    detected: Any,
    current_state: Any,
    decision_reason: str,
    immediate_switch: bool,
    debouncer_count: int,
    debouncer_required: int,
    signal_source: str,
) -> str:
    """Форматирует подробную строку диагностики по Tier 0–3 и принятому решению."""
    ts = time.strftime("%H:%M:%S")
    in_cls = tier_signals.input_cls
    act_mode = in_cls.activity_mode if in_cls is not None else "off"
    if in_cls is not None and in_cls.state_hint is not None:
        in_hint = f"{_fmt_opt_state(in_cls.state_hint)}/{in_cls.confidence:.2f}"
    else:
        in_hint = "None"
    io_mb = float(tier_signals.disk_read_bps or 0.0) / (1024.0 * 1024.0)
    audio_s = f"{tier_signals.audio_peak:.2f}" if tier_signals.audio_peak is not None else "-"
    log_hint = _fmt_opt_state(tier_signals.log_state_hint)

    clip_mark = "!" if clip_changed else ""
    t0 = (
        f"T0[fg={fg_proc or '-'} hung={int(tier_signals.is_hung)} "
        f"cur={int(tier_signals.cursor_visible)} clip={int(tier_signals.cursor_clipped)}{clip_mark} "
        f"idle={idle_sec:.1f}s]"
    )
    t1 = f"T1[act={act_mode} hint={in_hint} io={io_mb:.1f}MB/s audio={audio_s} log={log_hint}]"
    dprobe_s = f" dprobe={death_probe_rem:.1f}s" if death_probe_rem > 0.0 else ""
    t2 = (
        f"T2[std={tier_signals.frame_std:.1f} mad={tier_signals.motion_mad:.1f} "
        f"dark={int(is_dark_screen)} lb={int(has_letterbox)} "
        f"spin={int(tier_signals.is_loading_spinner)} blur={int(tier_signals.blur_drop_edge)}{dprobe_s}]"
    )

    ocr_status = str(ocr_diag.get("status") or "idle")
    ocr_trig = str(ocr_diag.get("trigger") or "")
    trig_s = f"({ocr_trig})" if ocr_trig else ""
    matched = str(ocr_diag.get("matched") or "")
    match_s = f" match={matched}" if matched else ""
    preview = str(ocr_diag.get("preview") or "")
    text_s = f' text="{preview}"' if preview else ""
    t3 = (
        f"T3[ocr={ocr_status}{trig_s} raw={_fmt_opt_state(ocr_diag.get('raw'))} "
        f"stable={_fmt_opt_state(ocr_diag.get('stable'))}{match_s}{text_s}]"
    )

    deb_s = f"{debouncer_count}/{debouncer_required}" if debouncer_count > 0 else f"0/{debouncer_required}"
    dec = (
        f"DEC[{_fmt_opt_state(detected)}->{_fmt_opt_state(current_state)} "
        f"reason={decision_reason or 'unknown'} imm={int(immediate_switch)} "
        f"deb={deb_s} src={signal_source or '-'}]"
    )
    return f"[{ts}] [DEBUG] {process_name}: {t0} {t1} {t2} {t3} {dec}"

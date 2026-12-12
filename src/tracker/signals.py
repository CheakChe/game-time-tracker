"""Многоуровневые сигналы Tier 0–2 (pHash, спиннер загрузки, blur, read-only log tailer и Sensor Fusion) (слой tracker)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np

from .input_patterns import InputClassification
from .io_utils import has_symlink_in_path, is_unc_or_control_path
from .state import GameState, _BUILTIN_STATE_VALUES

__all__ = [
    "PROFILE_MAX_LOG_RULES",
    "LOG_TAIL_MAX_CHUNK_BYTES",
    "ALLOWED_LOG_EXTS",
    "TierSignals",
    "compute_frame_phash",
    "hamming_distance_64",
    "detect_loading_spinner",
    "compute_laplacian_sharpness",
    "is_safe_game_log_path",
    "normalize_log_watch_config",
    "GameLogTailer",
    "resolve_tier_fallback_state",
]

PROFILE_MAX_LOG_RULES: int = 32
LOG_TAIL_MAX_CHUNK_BYTES: int = 64 * 1024  # 64 КиБ за один тик
ALLOWED_LOG_EXTS = {".log", ".txt"}


@dataclass(frozen=True)
class TierSignals:
    """Сводка неинвазивных сигналов Tier 0–2 за один тик трекинга."""

    # Tier 0: OS / GUI
    is_hung: bool = False
    cursor_visible: bool = False
    cursor_clipped: bool = False
    window_title: str = ""

    # Tier 1: Input / Audio / Disk I/O / Read-only Log
    input_cls: Optional[InputClassification] = None
    audio_peak: Optional[float] = None
    disk_read_bps: float = 0.0
    log_state_hint: Optional[GameState | str] = None

    # Tier 2: Cheap frame metrics (without OCR)
    motion_mad: float = 0.0
    frame_std: float = 99.0
    death_visual_edge: bool = False
    is_letterbox: bool = False
    frame_phash: Optional[int] = None
    phash_changed: bool = True
    is_loading_spinner: bool = False
    blur_drop_edge: bool = False


def compute_frame_phash(gray: np.ndarray) -> int:
    """
    Быстрый 64-битный dHash по градациям серого (9x8) на чистом NumPy (<0.05 мс).
    Позволяет пропускать повторный WinRT OCR, когда экран статичен.
    """
    if gray is None or gray.size == 0 or gray.ndim < 2:
        return 0
    h, w = gray.shape[:2]
    if h < 8 or w < 9:
        return 0
    ys = np.linspace(0, h - 1, 8).astype(np.int32)
    xs = np.linspace(0, w - 1, 9).astype(np.int32)
    sampled = gray[np.ix_(ys, xs)]
    diff = sampled[:, 1:] > sampled[:, :-1]
    bits = 0
    for val in diff.ravel():
        bits = (bits << 1) | (1 if bool(val) else 0)
    return bits


def hamming_distance_64(a: Optional[int], b: Optional[int]) -> int:
    """Расстояние Хэмминга между двумя 64-битными dHash."""
    if a is None or b is None:
        return 64
    return int((int(a) ^ int(b)).bit_count())


def detect_loading_spinner(curr_gray: np.ndarray, prev_gray: Optional[np.ndarray]) -> bool:
    """
    Определяет статичный экран с анимированным спиннером загрузки в одном из углов:
    >=85% блоков 4x4 статичны (diff < 1.5), но 1–2 угловых блока активно меняются (diff >= 4.0).
    """
    if curr_gray is None or prev_gray is None or curr_gray.shape != prev_gray.shape:
        return False
    h, w = curr_gray.shape[:2]
    if h < 16 or w < 16:
        return False
    diff = np.abs(curr_gray.astype(np.float32) - prev_gray.astype(np.float32))
    rows, cols = 4, 4
    bh, bw = h // rows, w // cols
    if bh <= 0 or bw <= 0:
        return False

    static_cells = 0
    active_corner_cells = 0
    active_non_corner_cells = 0
    corners = {(0, 0), (0, cols - 1), (rows - 1, 0), (rows - 1, cols - 1)}

    for r in range(rows):
        for c in range(cols):
            cell_mean = float(np.mean(diff[r * bh : (r + 1) * bh, c * bw : (c + 1) * bw]))
            if cell_mean < 1.5:
                static_cells += 1
            elif cell_mean >= 4.0:
                if (r, c) in corners:
                    active_corner_cells += 1
                else:
                    active_non_corner_cells += 1

    return static_cells >= 13 and 1 <= active_corner_cells <= 2 and active_non_corner_cells == 0


def compute_laplacian_sharpness(gray: np.ndarray) -> float:
    """Оценивает резкость миниатюры через дисперсию 2D-лапласиана (чистый NumPy, детектор blur-паузы)."""
    if gray is None or gray.ndim < 2 or gray.shape[0] < 4 or gray.shape[1] < 4:
        return 0.0
    g = gray.astype(np.float32)
    lap = (
        g[:-2, 1:-1]
        + g[2:, 1:-1]
        + g[1:-1, :-2]
        + g[1:-1, 2:]
        - 4.0 * g[1:-1, 1:-1]
    )
    return float(np.var(lap))


def is_safe_game_log_path(path_str: str) -> bool:
    """Проверяет, что путь к текстовому логу игры локальный, без UNC и имеет допустимое расширение."""
    raw = str(path_str or "").strip()
    if is_unc_or_control_path(raw):
        return False
    p = Path(raw)
    if p.suffix.lower() not in ALLOWED_LOG_EXTS:
        return False
    return True


def normalize_log_watch_config(raw: object, warnings_out: Optional[List[str]] = None) -> Dict:
    """Валидирует опциональную секцию read-only наблюдения за текстовым логом игры."""
    if not raw:
        return {}
    if not isinstance(raw, dict):
        if warnings_out is not None:
            warnings_out.append("Поле 'log_watch' должно быть объектом JSON — проигнорировано.")
        return {}
    path_str = str(raw.get("path") or "").strip()
    if path_str and not is_safe_game_log_path(path_str):
        if warnings_out is not None:
            warnings_out.append("Путь в 'log_watch.path' отброшен: разрешены только локальные .log/.txt без UNC.")
        path_str = ""

    rules_out: Dict[str, List[str]] = {}
    raw_rules = raw.get("rules") if isinstance(raw.get("rules"), dict) else raw.get("patterns")
    if isinstance(raw_rules, dict):
        total_rules = 0
        for st_key, patterns in raw_rules.items():
            st_clean = str(st_key or "").strip()
            if not st_clean or not isinstance(patterns, list):
                continue
            cleaned: List[str] = []
            for pat in patterns:
                if total_rules >= PROFILE_MAX_LOG_RULES:
                    raise ValueError(f"Слишком много правил в 'log_watch.rules'. Лимит — {PROFILE_MAX_LOG_RULES}.")
                s = str(pat or "").strip()
                if s and len(s) <= 120:
                    cleaned.append(s)
                    total_rules += 1
            if cleaned:
                rules_out[st_clean] = cleaned

    if not path_str and not rules_out:
        return {}
    return {
        "enabled": bool(raw.get("enabled", bool(path_str and rules_out))) if path_str else False,
        "path": path_str,
        "rules": rules_out,
    }


class GameLogTailer:
    """
    Безопасный read-only tailer текстового лога игры (только чтение хвоста по seek/st_size,
    без блокировки файла, с отказом от симлинков и UNC-путей).
    """

    def __init__(self, config: Optional[Dict] = None):
        self._config: Dict = normalize_log_watch_config(config)
        self._offset: Optional[int] = None
        self._last_state: Optional[GameState | str] = None
        self._compiled: List[Tuple[GameState | str, re.Pattern]] = []
        self._compile_rules()

    def _compile_rules(self) -> None:
        self._compiled.clear()
        rules = self._config.get("rules") or {}
        for st_name, patterns in rules.items():
            upper = st_name.upper()
            target_state: GameState | str = GameState(upper) if upper in _BUILTIN_STATE_VALUES else st_name
            for pat in patterns:
                self._compiled.append((target_state, re.compile(re.escape(pat), re.IGNORECASE)))

    def update_config(self, config: Optional[Dict]) -> None:
        new_cfg = normalize_log_watch_config(config)
        if new_cfg.get("path") != self._config.get("path"):
            self._offset = None
            self._last_state = None
        self._config = new_cfg
        self._compile_rules()

    def reset(self) -> None:
        self._last_state = None

    @property
    def enabled(self) -> bool:
        return bool(self._config.get("enabled")) and bool(self._config.get("path")) and bool(self._compiled)

    def poll(self) -> Optional[GameState | str]:
        """Читает только новые байты (до LOG_TAIL_MAX_CHUNK_BYTES) и возвращает совпавшее состояние."""
        if not self.enabled:
            return None
        path_str = str(self._config.get("path") or "")
        if not is_safe_game_log_path(path_str):
            return None
        p = Path(path_str)
        try:
            if has_symlink_in_path(p) or not p.is_file():
                return None
            st = p.stat()
            size = st.st_size
            if self._offset is None:
                # Стартуем с конца файла, чтобы не проигрывать старую историю до запуска трекера
                self._offset = size
                return None
            if size < self._offset:
                # Лог пересоздан / ротирован игрой
                self._offset = 0
            if size == self._offset:
                return None
            read_from = max(self._offset, size - LOG_TAIL_MAX_CHUNK_BYTES)
            with p.open("rb") as fh:
                fh.seek(read_from)
                chunk = fh.read(LOG_TAIL_MAX_CHUNK_BYTES)
            self._offset = read_from + len(chunk)
        except OSError:
            return None

        text = chunk.decode("utf-8", errors="ignore")
        matched: Optional[GameState | str] = None
        for line in text.splitlines():
            if not line.strip():
                continue
            for target_state, regex in self._compiled:
                if regex.search(line) is not None:
                    matched = target_state
        if matched is not None:
            self._last_state = matched
        return matched


def resolve_tier_fallback_state(
    signals: TierSignals,
    *,
    is_idle: bool,
    within_cutscene_limit: bool,
    audio_enabled: bool,
    io_loading_enabled: bool,
    input_fallback_enabled: bool,
) -> Optional[Tuple[GameState | str, bool, str]]:
    """
    Применяет каскад неинвазивных сигналов Tier 0–2 как уточнение/fallback,
    когда сильный OCR/шаблон не сработал.
    Возвращает (state, immediate_switch, signal_source) или None.
    """
    # Tier 0: зависшее окно (IsHungAppWindow) не должно засчитываться в чистый геймплей
    if signals.is_hung:
        return GameState.LOADING, False, "tier0_hung"

    # Tier 1: явное событие из read-only лога игры
    if signals.log_state_hint is not None:
        return signals.log_state_hint, True, "tier1_log"

    # Tier 2: статичный экран с угловым спиннером загрузки
    if signals.is_loading_spinner and not signals.cursor_visible:
        return GameState.LOADING, False, "tier2_spinner"

    # Tier 1: всплеск Disk Read I/O (>= 25 МБ/с) без активного геймплейного ввода -> LOADING
    in_cls = signals.input_cls
    is_active_play_input = in_cls is not None and in_cls.activity_mode in ("combat_active", "exploring")
    if io_loading_enabled and signals.disk_read_bps >= 25.0 * 1024 * 1024 and not is_active_play_input:
        return GameState.LOADING, False, "tier1_disk_io"

    # Tier 1: паттерн ввода (fallback без OCR / Exclusive Fullscreen / экран без текста)
    if input_fallback_enabled and in_cls is not None and in_cls.state_hint is not None and in_cls.confidence >= 0.7:
        if in_cls.state_hint == GameState.GAMEPLAY:
            return GameState.GAMEPLAY, False, "tier1_input"
        return in_cls.state_hint, False, "tier1_input"

    # Tier 1: WASAPI-аудио помогает отличить CUTSCENE (идёт речь/музыка без ввода) от тихого AFK
    if (
        audio_enabled
        and is_idle
        and within_cutscene_limit
        and not signals.cursor_visible
        and signals.audio_peak is not None
        and signals.audio_peak >= 0.03
        and signals.motion_mad >= 0.8
    ):
        return GameState.CUTSCENE, False, "tier1_audio"

    return None

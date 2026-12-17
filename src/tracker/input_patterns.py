"""Анализ паттернов ввода (клавиатура allowlist, мышь, геймпад) без глобальных хуков (слой tracker)."""

from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import dataclass
from typing import Dict, List, Optional, Set, Tuple

from .state import GameState

__all__ = [
    "INPUT_ROLES",
    "TOGGLE_INPUT_ROLES",
    "PROFILE_MAX_INPUT_ROLES",
    "PROFILE_MAX_KEYS_PER_ROLE",
    "KEY_TOKEN_TO_VK",
    "GAMEPAD_ROLE_TOKENS",
    "ACTIVITY_LABELS",
    "DEFAULT_INPUT_BINDINGS",
    "normalize_key_token",
    "default_input_profile",
    "normalize_input_profile",
    "InputSample",
    "InputClassification",
    "InputPatternClassifier",
    "sleep_with_toggle_poll",
]

INPUT_ROLES: Tuple[str, ...] = (
    "move",
    "action_combat",
    "pause_toggle",
    "inventory_toggle",
    "map_toggle",
    "interact_dialogue",
    "skip_cutscene",
)

TOGGLE_INPUT_ROLES: Tuple[str, ...] = (
    "pause_toggle",
    "inventory_toggle",
    "map_toggle",
)

PROFILE_MAX_INPUT_ROLES: int = 16
PROFILE_MAX_KEYS_PER_ROLE: int = 24

# Белый список виртуальных клавиш Win32 для GetAsyncKeyState (никаких глобальных хуков и записи текста)
KEY_TOKEN_TO_VK: Dict[str, int] = {
    "LMB": 0x01,
    "RMB": 0x02,
    "MMB": 0x04,
    "XMB1": 0x05,
    "XMB2": 0x06,
    "BACKSPACE": 0x08,
    "TAB": 0x09,
    "ENTER": 0x0D,
    "SHIFT": 0x10,
    "CTRL": 0x11,
    "ALT": 0x12,
    "PAUSE": 0x13,
    "CAPSLOCK": 0x14,
    "ESC": 0x1B,
    "SPACE": 0x20,
    "PGUP": 0x21,
    "PGDN": 0x22,
    "END": 0x23,
    "HOME": 0x24,
    "LEFT": 0x25,
    "UP": 0x26,
    "RIGHT": 0x27,
    "DOWN": 0x28,
    "INSERT": 0x2D,
    "DELETE": 0x2E,
    "LSHIFT": 0xA0,
    "RSHIFT": 0xA1,
    "LCTRL": 0xA2,
    "RCTRL": 0xA3,
    "LALT": 0xA4,
    "RALT": 0xA5,
    "OEM_TILDE": 0xC0,
}

for _digit in range(10):
    KEY_TOKEN_TO_VK[str(_digit)] = 0x30 + _digit
for _idx, _ch in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ"):
    KEY_TOKEN_TO_VK[_ch] = 0x41 + _idx
for _fn in range(1, 13):
    KEY_TOKEN_TO_VK[f"F{_fn}"] = 0x6F + _fn

GAMEPAD_ROLE_TOKENS: Tuple[str, ...] = (
    "GP_A",
    "GP_B",
    "GP_X",
    "GP_Y",
    "GP_LB",
    "GP_RB",
    "GP_LT",
    "GP_RT",
    "GP_START",
    "GP_BACK",
    "GP_LSTICK",
    "GP_RSTICK",
    "GP_DPAD",
)

_KEY_ALIASES: Dict[str, str] = {
    "ESCAPE": "ESC",
    "RETURN": "ENTER",
    "SPACEBAR": "SPACE",
    "CONTROL": "LCTRL",
    "LEFTCONTROL": "LCTRL",
    "RIGHTCONTROL": "RCTRL",
    "LEFTSHIFT": "LSHIFT",
    "RIGHTSHIFT": "RSHIFT",
    "LEFTALT": "LALT",
    "RIGHTALT": "RALT",
    "MOUSE1": "LMB",
    "LEFTMOUSEBUTTON": "LMB",
    "LEFTBUTTON": "LMB",
    "RIGHTBUTTON": "RMB",
    "MIDDLEBUTTON": "MMB",
    "MOUSELEFT": "LMB",
    "MOUSE2": "RMB",
    "RIGHTMOUSEBUTTON": "RMB",
    "MOUSERIGHT": "RMB",
    "MOUSE3": "MMB",
    "MIDDLEMOUSEBUTTON": "MMB",
    "MOUSE4": "XMB1",
    "THUMBMOUSEBUTTON": "XMB1",
    "MOUSE5": "XMB2",
    "THUMBMOUSEBUTTON2": "XMB2",
    "ARROWUP": "UP",
    "ARROWDOWN": "DOWN",
    "ARROWLEFT": "LEFT",
    "ARROWRIGHT": "RIGHT",
    "KEYW": "W",
    "KEYA": "A",
    "KEYS": "S",
    "KEYD": "D",
    "SHIFTLEFT": "LSHIFT",
    "SHIFTRIGHT": "RSHIFT",
    "CONTROLLEFT": "LCTRL",
    "CONTROLRIGHT": "RCTRL",
    "ALTLEFT": "LALT",
    "ALTRIGHT": "RALT",
    "TILDE": "OEM_TILDE",
    "BACKQUOTE": "OEM_TILDE",
    "GRAVE": "OEM_TILDE",
    "WHEEL": "WHEEL",
    "MWHEELUP": "WHEEL",
    "MWHEELDOWN": "WHEEL",
}

ACTIVITY_LABELS: Dict[str, str] = {
    "combat_active": "Бой / Экшен",
    "exploring": "Исследование",
    "ui_navigation": "Навигация в UI",
    "dialogue_reading": "Диалог / Чтение",
    "watching_cutscene": "Просмотр катсцены",
    "idle": "Бездействие",
    "unknown": "",
}

DEFAULT_INPUT_BINDINGS: Dict[str, List[str]] = {
    "move": ["W", "A", "S", "D", "UP", "DOWN", "LEFT", "RIGHT", "GP_LSTICK"],
    "action_combat": ["LMB", "RMB", "SPACE", "LSHIFT", "LCTRL", "Q", "R", "1", "2", "3", "4", "GP_X", "GP_Y", "GP_RB", "GP_RT"],
    "pause_toggle": ["ESC", "GP_START"],
    "inventory_toggle": ["I", "TAB", "B", "GP_BACK"],
    "map_toggle": ["M"],
    "interact_dialogue": ["E", "F", "ENTER", "SPACE", "GP_A"],
    "skip_cutscene": ["ESC", "SPACE", "ENTER", "GP_B"],
}

_VALID_SOURCES = {"manual", "auto_config", "genre_preset"}


def normalize_key_token(token: str) -> str:
    """Нормализует имя клавиши/кнопки в канонический токен или возвращает пустую строку."""
    raw = str(token or "").strip().upper()
    if not raw or len(raw) > 32:
        return ""
    compact = raw.replace(" ", "").replace("-", "_")
    if compact.startswith("KEY") and len(compact) == 4 and compact[3].isalpha():
        compact = compact[3]
    elif compact.startswith("DIGIT") and len(compact) == 6 and compact[5].isdigit():
        compact = compact[5]
    compact = _KEY_ALIASES.get(compact.replace("_", ""), compact)
    compact = _KEY_ALIASES.get(compact, compact)
    if compact in KEY_TOKEN_TO_VK or compact in GAMEPAD_ROLE_TOKENS or compact == "WHEEL":
        return compact
    return ""


def default_input_profile() -> Dict:
    """Возвращает дефолтный блок настроек паттернов ввода для GameProfile."""
    return {
        "enabled": False,
        "source": "manual",
        "use_as_ocr_trigger": True,
        "use_as_state_fallback": True,
        "bindings": {role: list(keys) for role, keys in DEFAULT_INPUT_BINDINGS.items()},
    }


def normalize_input_profile(raw: object, warnings_out: Optional[List[str]] = None) -> Dict:
    """Валидирует и нормализует input_profile с соблюдением лимитов импорта."""
    base = default_input_profile()
    if raw is None:
        return base
    if not isinstance(raw, dict):
        if warnings_out is not None:
            warnings_out.append("Поле 'input_profile' должно быть объектом JSON — использованы значения по умолчанию.")
        return base

    for bf in ("enabled", "use_as_ocr_trigger", "use_as_state_fallback"):
        if bf in raw:
            if isinstance(raw[bf], bool):
                base[bf] = raw[bf]
            elif warnings_out is not None:
                warnings_out.append(f"Поле 'input_profile.{bf}' должно быть true/false.")

    src = str(raw.get("source") or "manual").strip().lower()
    base["source"] = src if src in _VALID_SOURCES else "manual"

    raw_bindings = raw.get("bindings")
    if isinstance(raw_bindings, dict):
        if len(raw_bindings) > PROFILE_MAX_INPUT_ROLES:
            raise ValueError(
                f"Слишком много ролей управления в 'input_profile.bindings' ({len(raw_bindings)}). "
                f"Лимит — {PROFILE_MAX_INPUT_ROLES}."
            )
        norm_bindings: Dict[str, List[str]] = {role: list(keys) for role, keys in DEFAULT_INPUT_BINDINGS.items()}
        for role_key, raw_keys in raw_bindings.items():
            role = str(role_key or "").strip().lower()
            if role not in INPUT_ROLES:
                if warnings_out is not None and role:
                    warnings_out.append(f"Неизвестная роль управления '{role}' проигнорирована.")
                continue
            if not isinstance(raw_keys, list):
                if warnings_out is not None:
                    warnings_out.append(f"Роль 'input_profile.bindings.{role}' должна быть списком.")
                continue
            if len(raw_keys) > PROFILE_MAX_KEYS_PER_ROLE:
                raise ValueError(
                    f"Слишком много клавиш в 'input_profile.bindings.{role}' ({len(raw_keys)}). "
                    f"Лимит — {PROFILE_MAX_KEYS_PER_ROLE}."
                )
            cleaned_keys: List[str] = []
            seen: Set[str] = set()
            for item in raw_keys:
                tok = normalize_key_token(str(item or ""))
                if tok and tok not in seen:
                    seen.add(tok)
                    cleaned_keys.append(tok)
            norm_bindings[role] = cleaned_keys
        base["bindings"] = norm_bindings
    elif raw_bindings is not None and warnings_out is not None:
        warnings_out.append("Поле 'input_profile.bindings' должно быть объектом JSON.")

    return base


@dataclass(frozen=True)
class InputSample:
    """Агрегированный срез ввода за один тик (без сырых последовательностей текста)."""

    ts: float
    pressed_tokens: Tuple[str, ...] = ()
    held_tokens: Tuple[str, ...] = ()
    mouse_delta_px: float = 0.0
    mouse_clicks: int = 0
    mouse_scrolls: int = 0
    cursor_visible: bool = False
    cursor_clipped: bool = False
    gamepad_roles: Tuple[str, ...] = ()


@dataclass(frozen=True)
class InputClassification:
    """Результат классификации паттерна ввода за скользящее окно."""

    activity_mode: str = "unknown"
    activity_label: str = ""
    state_hint: Optional[GameState] = None
    confidence: float = 0.0
    trigger_ocr: bool = False
    trigger_reason: str = ""
    active_roles: Tuple[str, ...] = ()


@dataclass
class _WindowEntry:
    ts: float
    roles_pressed: Set[str]
    roles_held: Set[str]
    mouse_delta_px: float
    mouse_clicks: int
    mouse_scrolls: int
    cursor_visible: bool
    cursor_clipped: bool


class InputPatternClassifier:
    """
    Классификатор паттернов нажатий и движения мыши по скользящему окну в RAM.
    Не хранит сырые символы или текст; мгновенно очищается при потере фокуса окна.
    """

    WINDOW_SEC: float = 6.0

    def __init__(self, input_profile: Optional[Dict] = None):
        self._profile: Dict = normalize_input_profile(input_profile)
        self._token_to_roles: Dict[str, List[str]] = {}
        self._watched_tokens: Tuple[str, ...] = ()
        self._toggle_tokens: Tuple[str, ...] = ()
        self._window: deque[_WindowEntry] = deque(maxlen=20)
        self._last_toggle_ts: Dict[str, float] = {}
        self._last_move_ts: float = -1e9
        self._last_combat_ts: float = -1e9
        self._rebuild_index()

    def _rebuild_index(self) -> None:
        mapping: Dict[str, List[str]] = {}
        watched: List[str] = []
        seen: Set[str] = set()
        toggle_list: List[str] = []
        toggle_seen: Set[str] = set()
        bindings = self._profile.get("bindings") or {}
        for role, keys in bindings.items():
            if role not in INPUT_ROLES:
                continue
            is_toggle = role in TOGGLE_INPUT_ROLES
            for key in keys or []:
                tok = normalize_key_token(key)
                if not tok:
                    continue
                mapping.setdefault(tok, []).append(role)
                if tok not in seen:
                    seen.add(tok)
                    watched.append(tok)
                if is_toggle and tok not in toggle_seen:
                    toggle_seen.add(tok)
                    toggle_list.append(tok)
        self._token_to_roles = mapping
        self._watched_tokens = tuple(watched)
        self._toggle_tokens = tuple(toggle_list)

    def update_profile(self, input_profile: Optional[Dict]) -> None:
        self._profile = normalize_input_profile(input_profile)
        self._rebuild_index()

    @property
    def enabled(self) -> bool:
        return bool(self._profile.get("enabled", False))

    @property
    def use_as_ocr_trigger(self) -> bool:
        return bool(self._profile.get("use_as_ocr_trigger", True))

    @property
    def use_as_state_fallback(self) -> bool:
        return bool(self._profile.get("use_as_state_fallback", True))

    @property
    def watched_tokens(self) -> Tuple[str, ...]:
        return self._watched_tokens

    @property
    def toggle_tokens(self) -> Tuple[str, ...]:
        """Токены клавиш переключения экранов (pause/inventory/map) из профиля игры."""
        return self._toggle_tokens

    def reset(self) -> None:
        """Сбрасывает буфер ввода в RAM (обязательно при UNFOCUSED / NOT_RUNNING)."""
        self._window.clear()
        self._last_toggle_ts.clear()
        self._last_move_ts = -1e9
        self._last_combat_ts = -1e9

    def _map_tokens(self, tokens: Tuple[str, ...]) -> Set[str]:
        roles: Set[str] = set()
        for raw in tokens:
            tok = normalize_key_token(raw)
            if tok and tok in self._token_to_roles:
                roles.update(self._token_to_roles[tok])
        return roles

    def update(
        self,
        sample: InputSample,
        *,
        frame_motion_mad: float = 0.0,
        is_idle: bool = False,
    ) -> InputClassification:
        """Обновляет скользящее окно и вычисляет текущую активность и подсказку состояния."""
        now = sample.ts if sample.ts > 0 else time.monotonic()
        pressed_roles = self._map_tokens(sample.pressed_tokens) | self._map_tokens(sample.gamepad_roles)
        held_roles = self._map_tokens(sample.held_tokens) | self._map_tokens(sample.gamepad_roles)
        if sample.mouse_clicks > 0 and "LMB" in self._token_to_roles:
            pressed_roles.update(self._token_to_roles["LMB"])

        if "move" in pressed_roles or "move" in held_roles:
            self._last_move_ts = now
        if "action_combat" in pressed_roles or "action_combat" in held_roles:
            self._last_combat_ts = now

        trigger_ocr = False
        trigger_reason = ""
        toggle_pressed_now = False
        for toggle_role in TOGGLE_INPUT_ROLES:
            if toggle_role in pressed_roles:
                self._last_toggle_ts[toggle_role] = now
                toggle_pressed_now = True
                if self.use_as_ocr_trigger:
                    trigger_ocr = True
                    trigger_reason = toggle_role

        self._window.append(
            _WindowEntry(
                ts=now,
                roles_pressed=pressed_roles,
                roles_held=held_roles,
                mouse_delta_px=max(0.0, float(sample.mouse_delta_px)),
                mouse_clicks=max(0, int(sample.mouse_clicks)),
                mouse_scrolls=max(0, int(sample.mouse_scrolls)),
                cursor_visible=bool(sample.cursor_visible),
                cursor_clipped=bool(sample.cursor_clipped),
            )
        )
        while self._window and (now - self._window[0].ts) > self.WINDOW_SEC:
            self._window.popleft()

        move_ticks = sum(1 for e in self._window if "move" in e.roles_held or "move" in e.roles_pressed)
        combat_ticks = sum(1 for e in self._window if "action_combat" in e.roles_pressed or "action_combat" in e.roles_held)
        dialogue_ticks = sum(1 for e in self._window if "interact_dialogue" in e.roles_pressed)
        total_mouse_delta = sum(e.mouse_delta_px for e in self._window)
        total_clicks = sum(e.mouse_clicks for e in self._window)
        total_scrolls = sum(e.mouse_scrolls for e in self._window)
        has_any_input = (
            move_ticks > 0
            or combat_ticks > 0
            or dialogue_ticks > 0
            or total_mouse_delta >= 12.0
            or total_clicks > 0
            or total_scrolls > 0
            or bool(pressed_roles)
            or bool(held_roles)
        )

        # Проверяем недавний toggle экрана, если ПОСЛЕ него не было нового движения/боя
        last_pause_ts = self._last_toggle_ts.get("pause_toggle", -1e9)
        last_inv_ts = max(
            self._last_toggle_ts.get("inventory_toggle", -1e9),
            self._last_toggle_ts.get("map_toggle", -1e9),
        )
        recent_pause = (
            (now - last_pause_ts) <= 4.0
            and self._last_move_ts <= last_pause_ts
            and self._last_combat_ts <= last_pause_ts
        )
        recent_inv = (
            (now - last_inv_ts) <= 4.0
            and self._last_move_ts <= last_inv_ts
            and self._last_combat_ts <= last_inv_ts
        )
        recent_toggle_active = recent_pause or recent_inv

        # 1. Классификация текущей активности («что делает пользователь»)
        if recent_toggle_active and (toggle_pressed_now or sample.cursor_visible or frame_motion_mad < 1.5):
            activity_mode = "ui_navigation"
        elif is_idle or not has_any_input:
            if frame_motion_mad >= 2.0 and not sample.cursor_visible:
                activity_mode = "watching_cutscene"
            else:
                activity_mode = "idle"
        elif sample.cursor_visible and not sample.cursor_clipped and move_ticks == 0:
            if dialogue_ticks > 0 and total_scrolls == 0 and total_clicks <= 2:
                activity_mode = "dialogue_reading"
            else:
                activity_mode = "ui_navigation"
        elif combat_ticks >= 2 and (move_ticks >= 1 or total_mouse_delta >= 40.0 or sample.cursor_clipped):
            activity_mode = "combat_active"
        elif move_ticks >= 1 or (not sample.cursor_visible and total_mouse_delta >= 45.0):
            activity_mode = "exploring"
        elif dialogue_ticks >= 1 and move_ticks == 0:
            activity_mode = "dialogue_reading"
        elif total_clicks > 0 or total_scrolls > 0:
            activity_mode = "ui_navigation" if sample.cursor_visible else "combat_active"
        elif pressed_roles and pressed_roles.issubset(set(TOGGLE_INPUT_ROLES) | {"skip_cutscene"}):
            activity_mode = "ui_navigation"
        else:
            activity_mode = "exploring"

        # 2. Подсказка состояния («где пользователь в игре») с защитой от слепого toggle latch
        state_hint: Optional[GameState] = None
        confidence = 0.0

        pause_hint_ok = recent_pause and (sample.cursor_visible or activity_mode == "ui_navigation" or frame_motion_mad < 1.5)
        inv_hint_ok = recent_inv and (sample.cursor_visible or activity_mode == "ui_navigation" or frame_motion_mad < 1.5)

        if pause_hint_ok and (not inv_hint_ok or last_pause_ts >= last_inv_ts):
            state_hint = GameState.PAUSE
            confidence = 0.78
        elif inv_hint_ok:
            state_hint = GameState.INVENTORY
            confidence = 0.78
        elif activity_mode in ("combat_active", "exploring"):
            state_hint = GameState.GAMEPLAY
            confidence = 0.85 if move_ticks >= 2 or combat_ticks >= 2 else 0.65
        elif activity_mode == "ui_navigation" and not sample.cursor_clipped and move_ticks == 0 and frame_motion_mad < 1.5:
            state_hint = GameState.INVENTORY
            confidence = 0.55

        active_roles = tuple(sorted(pressed_roles | held_roles))
        return InputClassification(
            activity_mode=activity_mode,
            activity_label=ACTIVITY_LABELS.get(activity_mode, ""),
            state_hint=state_hint,
            confidence=confidence,
            trigger_ocr=trigger_ocr,
            trigger_reason=trigger_reason,
            active_roles=active_roles,
        )


async def sleep_with_toggle_poll(
    probe: object,
    duration_sec: float,
    toggle_tokens: Tuple[str, ...],
    *,
    step_sec: float = 0.055,
    min_early_wake_sec: float = 0.15,
    stop_evt: object = None,
) -> bool:
    """
    Спит `duration_sec`, при наличии `toggle_tokens` аккуратно допрашивая их каждые ~55 мс
    через `probe.sample_toggle_keys(...)` (только когда игра в фокусе, без глобальных хуков).
    Если передан `stop_evt` (threading.Event), немедленно прерывает сон при его установке.
    Возвращает True, если было зафиксировано короткое нажатие toggle-клавиши и сон прерван раньше.
    """
    dur = max(0.0, float(duration_sec))
    if dur <= 0.0:
        return False
    is_stopped = getattr(stop_evt, "is_set", None) if stop_evt is not None else None
    sampler = getattr(probe, "sample_toggle_keys", None) if probe is not None else None
    if not toggle_tokens or not callable(sampler):
        if not callable(is_stopped):
            await asyncio.sleep(dur)
            return False
        deadline = time.monotonic() + dur
        while not is_stopped():
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                break
            await asyncio.sleep(min(0.1, rem))
        return False

    start = time.monotonic()
    deadline = start + dur
    chunk = max(0.02, float(step_sec))
    latched_any = False
    while True:
        if callable(is_stopped) and is_stopped():
            return latched_any
        now = time.monotonic()
        rem = deadline - now
        if rem <= 0.0:
            return latched_any
        await asyncio.sleep(min(chunk, rem))
        if callable(is_stopped) and is_stopped():
            return latched_any
        if sampler(toggle_tokens):
            latched_any = True
        if latched_any and (time.monotonic() - start) >= min_early_wake_sec:
            return True

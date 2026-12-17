"""Модели профиля игры, дефолтные ключевые слова и парсер импорта JSON-профилей (слой tracker)."""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .input_patterns import (
    PROFILE_MAX_INPUT_ROLES,
    PROFILE_MAX_KEYS_PER_ROLE,
    default_input_profile,
    normalize_input_profile,
)
from .io_utils import is_unc_or_control_path, loads_json_bounded, read_json_file_bounded
from .signals import PROFILE_MAX_LOG_RULES, is_safe_game_log_path, normalize_log_watch_config
from .state import GameState, _BUILTIN_STATE_VALUES

__all__ = [
    "PROFILE_JSON_MAX_BYTES",
    "PROFILE_JSON_MAX_DEPTH",
    "PROFILE_MAX_KEYWORDS_PER_LIST",
    "PROFILE_MAX_KEYWORD_LEN",
    "PROFILE_MAX_CUSTOM_STATES",
    "PROFILE_MAX_TEMPLATES",
    "PROFILE_MAX_OCR_LANGS",
    "PROFILE_MAX_INPUT_ROLES",
    "PROFILE_MAX_KEYS_PER_ROLE",
    "PROFILE_MAX_LOG_RULES",
    "PROFILE_MAX_PROCESS_NAMES",
    "PROFILE_MAX_WINDOW_FILTER_LEN",
    "GameProfile",
    "normalize_process_names",
    "normalize_window_title_filter",
    "default_keywords",
    "normalize_custom_states",
    "parse_imported_profile_json",
    "sanitize_profile_dict",
    "_extract_json_object_text",
    "_is_safe_template_path",
]

PROFILE_JSON_MAX_BYTES: int = 5 * 1024 * 1024  # 5 МиБ
PROFILE_JSON_MAX_DEPTH: int = 16
PROFILE_MAX_KEYWORDS_PER_LIST: int = 250
PROFILE_MAX_KEYWORD_LEN: int = 120
PROFILE_MAX_CUSTOM_STATES: int = 32
PROFILE_MAX_TEMPLATES: int = 64
PROFILE_MAX_OCR_LANGS: int = 16
PROFILE_MAX_PROCESS_NAMES: int = 16
PROFILE_MAX_WINDOW_FILTER_LEN: int = 120

_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_ALLOWED_TEMPLATE_EXTS = {".png", ".jpg", ".jpeg", ".bmp", ".webp"}


def _is_safe_template_path(path_str: str) -> bool:
    """Проверяет, что путь к шаблону не является UNC-путём и имеет допустимое расширение изображения."""
    raw = str(path_str or "").strip()
    if is_unc_or_control_path(raw):
        return False
    ext = Path(raw).suffix.lower()
    return ext in _ALLOWED_TEMPLATE_EXTS


def _is_absolute_any_os_path(path_str: str) -> bool:
    r"""Возвращает True для абсолютных путей Windows (C:\...) и POSIX (/...)."""
    raw = str(path_str or "").strip()
    if not raw:
        return False
    if raw.startswith(("/", "\\")) or Path(raw).is_absolute():
        return True
    return len(raw) >= 2 and raw[0].isalpha() and raw[1] == ":"


def sanitize_profile_dict(
    data: Dict,
    *,
    strip_log_watch_path: bool = False,
    strip_absolute_templates: bool = False,
) -> Tuple[Dict, bool]:
    """
    Единая санитизация словаря profile.json для портативного экспорта и импорта из бэкапа.
    Очищает пути логов (jsonl_log_file/output_file), небезопасные template_paths (поддерживая
    канонический str и legacy list[str]) и небезопасный или машинно-специфичный log_watch.path.
    Возвращает `(cleaned_dict, changed)`.
    """
    if not isinstance(data, dict):
        return {}, False
    out = dict(data)
    changed = False

    for pf in ("jsonl_log_file", "output_file"):
        if out.get(pf):
            out[pf] = ""
            changed = True

    tp = out.get("template_paths")
    if isinstance(tp, dict):
        clean_tp: Dict = {}
        tp_changed = False
        for st_key, paths_val in tp.items():
            key_str = str(st_key).strip()
            if not key_str:
                tp_changed = True
                continue
            if isinstance(paths_val, str):
                p_clean = paths_val.strip()
                if p_clean and _is_safe_template_path(p_clean) and not (
                    strip_absolute_templates and _is_absolute_any_os_path(p_clean)
                ):
                    clean_tp[key_str] = p_clean
                    if p_clean != paths_val:
                        tp_changed = True
                else:
                    tp_changed = True
            elif isinstance(paths_val, list):
                kept = [
                    str(p).strip()
                    for p in paths_val
                    if isinstance(p, str)
                    and _is_safe_template_path(p)
                    and not (strip_absolute_templates and _is_absolute_any_os_path(p))
                ]
                if len(kept) != len(paths_val):
                    tp_changed = True
                if kept:
                    clean_tp[key_str] = kept
            else:
                tp_changed = True
        if tp_changed:
            out["template_paths"] = clean_tp
            changed = True

    lw = out.get("log_watch")
    if isinstance(lw, dict):
        lw_path = str(lw.get("path") or "").strip()
        should_clear_lw = (strip_log_watch_path and bool(lw_path)) or (
            bool(lw_path) and not is_safe_game_log_path(lw_path)
        )
        if should_clear_lw:
            lw_copy = dict(lw)
            lw_copy["path"] = ""
            lw_copy["enabled"] = False
            rules = lw_copy.get("rules") if isinstance(lw_copy.get("rules"), dict) else lw_copy.get("patterns")
            out["log_watch"] = lw_copy if (isinstance(rules, dict) and bool(rules)) else {}
            changed = True
        elif not lw_path and lw.get("enabled"):
            lw_copy = dict(lw)
            lw_copy["enabled"] = False
            out["log_watch"] = lw_copy
            changed = True

    return out, changed



def normalize_process_names(
    raw_list,
    *,
    primary: str = "",
    warnings_out: Optional[List[str]] = None,
) -> List[str]:
    """Нормализует список дополнительных имён процессов игры (мульти-процессный трекинг)."""
    out: List[str] = []
    primary_low = str(primary or "").strip().lower()
    seen: set[str] = {primary_low} if primary_low else set()
    if raw_list is None:
        return out
    if isinstance(raw_list, str):
        items = [p.strip() for p in re.split(r"[,;\n]+", raw_list) if p.strip()]
    elif isinstance(raw_list, list):
        items = raw_list
    else:
        if warnings_out is not None:
            warnings_out.append("Поле 'process_names' должно быть списком строк — проигнорировано.")
        return out

    for item in items:
        if not isinstance(item, str):
            continue
        cleaned = os.path.basename(item.strip())
        if not cleaned or "\x00" in cleaned or any(ch in cleaned for ch in ("/", "\\", ":", "*", "?", '"', "<", ">", "|")):
            if warnings_out is not None:
                warnings_out.append(f"Недопустимое имя процесса '{item}' в 'process_names' отброшено.")
            continue
        low = cleaned.lower()
        if low in seen:
            continue
        seen.add(low)
        out.append(cleaned)
        if len(out) >= PROFILE_MAX_PROCESS_NAMES:
            if warnings_out is not None and len(items) > PROFILE_MAX_PROCESS_NAMES:
                warnings_out.append(f"Список 'process_names' ограничен {PROFILE_MAX_PROCESS_NAMES} элементами.")
            break
    return out


def normalize_window_title_filter(
    raw_val,
    warnings_out: Optional[List[str]] = None,
) -> str:
    """Нормализует необязательный фильтр подстроки заголовка окна."""
    if raw_val is None:
        return ""
    if not isinstance(raw_val, str):
        if warnings_out is not None:
            warnings_out.append("Поле 'window_title_filter' должно быть строкой — проигнорировано.")
        return ""
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", raw_val).strip()
    if len(cleaned) > PROFILE_MAX_WINDOW_FILTER_LEN:
        cleaned = cleaned[:PROFILE_MAX_WINDOW_FILTER_LEN].strip()
        if warnings_out is not None:
            warnings_out.append(f"Поле 'window_title_filter' обрезано до {PROFILE_MAX_WINDOW_FILTER_LEN} символов.")
    return cleaned


def normalize_custom_states(raw_list, warnings_out: Optional[List[str]] = None) -> List[Dict]:
    """Нормализует список пользовательских состояний профиля и при необходимости пишет предупреждения."""
    out: List[Dict] = []
    seen: set[str] = set()
    if not isinstance(raw_list, list):
        if raw_list is not None and warnings_out is not None:
            warnings_out.append("Поле 'custom_states' должно быть списком — проигнорировано.")
        return out
    for idx, item in enumerate(raw_list):
        if not isinstance(item, dict):
            if warnings_out is not None:
                warnings_out.append(f"Пользовательское состояние #{idx + 1} отброшено: ожидался объект JSON.")
            continue
        raw_name = str(item.get("name") or item.get("label") or "").strip()
        if not raw_name:
            if warnings_out is not None:
                warnings_out.append(f"Пользовательское состояние #{idx + 1} отброшено: пустое имя ('name').")
            continue
        if raw_name.upper() in _BUILTIN_STATE_VALUES:
            if warnings_out is not None:
                warnings_out.append(f"Пользовательское состояние '{raw_name}' отброшено: имя совпадает со встроенным состоянием.")
            continue
        key_low = raw_name.lower()
        if key_low in seen:
            if warnings_out is not None:
                warnings_out.append(f"Дублирующееся пользовательское состояние '{raw_name}' отброшено.")
            continue
        seen.add(key_low)
        label = str(item.get("label") or raw_name).strip() or raw_name
        color = str(item.get("color") or "#a855f7").strip()
        if not _HEX_COLOR_RE.match(color):
            color = "#a855f7"
        count_as_play = bool(item.get("count_as_play", True))
        strong = [str(x).strip() for x in (item.get("strong") or []) if str(x).strip()]
        weak = [str(x).strip() for x in (item.get("weak") or []) if str(x).strip()]
        out.append({
            "name": raw_name,
            "label": label,
            "color": color,
            "count_as_play": count_as_play,
            "strong": strong,
            "weak": weak,
        })
    return out


def default_keywords() -> Dict[str, Dict[str, List[str]]]:
    """Дефолтный словарь ключевых слов (strong / weak) для RU и EN."""
    return {
        GameState.DEATH.value: {
            "strong": [
                "you died", "you are dead", "game over", "load last checkpoint",
                "вы погибли", "вы умерли", "вы мертвы", "игра окончена",
                "загрузить последнее сохранение", "последняя контрольная точка",
            ],
            "weak": [
                "try again", "respawn", "retry", "wasted",
                "попробовать снова", "повторить", "возродиться",
            ],
        },
        GameState.MENU.value: {
            "strong": [
                "main menu", "new game", "load game", "quit to desktop", "exit game", "title screen",
                "press any key", "press any button",
                "главное меню", "новая игра", "загрузить игру", "выйти на рабочий стол", "выход из игры",
                "нажмите любую кнопку", "нажмите любую клавишу",
            ],
            "weak": ["continue", "продолжить", "credits", "титры", "quit", "выход"],
        },
        GameState.SETTINGS.value: {
            "strong": [
                "graphics", "display", "keybindings", "key bindings", "resolution", "vsync",
                "master volume", "music volume", "sfx volume", "fullscreen", "windowed", "sensitivity",
                "графика", "видео", "аудио", "разрешение", "настройки звука", "настройки управления",
                "громкость", "полный экран", "чувствительность", "язык текста",
            ],
            "weak": [
                "settings", "options", "audio", "video", "controls", "sound", "language",
                "настройки", "параметры", "звук", "экран", "управление", "язык",
            ],
        },
        GameState.PAUSE.value: {
            "strong": [
                "paused", "game paused", "resume", "resume game", "return to main menu", "quit to menu",
                "пауза", "игра на паузе", "продолжить игру", "вернуться в игру", "в главное меню", "выйти в меню",
            ],
            "weak": ["pause", "restart", "продолжить", "заново"],
        },
        GameState.INVENTORY.value: {
            "strong": [
                "inventory", "equipment", "backpack", "skill tree", "crafting",
                "инвентарь", "снаряжение", "рюкзак", "навыки", "крафт",
            ],
            "weak": [
                "items", "weight", "character", "map", "quests",
                "предметы", "вес", "персонаж", "карта", "задания", "журнал",
            ],
        },
        GameState.CUTSCENE.value: {
            "strong": [
                "skip cutscene", "hold to skip", "press to skip", "hold esc to skip",
                "пропустить ролик", "пропустить катсцену", "удерживайте чтобы пропустить",
                "нажмите чтобы пропустить",
            ],
            "weak": [],
        },
        GameState.GAMEPLAY.value: {
            "strong": [],
            "weak": [],
        },
        GameState.LOADING.value: {
            "strong": ["loading...", "now loading", "please wait", "загрузка...", "идет загрузка", "подождите"],
            "weak": ["loading", "загрузка", "tip:", "совет:"],
        },
    }


@dataclass
class GameProfile:
    process_name: str
    process_names: List[str] = field(default_factory=list)
    window_title_filter: str = ""
    enabled: bool = True
    output_file: str = ""
    jsonl_log_file: str = ""

    idle_timeout_sec: float = 30.0
    poll_interval_sec: float = 1.0
    ocr_interval_sec: float = 1.5
    debounce_ticks: int = 2
    checkpoint_interval_sec: float = 15.0   # периодическая фиксация длинных интервалов в .jsonl
    max_cutscene_sec: float = 180.0         # максимум времени в CUTSCENE без ввода, далее -> AFK
    startup_grace_sec: float = 45.0         # фаза старта (логотипы -> LOADING) до первого MENU или таймаута

    # Гибкая настройка учёта пограничных состояний
    count_inventory_as_play: bool = True
    count_cutscenes_as_play: bool = True

    # Учёт смертей
    death_tracking_enabled: bool = True
    death_cooldown_sec: float = 15.0
    death_probe_interval_sec: float = 0.2   # шаг опроса OCR при затемнении экрана (0.1–1.0 с)
    # Разовый прогон OCR при резком затемнении / покраснении (по фронту, без спама в тёмных локациях)
    death_visual_trigger: bool = True

    # Настройки OCR
    ocr_enabled: bool = True
    ocr_only_when_cursor_visible: bool = False
    use_cursor_trigger: bool = True
    ocr_languages: Optional[List[str]] = None

    # Пороги визуального анализа (для сжатой миниатюры 64x36)
    motion_diff_threshold: float = 3.5      # порог входа в CUTSCENE (реальное движение/смена плана)
    motion_hold_threshold: float = 1.5      # порог удержания CUTSCENE в 6-сек окне (защита от пауз в диалогах)
    black_screen_std_threshold: float = 8.0
    ocr_resize_width: int = 1280

    # Мёртвая зона стиков геймпада (XInput: -32768..32767) и триггеров (0..255)
    gamepad_stick_deadzone: int = 7849
    gamepad_trigger_deadzone: int = 30

    # Опциональные шаблоны картинок: {"DEATH": "templates/skull.png", "PAUSE": "templates/pause.png"}
    template_paths: Dict[str, str] = field(default_factory=dict)
    template_threshold: float = 0.82

    # Умные неинвазивные сигналы Tier 0–2 (оптимизация OCR и детекция активности)
    phash_skip_ocr_enabled: bool = True
    audio_signal_enabled: bool = True
    io_loading_signal_enabled: bool = True
    input_profile: Dict = field(default_factory=default_input_profile)
    log_watch: Dict = field(default_factory=dict)

    keywords: Dict[str, Dict[str, List[str]]] = field(default_factory=default_keywords)
    custom_states: List[Dict] = field(default_factory=list)

    def all_process_names(self) -> List[str]:
        """Имена для матчинга: каноническое и дополнительные, в нижнем регистре.

        Копия профиля для macOS может исключить каноническое имя
        (_omit_primary_from_match): в timeline.jsonl остаётся process_name
        из profile.json, а совпадение идёт по process_names.
        """
        out: List[str] = []
        seen: set[str] = set()
        raw_names: List[str] = []
        if not getattr(self, "_omit_primary_from_match", False):
            raw_names.append(self.process_name)
        raw_names.extend(self.process_names or [])
        for raw in raw_names:
            low = str(raw or "").strip().lower()
            if low and low not in seen:
                seen.add(low)
                out.append(low)
        return out

    def matches_process(self, proc_name: Optional[str]) -> bool:
        """Проверяет, принадлежит ли имя процесса профилю (основной или один из process_names)."""
        low = str(proc_name or "").strip().lower()
        if not low:
            return False
        return low in self.all_process_names()

    def matches_window(self, proc_name: Optional[str], window_title: str = "") -> bool:
        """Проверяет совпадение процесса и (если задан) фильтра заголовка окна."""
        if not self.matches_process(proc_name):
            return False
        flt = str(self.window_title_filter or "").strip().lower()
        if not flt:
            return True
        return flt in str(window_title or "").lower()

    def to_dict(self) -> Dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict, process_override: Optional[str] = None) -> "GameProfile":
        valid_fields = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in data.items() if k in valid_fields}
        if process_override:
            filtered["process_name"] = process_override
        prof = cls(**filtered)
        defaults = default_keywords()
        for st_key, st_rules in defaults.items():
            if st_key not in prof.keywords:
                prof.keywords[st_key] = st_rules
        prof.process_names = normalize_process_names(prof.process_names, primary=prof.process_name)
        prof.window_title_filter = normalize_window_title_filter(prof.window_title_filter)
        prof.custom_states = normalize_custom_states(prof.custom_states)
        prof.input_profile = normalize_input_profile(prof.input_profile)
        prof.log_watch = normalize_log_watch_config(prof.log_watch)
        return prof

    @classmethod
    def from_json(cls, path: Path, process_override: Optional[str] = None) -> "GameProfile":
        data = read_json_file_bounded(path, max_bytes=PROFILE_JSON_MAX_BYTES, max_depth=PROFILE_JSON_MAX_DEPTH)
        return cls.from_dict(data, process_override=process_override)


def _extract_json_object_text(raw_text: str) -> str:
    """Извлекает JSON-объект из текста (убирает markdown-ограждения ```json ... ``` и лишний текст вокруг)."""
    s = (raw_text or "").strip()
    if not s:
        raise ValueError("Пустой текст JSON.")
    # Сначала ищем fenced-блок ```json ... ``` или ``` ... ```
    fence_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", s, flags=re.DOTALL | re.IGNORECASE)
    if fence_match:
        return fence_match.group(1).strip()
    if s.startswith("{") and s.endswith("}"):
        return s
    # Иначе пытаемся найти первый сбалансированный JSON-объект
    start = s.find("{")
    if start == -1:
        raise ValueError("В тексте не найден JSON-объект '{...}'.")
    depth = 0
    in_str = False
    esc = False
    for idx in range(start, len(s)):
        ch = s[idx]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return s[start:idx + 1]
    raise ValueError("Незакрытая фигурная скобка в JSON-объекте.")


def _validate_keyword_list_limit(raw_list: object, label: str) -> None:
    if not isinstance(raw_list, list):
        return
    if len(raw_list) > PROFILE_MAX_KEYWORDS_PER_LIST:
        raise ValueError(
            f"Слишком много ключевых слов в '{label}' ({len(raw_list)}). "
            f"Лимит — {PROFILE_MAX_KEYWORDS_PER_LIST}."
        )
    for item in raw_list:
        if isinstance(item, str) and len(item.strip()) > PROFILE_MAX_KEYWORD_LEN:
            raise ValueError(
                f"Ключевое слово в '{label}' слишком длинное (лимит — {PROFILE_MAX_KEYWORD_LEN} символов)."
            )


def _validate_profile_import_limits(data: Dict) -> None:
    """Проверяет жёсткие лимиты импорта профиля (число элементов и длину фраз)."""
    langs = data.get("ocr_languages")
    if isinstance(langs, list) and len(langs) > PROFILE_MAX_OCR_LANGS:
        raise ValueError(f"Слишком много языков OCR ({len(langs)}). Лимит — {PROFILE_MAX_OCR_LANGS}.")

    tpls = data.get("template_paths")
    if isinstance(tpls, dict) and len(tpls) > PROFILE_MAX_TEMPLATES:
        raise ValueError(f"Слишком много шаблонов в 'template_paths' ({len(tpls)}). Лимит — {PROFILE_MAX_TEMPLATES}.")

    cstates = data.get("custom_states")
    if isinstance(cstates, list):
        if len(cstates) > PROFILE_MAX_CUSTOM_STATES:
            raise ValueError(
                f"Слишком много пользовательских состояний ({len(cstates)}). "
                f"Лимит — {PROFILE_MAX_CUSTOM_STATES}."
            )
        for idx, cs in enumerate(cstates):
            if isinstance(cs, dict):
                cs_label = str(cs.get("name") or cs.get("label") or f"custom_states[{idx}]")
                _validate_keyword_list_limit(cs.get("strong"), f"{cs_label}.strong")
                _validate_keyword_list_limit(cs.get("weak"), f"{cs_label}.weak")

    kw = data.get("keywords")
    if isinstance(kw, dict):
        for st_key, raw_rules in kw.items():
            if isinstance(raw_rules, dict):
                _validate_keyword_list_limit(raw_rules.get("strong"), f"keywords.{st_key}.strong")
                _validate_keyword_list_limit(raw_rules.get("weak"), f"keywords.{st_key}.weak")


def parse_imported_profile_json(
    raw_text: str,
    process_override: Optional[str] = None,
    existing_profile: Optional[GameProfile] = None,
    merge_default_keywords: bool = False,
    allow_path_overrides: bool = False,
) -> Tuple[GameProfile, List[str]]:
    """
    Парсит и валидирует JSON-профиль игры (в том числе сгенерированный LLM).
    По умолчанию игнорирует пути jsonl_log_file/output_file из импорта ради безопасности.
    Возвращает (GameProfile, список предупреждений).
    """
    warnings_list: List[str] = []
    if not isinstance(raw_text, str):
        raise ValueError("Пустой текст JSON.")
    if len(raw_text) > PROFILE_JSON_MAX_BYTES or len(raw_text.encode("utf-8", errors="ignore")) > PROFILE_JSON_MAX_BYTES:
        raise ValueError(
            f"Размер JSON-профиля превышает допустимый лимит ({PROFILE_JSON_MAX_BYTES // (1024 * 1024)} МБ)."
        )
    json_str = _extract_json_object_text(raw_text)
    try:
        data = loads_json_bounded(
            json_str,
            max_bytes=PROFILE_JSON_MAX_BYTES,
            max_depth=PROFILE_JSON_MAX_DEPTH,
        )
    except json.JSONDecodeError as e:
        raise ValueError(f"Ошибка синтаксиса JSON (строка {e.lineno}, столбец {e.colno}): {e.msg}") from e

    if not isinstance(data, dict):
        raise ValueError("Корневой элемент JSON должен быть объектом {...}.")

    # Поддержка обёрток {"profile": {...}} или {"profiles": [{...}]}
    if "process_name" not in data:
        if isinstance(data.get("profile"), dict):
            data = data["profile"]
        elif isinstance(data.get("profiles"), list) and len(data["profiles"]) == 1 and isinstance(data["profiles"][0], dict):
            data = data["profiles"][0]

    _validate_profile_import_limits(data)

    proc = (process_override or data.get("process_name") or "").strip()
    if not proc:
        raise ValueError("Не указано поле 'process_name' (имя процесса игры, например 'Game.exe').")
    proc = os.path.basename(proc.replace("\\", "/"))
    if not proc.lower().endswith(".exe"):
        warnings_list.append(f"Имя процесса '{proc}' не оканчивается на .exe — проверьте корректность.")

    valid_fields = {f.name for f in GameProfile.__dataclass_fields__.values()}
    unknown_keys = [k for k in data.keys() if k not in valid_fields]
    if unknown_keys:
        warnings_list.append(f"Проигнорированы неизвестные поля: {', '.join(unknown_keys[:8])}")

    if proc.lower() == "game.exe":
        warnings_list.append("Имя процесса указано как 'Game.exe' (шаблон) — замените на реальный .exe игры.")

    # Если обновляем существующий профиль, сохраняем его значения для полей, отсутствующих в JSON
    if existing_profile is not None:
        cleaned: Dict = existing_profile.to_dict()
        cleaned["process_name"] = proc
    else:
        cleaned: Dict = {"process_name": proc}

    bool_fields = (
        "enabled", "count_inventory_as_play", "count_cutscenes_as_play",
        "death_tracking_enabled", "death_visual_trigger",
        "ocr_enabled", "ocr_only_when_cursor_visible", "use_cursor_trigger",
        "phash_skip_ocr_enabled", "audio_signal_enabled", "io_loading_signal_enabled",
    )
    for bf in bool_fields:
        if bf in data and isinstance(data[bf], bool):
            cleaned[bf] = data[bf]
        elif bf in data:
            warnings_list.append(f"Поле '{bf}' должно быть true/false — оставлено значение по умолчанию.")

    float_bounds = {
        "idle_timeout_sec": (5.0, 3600.0),
        "poll_interval_sec": (0.2, 10.0),
        "ocr_interval_sec": (0.5, 15.0),
        "checkpoint_interval_sec": (10.0, 600.0),
        "max_cutscene_sec": (30.0, 1800.0),
        "startup_grace_sec": (0.0, 300.0),
        "death_cooldown_sec": (1.0, 120.0),
        "death_probe_interval_sec": (0.1, 1.0),
        "motion_diff_threshold": (0.5, 30.0),
        "motion_hold_threshold": (0.2, 20.0),
        "black_screen_std_threshold": (0.5, 25.0),
        "template_threshold": (0.5, 0.99),
    }
    for ff, (lo, hi) in float_bounds.items():
        if ff in data and data[ff] is not None:
            if isinstance(data[ff], (int, float)) and not isinstance(data[ff], bool):
                val = float(data[ff])
                clamped = min(hi, max(lo, val))
                if clamped != val:
                    warnings_list.append(f"Поле '{ff}' ({val}) ограничено диапазоном [{lo}, {hi}] -> {clamped}.")
                cleaned[ff] = clamped
            else:
                warnings_list.append(f"Поле '{ff}' должно быть числом — оставлено значение по умолчанию.")

    int_bounds = {
        "debounce_ticks": (1, 5),
        "ocr_resize_width": (640, 2560),
        "gamepad_stick_deadzone": (0, 32000),
        "gamepad_trigger_deadzone": (0, 250),
    }
    for inf, (lo, hi) in int_bounds.items():
        if inf in data and data[inf] is not None:
            if isinstance(data[inf], (int, float)) and not isinstance(data[inf], bool):
                val = int(round(float(data[inf])))
                clamped = min(hi, max(lo, val))
                if clamped != val:
                    warnings_list.append(f"Поле '{inf}' ({val}) ограничено диапазоном [{lo}, {hi}] -> {clamped}.")
                cleaned[inf] = clamped
            else:
                warnings_list.append(f"Поле '{inf}' должно быть целым числом — оставлено значение по умолчанию.")

    # ocr_languages: None или список непустых строк
    if "ocr_languages" in data:
        langs = data["ocr_languages"]
        if langs is None:
            cleaned["ocr_languages"] = None
        elif isinstance(langs, list):
            norm_langs = [str(x).strip() for x in langs if isinstance(x, str) and x.strip()]
            cleaned["ocr_languages"] = norm_langs if norm_langs else None
        else:
            warnings_list.append("Поле 'ocr_languages' должно быть списком строк (например ['ru']) или null.")

    # Пути логов: по умолчанию защищаем от подмены из внешнего/LLM JSON
    for pf in ("jsonl_log_file", "output_file"):
        imp_val = str(data.get(pf) or "").strip() if isinstance(data.get(pf), str) else ""
        existing_val = getattr(existing_profile, pf, "") if existing_profile is not None else ""
        if allow_path_overrides and imp_val:
            cleaned[pf] = imp_val
        else:
            if imp_val and imp_val != existing_val:
                warnings_list.append(f"Поле '{pf}' из импорта проигнорировано в целях безопасности (пути логов управляются приложением).")
            if existing_profile is not None:
                cleaned[pf] = existing_val

    if isinstance(data.get("template_paths"), dict):
        safe_tpls: Dict[str, str] = {}
        for k, v in data["template_paths"].items():
            if not isinstance(k, str) or not isinstance(v, str):
                continue
            k_clean = k.strip()
            v_clean = v.strip()
            if not k_clean or not v_clean:
                continue
            if not _is_safe_template_path(v_clean):
                warnings_list.append(f"Шаблон '{k_clean}' отброшен: небезопасный путь или недопустимое расширение файла.")
                continue
            safe_tpls[k_clean] = v_clean
        cleaned["template_paths"] = safe_tpls

    if "process_names" in data and data.get("process_names") is not None:
        cleaned["process_names"] = normalize_process_names(
            data["process_names"], primary=proc, warnings_out=warnings_list
        )
    elif existing_profile is not None:
        cleaned["process_names"] = normalize_process_names(
            getattr(existing_profile, "process_names", []), primary=proc
        )

    if "window_title_filter" in data and data.get("window_title_filter") is not None:
        cleaned["window_title_filter"] = normalize_window_title_filter(
            data["window_title_filter"], warnings_out=warnings_list
        )
    elif existing_profile is not None:
        cleaned["window_title_filter"] = normalize_window_title_filter(
            getattr(existing_profile, "window_title_filter", "")
        )

    if "custom_states" in data and data.get("custom_states") is not None:
        cleaned["custom_states"] = normalize_custom_states(data["custom_states"], warnings_out=warnings_list)
    elif existing_profile is not None:
        cleaned["custom_states"] = normalize_custom_states(getattr(existing_profile, "custom_states", []))

    if "input_profile" in data and data.get("input_profile") is not None:
        cleaned["input_profile"] = normalize_input_profile(data["input_profile"], warnings_out=warnings_list)
    elif existing_profile is not None:
        cleaned["input_profile"] = normalize_input_profile(getattr(existing_profile, "input_profile", None))

    if "log_watch" in data and data.get("log_watch") is not None:
        cleaned["log_watch"] = normalize_log_watch_config(data["log_watch"], warnings_out=warnings_list)
    elif existing_profile is not None:
        cleaned["log_watch"] = normalize_log_watch_config(getattr(existing_profile, "log_watch", None))

    # Ключевые слова: валидация, нормализация и дедупликация
    defaults = default_keywords()
    if "keywords" in data and isinstance(data["keywords"], dict):
        kw_out: Dict[str, Dict[str, List[str]]] = {}
        valid_states = set(defaults.keys())
        for st_key in valid_states:
            raw_rules = data["keywords"].get(st_key)
            if isinstance(raw_rules, dict):
                strong_src = raw_rules.get("strong", []) if isinstance(raw_rules.get("strong"), list) else []
                weak_src = raw_rules.get("weak", []) if isinstance(raw_rules.get("weak"), list) else []
                if merge_default_keywords:
                    strong_src = list(defaults[st_key].get("strong", [])) + list(strong_src)
                    weak_src = list(defaults[st_key].get("weak", [])) + list(weak_src)
                strong_clean: List[str] = []
                seen_strong: set = set()
                for w in strong_src:
                    if isinstance(w, str):
                        wn = re.sub(r"\s+", " ", w.strip().lower())
                        if not wn:
                            continue
                        if len(wn) < 2:
                            warnings_list.append(f"Слово '{wn}' в {st_key}.strong слишком короткое (<2 символов) — пропущено.")
                            continue
                        if len(wn) == 2:
                            warnings_list.append(f"Слово '{wn}' в {st_key}.strong очень короткое (2 символа) — проверьте на ложные срабатывания.")
                        if wn not in seen_strong:
                            seen_strong.add(wn)
                            strong_clean.append(wn)
                weak_clean: List[str] = []
                seen_weak: set = set()
                for w in weak_src:
                    if isinstance(w, str):
                        wn = re.sub(r"\s+", " ", w.strip().lower())
                        if wn and wn not in seen_strong and wn not in seen_weak:
                            seen_weak.add(wn)
                            weak_clean.append(wn)
                kw_out[st_key] = {"strong": strong_clean, "weak": weak_clean}
            else:
                base_rules = (
                    existing_profile.keywords.get(st_key, defaults[st_key])
                    if existing_profile is not None
                    else defaults[st_key]
                )
                kw_out[st_key] = {
                    "strong": list(base_rules.get("strong", [])),
                    "weak": list(base_rules.get("weak", [])),
                }
        cleaned["keywords"] = kw_out
        if all(not r["strong"] and not r["weak"] for r in kw_out.values()):
            warnings_list.append("Все списки ключевых слов пустые — OCR не сможет определять состояния (похоже на незаполненный шаблон).")

    prof = GameProfile.from_dict(cleaned, process_override=proc)
    return prof, warnings_list

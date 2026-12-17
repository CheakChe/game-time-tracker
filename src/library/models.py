"""Базовые модели и утилиты домена библиотеки игр (слой library)."""

from __future__ import annotations

import re
import urllib.parse
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from tracker.analytics_reports import PLAY_STATUS_LABELS_RU as _PLAY_STATUS_LABELS_RU
from tracker.io_utils import is_unc_or_control_path
from tracker.platform_gate import IS_WINDOWS

__all__ = [
    "IS_WINDOWS",
    "VALID_ACH_TYPES",
    "VALID_ACH_CONFIDENCES",
    "VALID_PLAY_STATUSES",
    "MAX_GAME_TAGS",
    "MAX_GAME_TAG_LEN",
    "normalize_play_status",
    "sync_play_status_and_completed",
    "normalize_tags",
    "ALLOWED_LAUNCH_URI_SCHEMES",
    "STORE_LAUNCH_URI_SCHEMES",
    "stores_conflict",
    "is_launch_uri_compatible_with_store",
    "strip_demo_suffix",
    "slugify",
    "validate_slug",
    "format_size_bytes",
    "ALLOWED_EXECUTABLE_EXTS",
    "FORBIDDEN_WINDOWS_EXECUTABLES",
    "FORBIDDEN_POSIX_EXECUTABLES",
    "FORBIDDEN_POSIX_SCRIPT_EXTS",
    "is_safe_launch_uri",
    "is_safe_local_executable_path",
    "is_safe_local_dir_path",
    "_clamp_ach_progress",
    "make_achievement_item",
    "GameMeta",
    "ScannedGame",
]

_SLUG_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")

_WINDOWS_RESERVED_SLUGS = frozenset({
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
})

VALID_ACH_TYPES = ("", "event", "cumulative", "constraint")
VALID_ACH_CONFIDENCES = ("", "certain", "likely", "unsure")
VALID_PLAY_STATUSES = tuple(_PLAY_STATUS_LABELS_RU.keys())
MAX_GAME_TAGS = 20
MAX_GAME_TAG_LEN = 32

ALLOWED_LAUNCH_URI_SCHEMES = frozenset({
    "steam",
    "com.epicgames.launcher",
    "goggalaxy",
    "uplay",
    "ubisoft",
    "origin",
    "origin2",
    "ea",
    "eadm",
    "battlenet",
    "xbox",
    "ms-xbox",
    "playnite",
    "heroic",
    "lutris",
    "itch",
    "rockstar",
    "minecraft",
})

STORE_LAUNCH_URI_SCHEMES: Dict[str, frozenset[str]] = {
    "steam": frozenset({"steam"}),
    "epic": frozenset({"com.epicgames.launcher"}),
    "gog": frozenset({"goggalaxy"}),
    "ubisoft": frozenset({"uplay", "ubisoft"}),
    "ea": frozenset({"origin", "origin2", "ea", "eadm"}),
    "xbox": frozenset({"xbox", "ms-xbox"}),
    "itch": frozenset({"itch"}),
    "emulator": frozenset(),
}



def normalize_play_status(raw_status: Any, *, completed_fallback: bool = False) -> str:
    """Нормализует статус прохождения игры (обратная совместимость с completed)."""
    val = str(raw_status or "").strip().lower()
    if val in VALID_PLAY_STATUSES and val:
        return val
    return "completed" if completed_fallback else ""


def sync_play_status_and_completed(
    meta: "GameMeta",
    *,
    play_status: Optional[str] = None,
    completed: Optional[bool] = None,
) -> None:
    """Единообразно синхронизирует `meta.play_status` и legacy-флаг `meta.completed`."""
    if play_status is not None:
        meta.play_status = normalize_play_status(play_status)
        meta.completed = meta.play_status in ("completed", "perfect")
    elif completed is not None:
        meta.completed = bool(completed)
        if meta.completed and meta.play_status not in ("completed", "perfect"):
            meta.play_status = "completed"
        elif not meta.completed and meta.play_status in ("completed", "perfect"):
            meta.play_status = ""


def normalize_tags(raw_tags: Any) -> List[str]:
    """Нормализует пользовательские теги игры (дедупликация, до MAX_GAME_TAGS, длина до MAX_GAME_TAG_LEN)."""
    if raw_tags is None:
        return []
    if isinstance(raw_tags, str):
        items = [t.strip() for t in re.split(r"[,;\n]+", raw_tags) if t.strip()]
    elif isinstance(raw_tags, list):
        items = [str(t or "").strip() for t in raw_tags]
    else:
        return []
    out: List[str] = []
    seen: set[str] = set()
    for item in items:
        cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", item).strip()
        cleaned = re.sub(r"\s+", " ", cleaned)[:MAX_GAME_TAG_LEN].strip()
        if not cleaned:
            continue
        low = cleaned.lower()
        if low in seen:
            continue
        seen.add(low)
        out.append(cleaned)
        if len(out) >= MAX_GAME_TAGS:
            break
    return out


_DEMO_SUFFIX_RE = re.compile(
    r"(?:[\s:\-–—]+(?:demo|playtest|free\s+trial|trial\s+version|prologue)"
    r"|\s*[\(\[](?:demo|playtest|free\s+trial|trial\s+version|prologue)[\)\]])\s*$",
    re.IGNORECASE,
)


def strip_demo_suffix(title: str) -> str:
    """Убирает суффикс demo/playtest/trial/prologue в конце названия (для подсказки цели при слиянии)."""
    cur = str(title or "").strip()
    if not cur:
        return ""
    for _ in range(3):
        nxt = _DEMO_SUFFIX_RE.sub("", cur).strip(" :-–—")
        if not nxt or nxt == cur:
            break
        cur = nxt
    return cur


def slugify(name: str) -> str:
    """Преобразует название игры в безопасное имя папки."""
    s = (name or "").strip().lower()
    trans = {
        "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
        "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
        "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
        "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "",
        "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
    }
    out = "".join(trans.get(ch, ch) for ch in s)
    out = re.sub(r"[^a-z0-9]+", "_", out).strip("_")[:64]
    if not out:
        return f"game_{uuid.uuid4().hex[:6]}"
    if out in _WINDOWS_RESERVED_SLUGS:
        return f"{out}_game"
    return out


def validate_slug(slug: str) -> str:
    """Проверяет безопасность slug (защита от Path Traversal и зарезервированных имён Windows)."""
    if not isinstance(slug, str) or not _SLUG_RE.fullmatch(slug) or slug in _WINDOWS_RESERVED_SLUGS:
        raise ValueError(f"Некорректный slug игры: {slug!r}")
    return slug


def format_size_bytes(size_bytes: int) -> str:
    """Форматирует размер в байтах в человекочитаемый вид (МБ / ГБ)."""
    if not size_bytes or size_bytes <= 0:
        return "—"
    gb = size_bytes / (1024 ** 3)
    if gb >= 1.0:
        return f"{gb:.1f} ГБ"
    mb = size_bytes / (1024 ** 2)
    return f"{mb:.0f} МБ"


def is_safe_launch_uri(uri: str) -> bool:
    """Проверяет, что launch_uri использует разрешённую игровую URI-схему (защита от file://, UNC и локальных команд)."""
    s = str(uri or "").strip()
    if not s or "://" not in s or any(ch in s for ch in ("\r", "\n", "\x00")):
        return False
    if s.startswith(("\\\\", "//")):
        return False
    parsed = urllib.parse.urlsplit(s)
    scheme = (parsed.scheme or "").strip().lower()
    return scheme in ALLOWED_LAUNCH_URI_SCHEMES


def stores_conflict(existing_store: str, incoming_store: str) -> bool:
    """Возвращает True, если обе записи принадлежат разным реальным магазинам (manual совместим с любым)."""
    ex = str(existing_store or "").strip().lower()
    inc = str(incoming_store or "").strip().lower()
    if not ex or ex == "manual" or not inc or inc == "manual":
        return False
    return ex != inc


def is_launch_uri_compatible_with_store(uri: str, store: str) -> bool:
    """Проверяет, что схема launch_uri соответствует магазину игры (не допускает steam:// у GOG и т.п.)."""
    s = str(uri or "").strip()
    if not s:
        return True
    if not is_safe_launch_uri(s):
        return False
    st = str(store or "").strip().lower()
    if not st or st == "manual" or st not in STORE_LAUNCH_URI_SCHEMES:
        return True
    scheme = (urllib.parse.urlsplit(s).scheme or "").strip().lower()
    return scheme in STORE_LAUNCH_URI_SCHEMES[st]


# Известные бинарные расширения. .sh сюда не входит: на POSIX это скрипт оболочки.
ALLOWED_EXECUTABLE_EXTS = {".exe", ".com", ".appimage", ".bin"}
FORBIDDEN_WINDOWS_EXECUTABLES = frozenset({
    "cmd.exe", "powershell.exe", "pwsh.exe", "wscript.exe", "cscript.exe",
    "mshta.exe", "rundll32.exe", "regsvr32.exe", "certutil.exe", "bitsadmin.exe",
    "msiexec.exe", "conhost.exe", "bash.exe", "wsl.exe", "control.exe",
    "reg.exe", "regedit.exe", "sc.exe", "net.exe", "net1.exe",
    "schtasks.exe", "taskkill.exe", "wmic.exe", "forfiles.exe", "pcalua.exe", "hh.exe",
})
# Системные интерпретаторы и LOLBins POSIX/macOS. Сравнение по basename, без каталога.
# env закрывает обход вида `/usr/bin/env python3` через launch_args.
FORBIDDEN_POSIX_EXECUTABLES = frozenset({
    "sh", "bash", "zsh", "dash",
    "osascript", "open", "curl", "wget",
    "python", "python2", "python3", "pythonw", "pythonw2", "pythonw3",
    "perl", "ruby",
    "sudo", "launchctl",
    "env",
})
FORBIDDEN_POSIX_SCRIPT_EXTS = frozenset({
    ".command", ".scpt", ".scptd", ".applescript", ".workflow", ".pkg",
    ".sh", ".bash", ".zsh", ".py", ".pyw", ".pl", ".rb",
})
_WINDOWS_SCRIPT_EXTS = frozenset({
    ".bat", ".cmd", ".ps1", ".vbs", ".vbe", ".js", ".jse", ".wsf", ".hta", ".scr", ".pif", ".lnk",
})
_POSIX_BINARY_SUFFIXES = (".exe", ".com", ".bin", ".appimage", ".app")
# python3.12, python3.13t, pythonw3.11, perl5.34, ruby3.2.
# Хвост d/m/dm/t/td — отладочная, pymalloc и free-threaded сборки CPython.
_POSIX_VERSIONED_INTERPRETER_RE = re.compile(
    r"^(?:pythonw?[23]?(?:\.\d+)+(?:dm|td|d|m|t)?|perl\d+(?:\.\d+)*|ruby\d+(?:\.\d+)*)$"
)


def _is_unc_or_control_path(raw_path: str) -> bool:
    return is_unc_or_control_path(raw_path)


def _strip_binary_suffix(name: str) -> Optional[str]:
    """Снимает один бинарный суффикс. ``None``, если снимать нечего."""
    for ext in _POSIX_BINARY_SUFFIXES:
        if name.endswith(ext) and len(name) > len(ext):
            return name[: -len(ext)]
    return None


def _posix_interpreter_basename(basename: str) -> str:
    """Имя без бинарных суффиксов: ``python3.exe`` и ``Python.app`` не обходят запрет ``python``.

    Суффиксы снимаются по кругу, поэтому ``python.exe.app`` тоже схлопывается в ``python``.
    ``Hades.app`` становится ``hades`` и в запретный список не попадает.
    Расширение скрипта проверяется уже по этому имени: ``exploit.py.exe`` остаётся ``exploit.py``.
    """
    name = basename.lower()
    while True:
        stripped = _strip_binary_suffix(name)
        if stripped is None:
            return name
        name = stripped


def _forbidden_windows_executable_name(basename: str) -> bool:
    """Имя из ``FORBIDDEN_WINDOWS_EXECUTABLES``, в том числе под лишним суффиксом.

    ``cmd.exe`` сравнивается как есть. ``cmd.exe.exe`` снимает внешний ``.exe``
    и снова попадает в список.
    """
    name = basename.lower()
    while name:
        if name in FORBIDDEN_WINDOWS_EXECUTABLES:
            return True
        stripped = _strip_binary_suffix(name)
        if stripped is None:
            return False
        name = stripped
    return False


def is_safe_local_executable_path(exe_path: str) -> bool:
    """Проверяет, что путь к исполняемому файлу игры локальный, не LOLBin и не скрипт.

    На Windows разрешён только ``.exe``, кроме ``FORBIDDEN_WINDOWS_EXECUTABLES``.
    Имя из этого списка запрещено и под лишним бинарным суффиксом (``cmd.exe.exe``).
    На POSIX/macOS дополнительно запрещены системные интерпретаторы
    (``sh``, ``python3``, ``osascript``, ``open`` и остальные из ``FORBIDDEN_POSIX_EXECUTABLES``,
    включая версии вроде ``python3.12``, ``python3.13t`` и ``pythonw3.11``) и расширения скриптов
    (``.command``, ``.scpt``, ``.sh``, ``.py`` и остальные из ``FORBIDDEN_POSIX_SCRIPT_EXTS``).
    Бандл ``.app`` игры и бинарник без расширения остаются допустимыми.
    Суффиксы ``.exe``, ``.app``, ``.bin`` и ``.appimage`` снимаются по кругу до разрешения
    ``.exe`` на Windows и до проверки интерпретатора на POSIX: ``Python.app`` и
    ``python.exe.app`` запрещены, скрытое расширение скрипта (``exploit.py.exe``,
    ``run.sh.app``, ``evil.bat.exe``) тоже.
    """
    s = str(exe_path or "").strip()
    if _is_unc_or_control_path(s):
        return False
    basename = re.split(r"[/\\]+", s)[-1].strip().lower()
    if not basename or _forbidden_windows_executable_name(basename):
        return False
    ext = Path(basename).suffix.lower()
    if ext in _WINDOWS_SCRIPT_EXTS or ext in FORBIDDEN_POSIX_SCRIPT_EXTS:
        return False
    interpreter = _posix_interpreter_basename(basename)
    hidden_ext = Path(interpreter).suffix.lower()
    if hidden_ext in _WINDOWS_SCRIPT_EXTS or hidden_ext in FORBIDDEN_POSIX_SCRIPT_EXTS:
        return False
    if IS_WINDOWS:
        return basename.endswith(".exe")
    if interpreter in FORBIDDEN_POSIX_EXECUTABLES or _POSIX_VERSIONED_INTERPRETER_RE.fullmatch(interpreter):
        return False
    return True


def is_safe_local_dir_path(dir_path: str) -> bool:
    """Проверяет, что путь к каталогу игры локальный (не UNC и без управляющих символов)."""
    return not _is_unc_or_control_path(dir_path)


def _clamp_ach_progress(val: Any) -> int:
    """Нормализует счётчик прогресса ачивки в диапазон [0, 1_000_000]."""
    try:
        return max(0, min(1_000_000, int(val or 0)))
    except (TypeError, ValueError):
        return 0


def make_achievement_item(
    *,
    ach_id: str,
    name: str,
    description: str = "",
    icon: str = "",
    icon_gray: str = "",
    hidden: bool = False,
    percent: Optional[float] = None,
    unlocked: bool = False,
    unlocked_at: str = "",
    auto_unlocked: bool = False,
    manual_unlocked: bool = False,
    custom: bool = False,
    imported: bool = False,
    ach_type: Optional[str] = None,
    confidence: Optional[str] = None,
    progress_current: Optional[int] = None,
    progress_target: Optional[int] = None,
    user_note: Optional[str] = None,
) -> Dict:
    """Единая фабрика словаря ачивки для всех источников, импорта и пользовательских записей."""
    item: Dict = {
        "id": str(ach_id or "").strip(),
        "name": str(name or "").strip(),
        "description": str(description or "").strip(),
        "icon": str(icon or "").strip(),
        "icon_gray": str(icon_gray or "").strip(),
        "hidden": bool(hidden),
        "percent": percent,
        "unlocked": bool(unlocked),
        "unlocked_at": str(unlocked_at or "").strip(),
        "auto_unlocked": bool(auto_unlocked),
        "manual_unlocked": bool(manual_unlocked),
        "custom": bool(custom),
    }
    if imported:
        item["imported"] = True
    if ach_type is not None:
        item["ach_type"] = str(ach_type)
    if confidence is not None:
        item["confidence"] = str(confidence)
    if progress_current is not None:
        item["progress_current"] = _clamp_ach_progress(progress_current)
    if progress_target is not None:
        item["progress_target"] = _clamp_ach_progress(progress_target)
    if user_note is not None:
        item["user_note"] = str(user_note)[:300]
    return item


@dataclass
class GameMeta:
    slug: str
    title: str
    process_name: str
    store: str = "manual"           # steam | epic | gog | minecraft | horizon | manual
    app_id: str = ""                # Steam appid / Epic AppName / GOG gameID
    install_dir: str = ""
    executable_path: str = ""
    launch_uri: str = ""            # steam://rungameid/... или com.epicgames.launcher://...
    launch_args: str = ""
    size_bytes: int = 0
    version: str = ""
    developer: str = ""
    publisher: str = ""
    release_date: str = ""
    last_updated: str = ""
    description: str = ""
    genres: List[str] = field(default_factory=list)
    favorite: bool = False
    collections: List[str] = field(default_factory=list)
    added_at: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    last_played: str = ""
    hero_image: str = ""            # относительный путь внутри папки игры, напр. assets/hero.jpg
    icon_image: str = ""            # относительный путь внутри папки игры, напр. assets/icon.png
    hltb_main_hours: float = 0.0    # HowLongToBeat: Main Story (часы)
    hltb_extra_hours: float = 0.0   # HowLongToBeat: Main + Sides (часы)
    hltb_complete_hours: float = 0.0  # HowLongToBeat: Completionist (часы)
    store_playtime_sec: float = 0.0   # Базовое время в магазине на момент синка/ввода
    store_playtime_anchor_sec: float = 0.0  # Значение launched_sec трекера в момент установки store_playtime_sec
    rating: Optional[float] = None    # Личная оценка от 0.1 до 10.0
    review: str = ""                  # Личный отзыв / заметка об игре
    completed: bool = False           # Отметка «игра пройдена / завершена» (синк с play_status)
    play_status: str = ""             # '' | backlog | playing | completed | perfect | paused | dropped
    tags: List[str] = field(default_factory=list)
    metadata_sources: List[str] = field(default_factory=list)
    metadata_checked_at: str = ""                            # ISO-время последней попытки загрузки онлайн-метаданных
    metadata_source_ref: Dict = field(default_factory=dict)  # Выбранный пользователем вариант {source, id, title, year}
    hltb_source_ref: Dict = field(default_factory=dict)      # Отдельно закреплённый источник HLTB {id, title, year}
    custom_cover: bool = False                               # Обложка выбрана вручную (защита от перезаписи)
    custom_icon: bool = False                                # Иконка выбрана вручную (защита от перезаписи)
    hidden: bool = False                                     # Скрыта из основного списка сайдбара

    def to_dict(self) -> Dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict) -> "GameMeta":
        valid = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in data.items() if k in valid}
        if not filtered.get("slug"):
            filtered["slug"] = slugify(filtered.get("title") or filtered.get("process_name") or "game")
        if not filtered.get("title"):
            filtered["title"] = Path(filtered.get("process_name") or filtered["slug"]).stem
        if not filtered.get("process_name"):
            filtered["process_name"] = f"{filtered['slug']}.exe"
        if "rating" in filtered:
            raw_r = filtered.get("rating")
            if raw_r is None or raw_r == "":
                filtered["rating"] = None
            else:
                try:
                    rv = round(float(raw_r), 1)
                    filtered["rating"] = max(0.1, min(10.0, rv)) if rv > 0 else None
                except (TypeError, ValueError):
                    filtered["rating"] = None
        raw_completed = bool(filtered.get("completed", False))
        raw_status = filtered.get("play_status")
        norm_status = normalize_play_status(raw_status, completed_fallback=raw_completed)
        filtered["play_status"] = norm_status
        filtered["completed"] = norm_status in ("completed", "perfect") or (raw_completed and not norm_status)
        if "tags" in filtered:
            filtered["tags"] = normalize_tags(filtered.get("tags"))
        if "review" in filtered and filtered["review"] is None:
            filtered["review"] = ""
        if "custom_cover" in filtered:
            filtered["custom_cover"] = bool(filtered.get("custom_cover", False))
        if "custom_icon" in filtered:
            filtered["custom_icon"] = bool(filtered.get("custom_icon", False))
        if "hidden" in filtered:
            filtered["hidden"] = bool(filtered.get("hidden", False))
        if "metadata_checked_at" in filtered and filtered["metadata_checked_at"] is None:
            filtered["metadata_checked_at"] = ""
        return cls(**filtered)


@dataclass
class ScannedGame:
    title: str
    store: str
    app_id: str
    install_dir: str
    executable_path: str
    process_name: str
    launch_uri: str
    size_bytes: int = 0
    version: str = ""
    last_updated: str = ""
    store_playtime_sec: float = 0.0

    def to_dict(self) -> Dict:
        return asdict(self)

"""Единые атомарные операции записи, потоковое чтение JSONL, безопасное ограниченное чтение, ротация логов и BoundedStatCache (слой tracker)."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import threading
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Dict, Generic, Iterator, List, Optional, Sequence, Tuple, TypeVar

__all__ = [
    "LOG_MAX_BYTES",
    "JSON_DEFAULT_MAX_BYTES",
    "JSON_DEFAULT_MAX_DEPTH",
    "TIMELINE_CACHE_FILENAME",
    "TIMELINE_LINE_MAX_BYTES",
    "BoundedStatCache",
    "file_stat_sig",
    "is_unc_or_control_path",
    "has_symlink_in_path",
    "open_sqlite_readonly",
    "invalidate_timeline_cache",
    "rotate_log_file",
    "append_rotating_log_line",
    "read_bytes_bounded",
    "read_text_bounded",
    "check_json_nesting_depth",
    "loads_json_bounded",
    "read_json_file_bounded",
    "atomic_write_bytes",
    "atomic_write_text",
    "atomic_write_json",
    "write_jsonl_lines_atomic",
    "write_jsonl_records_atomic",
    "append_jsonl_record",
    "iter_jsonl_records",
    "read_jsonl_records_strict",
]

LOG_MAX_BYTES: int = 1_048_576  # 1 МиБ — единый порог ротации логов приложения
JSON_DEFAULT_MAX_BYTES: int = 10 * 1024 * 1024  # 10 МиБ
JSON_DEFAULT_MAX_DEPTH: int = 32
TIMELINE_CACHE_FILENAME: str = "timeline_cache.json"
TIMELINE_LINE_MAX_BYTES: int = 1024 * 1024  # 1 МиБ лимит длины одной строки JSONL

K = TypeVar("K")
V = TypeVar("V")


def _format_limit_mb(max_bytes: int) -> str:
    if max_bytes >= 1024 * 1024:
        mb = max_bytes / (1024 * 1024)
        return f"{int(mb)} МБ" if abs(mb - round(mb)) < 1e-9 else f"{mb:.1f} МБ"
    if max_bytes >= 1024:
        return f"{max(1, round(max_bytes / 1024))} КБ"
    return f"{max_bytes} Б"


def file_stat_sig(path: Optional[Path]) -> Tuple[int, int]:
    """Возвращает файловую сигнатуру (st_size, st_mtime_ns) или (-1, -1), если файла нет."""
    if path is None:
        return (-1, -1)
    try:
        st = path.stat()
        return (int(st.st_size), int(st.st_mtime_ns))
    except OSError:
        return (-1, -1)


def is_unc_or_control_path(raw_path: str) -> bool:
    """Возвращает True, если путь пустой, содержит управляющие символы или является сетевым UNC-путём."""
    s = str(raw_path or "").strip()
    if not s or any(ch in s for ch in ("\r", "\n", "\x00")):
        return True
    low = s.lower()
    if low.startswith(("\\\\", "//", "\\?\\unc", "//?/unc", "\\??\\unc")):
        return True
    return False


def has_symlink_in_path(path: Path, *, stop_at: Optional[Path] = None) -> bool:
    """
    Проверяет наличие символических ссылок в самом пути или его родительских каталогах.

    Если задан `stop_at`, проверяет каждый компонент относительного пути под `stop_at`
    (и сразу возвращает True при наличии `..`, не допуская обхода проверки до `.resolve()`).
    """
    if stop_at is not None:
        try:
            if path.is_absolute() or bool(path.anchor) or bool(path.drive) or bool(path.root):
                return True
            rel_parts = path.parts
        except (OSError, ValueError, TypeError):
            return True
        cur = stop_at
        for part in rel_parts:
            if part in ("", "."):
                continue
            if part == "..":
                return True
            cur = cur / part
            try:
                if cur.is_symlink():
                    return True
            except OSError:
                return True
        return False

    try:
        for anc in (path, *path.parents):
            if anc.is_symlink():
                return True
    except OSError:
        return True
    return False



def open_sqlite_readonly(path: Path, *, timeout: float = 2.0) -> sqlite3.Connection:
    """
    Открывает локальную SQLite-БД строго в режиме read-only через корректный file:// URI.
    Блокирует символические ссылки (включая родительские каталоги) и отсутствующие файлы.
    """
    p = Path(path)
    if has_symlink_in_path(p):
        raise PermissionError(f"Символическая ссылка в пути к SQLite-БД запрещена: {p}")
    if not p.is_file():
        raise FileNotFoundError(f"Файл SQLite-БД не найден: {p}")
    uri = f"{p.resolve().as_uri()}?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=float(timeout))


def invalidate_timeline_cache(jsonl_path: Path) -> bool:
    """Удаляет производный `timeline_cache.json` рядом с `timeline.jsonl`, если он существует."""
    cache_path = Path(jsonl_path).with_name(TIMELINE_CACHE_FILENAME)
    try:
        if cache_path.is_symlink() or not cache_path.is_file():
            return False
        cache_path.unlink()
        return True
    except OSError:
        return False


class BoundedStatCache(Generic[K, V]):
    """
    Потокобезопасный LRU-кэш с валидацией по сигнатуре состояния (обычно `(st_size, st_mtime_ns)`).

    Логический ключ `key` отделён от сигнатуры `sig`, поэтому при изменении файла
    старая запись перезаписывается на месте и не выедает лимит `maxsize`.
    """

    def __init__(
        self,
        maxsize: int = 128,
        *,
        copy_fn: Optional[Callable[[V], V]] = None,
    ) -> None:
        self._maxsize = max(1, int(maxsize))
        self._copy_fn = copy_fn
        self._lock = threading.RLock()
        self._entries: "OrderedDict[K, Tuple[Any, V]]" = OrderedDict()

    @property
    def maxsize(self) -> int:
        return self._maxsize

    def _clone(self, value: V) -> V:
        return self._copy_fn(value) if self._copy_fn is not None else value

    def get(self, key: K, sig: Any, *, copy_result: bool = True) -> Tuple[bool, Optional[V]]:
        """Возвращает `(True, value)` при совпадении сигнатуры (обновляя LRU), иначе `(False, None)`."""
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return False, None
            cached_sig, cached_val = entry
            if cached_sig != sig:
                return False, None
            self._entries.move_to_end(key)
            return True, (self._clone(cached_val) if copy_result else cached_val)

    def set(self, key: K, sig: Any, value: V, *, copy_result: bool = True) -> V:
        """Сохраняет значение с сигнатурой `sig`, обновляя LRU и вытесняя самую старую запись сверх `maxsize`."""
        stored = self._clone(value)
        with self._lock:
            self._entries[key] = (sig, stored)
            self._entries.move_to_end(key)
            while len(self._entries) > self._maxsize:
                self._entries.popitem(last=False)
        return self._clone(stored) if copy_result else stored

    def get_or_load(
        self,
        key: K,
        sig: Any,
        loader: Callable[[], V],
        *,
        copy_result: bool = True,
    ) -> V:
        """Возвращает значение из кэша или вычисляет через `loader()` вне блокировки и кэширует."""
        hit, val = self.get(key, sig, copy_result=copy_result)
        if hit:
            return val  # type: ignore[return-value]
        fresh = loader()
        return self.set(key, sig, fresh, copy_result=copy_result)

    def invalidate(self, key: K) -> None:
        """Удаляет конкретный ключ из кэша."""
        with self._lock:
            self._entries.pop(key, None)

    def invalidate_where(self, predicate: Callable[[K], bool]) -> int:
        """Удаляет все ключи, удовлетворяющие предикату, и возвращает число удалённых записей."""
        removed = 0
        with self._lock:
            to_drop = [k for k in self._entries if predicate(k)]
            for k in to_drop:
                self._entries.pop(k, None)
                removed += 1
        return removed

    def clear(self) -> None:
        """Полностью очищает кэш."""
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def __contains__(self, key: object) -> bool:
        with self._lock:
            return key in self._entries


def rotate_log_file(
    path: Path,
    *,
    max_bytes: int = LOG_MAX_BYTES,
    backup_suffix: str = ".log.1",
) -> bool:
    """
    Выполняет ротацию лог-файла (`foo.log` -> `foo.log.1`), если его размер превышает `max_bytes`.
    Возвращает True, если ротация была выполнена.
    """
    try:
        if not path.exists() or path.stat().st_size <= max_bytes:
            return False
        bak = path.with_suffix(backup_suffix) if path.suffix else path.with_name(f"{path.name}.1")
        os.replace(path, bak)
        return True
    except OSError:
        return False


def append_rotating_log_line(
    path: Path,
    line: str,
    *,
    max_bytes: int = LOG_MAX_BYTES,
    lock: Optional[threading.Lock] = None,
) -> None:
    """Потокобезопасно дописывает строку в лог-файл с предварительной ротацией при превышении `max_bytes`."""
    guard = lock if lock is not None else contextlib.nullcontext()
    with guard:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            rotate_log_file(path, max_bytes=max_bytes)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
                fh.flush()
        except OSError:
            pass


def read_bytes_bounded(path: Path, max_bytes: int, *, read_len: Optional[int] = None) -> bytes:
    """
    Безопасно читает файл с жёстким лимитом размера (защита от OOM и TOCTOU).
    Бросает `ValueError`, если файл превышает `max_bytes`.
    `read_len` возвращает только начало файла и не снимает проверку размера.
    """
    limit = max(1, int(max_bytes))
    st = path.stat()
    if st.st_size > limit:
        raise ValueError(f"Файл «{path.name}» слишком большой (лимит — {_format_limit_mb(limit)}).")
    take = limit + 1
    if read_len is not None:
        take = min(limit, max(0, int(read_len)))
    with path.open("rb") as fh:
        data = fh.read(take)
    if read_len is None and len(data) > limit:
        raise ValueError(f"Файл «{path.name}» слишком большой (лимит — {_format_limit_mb(limit)}).")
    return data


def read_text_bounded(
    path: Path,
    max_bytes: int,
    *,
    encodings: Sequence[str] = ("utf-8",),
    errors: str = "strict",
) -> str:
    """
    Безопасно читает текстовый файл с лимитом `max_bytes` и перебором кодировок.
    При превышении лимита бросает `ValueError`, при невозможности декодирования — `UnicodeDecodeError`.
    """
    raw = read_bytes_bounded(path, max_bytes)
    encs = tuple(encodings) if encodings else ("utf-8",)
    last_err: Optional[UnicodeDecodeError] = None
    for enc in encs:
        try:
            return raw.decode(enc, errors=errors)
        except UnicodeDecodeError as exc:
            last_err = exc
    if last_err is not None:
        raise last_err
    return raw.decode("utf-8", errors=errors)


def check_json_nesting_depth(raw_text: str, max_depth: int = JSON_DEFAULT_MAX_DEPTH) -> int:
    """
    Итеративно проверяет глубину вложенности `{` / `[` вне строковых литералов JSON.
    Предотвращает `RecursionError` при разборе глубоко вложенного или вредоносного JSON.
    """
    limit = max(1, int(max_depth))
    depth = 0
    max_seen = 0
    in_str = False
    esc = False
    for ch in raw_text:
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
            elif ch in "{[":
                depth += 1
                if depth > limit:
                    raise ValueError(
                        f"Превышена максимальная глубина вложенности JSON (лимит — {limit})."
                    )
                if depth > max_seen:
                    max_seen = depth
            elif ch in "}]":
                if depth > 0:
                    depth -= 1
    return max_seen


def loads_json_bounded(
    raw_text: str,
    *,
    max_bytes: int = JSON_DEFAULT_MAX_BYTES,
    max_depth: int = JSON_DEFAULT_MAX_DEPTH,
) -> Any:
    """
    Безопасно парсит JSON-строку с проверкой размера в байтах и максимальной глубины вложенности.
    """
    if not isinstance(raw_text, str):
        raise ValueError("Ожидалась текстовая строка JSON.")
    limit_b = max(1, int(max_bytes))
    if len(raw_text) > limit_b or len(raw_text.encode("utf-8", errors="ignore")) > limit_b:
        raise ValueError(f"Размер JSON превышает допустимый лимит ({_format_limit_mb(limit_b)}).")
    check_json_nesting_depth(raw_text, max_depth=max_depth)
    return json.loads(raw_text)


def read_json_file_bounded(
    path: Path,
    *,
    max_bytes: int = JSON_DEFAULT_MAX_BYTES,
    max_depth: int = JSON_DEFAULT_MAX_DEPTH,
    encoding: str = "utf-8",
    errors: str = "strict",
) -> Any:
    """Читает JSON-файл с диском с жёсткими лимитами размера и глубины вложенности."""
    raw_text = read_text_bounded(path, max_bytes=max_bytes, encodings=(encoding,), errors=errors)
    return loads_json_bounded(raw_text, max_bytes=max_bytes, max_depth=max_depth)


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Атомарно записывает байты на диск через временный файл + flush() + os.fsync() + os.replace()."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with tmp.open("wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    """Атомарно записывает текст на диск."""
    atomic_write_bytes(path, text.encode(encoding))


def atomic_write_json(path: Path, data: Any, indent: Optional[int] = 2) -> None:
    """Атомарно записывает JSON-объект на диск (при indent=None — компактный JSON)."""
    if indent is None:
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    else:
        payload = json.dumps(data, ensure_ascii=False, indent=indent)
    atomic_write_text(path, payload, encoding="utf-8")


def write_jsonl_lines_atomic(path: Path, lines: List[str]) -> None:
    """Атомарно перезаписывает JSONL-файл списком уже сериализованных строк."""
    payload = ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")
    atomic_write_bytes(path, payload)


def append_jsonl_record(path: Path, record: Dict) -> None:
    """Дописывает одну JSON-запись в конец JSONL-файла с flush() + os.fsync()."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())


def iter_jsonl_records(path: Path) -> Iterator[Dict]:
    """Потоково читает dict-записи из JSONL-файла с лимитом размера/глубины, пропуская пустые и повреждённые строки."""
    if not path.exists():
        return
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                s = line.strip()
                if not s:
                    continue
                try:
                    rec = loads_json_bounded(s, max_bytes=TIMELINE_LINE_MAX_BYTES, max_depth=16)
                except (json.JSONDecodeError, ValueError):
                    continue
                if isinstance(rec, dict):
                    yield rec
    except OSError:
        return


def read_jsonl_records_strict(path: Path) -> List[Dict]:
    """Читает все dict-записи из JSONL-файла, пробрасывая OSError вместо молчаливого возврата пустого списка."""
    if not path.exists():
        return []
    out: List[Dict] = []
    with path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            s = line.strip()
            if not s:
                continue
            try:
                rec = loads_json_bounded(s, max_bytes=TIMELINE_LINE_MAX_BYTES, max_depth=16)
            except (json.JSONDecodeError, ValueError):
                continue
            if isinstance(rec, dict):
                out.append(rec)
    return out


def write_jsonl_records_atomic(path: Path, records: Sequence[Dict]) -> None:
    """Атомарно перезаписывает JSONL-файл списком dict-записей и инвалидирует timeline_cache.json."""
    lines = [json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in records]
    write_jsonl_lines_atomic(path, lines)
    invalidate_timeline_cache(path)

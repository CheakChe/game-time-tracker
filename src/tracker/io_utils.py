"""Единые атомарные операции записи и потоковое чтение JSONL (слой tracker)."""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Any, Dict, Iterator, List

__all__ = [
    "atomic_write_bytes",
    "atomic_write_text",
    "atomic_write_json",
    "write_jsonl_lines_atomic",
    "append_jsonl_record",
    "iter_jsonl_records",
]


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


def atomic_write_json(path: Path, data: Any, indent: int = 2) -> None:
    """Атомарно записывает JSON-объект на диск."""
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
    """Потоково читает dict-записи из JSONL-файла, пропуская пустые и повреждённые строки."""
    if not path.exists():
        return
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                s = line.strip()
                if not s:
                    continue
                try:
                    rec = json.loads(s)
                except json.JSONDecodeError:
                    continue
                if isinstance(rec, dict):
                    yield rec
    except OSError:
        return

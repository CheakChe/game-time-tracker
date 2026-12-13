#!/usr/bin/python3
"""Rebuild .cursor/rules from master_prompt.md and agents.md.

Those files stay the only sources. The hook refreshes the generated views at
session start, before each prompt, and after a source file is edited. A source
that did not change is left untouched. If one source cannot be read, the other
is still refreshed.
"""

from __future__ import annotations

import hashlib
import json
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Source:
    name: str
    rule_name: str
    description: str
    intro: str


SOURCES: tuple[Source, ...] = (
    Source(
        name="master_prompt.md",
        rule_name="master-prompt.mdc",
        description=(
            "Свежие правила профиля из master_prompt.md. "
            "Файл генерируется автоматически, не редактировать вручную."
        ),
        intro=(
            "Источник правил профиля — только `master_prompt.md` в корне репозитория.\n"
            "Этот файл пересобирается из него при старте сессии, перед каждым сообщением "
            "и после сохранения `master_prompt.md`. Не редактируй его вручную.\n"
            "Перед генерацией или правкой профиля, JSON для импорта, ключевых слов, "
            "`custom_states` или калибровки OCR прочитай `master_prompt.md` с диска и "
            "выполни его текущий текст. Если он отличается от копии ниже, верен файл на диске.\n"
        ),
    ),
    Source(
        name="agents.md",
        rule_name="agents.mdc",
        description=(
            "Свежие правила разработки из agents.md. "
            "Файл генерируется автоматически, не редактировать вручную."
        ),
        intro=(
            "Источник правил разработки — только `agents.md` в корне репозитория.\n"
            "Этот файл пересобирается из него при старте сессии, перед каждым сообщением "
            "и после сохранения `agents.md`. Не редактируй его вручную.\n"
            "Перед правками кода прочитай `agents.md` с диска и следуй его текущему тексту. "
            "Если он отличается от копии ниже, верен файл на диске.\n"
        ),
    ),
)


def rule_path(root: Path, source: Source) -> Path:
    return root / ".cursor" / "rules" / source.rule_name


def render(source: Source, source_text: str, digest: str) -> str:
    note = (
        "---\n"
        f"description: {json.dumps(source.description, ensure_ascii=False)}\n"
        "alwaysApply: true\n"
        "---\n"
        "\n"
        f"{source.intro}\n"
        f"<!-- source: {source.name} sha256:{digest} -->\n"
        "\n"
    )
    body = source_text
    if body and not body.endswith("\n"):
        body += "\n"
    return note + body


def edited_paths(payload: dict) -> list[str]:
    found: list[str] = []
    for key in ("file_path", "filePath", "path"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            found.append(value)
    for key in ("file_paths", "files"):
        value = payload.get(key)
        if not isinstance(value, list):
            continue
        for item in value:
            if isinstance(item, str) and item:
                found.append(item)
            elif isinstance(item, dict):
                for nested in ("file_path", "filePath", "path", "uri"):
                    nested_value = item.get(nested)
                    if isinstance(nested_value, str) and nested_value:
                        found.append(nested_value)
    return found


def sources_to_sync(payload: dict) -> tuple[Source, ...]:
    event = str(payload.get("hook_event_name") or payload.get("event") or "")
    paths = edited_paths(payload)
    if event == "afterFileEdit" or (not event and paths):
        names = {Path(path).name for path in paths}
        return tuple(source for source in SOURCES if source.name in names)
    return SOURCES


def sync_source(root: Path, source: Source) -> bool:
    """Return True when the rule file was rewritten."""
    origin = root / source.name
    if not origin.is_file():
        print(f"sync_cursor_rules: missing {origin}", file=sys.stderr)
        return False
    source_text = origin.read_text(encoding="utf-8")
    digest = hashlib.sha256(source_text.encode("utf-8")).hexdigest()
    rendered = render(source, source_text, digest)
    destination = rule_path(root, source)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.is_file() and destination.read_text(encoding="utf-8") == rendered:
        return False
    temporary = destination.with_suffix(".mdc.tmp")
    temporary.write_text(rendered, encoding="utf-8")
    temporary.replace(destination)
    return True


def load_payload() -> dict:
    if sys.stdin.isatty():
        return {}
    raw = sys.stdin.read()
    if not raw.strip():
        return {}
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        print("sync_cursor_rules: ignored invalid stdin JSON", file=sys.stderr)
        return {}
    return payload if isinstance(payload, dict) else {}


def main() -> int:
    try:
        payload = load_payload()
        for source in sources_to_sync(payload):
            try:
                sync_source(ROOT, source)
            except Exception as exc:
                print(f"sync_cursor_rules: {source.name}: {exc}", file=sys.stderr)
    except Exception as exc:
        print(f"sync_cursor_rules: {exc}", file=sys.stderr)
    sys.stdout.write("{}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

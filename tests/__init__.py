"""Пакет модульных, регрессионных и архитектурных тестов Game Time Tracker."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

_SRC_DIR = str(Path(__file__).resolve().parent.parent / "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)


def _use_resolved_tempdir_when_symlink() -> None:
    """Каталог tempfile без симлинка в предках, чтобы проверки пути принимали фикстуры.

    На macOS `tempfile` указывает на `/var/folders`, а `/var` — симлинк на `/private/var`.
    На Windows временная папка обычная: окружение и кэш `tempfile` не меняются.
    """
    from tracker.io_utils import has_symlink_in_path

    current = Path(tempfile.gettempdir())
    if not has_symlink_in_path(current):
        return
    resolved = str(current.resolve())
    os.environ["TMPDIR"] = resolved
    os.environ["TEMP"] = resolved
    os.environ["TMP"] = resolved
    tempfile.tempdir = None


_use_resolved_tempdir_when_symlink()

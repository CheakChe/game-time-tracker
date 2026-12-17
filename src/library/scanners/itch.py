"""Локальный сканер библиотеки Itch.io (Butler SQLite DB, read-only) — слой library."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Dict, List, Optional

from tracker.io_utils import has_symlink_in_path, open_sqlite_readonly
from tracker.platform_gate import IS_WINDOWS

from ..models import ScannedGame, slugify
from ..network import INTEGRATION_HEALTH
from .fs_probe import (
    _compute_dir_size_bytes,
    _guess_last_updated_from_fs,
    guess_game_executable,
)

__all__ = [
    "ItchStoreScanner",
    "find_itch_butler_db",
    "scan_itch_games",
]


def find_itch_butler_db(db_path_override: Optional[Path] = None) -> Optional[Path]:
    """Ищет базу butler.db клиента Itch.io."""
    if db_path_override is not None:
        return db_path_override if db_path_override.is_file() else None
    candidates: List[Path] = []
    if IS_WINDOWS:
        appdata = os.environ.get("APPDATA", "")
        if appdata:
            candidates.append(Path(appdata) / "itch" / "db" / "butler.db")
    else:
        candidates.append(Path.home() / ".config" / "itch" / "db" / "butler.db")
    for cand in candidates:
        if cand.is_file() and not has_symlink_in_path(cand):
            return cand
    return None


def scan_itch_games(db_path_override: Optional[Path] = None) -> List[ScannedGame]:
    """Читает установленные игры из butler.db клиента Itch.io (только чтение)."""
    db_path = find_itch_butler_db(db_path_override)
    if db_path is None or has_symlink_in_path(db_path):
        return []
    results: Dict[str, ScannedGame] = {}
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = open_sqlite_readonly(db_path, timeout=2.0)
        cur = conn.cursor()
        cur.execute(
            """
            SELECT c.game_id, g.title, c.install_folder_name, c.installed_size, il.path
            FROM caves c
            JOIN games g ON g.id = c.game_id
            LEFT JOIN install_locations il ON il.id = c.install_location_id
            """
        )
        for row in cur.fetchall():
            app_id = str(row[0] or "").strip()
            title = str(row[1] or "").strip()
            folder_name = str(row[2] or "").strip()
            inst_size = int(row[3] or 0)
            base_path = str(row[4] or "").strip()
            if not app_id or not title:
                continue
            install_dir = str(Path(base_path) / folder_name) if (base_path and folder_name) else folder_name
            p_dir = Path(install_dir) if install_dir else None
            exe_path, proc_name = (
                guess_game_executable(install_dir, title)
                if (p_dir is not None and p_dir.is_dir())
                else ("", "")
            )
            if not proc_name:
                proc_name = f"{slugify(title)}.exe"
            if inst_size <= 0 and p_dir is not None and p_dir.is_dir():
                inst_size = _compute_dir_size_bytes(install_dir, max_seconds=1.5)
            results[app_id] = ScannedGame(
                title=title,
                store="itch",
                app_id=app_id,
                install_dir=install_dir,
                executable_path=exe_path,
                process_name=proc_name,
                launch_uri=f"itch://games/{app_id}",
                size_bytes=inst_size,
                last_updated=_guess_last_updated_from_fs(exe_path, install_dir),
            )
    except (sqlite3.Error, OSError, ValueError) as exc:
        INTEGRATION_HEALTH.record_error("itch_local", "parse_error", f"Ошибка чтения butler.db: {exc}", context=str(db_path))
        return []
    finally:
        if conn is not None:
            conn.close()
    games = sorted(results.values(), key=lambda g: g.title.lower())
    INTEGRATION_HEALTH.record_ok("itch_local", f"scan ({len(games)})")
    return games


class ItchStoreScanner:
    """Сканер Itch.io по единому StoreScannerProtocol."""

    store_id: str = "itch"

    def __init__(self, db_path_override: Optional[Path] = None):
        self._db_path_override = db_path_override

    def scan(self) -> List[ScannedGame]:
        return scan_itch_games(db_path_override=self._db_path_override)

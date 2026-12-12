"""Локальный сканер библиотеки GOG / GOG Galaxy 2.0 (слой library)."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Dict, List, Optional

from tracker.io_utils import open_sqlite_readonly

from ..models import IS_WINDOWS, ScannedGame, slugify
from ..network import INTEGRATION_HEALTH
from .base import find_gog_galaxy_db
from .fs_probe import guess_game_executable

__all__ = [
    "GogStoreScanner",
    "_load_gog_galaxy_playtimes",
    "scan_gog_games",
]



def _load_gog_galaxy_playtimes(db_path_override: Optional[Path] = None) -> Dict[str, int]:
    """Читает время игры из локальной SQLite-базы GOG Galaxy 2.0 (GameTimes.minutesInGame)."""
    candidates = find_gog_galaxy_db(db_path_override)

    out: Dict[str, int] = {}
    for dbp in candidates:
        if not dbp.exists():
            continue
        try:
            conn = open_sqlite_readonly(dbp, timeout=1.5)
            try:
                cur = conn.execute("SELECT releaseKey, minutesInGame FROM GameTimes WHERE minutesInGame > 0")
                for rel_key, mins in cur.fetchall():
                    if not rel_key or not mins:
                        continue
                    rk = str(rel_key).strip()
                    sec = int(mins) * 60
                    out[rk.lower()] = max(out.get(rk.lower(), 0), sec)
                    if "_" in rk:
                        gid = rk.split("_", 1)[1].lower()
                        out[gid] = max(out.get(gid, 0), sec)
            finally:
                conn.close()
            if out:
                break
        except (sqlite3.Error, OSError, ValueError) as e:
            msg = str(e)
            cat = "db_locked" if "locked" in msg.lower() else ("schema_changed" if "no such" in msg.lower() else "local_io")
            INTEGRATION_HEALTH.record_error("gog_local", cat, f"Ошибка чтения galaxy-2.0.db: {msg}", context=str(dbp))
            continue
    if out:
        INTEGRATION_HEALTH.record_ok("gog_local", "GameTimes")
    return out


def scan_gog_games() -> List[ScannedGame]:
    """Сканирует установленные игры GOG через реестр Windows."""
    if not IS_WINDOWS:
        return []
    gog_playtimes = _load_gog_galaxy_playtimes()
    games: List[ScannedGame] = []
    seen = set()
    try:
        import winreg
        for root_path in (r"SOFTWARE\WOW6432Node\GOG.com\Games", r"SOFTWARE\GOG.com\Games"):
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, root_path) as parent:
                    idx = 0
                    while True:
                        try:
                            sub_name = winreg.EnumKey(parent, idx)
                            idx += 1
                        except OSError:
                            break
                        try:
                            with winreg.OpenKey(parent, sub_name) as gk:
                                def _get(k: str) -> str:
                                    try:
                                        v, _ = winreg.QueryValueEx(gk, k)
                                        return str(v).strip()
                                    except OSError:
                                        return ""
                                title = _get("gameName")
                                game_id = _get("gameID") or sub_name
                                install_dir = _get("path")
                                exe_path = _get("exe")
                                ver = _get("ver")
                                if not title or game_id in seen:
                                    continue
                                seen.add(game_id)
                                proc_name = Path(exe_path).name if exe_path else ""
                                if not proc_name and install_dir:
                                    exe_path, proc_name = guess_game_executable(install_dir, title)
                                if not proc_name:
                                    proc_name = f"{slugify(title)}.exe"
                                games.append(
                                    ScannedGame(
                                        title=title,
                                        store="gog",
                                        app_id=game_id,
                                        install_dir=install_dir,
                                        executable_path=exe_path,
                                        process_name=proc_name,
                                        launch_uri="",
                                        size_bytes=0,
                                        version=ver,
                                        last_updated="",
                                        store_playtime_sec=float(gog_playtimes.get(f"gog_{game_id}".lower()) or gog_playtimes.get(game_id.lower()) or 0.0),
                                    )
                                )
                        except OSError:
                            continue
            except OSError:
                continue
    except Exception as e:
        INTEGRATION_HEALTH.record_error("win_registry", "local_io", f"Ошибка сканирования GOG в реестре: {e}", context=r"HKLM\SOFTWARE\GOG.com\Games")
    if games:
        INTEGRATION_HEALTH.record_ok("win_registry", f"gog_scan ({len(games)})")
    return games



class GogStoreScanner:
    """Провайдер локального сканера GOG (StoreScannerProtocol)."""

    store_id: str = "gog"

    def scan(self) -> List[ScannedGame]:
        return scan_gog_games()

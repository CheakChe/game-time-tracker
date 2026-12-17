"""Локальный сканер библиотеки GOG / GOG Galaxy 2.0 (слой library)."""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from tracker.io_utils import loads_json_bounded, open_sqlite_readonly
from tracker.platform_gate import IS_MACOS, IS_WINDOWS

from ..models import ScannedGame, slugify
from ..network import INTEGRATION_HEALTH
from .base import find_gog_galaxy_db
from .fs_probe import (
    _clean_version_string,
    _compute_dir_size_bytes,
    _guess_last_updated_from_fs,
    _guess_version_from_path,
    _read_local_marker_info,
    guess_game_executable,
    macos_bundle_version,
)

__all__ = [
    "GogStoreScanner",
    "_load_gog_galaxy_playtimes",
    "_scan_gog_galaxy_installed",
    "scan_gog_games",
]

_SQL_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")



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


def _quote_sql_ident(name: str) -> str:
    if not _SQL_IDENT_RE.match(name):
        raise ValueError(f"Недопустимое имя SQL: {name}")
    return f'"{name}"'


def _gog_sqlite_tables(conn: sqlite3.Connection) -> Dict[str, str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {str(row[0]).lower(): str(row[0]) for row in rows if row and row[0]}


def _gog_sqlite_columns(conn: sqlite3.Connection, table: str) -> Dict[str, str]:
    rows = conn.execute(f"PRAGMA table_info({_quote_sql_ident(table)})").fetchall()
    return {str(row[1]).lower(): str(row[1]) for row in rows if row and row[1]}


def _gog_title_map(conn: sqlite3.Connection, tables: Dict[str, str]) -> Dict[str, str]:
    """Возвращает {productId: title} из LimitedDetails или GamePieces."""
    titles: Dict[str, str] = {}
    limited = tables.get("limiteddetails")
    if limited:
        cols = _gog_sqlite_columns(conn, limited)
        if "productid" in cols and "title" in cols:
            sql = (
                f"SELECT {_quote_sql_ident(cols['productid'])}, {_quote_sql_ident(cols['title'])} "
                f"FROM {_quote_sql_ident(limited)}"
            )
            for pid, title in conn.execute(sql):
                name = str(title or "").strip()
                if pid is not None and name:
                    titles[str(pid)] = name
    if titles:
        return titles
    pieces = tables.get("gamepieces")
    piece_types = tables.get("gamepiecetypes")
    if not pieces or not piece_types:
        return titles
    gp_cols = _gog_sqlite_columns(conn, pieces)
    gpt_cols = _gog_sqlite_columns(conn, piece_types)
    if not {"releasekey", "gamepiecetypeid", "value"} <= set(gp_cols) or not {"id", "type"} <= set(gpt_cols):
        return titles
    sql = (
        f"SELECT gp.{_quote_sql_ident(gp_cols['releasekey'])}, gp.{_quote_sql_ident(gp_cols['value'])} "
        f"FROM {_quote_sql_ident(pieces)} gp "
        f"JOIN {_quote_sql_ident(piece_types)} gpt "
        f"ON gp.{_quote_sql_ident(gp_cols['gamepiecetypeid'])} = gpt.{_quote_sql_ident(gpt_cols['id'])} "
        f"WHERE lower(gpt.{_quote_sql_ident(gpt_cols['type'])}) = ?"
    )
    for release_key, raw in conn.execute(sql, ("title",)):
        rk = str(release_key or "")
        if not rk.lower().startswith("gog_"):
            continue
        pid = rk.split("_", 1)[1]
        if not pid or pid in titles or not isinstance(raw, str):
            continue
        try:
            parsed = loads_json_bounded(raw, max_bytes=1024 * 1024, max_depth=8)
        except (json.JSONDecodeError, ValueError, TypeError):
            continue
        if isinstance(parsed, dict):
            name = str(parsed.get("title") or "").strip()
            if name:
                titles[pid] = name
    return titles


def _gog_installed_rows(conn: sqlite3.Connection, tables: Dict[str, str]) -> List[Tuple[str, str]]:
    table = tables.get("installedbaseproducts")
    if not table:
        return []
    cols = _gog_sqlite_columns(conn, table)
    if "productid" not in cols:
        return []
    path_col = cols.get("installationpath") or cols.get("installpath") or cols.get("path")
    id_sql = _quote_sql_ident(cols["productid"])
    table_sql = _quote_sql_ident(table)
    rows: List[Tuple[str, str]] = []
    if path_col:
        sql = f"SELECT {id_sql}, {_quote_sql_ident(path_col)} FROM {table_sql}"
        for pid, path in conn.execute(sql):
            if pid is None:
                continue
            rows.append((str(pid), str(path or "").strip()))
    else:
        for (pid,) in conn.execute(f"SELECT {id_sql} FROM {table_sql}"):
            if pid is not None:
                rows.append((str(pid), ""))
    return rows


def _gog_process_fallback(title: str) -> str:
    """Имя процесса, если бинарник не найден: бандл на macOS, иначе .exe."""
    slug = slugify(title)
    if IS_MACOS:
        return f"{slug}.app"
    return f"{slug}.exe"


def _gog_install_snapshot(install_dir: str, exe_path: str) -> Tuple[int, str, str]:
    """Размер, версия и дата с диска: маркеры GOG, сегмент пути, затем версия бандла."""
    size_bytes = _compute_dir_size_bytes(install_dir, max_seconds=1.5) if install_dir else 0
    last_updated = _guess_last_updated_from_fs(exe_path, install_dir)
    version = ""
    if install_dir:
        version = str(_read_local_marker_info(install_dir).get("version") or "")
    if not version:
        version = _guess_version_from_path(exe_path, install_dir)
    if not version and exe_path:
        version = _clean_version_string(macos_bundle_version(Path(exe_path)))
    return size_bytes, version, last_updated


def _scan_gog_galaxy_installed(db_path_override: Optional[Path] = None) -> List[ScannedGame]:
    """Сканирует установленные игры GOG Galaxy по таблице InstalledBaseProducts."""
    playtimes = _load_gog_galaxy_playtimes(db_path_override)
    games: List[ScannedGame] = []
    seen = set()
    for dbp in find_gog_galaxy_db(db_path_override):
        if not dbp.is_file():
            continue
        conn = None
        try:
            conn = open_sqlite_readonly(dbp, timeout=1.5)
            tables = _gog_sqlite_tables(conn)
            titles = _gog_title_map(conn, tables)
            installed = _gog_installed_rows(conn, tables)
        except (sqlite3.Error, OSError, ValueError) as e:
            msg = str(e)
            cat = "db_locked" if "locked" in msg.lower() else ("schema_changed" if "no such" in msg.lower() else "local_io")
            INTEGRATION_HEALTH.record_error("gog_local", cat, f"Ошибка чтения установленных игр GOG Galaxy: {msg}", context=str(dbp))
            continue
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
        for game_id, install_dir in installed:
            if not game_id or game_id in seen:
                continue
            seen.add(game_id)
            title = titles.get(game_id) or (Path(install_dir).name if install_dir else "") or f"GOG {game_id}"
            exe_path, proc_name = "", ""
            if install_dir:
                exe_path, proc_name = guess_game_executable(install_dir, title)
            if not proc_name:
                proc_name = _gog_process_fallback(title)
            size_bytes, version, last_updated = _gog_install_snapshot(install_dir, exe_path)
            games.append(
                ScannedGame(
                    title=title,
                    store="gog",
                    app_id=game_id,
                    install_dir=install_dir,
                    executable_path=exe_path,
                    process_name=proc_name,
                    launch_uri=f"goggalaxy://openGameView/{game_id}",
                    size_bytes=size_bytes,
                    version=version,
                    last_updated=last_updated,
                    store_playtime_sec=float(playtimes.get(f"gog_{game_id}".lower()) or playtimes.get(game_id.lower()) or 0.0),
                )
            )
        if games:
            INTEGRATION_HEALTH.record_ok("gog_local", f"installed ({len(games)})")
            break
    return games


def scan_gog_games(db_path_override: Optional[Path] = None) -> List[ScannedGame]:
    """Сканирует установленные игры GOG: реестр Windows или база Galaxy на macOS."""
    if not IS_WINDOWS:
        return _scan_gog_galaxy_installed(db_path_override)
    return _scan_gog_registry(db_path_override)


def _scan_gog_registry(db_path_override: Optional[Path] = None) -> List[ScannedGame]:
    """Сканирует установленные игры GOG через реестр Windows."""
    gog_playtimes = _load_gog_galaxy_playtimes(db_path_override)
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
                                    proc_name = _gog_process_fallback(title)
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

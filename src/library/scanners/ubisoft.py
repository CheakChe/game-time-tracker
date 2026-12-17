"""Локальный сканер библиотеки Ubisoft Connect (слой library)."""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Optional, Tuple

from tracker.io_utils import has_symlink_in_path
from tracker.platform_gate import IS_WINDOWS

from ..models import ScannedGame, is_safe_local_dir_path, slugify
from ..network import INTEGRATION_HEALTH
from .fs_probe import (
    _compute_dir_size_bytes,
    _guess_last_updated_from_fs,
    guess_game_executable,
)

__all__ = [
    "UbisoftStoreScanner",
    "build_ubisoft_scanned_game",
    "scan_ubisoft_games",
]


def build_ubisoft_scanned_game(app_id: str, install_dir: str, title: str = "") -> Optional[ScannedGame]:
    """Строит запись ScannedGame для игры Ubisoft Connect."""
    aid = str(app_id or "").strip()
    idir = str(install_dir or "").strip().rstrip("\\/")
    if not aid or not idir or not is_safe_local_dir_path(idir):
        return None
    p_dir = Path(idir)
    if has_symlink_in_path(p_dir) or not p_dir.is_dir():
        return None
    game_title = str(title or "").strip() or p_dir.name
    if not game_title:
        return None
    exe_path, proc_name = guess_game_executable(idir, game_title)
    if not proc_name:
        proc_name = f"{slugify(game_title)}.exe"
    return ScannedGame(
        title=game_title,
        store="ubisoft",
        app_id=aid,
        install_dir=idir,
        executable_path=exe_path,
        process_name=proc_name,
        launch_uri=f"uplay://launch/{aid}/0",
        size_bytes=_compute_dir_size_bytes(idir, max_seconds=1.5),
        last_updated=_guess_last_updated_from_fs(exe_path, idir),
    )


def _discover_ubisoft_installs(
    installs_override: Optional[List[Tuple[str, str, str]]] = None,
) -> List[Tuple[str, str, str]]:
    if installs_override is not None:
        return list(installs_override)
    found: List[Tuple[str, str, str]] = []
    if not IS_WINDOWS:
        return found
    try:
        import winreg
        for reg_path in (
            r"SOFTWARE\WOW6432Node\Ubisoft\Launcher\Installs",
            r"SOFTWARE\Ubisoft\Launcher\Installs",
        ):
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, reg_path) as k:
                    idx = 0
                    while idx < 512:
                        try:
                            app_id = winreg.EnumKey(k, idx)
                            idx += 1
                        except OSError:
                            break
                        try:
                            with winreg.OpenKey(k, app_id) as sk:
                                val, _ = winreg.QueryValueEx(sk, "InstallDir")
                                if val:
                                    found.append((str(app_id).strip(), str(val).strip(), ""))
                        except OSError:
                            continue
            except FileNotFoundError:
                continue
            except OSError as exc:
                INTEGRATION_HEALTH.record_error("ubisoft_local", "parse_error", f"Ошибка чтения реестра Ubisoft Connect: {exc}")
                continue
    except ImportError:
        return found
    return found


def scan_ubisoft_games(
    installs_override: Optional[List[Tuple[str, str, str]]] = None,
) -> List[ScannedGame]:
    """Сканирует установленные игры Ubisoft Connect."""
    results: Dict[str, ScannedGame] = {}
    for app_id, install_dir, title in _discover_ubisoft_installs(installs_override):
        game = build_ubisoft_scanned_game(app_id, install_dir, title=title)
        if game is not None:
            results[game.app_id.lower()] = game
    games = sorted(results.values(), key=lambda g: g.title.lower())
    INTEGRATION_HEALTH.record_ok("ubisoft_local", f"scan ({len(games)})")
    return games


class UbisoftStoreScanner:
    """Сканер Ubisoft Connect по единому StoreScannerProtocol."""

    store_id: str = "ubisoft"

    def __init__(self, installs_override: Optional[List[Tuple[str, str, str]]] = None):
        self._installs_override = installs_override

    def scan(self) -> List[ScannedGame]:
        return scan_ubisoft_games(installs_override=self._installs_override)

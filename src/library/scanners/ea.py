"""Локальный сканер библиотеки EA App / Origin (слой library)."""

from __future__ import annotations

import os
import time
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Dict, List, Optional

from tracker.platform_gate import IS_WINDOWS

from ..models import ScannedGame, slugify
from ..network import INTEGRATION_HEALTH
from .base import _read_text_bounded
from .fs_probe import (
    _compute_dir_size_bytes,
    _guess_last_updated_from_fs,
    guess_game_executable,
)

__all__ = [
    "EaStoreScanner",
    "parse_ea_manifest_file",
    "parse_ea_installerdata_xml",
    "scan_ea_games",
]


def parse_ea_manifest_file(mfst_path: Path) -> Optional[ScannedGame]:
    """Парсит query-string манифест Origin / EA App (*.mfst)."""
    if not mfst_path.is_file() or mfst_path.is_symlink():
        return None
    try:
        raw = _read_text_bounded(mfst_path, max_bytes=128 * 1024, encoding="utf-8")
    except OSError:
        return None
    qs = raw.lstrip("?").strip()
    if not qs:
        return None
    params = urllib.parse.parse_qs(qs, keep_blank_values=False)
    app_id = str((params.get("id") or params.get("offerId") or [""])[0]).strip()
    install_dir = str((params.get("dipinstallpath") or params.get("installpath") or [""])[0]).strip().rstrip("\\/")
    if not app_id or not install_dir:
        return None
    p_dir = Path(install_dir)
    title = str((params.get("displayname") or [""])[0]).strip() or p_dir.name or mfst_path.parent.name
    if not title:
        return None
    exe_path, proc_name = guess_game_executable(install_dir, title) if p_dir.is_dir() else ("", "")
    if not proc_name:
        proc_name = f"{slugify(title)}.exe"
    return ScannedGame(
        title=title,
        store="ea",
        app_id=app_id,
        install_dir=install_dir,
        executable_path=exe_path,
        process_name=proc_name,
        launch_uri=f"origin2://game/launch?offerIds={urllib.parse.quote(app_id, safe='')}",
        size_bytes=_compute_dir_size_bytes(install_dir, max_seconds=1.5) if p_dir.is_dir() else 0,
        version=str((params.get("currentstate") or [""])[0]).strip(),
        last_updated=_guess_last_updated_from_fs(str(mfst_path), exe_path, install_dir),
    )


def parse_ea_installerdata_xml(xml_path: Path) -> Optional[ScannedGame]:
    """Парсит __Installer/installerdata.xml в папке игры EA App."""
    if not xml_path.is_file() or xml_path.is_symlink():
        return None
    try:
        raw = _read_text_bounded(xml_path, max_bytes=256 * 1024, encoding="utf-8")
        root = ET.fromstring(raw)
    except (OSError, ET.ParseError, ValueError) as exc:
        INTEGRATION_HEALTH.record_error("ea_local", "parse_error", f"Ошибка чтения installerdata.xml: {exc}", context=str(xml_path))
        return None

    install_dir = str(xml_path.parent.parent if xml_path.parent.name.lower() == "__installer" else xml_path.parent)
    app_id = ""
    for tag in (".//contentID", ".//contentIDs/contentID", ".//offerId"):
        el = root.find(tag)
        if el is not None and (el.text or "").strip():
            app_id = (el.text or "").strip()
            break
    title = ""
    for tag in (".//gameTitle", ".//gameTitles/gameTitle", ".//displayName"):
        el = root.find(tag)
        if el is not None and (el.text or "").strip():
            title = (el.text or "").strip()
            break
    if not title:
        title = Path(install_dir).name
    if not title or not app_id:
        return None

    exe_path, proc_name = guess_game_executable(install_dir, title) if Path(install_dir).is_dir() else ("", "")
    if not proc_name:
        proc_name = f"{slugify(title)}.exe"
    return ScannedGame(
        title=title,
        store="ea",
        app_id=app_id,
        install_dir=install_dir,
        executable_path=exe_path,
        process_name=proc_name,
        launch_uri=f"origin2://game/launch?offerIds={urllib.parse.quote(app_id, safe='')}",
        size_bytes=_compute_dir_size_bytes(install_dir, max_seconds=1.5) if Path(install_dir).is_dir() else 0,
        last_updated=_guess_last_updated_from_fs(str(xml_path), exe_path, install_dir),
    )


def _discover_ea_dirs(roots_override: Optional[List[Path]] = None) -> List[Path]:
    if roots_override is not None:
        return [p for p in roots_override if p.is_dir()]
    dirs: List[Path] = []
    if not IS_WINDOWS:
        return dirs
    prog_data = Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData"))
    for cand in (
        prog_data / "Origin" / "LocalContent",
        prog_data / "EA Desktop" / "InstallData",
        Path(r"C:\Program Files\EA Games"),
    ):
        if cand.is_dir():
            dirs.append(cand)
    return dirs


def _collect_ea_manifests(
    root: Path,
    *,
    max_depth: int = 4,
    max_seconds: float = 3.0,
) -> tuple[List[Path], List[Path]]:
    """Ограниченный по глубине и времени обход каталога EA/Origin (без следования по симлинкам)."""
    mfst_files: List[Path] = []
    xml_files: List[Path] = []
    deadline = time.monotonic() + max_seconds
    stack: List[tuple[Path, int]] = [(root, 0)]
    steps = 0
    while stack:
        cur, depth = stack.pop()
        steps += 1
        if (steps & 31) == 0 and time.monotonic() > deadline:
            break
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_file(follow_symlinks=False):
                            low = entry.name.lower()
                            if low.endswith(".mfst"):
                                mfst_files.append(Path(entry.path))
                            elif low == "installerdata.xml":
                                xml_files.append(Path(entry.path))
                        elif depth < max_depth and entry.is_dir(follow_symlinks=False):
                            stack.append((Path(entry.path), depth + 1))
                    except OSError:
                        continue
        except OSError:
            continue
    return mfst_files, xml_files


def scan_ea_games(roots_override: Optional[List[Path]] = None) -> List[ScannedGame]:
    """Сканирует установленные игры EA App / Origin."""
    results: Dict[str, ScannedGame] = {}
    for root in _discover_ea_dirs(roots_override):
        mfst_files, xml_files = _collect_ea_manifests(root)
        for mfst in mfst_files:
            game = parse_ea_manifest_file(mfst)
            if game is not None:
                results[game.app_id.lower()] = game
        for xml_p in xml_files:
            game = parse_ea_installerdata_xml(xml_p)
            if game is not None and game.app_id.lower() not in results:
                results[game.app_id.lower()] = game
    games = sorted(results.values(), key=lambda g: g.title.lower())
    INTEGRATION_HEALTH.record_ok("ea_local", f"scan ({len(games)})")
    return games


class EaStoreScanner:
    """Сканер EA App / Origin по единому StoreScannerProtocol."""

    store_id: str = "ea"

    def __init__(self, roots_override: Optional[List[Path]] = None):
        self._roots_override = roots_override

    def scan(self) -> List[ScannedGame]:
        return scan_ea_games(roots_override=self._roots_override)

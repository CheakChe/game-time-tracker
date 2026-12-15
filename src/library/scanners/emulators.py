"""Локальный сканер ROM-библиотек эмуляторов (RetroArch / RPCS3 / PCSX2) для RetroAchievements — слой library."""

from __future__ import annotations

from tracker.io_utils import has_symlink_in_path, is_unc_or_control_path, loads_json_bounded
from tracker.platform_gate import IS_WINDOWS
import os
import re
from pathlib import Path
from typing import Dict, List, Optional

from ..models import ScannedGame, slugify
from ..network import INTEGRATION_HEALTH
from .base import _read_text_bounded

__all__ = [
    "EMULATOR_ROM_EXTS",
    "EmulatorRomScanner",
    "parse_retroarch_playlist",
    "scan_rpcs3_games",
    "scan_pcsx2_roms",
    "scan_emulator_games",
]

EMULATOR_ROM_EXTS = frozenset({
    ".iso", ".chd", ".cso", ".bin", ".cue", ".rvz", ".wbfs",
    ".nes", ".sfc", ".smc", ".gba", ".gbc", ".gb", ".nds", ".3ds",
    ".n64", ".z64", ".v64", ".md", ".gen", ".sms", ".pce", ".zip", ".7z",
})


def parse_retroarch_playlist(lpl_path: Path) -> List[ScannedGame]:
    """Парсит JSON-плейлист RetroArch (*.lpl)."""
    if is_unc_or_control_path(str(lpl_path)) or has_symlink_in_path(lpl_path) or not lpl_path.is_file():
        return []
    try:
        raw = _read_text_bounded(lpl_path, max_bytes=4 * 1024 * 1024, encoding="utf-8")
        data = loads_json_bounded(raw, max_bytes=4 * 1024 * 1024, max_depth=24)
    except (OSError, ValueError) as exc:
        INTEGRATION_HEALTH.record_error("emulators_local", "parse_error", f"Ошибка чтения плейлиста RetroArch: {exc}", context=str(lpl_path))
        return []
    if not isinstance(data, dict):
        return []
    items = data.get("items")
    if not isinstance(items, list):
        return []
    out: List[ScannedGame] = []
    for item in items[:500]:
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or "").strip()
        rom_path = str(item.get("path") or "").strip()
        if not label and rom_path:
            label = Path(rom_path).stem
        if not label:
            continue
        crc = str(item.get("crc32") or "").strip().split("|")[0]
        app_id = f"retroarch:{crc or slugify(label)}"
        safe_rom_path = rom_path if (rom_path and not is_unc_or_control_path(rom_path)) else ""
        install_dir = str(Path(safe_rom_path).parent) if safe_rom_path else str(lpl_path.parent)
        size_bytes = 0
        if safe_rom_path:
            rp = Path(safe_rom_path)
            if not has_symlink_in_path(rp) and rp.is_file():
                try:
                    size_bytes = int(rp.stat().st_size)
                except OSError:
                    size_bytes = 0
        out.append(
            ScannedGame(
                title=label,
                store="emulator",
                app_id=app_id,
                install_dir=install_dir,
                executable_path="",
                process_name="retroarch.exe",
                launch_uri="",
                size_bytes=size_bytes,
            )
        )
    return out


def scan_rpcs3_games(rpcs3_dir: Optional[Path] = None) -> List[ScannedGame]:
    """Сканирует games.yml или dev_hdd0/game эмулятора RPCS3."""
    if rpcs3_dir is None or is_unc_or_control_path(str(rpcs3_dir)) or has_symlink_in_path(rpcs3_dir) or not rpcs3_dir.is_dir():
        return []
    out: List[ScannedGame] = []
    games_yml = rpcs3_dir / "games.yml"
    if games_yml.is_file() and not games_yml.is_symlink():
        try:
            raw = _read_text_bounded(games_yml, max_bytes=1024 * 1024, encoding="utf-8")
        except OSError:
            raw = ""
        for line in raw.splitlines():
            m = re.match(r"^\s*([A-Z0-9_-]{6,16})\s*:\s*(.+?)\s*$", line)
            if not m:
                continue
            serial, path_str = m.group(1), m.group(2).strip().strip('"').strip("'")
            if not path_str or is_unc_or_control_path(path_str):
                continue
            title = Path(path_str).name or serial
            out.append(
                ScannedGame(
                    title=title,
                    store="emulator",
                    app_id=f"rpcs3:{serial}",
                    install_dir=path_str,
                    executable_path="",
                    process_name="rpcs3.exe",
                    launch_uri="",
                )
            )
    return out


def scan_pcsx2_roms(pcsx2_roms_dir: Optional[Path] = None) -> List[ScannedGame]:
    """Сканирует каталог ROM-образов PCSX2 (.iso, .chd, .cso)."""
    if (
        pcsx2_roms_dir is None
        or is_unc_or_control_path(str(pcsx2_roms_dir))
        or has_symlink_in_path(pcsx2_roms_dir)
        or not pcsx2_roms_dir.is_dir()
    ):
        return []
    out: List[ScannedGame] = []
    try:
        entries = list(pcsx2_roms_dir.iterdir())
    except OSError:
        return []
    for entry in entries[:300]:
        if not entry.is_file() or entry.is_symlink():
            continue
        if entry.suffix.lower() not in (".iso", ".chd", ".cso", ".bin"):
            continue
        title = entry.stem.strip()
        if not title:
            continue
        try:
            sz = int(entry.stat().st_size)
        except OSError:
            sz = 0
        out.append(
            ScannedGame(
                title=title,
                store="emulator",
                app_id=f"pcsx2:{slugify(title)}",
                install_dir=str(entry.parent),
                executable_path="",
                process_name="pcsx2-qt.exe",
                launch_uri="",
                size_bytes=sz,
            )
        )
    return out


def scan_emulator_games(
    *,
    retroarch_playlists_dir: Optional[Path] = None,
    rpcs3_dir: Optional[Path] = None,
    pcsx2_roms_dir: Optional[Path] = None,
) -> List[ScannedGame]:
    """Объединяет обнаруженные ROM-библиотеки RetroArch, RPCS3 и PCSX2."""
    results: Dict[str, ScannedGame] = {}

    ra_dirs: List[Path] = []
    if retroarch_playlists_dir is not None:
        ra_dirs.append(retroarch_playlists_dir)
    elif IS_WINDOWS:
        appdata = os.environ.get("APPDATA", "")
        if appdata:
            ra_dirs.append(Path(appdata) / "RetroArch" / "playlists")
        ra_dirs.append(Path(r"C:\RetroArch-Win64\playlists"))

    for rdir in ra_dirs:
        if not rdir.is_dir():
            continue
        try:
            for lpl in rdir.glob("*.lpl"):
                for g in parse_retroarch_playlist(lpl):
                    results[g.app_id.lower()] = g
        except OSError:
            continue

    if rpcs3_dir is None and IS_WINDOWS:
        appdata = os.environ.get("APPDATA", "")
        if appdata:
            cand = Path(appdata) / "rpcs3"
            if cand.is_dir():
                rpcs3_dir = cand
    for g in scan_rpcs3_games(rpcs3_dir):
        results[g.app_id.lower()] = g

    for g in scan_pcsx2_roms(pcsx2_roms_dir):
        results[g.app_id.lower()] = g

    games = sorted(results.values(), key=lambda g: g.title.lower())
    INTEGRATION_HEALTH.record_ok("emulators_local", f"scan ({len(games)})")
    return games


class EmulatorRomScanner:
    """Сканер ROM-библиотек эмуляторов по единому StoreScannerProtocol."""

    store_id: str = "emulator"

    def __init__(
        self,
        *,
        retroarch_playlists_dir: Optional[Path] = None,
        rpcs3_dir: Optional[Path] = None,
        pcsx2_roms_dir: Optional[Path] = None,
    ):
        self._ra_dir = retroarch_playlists_dir
        self._rpcs3_dir = rpcs3_dir
        self._pcsx2_dir = pcsx2_roms_dir

    def scan(self) -> List[ScannedGame]:
        return scan_emulator_games(
            retroarch_playlists_dir=self._ra_dir,
            rpcs3_dir=self._rpcs3_dir,
            pcsx2_roms_dir=self._pcsx2_dir,
        )

"""Локальный сканер игр Xbox App / PC Game Pass (GamingServices) — слой library."""

from __future__ import annotations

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
    "XboxStoreScanner",
    "parse_xbox_microsoft_game_config",
    "scan_xbox_games",
]


def parse_xbox_microsoft_game_config(config_path: Path) -> Optional[ScannedGame]:
    """Парсит файл MicrosoftGame.config из папки игры Xbox App / PC Game Pass."""
    if not config_path.is_file() or config_path.is_symlink():
        return None
    try:
        raw = _read_text_bounded(config_path, max_bytes=256 * 1024, encoding="utf-8")
        root = ET.fromstring(raw)
    except (OSError, ET.ParseError, ValueError) as exc:
        INTEGRATION_HEALTH.record_error("xbox_local", "parse_error", f"Ошибка чтения MicrosoftGame.config: {exc}", context=str(config_path))
        return None

    install_dir = str(config_path.parent)
    identity = root.find(".//Identity")
    app_id = str(identity.attrib.get("Name") or "").strip() if identity is not None else ""
    version = str(identity.attrib.get("Version") or "").strip() if identity is not None else ""

    visuals = root.find(".//ShellVisuals")
    title = ""
    if visuals is not None:
        title = str(visuals.attrib.get("DefaultDisplayName") or "").strip()
    if not title or title.lower().startswith("ms-resource:"):
        title = config_path.parent.name
        if title.lower() == "content" and config_path.parent.parent.name:
            title = config_path.parent.parent.name
    if not title:
        return None
    if not app_id:
        app_id = slugify(title)

    exe_rel = ""
    exe_el = root.find(".//ExecutableList/Executable")
    if exe_el is not None:
        exe_rel = str(exe_el.attrib.get("Name") or "").strip()

    exe_path = ""
    proc_name = ""
    if exe_rel:
        cand = config_path.parent / exe_rel
        exe_path = str(cand)
        proc_name = cand.name
    if (not exe_path or not Path(exe_path).exists()) and install_dir:
        g_exe, g_proc = guess_game_executable(install_dir, title)
        if g_exe:
            exe_path, proc_name = g_exe, g_proc
    if not proc_name:
        proc_name = f"{slugify(title)}.exe"

    size_bytes = _compute_dir_size_bytes(install_dir, max_seconds=1.5)
    last_upd = _guess_last_updated_from_fs(str(config_path), exe_path, install_dir)
    return ScannedGame(
        title=title,
        store="xbox",
        app_id=app_id,
        install_dir=install_dir,
        executable_path=exe_path,
        process_name=proc_name,
        launch_uri=f"xbox://launch/{app_id}",
        size_bytes=size_bytes,
        version=version,
        last_updated=last_upd,
    )


def _iter_local_fixed_drives() -> List[str]:
    """Возвращает буквы только локальных фиксированных дисков (DRIVE_FIXED), исключая сетевые и оптические."""
    if not IS_WINDOWS:
        return []
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        mask = int(kernel32.GetLogicalDrives())
        drives: List[str] = []
        for idx, letter in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ"):
            if not (mask & (1 << idx)):
                continue
            if letter in ("A", "B"):
                continue
            # DRIVE_FIXED = 3 (пропускаем DRIVE_REMOTE / DRIVE_CDROM, которые могут блокировать is_dir)
            if int(kernel32.GetDriveTypeW(f"{letter}:\\")) == 3:
                drives.append(letter)
        return drives
    except (ImportError, OSError, AttributeError, ValueError):
        return ["C"]


def _discover_xbox_roots(roots_override: Optional[List[Path]] = None) -> List[Path]:
    if roots_override is not None:
        return [p for p in roots_override if p.is_dir()]
    roots: List[Path] = []
    seen: set[str] = set()

    def _add(p: Path) -> None:
        key = str(p).lower()
        if key not in seen and p.is_dir():
            seen.add(key)
            roots.append(p)

    if IS_WINDOWS:
        for letter in _iter_local_fixed_drives():
            _add(Path(f"{letter}:\\XboxGames"))
        try:
            import winreg
            reg_path = r"SYSTEM\CurrentControlSet\Services\GamingServices\PackageRepository\Root"
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, reg_path) as k:
                idx = 0
                while idx < 512:
                    try:
                        sub = winreg.EnumKey(k, idx)
                        idx += 1
                    except OSError:
                        break
                    try:
                        with winreg.OpenKey(k, sub) as sk:
                            val, _ = winreg.QueryValueEx(sk, "Root")
                            if val:
                                _add(Path(str(val).strip()))
                    except OSError:
                        continue
        except OSError:
            pass
    return roots


def scan_xbox_games(roots_override: Optional[List[Path]] = None) -> List[ScannedGame]:
    """Сканирует установленные игры Xbox App / PC Game Pass."""
    results: Dict[str, ScannedGame] = {}
    for root in _discover_xbox_roots(roots_override):
        try:
            entries = list(root.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not entry.is_dir() or entry.is_symlink():
                continue
            for cfg in (entry / "Content" / "MicrosoftGame.config", entry / "MicrosoftGame.config"):
                if cfg.is_file():
                    game = parse_xbox_microsoft_game_config(cfg)
                    if game is not None:
                        results[game.app_id.lower()] = game
                    break
    games = sorted(results.values(), key=lambda g: g.title.lower())
    INTEGRATION_HEALTH.record_ok("xbox_local", f"scan ({len(games)})")
    return games


class XboxStoreScanner:
    """Сканер Xbox App / PC Game Pass по единому StoreScannerProtocol."""

    store_id: str = "xbox"

    def __init__(self, roots_override: Optional[List[Path]] = None):
        self._roots_override = roots_override

    def scan(self) -> List[ScannedGame]:
        return scan_xbox_games(roots_override=self._roots_override)

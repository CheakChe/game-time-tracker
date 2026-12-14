"""Локальный сканер Minecraft Launcher (слой library).

Проверки пути `_safe_dir` и `_safe_file` общие со сканером Horizon.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import List, Optional

from tracker.io_utils import has_symlink_in_path
from tracker.platform_gate import IS_MACOS, IS_WINDOWS

from ..models import ScannedGame
from ..network import INTEGRATION_HEALTH
from .fs_probe import macos_launch_process_names

__all__ = [
    "MinecraftStoreScanner",
    "scan_minecraft_games",
]


def _safe_dir(path: Path) -> bool:
    try:
        return path.is_dir() and not path.is_symlink() and not has_symlink_in_path(path)
    except OSError:
        return False


def _safe_file(path: Path) -> bool:
    try:
        return path.is_file() and not path.is_symlink() and not has_symlink_in_path(path)
    except OSError:
        return False


def _macos_bundle_executable(app_path: Path) -> str:
    """Возвращает бинарник внутри .app, предпочитая имя бандла."""
    if not _safe_dir(app_path):
        return ""
    macos_dir = app_path / "Contents" / "MacOS"
    if not macos_dir.is_dir():
        return ""
    files: List[Path] = []
    try:
        for child in macos_dir.iterdir():
            if child.is_file() and not child.is_symlink() and not child.name.startswith("."):
                files.append(child)
    except OSError:
        return ""
    if not files:
        return ""
    stem = app_path.stem.lower()
    for child in files:
        if stem and stem in child.name.lower():
            return str(child)
    return str(files[0])


def _first_existing_file(candidates: List[Path]) -> str:
    for path in candidates:
        if _safe_file(path):
            return str(path)
    return ""


def _minecraft_data_dirs() -> List[Path]:
    candidates: List[Path] = []
    if IS_WINDOWS:
        appdata = os.environ.get("APPDATA", "")
        if appdata:
            candidates.append(Path(appdata) / ".minecraft")
    elif IS_MACOS:
        candidates.append(Path.home() / "Library" / "Application Support" / "minecraft")
    else:
        candidates.append(Path.home() / ".minecraft")
    return [path for path in candidates if _safe_dir(path)]


def _minecraft_launcher_executable() -> str:
    if IS_MACOS:
        homes = [Path("/Applications"), Path.home() / "Applications"]
        for root in homes:
            found = _macos_bundle_executable(root / "Minecraft.app")
            if found:
                return found
        return ""
    if IS_WINDOWS:
        local = os.environ.get("LOCALAPPDATA", "")
        prog_x86 = os.environ.get("ProgramFiles(x86)", "")
        prog = os.environ.get("PROGRAMFILES", "")
        candidates: List[Path] = []
        if local:
            candidates.append(Path(local) / "Programs" / "minecraft-launcher" / "MinecraftLauncher.exe")
            candidates.append(Path(local) / "Minecraft Launcher" / "MinecraftLauncher.exe")
        for base in (prog_x86, prog):
            if base:
                candidates.append(Path(base) / "Minecraft Launcher" / "MinecraftLauncher.exe")
        return _first_existing_file(candidates)
    return ""


def _installed_minecraft_versions(data_dir: Path) -> List[str]:
    versions_dir = data_dir / "versions"
    if not _safe_dir(versions_dir):
        return []
    found: List[str] = []
    try:
        children = sorted(versions_dir.iterdir(), key=lambda item: item.name.lower())
    except OSError:
        return []
    for child in children:
        if not child.is_dir() or child.is_symlink():
            continue
        jar = child / f"{child.name}.jar"
        if _safe_file(jar):
            found.append(child.name)
    return found


def scan_minecraft_games(
    data_dir_override: Optional[Path] = None,
    launcher_path_override: Optional[Path] = None,
) -> List[ScannedGame]:
    """Находит установленные версии Minecraft по client.jar в папке лаунчера."""
    if data_dir_override is not None:
        data_dirs = [data_dir_override] if _safe_dir(data_dir_override) else []
    else:
        data_dirs = _minecraft_data_dirs()
    if launcher_path_override is not None:
        executable = str(launcher_path_override) if _safe_file(launcher_path_override) else ""
    else:
        executable = _minecraft_launcher_executable()
    proc_name = Path(executable).name if executable else ("Minecraft.app" if IS_MACOS else "MinecraftLauncher.exe")
    games: List[ScannedGame] = []
    seen: set[str] = set()
    for data_dir in data_dirs:
        version_ids = _installed_minecraft_versions(data_dir)
        for version_id in version_ids:
            if version_id in seen:
                continue
            seen.add(version_id)
            title = "Minecraft" if len(version_ids) == 1 else f"Minecraft {version_id}"
            version_dir = data_dir / "versions" / version_id
            version_proc = proc_name
            if IS_MACOS:
                resolved = macos_launch_process_names(str(version_dir), executable, proc_name or "launcher")
                if resolved:
                    version_proc = resolved[0]
            games.append(
                ScannedGame(
                    title=title,
                    store="minecraft",
                    app_id=version_id,
                    install_dir=str(version_dir),
                    executable_path=executable,
                    process_name=version_proc,
                    launch_uri="",
                    version=version_id,
                )
            )
    INTEGRATION_HEALTH.record_ok("minecraft_local", f"scan ({len(games)})")
    return games


class MinecraftStoreScanner:
    """Сканер официального Minecraft Launcher (StoreScannerProtocol)."""

    store_id: str = "minecraft"

    def __init__(
        self,
        data_dir_override: Optional[Path] = None,
        launcher_path_override: Optional[Path] = None,
    ) -> None:
        self._data_dir_override = data_dir_override
        self._launcher_path_override = launcher_path_override

    def scan(self) -> List[ScannedGame]:
        return scan_minecraft_games(self._data_dir_override, self._launcher_path_override)


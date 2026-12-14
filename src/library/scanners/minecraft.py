"""Локальные сканеры Minecraft Launcher и Horizon (слой library)."""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from tracker.io_utils import has_symlink_in_path, loads_json_bounded, read_text_bounded
from tracker.platform_gate import IS_MACOS, IS_WINDOWS

from ..models import ScannedGame
from ..network import INTEGRATION_HEALTH
from .fs_probe import macos_launch_process_names

__all__ = [
    "HorizonStoreScanner",
    "MinecraftStoreScanner",
    "scan_horizon_games",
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


def _read_json_object(path: Path, integration: str) -> tuple[dict, bool]:
    """Читает JSON-объект. Отсутствующий файл — пустой объект без ошибки.

    Второй элемент — сбой разбора существующего файла. Ошибка уже записана
    в INTEGRATION_HEALTH, вызывающий код не должен затирать её через record_ok.
    """
    if not _safe_file(path):
        return {}, False
    try:
        raw = read_text_bounded(path, max_bytes=256 * 1024)
        data = loads_json_bounded(raw, max_bytes=256 * 1024, max_depth=8)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        INTEGRATION_HEALTH.record_error(
            integration,
            "parse_error",
            f"Ошибка разбора {path.name}: {exc}",
            context=str(path),
        )
        return {}, True
    if isinstance(data, dict):
        return data, False
    INTEGRATION_HEALTH.record_error(
        integration,
        "parse_error",
        f"Ожидался JSON-объект в {path.name}.",
        context=str(path),
    )
    return {}, True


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


def _horizon_launcher_dirs() -> List[Path]:
    candidates: List[Path] = []
    if IS_WINDOWS:
        appdata = os.environ.get("APPDATA", "")
        if appdata:
            candidates.append(Path(appdata) / "horizon-launcher")
    elif IS_MACOS:
        candidates.append(Path.home() / "Library" / "Application Support" / "horizon-launcher")
    else:
        xdg = os.environ.get("XDG_DATA_HOME", "")
        base = Path(xdg) if xdg else Path.home() / ".local" / "share"
        candidates.append(base / "horizon-launcher")
    return [path for path in candidates if _safe_dir(path)]


def _horizon_launcher_executable(version_dir: Optional[Path] = None) -> str:
    if IS_MACOS:
        for root in (Path("/Applications"), Path.home() / "Applications"):
            found = _macos_bundle_executable(root / "Horizon.app")
            if found:
                return found
        if version_dir is not None:
            return _macos_bundle_executable(version_dir / "Horizon.app")
        return ""
    if IS_WINDOWS:
        local = os.environ.get("LOCALAPPDATA", "")
        appdata = os.environ.get("APPDATA", "")
        candidates: List[Path] = []
        if local:
            candidates.append(Path(local) / "Programs" / "horizon-launcher" / "horizon-launcher.exe")
            candidates.append(Path(local) / "horizon-launcher" / "horizon-launcher.exe")
        if appdata:
            candidates.append(Path(appdata) / "horizon-launcher" / "horizon-launcher.exe")
        if version_dir is not None:
            candidates.append(version_dir / "horizon-launcher.exe")
        return _first_existing_file(candidates)
    return ""


def _version_is_ready(version_dir: Path) -> bool:
    if not version_dir.is_dir() or version_dir.is_symlink():
        return False
    if (version_dir / ".installed").is_file() or (version_dir / "Horizon.app").is_dir():
        return True
    try:
        return any(child.is_file() and child.suffix.lower() == ".exe" for child in version_dir.iterdir())
    except OSError:
        return False


def _safe_version_dir(versions_dir: Path, name: str) -> Optional[Path]:
    if not name or name in {".", ".."} or "/" in name or "\\" in name or name != Path(name).name:
        return None
    child = versions_dir / name
    if not _version_is_ready(child):
        return None
    return child


def _select_horizon_version(launcher_dir: Path) -> tuple[Optional[Path], bool]:
    versions_dir = launcher_dir / "versions"
    if not _safe_dir(versions_dir):
        return None, False
    settings, broken = _read_json_object(launcher_dir / "settings.json", "horizon_local")
    selected = str(settings.get("selected") or "").strip()
    chosen = _safe_version_dir(versions_dir, selected)
    if chosen is not None:
        return chosen, broken
    ready: List[Path] = []
    try:
        children = list(versions_dir.iterdir())
    except OSError:
        return None, broken
    for child in children:
        if _version_is_ready(child):
            ready.append(child)
    if not ready:
        return None, broken

    def _mtime(path: Path) -> float:
        marker = path / ".installed"
        try:
            return marker.stat().st_mtime if marker.is_file() else path.stat().st_mtime
        except OSError:
            return 0.0

    ready.sort(key=_mtime, reverse=True)
    return ready[0], broken


def _horizon_playtime(launcher_dir: Path) -> tuple[float, str, bool]:
    payload, broken = _read_json_object(launcher_dir / "instances.json", "horizon_local")
    instances = payload.get("instances")
    if not isinstance(instances, dict):
        return 0.0, "", broken
    horizon = instances.get("horizon")
    if not isinstance(horizon, dict):
        return 0.0, "", broken
    played = 0.0
    try:
        raw_played = horizon.get("played_secs")
        if raw_played is not None:
            played = max(0.0, float(raw_played))
    except (TypeError, ValueError):
        played = 0.0
    last_upd = ""
    try:
        ts = int(horizon.get("last_played") or 0)
        if ts > 0:
            last_upd = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OSError, OverflowError):
        last_upd = ""
    return played, last_upd, broken


def scan_horizon_games(
    launcher_dir_override: Optional[Path] = None,
    executable_override: Optional[Path] = None,
) -> List[ScannedGame]:
    """Находит выбранную установленную версию Horizon и время из instances.json."""
    if launcher_dir_override is not None:
        launcher_dirs = [launcher_dir_override] if _safe_dir(launcher_dir_override) else []
    else:
        launcher_dirs = _horizon_launcher_dirs()
    games: List[ScannedGame] = []
    had_parse_error = False
    for launcher_dir in launcher_dirs:
        version_dir, settings_broken = _select_horizon_version(launcher_dir)
        had_parse_error = had_parse_error or settings_broken
        if version_dir is None:
            continue
        if executable_override is not None:
            executable = str(executable_override) if _safe_file(executable_override) else ""
        else:
            executable = _horizon_launcher_executable(version_dir)
        played, last_upd, playtime_broken = _horizon_playtime(launcher_dir)
        had_parse_error = had_parse_error or playtime_broken
        proc_name = Path(executable).name if executable else ("Horizon.app" if IS_MACOS else "horizon-launcher.exe")
        if IS_MACOS:
            resolved = macos_launch_process_names(str(version_dir), executable, proc_name or "horizon-launcher")
            if resolved:
                proc_name = resolved[0]
        games.append(
            ScannedGame(
                title="Horizon",
                store="horizon",
                app_id=version_dir.name,
                install_dir=str(version_dir),
                executable_path=executable,
                process_name=proc_name,
                launch_uri="",
                version=version_dir.name,
                last_updated=last_upd,
                store_playtime_sec=played,
            )
        )
        break
    if not had_parse_error:
        INTEGRATION_HEALTH.record_ok("horizon_local", f"scan ({len(games)})")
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


class HorizonStoreScanner:
    """Сканер лаунчера Horizon (StoreScannerProtocol)."""

    store_id: str = "horizon"

    def __init__(
        self,
        launcher_dir_override: Optional[Path] = None,
        executable_override: Optional[Path] = None,
    ) -> None:
        self._launcher_dir_override = launcher_dir_override
        self._executable_override = executable_override

    def scan(self) -> List[ScannedGame]:
        return scan_horizon_games(self._launcher_dir_override, self._executable_override)

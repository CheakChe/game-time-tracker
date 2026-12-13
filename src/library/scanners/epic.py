"""Локальный сканер библиотеки Epic Games Store (слой library)."""

from __future__ import annotations

import base64
import json
import os
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from tracker.io_utils import has_symlink_in_path, loads_json_bounded, read_bytes_bounded, read_text_bounded
from tracker.platform_gate import IS_MACOS
from ..models import IS_WINDOWS, ScannedGame, slugify
from ..network import INTEGRATION_HEALTH
from .fs_probe import (
    _compute_dir_size_bytes,
    _guess_last_updated_from_fs,
    _guess_macos_app,
    _guess_version_from_path,
    _pick_newer_version,
    guess_game_executable,
)

__all__ = [
    "EpicStoreScanner",
    "_epic_launch_uri",
    "parse_epic_manifest_file",
    "_discover_epic_paths",
    "_load_epic_catcache_titles",
    "_load_windows_uninstall_titles",
    "parse_epic_launcher_installed_dat",
    "scan_epic_games",
]



def _epic_launch_uri(app_name: str, namespace: str = "", item_id: str = "") -> str:
    if namespace and item_id and app_name:
        return f"com.epicgames.launcher://apps/{namespace}%3A{item_id}%3A{app_name}?action=launch&silent=true"
    return f"com.epicgames.launcher://apps/{app_name}?action=launch&silent=true"


def parse_epic_manifest_file(item_path: Path) -> Optional[ScannedGame]:
    """Парсит один JSON-манифест Epic Games (*.item), включая файлы с UTF-8 BOM."""
    if has_symlink_in_path(item_path):
        return None
    try:
        data = loads_json_bounded(read_text_bounded(item_path, max_bytes=4 * 1024 * 1024, encodings=("utf-8-sig", "utf-8"), errors="ignore"), max_bytes=4 * 1024 * 1024, max_depth=24)
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None

    install_dir = str(data.get("InstallLocation") or "").strip()
    # Пропускаем недокачанные установки только если папки игры реально нет на диске
    if data.get("bIsIncompleteInstall"):
        if not install_dir or (IS_WINDOWS and not Path(install_dir).exists()):
            return None

    # Пропускаем Unreal Engine / плагины, если это явно не игра
    cats = data.get("AppCategories")
    if isinstance(cats, list):
        cats_low = {str(c).lower() for c in cats}
        if ("engines" in cats_low or "plugins" in cats_low) and "games" not in cats_low:
            return None

    app_name = str(data.get("AppName") or "").strip()
    main_game = str(data.get("MainGameAppName") or "").strip()
    # Пропускаем DLC / дополнения, оставляем основные игры
    if main_game and app_name and main_game.lower() != app_name.lower():
        return None

    title = str(data.get("DisplayName") or "").strip()
    if not title and install_dir:
        title = Path(install_dir).name
    if not title or not app_name:
        return None

    launch_rel = str(data.get("LaunchExecutable") or "").strip()
    exe_path = ""
    proc_name = ""
    if install_dir and launch_rel:
        cand = Path(install_dir) / launch_rel
        exe_path = str(cand)
        proc_name = cand.name
    if (not exe_path or not Path(exe_path).exists()) and install_dir:
        g_exe, g_proc = ("", "")
        if IS_MACOS:
            g_exe, g_proc = _guess_macos_app(install_dir, title)
        if not g_exe:
            g_exe, g_proc = guess_game_executable(install_dir, title)
        if g_exe:
            exe_path, proc_name = g_exe, g_proc
    if not proc_name:
        proc_name = f"{slugify(title)}.exe"

    try:
        size_bytes = int(data.get("InstallSize") or 0)
    except (ValueError, TypeError):
        size_bytes = 0
    if size_bytes <= 0 and install_dir:
        size_bytes = _compute_dir_size_bytes(install_dir, max_seconds=2.0)

    last_upd = _guess_last_updated_from_fs(str(item_path), exe_path, install_dir)

    ns = str(data.get("CatalogNamespace") or "").strip()
    cid = str(data.get("CatalogItemId") or "").strip()

    return ScannedGame(
        title=title,
        store="epic",
        app_id=app_name,
        install_dir=install_dir,
        executable_path=exe_path,
        process_name=proc_name,
        launch_uri=_epic_launch_uri(app_name, ns, cid),
        size_bytes=size_bytes,
        version=str(data.get("AppVersionString") or "").strip(),
        last_updated=last_upd,
    )


def _discover_epic_paths(
    manifests_dir_override: Optional[Path] = None,
    launcher_dat_override: Optional[Path] = None,
) -> Tuple[List[Path], List[Path]]:
    """Находит папки Manifests и файлы LauncherInstalled.dat на Windows и macOS."""
    manifest_dirs: List[Path] = []
    dat_files: List[Path] = []

    def _add_dir(p: Path) -> None:
        key = str(p).lower()
        if all(str(x).lower() != key for x in manifest_dirs):
            manifest_dirs.append(p)

    def _add_dat(p: Path) -> None:
        key = str(p).lower()
        if all(str(x).lower() != key for x in dat_files):
            dat_files.append(p)

    if manifests_dir_override is not None:
        _add_dir(manifests_dir_override)
    if launcher_dat_override is not None:
        _add_dat(launcher_dat_override)

    if manifests_dir_override is not None or launcher_dat_override is not None:
        return manifest_dirs, dat_files

    # 1. Реестр Windows (пользовательский AppDataPath / EOS ModSdkMetadataDir)
    if IS_WINDOWS:
        try:
            import winreg
            reg_queries = (
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Epic Games\EpicGamesLauncher", "AppDataPath"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Epic Games\EpicGamesLauncher", "AppDataPath"),
                (winreg.HKEY_CURRENT_USER, r"Software\Epic Games\EOS", "ModSdkMetadataDir"),
            )
            for hive, subkey, val_name in reg_queries:
                try:
                    with winreg.OpenKey(hive, subkey) as k:
                        val, _ = winreg.QueryValueEx(k, val_name)
                        if not val:
                            continue
                        p = Path(str(val).strip())
                        if val_name == "AppDataPath":
                            _add_dir(p / "Manifests")
                            _add_dat(p.parent.parent / "UnrealEngineLauncher" / "LauncherInstalled.dat")
                        else:
                            # ModSdkMetadataDir обычно .../Data/EOSOverlay или .../Data/Manifests
                            _add_dir(p.parent / "Manifests")
                            _add_dir(p)
                except OSError:
                    continue
        except (ImportError, OSError, ValueError):
            pass

    # 2. Стандартные пути ProgramData / LocalAppData
    prog_data_candidates = []
    if os.environ.get("PROGRAMDATA"):
        prog_data_candidates.append(Path(os.environ["PROGRAMDATA"]))
    prog_data_candidates.append(Path(r"C:\ProgramData"))
    for pd in prog_data_candidates:
        _add_dir(pd / "Epic" / "EpicGamesLauncher" / "Data" / "Manifests")
        _add_dat(pd / "Epic" / "UnrealEngineLauncher" / "LauncherInstalled.dat")

    if os.environ.get("LOCALAPPDATA"):
        la = Path(os.environ["LOCALAPPDATA"])
        _add_dir(la / "EpicGamesLauncher" / "Saved" / "Manifests")
        _add_dat(la / "Epic" / "UnrealEngineLauncher" / "LauncherInstalled.dat")

    if IS_MACOS:
        support = Path.home() / "Library" / "Application Support" / "Epic"
        for launcher_name in ("EpicGamesLauncher", "Epic Games Launcher"):
            data = support / launcher_name / "Data"
            _add_dir(data / "Manifests")
            _add_dat(data / "LauncherInstalled.dat")
        _add_dat(support / "UnrealEngineLauncher" / "LauncherInstalled.dat")

    return manifest_dirs, dat_files


def _load_epic_catcache_titles(prog_data: Optional[Path] = None) -> Dict[str, str]:
    """
    Читает локальный кэш каталога Epic Games (catcache.bin — Base64 JSON),
    чтобы получать точные официальные названия игр (например, 'Arknights: Endfield'
    вместо имени папки 'ArknightsEndfieldgowoU' из LauncherInstalled.dat).
    """
    titles: Dict[str, str] = {}
    candidates: List[Path] = []
    if prog_data is not None:
        candidates.append(prog_data / "Epic" / "EpicGamesLauncher" / "Data" / "Catalog" / "catcache.bin")
    else:
        if os.environ.get("PROGRAMDATA"):
            candidates.append(Path(os.environ["PROGRAMDATA"]) / "Epic" / "EpicGamesLauncher" / "Data" / "Catalog" / "catcache.bin")
        candidates.append(Path(r"C:\ProgramData\Epic\EpicGamesLauncher\Data\Catalog\catcache.bin"))
        if IS_MACOS:
            support = Path.home() / "Library" / "Application Support" / "Epic"
            for launcher_name in ("EpicGamesLauncher", "Epic Games Launcher"):
                candidates.append(support / launcher_name / "Data" / "Catalog" / "catcache.bin")

    for cpath in candidates:
        if not cpath.exists() or has_symlink_in_path(cpath):
            continue
        try:
            raw_b64 = read_bytes_bounded(cpath, max_bytes=32 * 1024 * 1024)
            decoded = base64.b64decode(raw_b64)
            items = loads_json_bounded(decoded.decode("utf-8", errors="ignore"), max_bytes=32 * 1024 * 1024, max_depth=24)
            if not isinstance(items, list):
                continue
            for it in items:
                if not isinstance(it, dict):
                    continue
                t = str(it.get("title") or "").strip()
                item_id = str(it.get("id") or "").strip()
                ns = str(it.get("namespace") or "").strip()
                if not t:
                    continue
                if item_id:
                    titles[item_id.lower()] = t
                if ns and item_id:
                    titles[f"{ns.lower()}:{item_id.lower()}"] = t
                # Также проверяем releaseInfo -> appId
                rinfo = it.get("releaseInfo")
                if isinstance(rinfo, list):
                    for ri in rinfo:
                        if isinstance(ri, dict) and ri.get("appId"):
                            titles[str(ri["appId"]).strip().lower()] = t
            if titles:
                break
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError):
            continue
    return titles


def _load_windows_uninstall_titles() -> Dict[str, str]:
    """Читает DisplayName по InstallLocation из веток Uninstall реестра Windows."""
    if not IS_WINDOWS:
        return {}
    mapping: Dict[str, str] = {}
    try:
        import winreg
        roots = (
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
            (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        )
        for hive, path_str in roots:
            try:
                with winreg.OpenKey(hive, path_str) as parent:
                    idx = 0
                    while True:
                        try:
                            sub = winreg.EnumKey(parent, idx)
                            idx += 1
                        except OSError:
                            break
                        try:
                            with winreg.OpenKey(parent, sub) as k:
                                loc, _ = winreg.QueryValueEx(k, "InstallLocation")
                                name, _ = winreg.QueryValueEx(k, "DisplayName")
                                loc_s = str(loc or "").strip().lower().rstrip("\\/")
                                name_s = str(name or "").strip()
                                if loc_s and name_s:
                                    mapping[loc_s] = name_s
                        except OSError:
                            continue
            except OSError:
                continue
    except (OSError, ValueError):
        pass
    return mapping


def parse_epic_launcher_installed_dat(
    dat_path: Path,
    known_app_ids: set,
    known_install_dirs: set,
) -> List[ScannedGame]:
    """Резервный парсер LauncherInstalled.dat (если .item манифесты отсутствуют или в другом месте)."""
    if has_symlink_in_path(dat_path):
        return []
    try:
        data = loads_json_bounded(read_text_bounded(dat_path, max_bytes=8 * 1024 * 1024, encodings=("utf-8-sig", "utf-8"), errors="ignore"), max_bytes=8 * 1024 * 1024, max_depth=24)
    except (OSError, ValueError, json.JSONDecodeError):
        return []
    inst_list = data.get("InstallationList") if isinstance(data, dict) else None
    if not isinstance(inst_list, list):
        return []

    catcache_titles = _load_epic_catcache_titles()
    uninstall_titles = _load_windows_uninstall_titles()
    out: List[ScannedGame] = []
    for entry in inst_list:
        if not isinstance(entry, dict):
            continue
        app_name = str(entry.get("AppName") or "").strip()
        install_loc = str(entry.get("InstallLocation") or "").strip()
        if not app_name or not install_loc:
            continue
        # Пропускаем движки Unreal Engine
        if app_name.upper().startswith("UE_"):
            continue
        app_key = app_name.lower()
        loc_key = str(Path(install_loc)).lower().rstrip("\\/")
        if app_key in known_app_ids or loc_key in known_install_dirs:
            continue
        if IS_WINDOWS and not Path(install_loc).exists():
            continue

        ns = str(entry.get("NamespaceId") or "").strip()
        cid = str(entry.get("ItemId") or "").strip()
        title = (
            catcache_titles.get(f"{ns.lower()}:{cid.lower()}")
            or catcache_titles.get(cid.lower())
            or catcache_titles.get(app_key)
            or uninstall_titles.get(loc_key)
            or ""
        )
        if not title:
            folder_name = Path(install_loc).name.strip()
            # Убираем случайный 5-символьный суффикс Epic в конце папки (напр. ArknightsEndfieldgowoU -> ArknightsEndfield)
            cleaned_folder = re.sub(r"(?<=[a-z])[a-z]{3,4}[A-Z0-9]$", "", folder_name) if len(folder_name) > 10 else folder_name
            if cleaned_folder and " " not in cleaned_folder and re.search(r"[a-z][A-Z]", cleaned_folder):
                title = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", cleaned_folder)
            else:
                title = cleaned_folder or app_name

        exe_path, proc_name = "", ""
        if IS_MACOS:
            exe_path, proc_name = _guess_macos_app(install_loc, title)
        if not proc_name:
            exe_path, proc_name = guess_game_executable(install_loc, title)
        if not proc_name:
            proc_name = f"{slugify(title)}.exe"

        ver = str(entry.get("AppVersion") or "").strip()
        path_ver = _guess_version_from_path(exe_path, install_loc)
        if path_ver:
            ver = _pick_newer_version(ver, path_ver, prefer_candidate_if_incomparable=False)
        size_bytes = _compute_dir_size_bytes(install_loc, max_seconds=2.5)
        last_upd = _guess_last_updated_from_fs(exe_path, install_loc, str(dat_path))

        known_app_ids.add(app_key)
        known_install_dirs.add(loc_key)
        out.append(
            ScannedGame(
                title=title,
                store="epic",
                app_id=app_name,
                install_dir=install_loc,
                executable_path=exe_path,
                process_name=proc_name,
                launch_uri=_epic_launch_uri(app_name, ns, cid),
                size_bytes=size_bytes,
                version=ver,
                last_updated=last_upd,
            )
        )
    return out


def scan_epic_games(
    manifests_dir_override: Optional[Path] = None,
    launcher_dat_override: Optional[Path] = None,
    debug_log: Optional[List[str]] = None,
) -> List[ScannedGame]:
    """Сканирует установленные игры Epic Games Store (реестр + Manifests/*.item + LauncherInstalled.dat)."""
    manifest_dirs, dat_files = _discover_epic_paths(manifests_dir_override, launcher_dat_override)

    games: List[ScannedGame] = []
    seen_app_ids: set = set()
    seen_install_dirs: set = set()

    for mdir in manifest_dirs:
        exists = mdir.exists()
        if debug_log is not None:
            debug_log.append(f"Epic Manifests dir: {mdir} (exists={exists})")
        if not exists:
            continue
        item_files = sorted(mdir.glob("*.item"))
        if debug_log is not None:
            debug_log.append(f"  found *.item files: {len(item_files)}")
        for item in item_files:
            try:
                g = parse_epic_manifest_file(item)
            except Exception as e:
                INTEGRATION_HEALTH.record_error("epic_local", "parse_error", f"Ошибка разбора манифеста {item.name}: {e}", context=str(item))
                continue
            if not g:
                if debug_log is not None:
                    debug_log.append(f"  skipped manifest: {item.name}")
                continue
            app_key = g.app_id.lower()
            loc_key = str(Path(g.install_dir)).lower().rstrip("\\/") if g.install_dir else ""
            if app_key not in seen_app_ids:
                seen_app_ids.add(app_key)
                if loc_key:
                    seen_install_dirs.add(loc_key)
                games.append(g)

    for df in dat_files:
        exists = df.exists()
        if debug_log is not None:
            debug_log.append(f"Epic LauncherInstalled.dat: {df} (exists={exists})")
        if not exists:
            continue
        try:
            extra = parse_epic_launcher_installed_dat(df, seen_app_ids, seen_install_dirs)
        except Exception as e:
            INTEGRATION_HEALTH.record_error("epic_local", "parse_error", f"Ошибка разбора LauncherInstalled.dat: {e}", context=str(df))
            extra = []
        if debug_log is not None:
            debug_log.append(f"  added from LauncherInstalled.dat: {len(extra)}")
        games.extend(extra)

    if games:
        INTEGRATION_HEALTH.record_ok("epic_local", f"scan ({len(games)})")
    return games



class EpicStoreScanner:
    """Провайдер локального сканера Epic Games Store (StoreScannerProtocol)."""

    store_id: str = "epic"

    def __init__(self, manifests_dir_override: Optional[Path] = None) -> None:
        self._dir_override = manifests_dir_override

    def scan(self) -> List[ScannedGame]:
        return scan_epic_games(manifests_dir_override=self._dir_override)

"""Локальный сканер библиотеки Steam (VDF/ACF/localconfig, слой library)."""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from tracker.platform_gate import IS_MACOS

from ..models import ScannedGame, slugify
from ..network import INTEGRATION_HEALTH
from .base import _read_text_bounded, find_steam_roots
from .fs_probe import _guess_macos_app, guess_game_executable

__all__ = [
    "SteamStoreScanner",
    "_parse_vdf_keyvals",
    "parse_steam_library_folders_vdf",
    "parse_steam_acf_file",
    "_parse_steam_localconfig_playtimes",
    "_load_steam_playtimes",
    "scan_steam_games",
]



def _parse_vdf_keyvals(text: str) -> Dict[str, str]:
    """Простой парсер плоских пар "key" "value" из Steam .acf / .vdf."""
    result: Dict[str, str] = {}
    for match in re.finditer(r'"([^"]+)"\s+"([^"]*)"', text):
        k, v = match.group(1), match.group(2)
        if k not in result:
            result[k] = v
    return result


def parse_steam_library_folders_vdf(vdf_path: Path) -> List[Path]:
    """Извлекает пути всех библиотек Steam из libraryfolders.vdf."""
    if not vdf_path.exists():
        return []
    try:
        text = _read_text_bounded(vdf_path, max_bytes=4 * 1024 * 1024)
    except (OSError, ValueError, UnicodeDecodeError):
        return []
    if not text:
        return []
    paths: List[Path] = []
    seen = set()
    for match in re.finditer(r'"path"\s+"([^"]+)"', text, flags=re.IGNORECASE):
        raw = match.group(1).replace("\\\\", "\\")
        p = Path(raw)
        key = str(p).lower()
        if key not in seen:
            seen.add(key)
            paths.append(p)
    return paths


def parse_steam_acf_file(acf_path: Path) -> Optional[ScannedGame]:
    """Парсит один файл appmanifest_<appid>.acf."""
    try:
        text = _read_text_bounded(acf_path, max_bytes=4 * 1024 * 1024)
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if not text:
        return None
    kv = _parse_vdf_keyvals(text)
    appid = kv.get("appid", "").strip()
    name = kv.get("name", "").strip()
    installdir = kv.get("installdir", "").strip()
    if not appid or not name or not installdir:
        return None
    # Пропускаем Steamworks Common Redistributables и Proton/инструменты
    if appid in ("228980",) or "redistributable" in name.lower():
        return None

    full_install = acf_path.parent / "common" / installdir
    exe_path, proc_name = "", ""
    if IS_MACOS:
        exe_path, proc_name = _guess_macos_app(str(full_install), name)
    if not proc_name:
        exe_path, proc_name = guess_game_executable(str(full_install), name)
    if not proc_name:
        proc_name = f"{slugify(name)}.exe"

    try:
        size_bytes = int(kv.get("SizeOnDisk", "0") or 0)
    except ValueError:
        size_bytes = 0

    last_upd = ""
    try:
        ts = int(kv.get("LastUpdated", "0") or 0)
        if ts > 0:
            last_upd = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
    except (ValueError, TypeError, OverflowError, OSError):
        pass

    return ScannedGame(
        title=name,
        store="steam",
        app_id=appid,
        install_dir=str(full_install),
        executable_path=exe_path,
        process_name=proc_name,
        launch_uri=f"steam://rungameid/{appid}",
        size_bytes=size_bytes,
        version=kv.get("buildid", ""),
        last_updated=last_upd,
    )


def _parse_steam_localconfig_playtimes(vdf_path: Path) -> Dict[str, int]:
    """
    Парсит Steam userdata/<id>/config/localconfig.vdf и возвращает {appid: playtime_sec}.
    Ищет секцию apps -> <appid> -> Playtime (в минутах).
    """
    try:
        text = _read_text_bounded(vdf_path, max_bytes=32 * 1024 * 1024)
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    if not text:
        return {}
    out: Dict[str, int] = {}
    # Построчный стек ключей VDF — быстро и не зависит от вложенности
    stack: List[str] = []
    pending_key: Optional[str] = None
    in_apps_depth: Optional[int] = None
    cur_appid: Optional[str] = None

    token_re = re.compile(r'"([^"]*)"|([{}])')
    for line in text.splitlines():
        tokens = token_re.findall(line)
        if not tokens:
            continue
        i = 0
        while i < len(tokens):
            qstr, brace = tokens[i]
            if brace == "{":
                k = pending_key if pending_key is not None else ""
                stack.append(k)
                pending_key = None
                if in_apps_depth is None and k.lower() == "apps":
                    # Проверяем, что выше есть Valve/Steam
                    low_stack = [s.lower() for s in stack]
                    if "steam" in low_stack:
                        in_apps_depth = len(stack)
                elif in_apps_depth is not None and len(stack) == in_apps_depth + 1 and k.isdigit():
                    cur_appid = k
            elif brace == "}":
                if in_apps_depth is not None:
                    if len(stack) == in_apps_depth + 1:
                        cur_appid = None
                    elif len(stack) == in_apps_depth:
                        in_apps_depth = None
                        cur_appid = None
                if stack:
                    stack.pop()
                pending_key = None
            else:
                # Строковый токен: либо ключ секции, либо пара "key" "val"
                if i + 1 < len(tokens) and tokens[i + 1][1] == "":
                    k_str = qstr
                    v_str = tokens[i + 1][0]
                    if cur_appid is not None and len(stack) == (in_apps_depth or 0) + 1:
                        if k_str.lower() == "playtime":
                            try:
                                mins = int(v_str)
                                if mins > 0:
                                    out[cur_appid] = max(out.get(cur_appid, 0), mins * 60)
                            except ValueError:
                                pass
                    pending_key = None
                    i += 2
                    continue
                else:
                    pending_key = qstr
            i += 1
    return out


def _load_steam_playtimes(steam_roots: List[Path]) -> Dict[str, int]:
    """Собирает время игры из localconfig.vdf всех аккаунтов Steam (берёт максимум по appid)."""
    totals: Dict[str, int] = {}
    for sr in steam_roots:
        ud = sr / "userdata"
        if not ud.exists():
            continue
        for cfg in sorted(ud.glob("*/config/localconfig.vdf")):
            pt_map = _parse_steam_localconfig_playtimes(cfg)
            for appid, sec in pt_map.items():
                if sec > totals.get(appid, 0):
                    totals[appid] = sec
    return totals


def scan_steam_games(steam_root_override: Optional[Path] = None) -> List[ScannedGame]:
    """Сканирует установленные игры Steam."""
    steam_roots = find_steam_roots(steam_root_override)

    lib_folders: List[Path] = []
    seen_libs = set()
    for sr in steam_roots:
        if sr.exists():
            k = str(sr).lower()
            if k not in seen_libs:
                seen_libs.add(k)
                lib_folders.append(sr)
            for extra in parse_steam_library_folders_vdf(sr / "steamapps" / "libraryfolders.vdf"):
                ek = str(extra).lower()
                if ek not in seen_libs:
                    seen_libs.add(ek)
                    lib_folders.append(extra)

    playtimes = _load_steam_playtimes(steam_roots)
    games: List[ScannedGame] = []
    seen_ids = set()
    for lf in lib_folders:
        steamapps = lf / "steamapps"
        if not steamapps.exists():
            continue
        for acf in sorted(steamapps.glob("appmanifest_*.acf")):
            try:
                g = parse_steam_acf_file(acf)
            except Exception as e:
                INTEGRATION_HEALTH.record_error("steam_local", "parse_error", f"Ошибка разбора {acf.name}: {e}", context=str(acf))
                continue
            if g and g.app_id not in seen_ids:
                seen_ids.add(g.app_id)
                if g.app_id in playtimes:
                    g.store_playtime_sec = float(playtimes[g.app_id])
                games.append(g)
    if games:
        INTEGRATION_HEALTH.record_ok("steam_local", f"scan ({len(games)})")
    return games



class SteamStoreScanner:
    """Провайдер локального сканера Steam (StoreScannerProtocol)."""

    store_id: str = "steam"

    def __init__(self, steam_root_override: Optional[Path] = None) -> None:
        self._root_override = steam_root_override

    def scan(self) -> List[ScannedGame]:
        return scan_steam_games(steam_root_override=self._root_override)

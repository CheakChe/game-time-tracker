"""Локальные сканеры игр (Steam / Epic / GOG), PE-версии и FS-эвристики (слой library)."""

from __future__ import annotations

import base64
import json
import os
import re
import sqlite3
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .models import IS_WINDOWS, GameMeta, ScannedGame, slugify
from .network import INTEGRATION_HEALTH

__all__ = [
    "IGNORED_EXE_TOKENS",
    "IGNORED_DIRS",
    "_BINARY_SUBDIR_NAMES",
    "_LIBRARY_ROOT_NAMES",
    "_GENERIC_PE_COMPANIES",
    "_UNINSTALLER_EXE_RE",
    "find_steam_roots",
    "_find_steam_roots",
    "find_gog_galaxy_db",
    "normalize_title_key",
    "_normalize_title_key",
    "guess_game_executable",
    "_parse_vdf_keyvals",
    "parse_steam_library_folders_vdf",
    "parse_steam_acf_file",
    "_parse_steam_localconfig_playtimes",
    "_load_steam_playtimes",
    "scan_steam_games",
    "_compute_dir_size_bytes",
    "_guess_last_updated_from_fs",
    "_clean_fs_path",
    "_dir_has_game_exe",
    "is_game_installed",
    "resolve_game_install_dir",
    "_clean_version_string",
    "read_pe_version_info",
    "_read_local_marker_info",
    "_parse_comparable_semver",
    "_pick_newer_version",
    "_guess_version_from_path",
    "enrich_local_game_info",
    "_epic_launch_uri",
    "parse_epic_manifest_file",
    "_discover_epic_paths",
    "_load_epic_catcache_titles",
    "_load_windows_uninstall_titles",
    "parse_epic_launcher_installed_dat",
    "scan_epic_games",
    "_load_gog_galaxy_playtimes",
    "scan_gog_games",
    "scan_all_stores",
]


def _read_text_bounded(path: Path, max_bytes: int = 65536, encoding: str = "utf-8") -> str:
    """Читает текстовый файл с ограничением по размеру (защита от случайных крупных файлов)."""
    with path.open("rb") as fh:
        raw = fh.read(max_bytes)
    return raw.decode(encoding, errors="ignore")


def _read_reg_str(hive: int, subkey: str, value_name: str) -> Optional[str]:
    """Безопасно читает строковое значение из реестра Windows."""
    if not IS_WINDOWS:
        return None
    try:
        import winreg
        with winreg.OpenKey(hive, subkey) as k:
            val, _ = winreg.QueryValueEx(k, value_name)
            return str(val) if val else None
    except OSError:
        return None


def find_steam_roots(steam_root_override: Optional[Path] = None) -> List[Path]:
    """Возвращает список найденных корневых папок клиента Steam."""
    roots: List[Path] = []
    if steam_root_override is not None:
        if steam_root_override.exists():
            roots.append(steam_root_override)
        return roots
    if IS_WINDOWS:
        try:
            import winreg
            for hive, subkey, val_name in (
                (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", "InstallPath"),
            ):
                val = _read_reg_str(hive, subkey, val_name)
                if val:
                    p = Path(val)
                    if p.exists() and p not in roots:
                        roots.append(p)
                    break
        except ImportError:
            pass
        for fallback in (Path(r"C:\Program Files (x86)\Steam"), Path(r"C:\Program Files\Steam")):
            if fallback.exists() and fallback not in roots:
                roots.append(fallback)
    return roots


_find_steam_roots = find_steam_roots


def find_gog_galaxy_db(db_path_override: Optional[Path] = None) -> List[Path]:
    """Возвращает список кандидатов пути к локальной SQLite-базе GOG Galaxy 2.0 (galaxy-2.0.db)."""
    candidates: List[Path] = []
    if db_path_override is not None:
        candidates.append(db_path_override)
        return candidates
    prog_data = os.environ.get("PROGRAMDATA")
    if prog_data:
        candidates.append(Path(prog_data) / "GOG.com" / "Galaxy" / "storage" / "galaxy-2.0.db")
    default_db = Path(r"C:\ProgramData\GOG.com\Galaxy\storage\galaxy-2.0.db")
    if default_db not in candidates:
        candidates.append(default_db)
    return candidates


IGNORED_EXE_TOKENS = (
    "unins",
    "setup",
    "redist",
    "vcredist",
    "dxsetup",
    "crash",
    "reporter",
    "unitycrashhandler",
    "ue4prereq",
    "ueprereq",
    "easyanticheat",
    "battleye",
    "vc_redist",
    "dotnet",
    "directx",
    "physx",
    "updater",
    "patcher",
    "helper",
    "webhelper",
    "cefprocess",
    "activation",
    "cleanup",
    "configtool",
)

IGNORED_DIRS = {
    "_commonredist",
    "redist",
    "directx",
    "__installer",
    "support",
    "prerequisites",
    "easyanticheat",
    "battleye",
    "crashreportclient",
    "engine",
}


# Базовые модели (GameMeta, ScannedGame, slugify, validate_slug, format_size_bytes) вынесены в library/models.py

# ---------------------------------------------------------------------------
# Эвристика выбора игрового .exe внутри папки установки
# ---------------------------------------------------------------------------

def guess_game_executable(install_dir: str, game_title: str = "") -> Tuple[str, str]:
    """
    Ищет наиболее вероятный игровой .exe внутри install_dir.
    Возвращает (full_path, process_name).
    """
    root = Path(install_dir)
    if not install_dir or not root.exists() or not root.is_dir():
        return "", ""

    candidates: List[Tuple[int, Path]] = []
    title_tokens = set(re.findall(r"[a-z0-9]{3,}", (game_title or "").lower()))

    for dirpath, dirnames, filenames in os.walk(root):
        rel_parts = Path(dirpath).relative_to(root).parts
        # Ограничиваем глубину обхода до 4 уровней и отсекаем служебные папки
        if len(rel_parts) > 4:
            dirnames[:] = []
            continue
        dirnames[:] = [d for d in dirnames if d.lower() not in IGNORED_DIRS]

        for fn in filenames:
            if not fn.lower().endswith(".exe"):
                continue
            low = fn.lower()
            if any(tok in low for tok in IGNORED_EXE_TOKENS):
                continue
            full = Path(dirpath) / fn
            try:
                size = full.stat().st_size
            except OSError:
                size = 0

            score = 0
            # Unreal Engine Shipping-бинарник — почти всегда настоящий процесс игры
            if "win64-shipping.exe" in low or "win32-shipping.exe" in low:
                score += 120
            # Файл в корне папки игры получает бонус
            if len(rel_parts) == 0:
                score += 40
            elif len(rel_parts) == 1:
                score += 20
            # Совпадение токенов названия игры с именем .exe
            stem_tokens = set(re.findall(r"[a-z0-9]{3,}", full.stem.lower()))
            score += 35 * len(title_tokens & stem_tokens)
            # Крупный .exe обычно является движком игры, а не лаунчером-обёрткой
            if size >= 20 * 1024 * 1024:
                score += 30
            elif size >= 5 * 1024 * 1024:
                score += 15
            elif size < 500 * 1024:
                score -= 20
            if "launcher" in low:
                score -= 45

            candidates.append((score, full))

    if not candidates:
        return "", ""
    candidates.sort(key=lambda item: (item[0], item[1].stat().st_size if item[1].exists() else 0), reverse=True)
    best = candidates[0][1]
    return str(best), best.name


# ---------------------------------------------------------------------------
# Локальные сканеры Steam, Epic Games, GOG (без логина и без API-ключей)
# ---------------------------------------------------------------------------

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
        text = vdf_path.read_text(encoding="utf-8", errors="ignore")
    except (OSError, UnicodeDecodeError):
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
        text = acf_path.read_text(encoding="utf-8", errors="ignore")
    except (OSError, UnicodeDecodeError):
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
        text = vdf_path.read_text(encoding="utf-8", errors="ignore")
    except Exception:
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


def normalize_title_key(name: str) -> str:
    """Нормализует название игры для нечёткого сопоставления (только буквы и цифры)."""
    return re.sub(r"[^a-zа-я0-9]+", "", (name or "").lower())


_normalize_title_key = normalize_title_key



def _compute_dir_size_bytes(path_str: str, max_seconds: float = 2.0) -> int:
    """Быстро подсчитывает размер папки игры на диске с ограничением по времени."""
    if not path_str:
        return 0
    root = Path(path_str)
    if not root.exists() or not root.is_dir():
        return 0
    deadline = time.monotonic() + max_seconds
    total = 0
    stack = [str(root)]
    steps = 0
    try:
        while stack:
            cur = stack.pop()
            steps += 1
            if (steps & 63) == 0 and time.monotonic() > deadline:
                break
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        try:
                            if entry.is_symlink():
                                continue
                            if entry.is_file(follow_symlinks=False):
                                total += entry.stat(follow_symlinks=False).st_size
                            elif entry.is_dir(follow_symlinks=False):
                                stack.append(entry.path)
                        except OSError:
                            continue
            except OSError:
                continue
    except (OSError, ValueError):
        pass
    return total


def _guess_last_updated_from_fs(*paths: str) -> str:
    """Возвращает дату (YYYY-MM-DD) по самому свежему mtime среди указанных файлов/папок."""
    best_ts = 0.0
    for p_str in paths:
        if not p_str:
            continue
        try:
            p = Path(p_str)
            if p.exists():
                mt = p.stat().st_mtime
                if mt > best_ts:
                    best_ts = mt
        except OSError:
            continue
    if best_ts > 0:
        try:
            return datetime.fromtimestamp(best_ts).strftime("%Y-%m-%d")
        except (ValueError, TypeError, OverflowError, OSError):
            pass
    return ""


_BINARY_SUBDIR_NAMES = {
    "win64", "win32", "x64", "x86", "bin", "binaries", "system",
    "system64", "system32", "retail", "shipping", "release", "exe",
}
_LIBRARY_ROOT_NAMES = {
    "common", "steamapps", "program files", "program files (x86)",
    "games", "epic games", "gog games", "xboxgames", "users",
}
_GENERIC_PE_COMPANIES = {
    "microsoft corporation", "microsoft", "valve", "valve corporation",
    "unity technologies", "epic games, inc.", "epic games", "unknown", "none",
}


def _clean_fs_path(p_str: str) -> str:
    return str(p_str or "").strip().strip('"').strip("'").strip()


_UNINSTALLER_EXE_RE = re.compile(r"^(?:unins\d*|uninstall.*|uninst.*)\.exe$", re.IGNORECASE)


def _dir_has_game_exe(root: Path, max_depth: int = 2) -> bool:
    """Быстрая проверка (до глубины max_depth), есть ли в папке хотя бы один .exe (кроме деинсталляторов)."""
    stack = [(root, 0)]
    while stack:
        cur, depth = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_file(follow_symlinks=False):
                            name = entry.name
                            if name.lower().endswith(".exe") and not _UNINSTALLER_EXE_RE.match(name):
                                return True
                        elif depth < max_depth and entry.is_dir(follow_symlinks=False):
                            stack.append((Path(entry.path), depth + 1))
                    except OSError:
                        continue
        except OSError:
            continue
    return False


def is_game_installed(meta: GameMeta) -> bool:
    """
    Проверяет, установлена ли игра на диске по executable_path / install_dir.
    Если оба пути не заданы (например, ручная запись только по имени процесса), возвращает True,
    чтобы не помечать игру ложно как удалённую.
    """
    exe_str = _clean_fs_path(getattr(meta, "executable_path", ""))
    dir_str = _clean_fs_path(getattr(meta, "install_dir", ""))
    if not exe_str and not dir_str:
        return True
    if exe_str:
        try:
            if Path(exe_str).is_file():
                return True
        except OSError:
            pass
    if dir_str:
        try:
            dp = Path(dir_str)
            if dp.is_dir():
                if exe_str:
                    # exe по старому пути исчез (возможно, игра обновилась в другую подпапку,
                    # либо была удалена с остатками конфигов) — проверяем наличие .exe внутри папки
                    return _dir_has_game_exe(dp, max_depth=2)
                with os.scandir(dp) as it:
                    for _ in it:
                        return True
                return False
        except OSError:
            pass
    return False


def resolve_game_install_dir(exe_path: str, current_install_dir: str = "") -> str:
    """
    Определяет реальный корень игры по пути к .exe:
    если .exe лежит в Binaries/Win64, bin/x64, System и т. п., поднимается на 1–3 уровня вверх,
    не выходя в общие каталоги библиотеки (steamapps/common, Program Files, Games и т. д.).
    """
    exe_path = _clean_fs_path(exe_path)
    current_install_dir = _clean_fs_path(current_install_dir)
    if not exe_path:
        return current_install_dir
    try:
        exe_p = Path(exe_path)
        parent = exe_p.parent
    except Exception:
        return current_install_dir
    if not str(parent) or str(parent) == ".":
        return current_install_dir

    # Если current_install_dir уже задан и не совпадает с непосредственной папкой exe (например, из манифеста магазина) — не трогаем
    if current_install_dir:
        try:
            if Path(current_install_dir).resolve() != parent.resolve() and Path(current_install_dir).exists():
                return current_install_dir
        except (OSError, ValueError):
            pass

    cand = parent
    for _ in range(3):
        name_low = cand.name.lower()
        nxt = cand.parent
        if not nxt or nxt == cand:
            break
        nxt_low = nxt.name.lower()
        if nxt_low in _LIBRARY_ROOT_NAMES or len(nxt.parts) <= 1:
            break
        if name_low in _BINARY_SUBDIR_NAMES:
            cand = nxt
            continue
        # Проверяем, не лежит ли папка Binaries прямо внутри nxt (Unreal: <Game>/<Project>/Binaries/Win64)
        if cand.parent and cand.parent.name.lower() in _BINARY_SUBDIR_NAMES:
            cand = nxt
            continue
        # Если в nxt есть Engine/Content/goggame-*.info/steam_appid.txt, а в cand нет — поднимаемся
        try:
            if nxt.exists() and (
                (nxt / "Engine").is_dir()
                or any(nxt.glob("goggame-*.info"))
                or (nxt / "steam_appid.txt").is_file()
            ) and not (cand / "Engine").is_dir():
                if nxt_low not in _LIBRARY_ROOT_NAMES:
                    cand = nxt
                    continue
        except OSError:
            pass
        break
    return str(cand)


def _clean_version_string(raw: str) -> str:
    s = re.sub(r"\s+", " ", str(raw or "")).strip().strip(".,;:-")
    if not s:
        return ""
    low = s.lower()
    if low in {"0", "0.0", "0.0.0", "0.0.0.0", "0, 0, 0, 0", "unknown", "none", "n/a", "null"}:
        return ""
    # Убираем чисто нулевые кортежи
    if re.fullmatch(r"[0.,\s]+", s):
        return ""
    return s[:48]


def read_pe_version_info(exe_path: str) -> Dict[str, str]:
    """Читает ProductVersion / FileVersion / CompanyName из PE-ресурсов .exe на Windows через version.dll."""
    out = {"version": "", "company": "", "product": ""}
    if os.name != "nt" or not exe_path:
        return out
    try:
        if not Path(exe_path).is_file():
            return out
        import ctypes
        from ctypes import wintypes

        ver_dll = ctypes.WinDLL("version", use_last_error=True)
        get_size = ver_dll.GetFileVersionInfoSizeW
        get_size.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
        get_size.restype = wintypes.DWORD

        get_info = ver_dll.GetFileVersionInfoW
        get_info.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID]
        get_info.restype = wintypes.BOOL

        query_val = ver_dll.VerQueryValueW
        query_val.argtypes = [wintypes.LPCVOID, wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.UINT)]
        query_val.restype = wintypes.BOOL

        dummy = wintypes.DWORD(0)
        size = get_size(exe_path, ctypes.byref(dummy))
        if not size:
            return out
        buf = ctypes.create_string_buffer(size)
        if not get_info(exe_path, 0, size, buf):
            return out

        def _query_str(subblock: str) -> str:
            ptr = ctypes.c_void_p()
            ln = wintypes.UINT(0)
            if query_val(buf, subblock, ctypes.byref(ptr), ctypes.byref(ln)) and ptr.value and ln.value > 0:
                return ctypes.wstring_at(ptr.value, ln.value).rstrip("\x00").strip()
            return ""

        # Узнаём язык/кодовую страницу таблицы StringFileInfo
        trans_pairs = [("0409", "04b0"), ("0409", "04e4"), ("0000", "04b0")]
        t_ptr = ctypes.c_void_p()
        t_len = wintypes.UINT(0)
        if query_val(buf, r"\VarFileInfo\Translation", ctypes.byref(t_ptr), ctypes.byref(t_len)) and t_ptr.value and t_len.value >= 4:
            words = (ctypes.c_uint16 * 2).from_address(t_ptr.value)
            trans_pairs.insert(0, (f"{words[0]:04x}", f"{words[1]:04x}"))

        prod_ver = ""
        file_ver = ""
        for lang_hex, cp_hex in trans_pairs:
            prefix = f"\\StringFileInfo\\{lang_hex}{cp_hex}\\"
            if not prod_ver:
                prod_ver = _clean_version_string(_query_str(prefix + "ProductVersion"))
            if not file_ver:
                file_ver = _clean_version_string(_query_str(prefix + "FileVersion"))
            if not out["company"]:
                out["company"] = _query_str(prefix + "CompanyName").strip()[:120]
            if not out["product"]:
                out["product"] = _query_str(prefix + "ProductName").strip()[:120]
            if prod_ver and out["company"]:
                break

        out["version"] = prod_ver or file_ver

        # Fallback: VS_FIXEDFILEINFO
        if not out["version"]:
            f_ptr = ctypes.c_void_p()
            f_len = wintypes.UINT(0)
            if query_val(buf, "\\", ctypes.byref(f_ptr), ctypes.byref(f_len)) and f_ptr.value and f_len.value >= 52:
                dwords = (ctypes.c_uint32 * 13).from_address(f_ptr.value)
                # dwFileVersionMS = dwords[2], dwFileVersionLS = dwords[3]
                ms, ls = dwords[2], dwords[3]
                cand_v = f"{(ms >> 16) & 0xFFFF}.{ms & 0xFFFF}.{(ls >> 16) & 0xFFFF}.{ls & 0xFFFF}"
                out["version"] = _clean_version_string(cand_v)
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return out


def _read_local_marker_info(install_dir: str) -> Dict[str, str]:
    """Читает локальные маркеры в папке игры: goggame-*.info, steam_appid.txt, version.txt / build.txt."""
    out = {"version": "", "steam_appid": "", "gog_id": ""}
    if not install_dir:
        return out
    root = Path(install_dir)
    if not root.is_dir():
        return out
    try:
        for info_file in sorted(root.glob("goggame-*.info"))[:3]:
            try:
                raw_info = _read_text_bounded(info_file, max_bytes=262144, encoding="utf-8-sig")
                data = json.loads(raw_info) if raw_info else None
                if isinstance(data, dict):
                    v = _clean_version_string(data.get("version") or data.get("buildId") or "")
                    if v and not out["version"]:
                        out["version"] = v
                    gid = str(data.get("gameId") or "").strip()
                    if gid and not out["gog_id"]:
                        out["gog_id"] = gid
            except (OSError, ValueError, UnicodeDecodeError):
                continue
    except OSError:
        pass
    try:
        sa = root / "steam_appid.txt"
        if sa.is_file() and sa.stat().st_size <= 64:
            raw = sa.read_text(encoding="utf-8", errors="ignore").strip()
            m = re.search(r"\b(\d{2,9})\b", raw)
            if m:
                out["steam_appid"] = m.group(1)
    except OSError:
        pass
    if not out["version"]:
        for fname in ("version.txt", "VERSION.txt", "build.txt", "BUILD.txt"):
            vf = root / fname
            try:
                if vf.is_file() and 0 < vf.stat().st_size <= 1024:
                    for line in vf.read_text(encoding="utf-8", errors="ignore").splitlines():
                        v = _clean_version_string(line)
                        if v:
                            out["version"] = v
                            break
                    if out["version"]:
                        break
            except OSError:
                continue
    return out


def _parse_comparable_semver(ver: str) -> Optional[Tuple[int, int, int, int]]:
    """
    Парсит сопоставимую версию формата X.Y[.Z[.W]] (обязательно с точкой и major < 100).
    Нечисловые теги (CL-482910), Steam buildid (9527516) и версии движков (2022.3.15) возвращают None.
    """
    s = str(ver or "").strip()
    if not s:
        return None
    if s[0] in ("v", "V"):
        s = s[1:].strip()
    m = re.match(r"^(\d{1,2})\.(\d{1,4})(?:\.(\d{1,4}))?(?:\.(\d{1,5}))?(?:[-+\s].*)?$", s)
    if not m:
        return None
    parts = (
        int(m.group(1)),
        int(m.group(2)),
        int(m.group(3) or 0),
        int(m.group(4) or 0),
    )
    if parts == (0, 0, 0, 0):
        return None
    return parts


def _pick_newer_version(current_ver: str, candidate_ver: str, prefer_candidate_if_incomparable: bool = False) -> str:
    """
    Выбирает более свежую версию, если обе относятся к сопоставимому формату X.Y[.Z].
    Если форматы несопоставимы (например, Steam buildid или текстовый тег), сохраняет приоритет источника.
    """
    cur = str(current_ver or "").strip()
    cand = str(candidate_ver or "").strip()
    if not cand:
        return cur
    if not cur:
        return cand
    cur_sv = _parse_comparable_semver(cur)
    cand_sv = _parse_comparable_semver(cand)
    if cur_sv is not None and cand_sv is not None:
        return cand if cand_sv > cur_sv else cur
    return cand if prefer_candidate_if_incomparable else cur


def _guess_version_from_path(exe_path: str, install_dir: str = "") -> str:
    """Извлекает версию из версионного сегмента пути к .exe (например, ...\\1.6.0\\Games.exe)."""
    if not exe_path:
        return ""
    try:
        ep = Path(exe_path)
    except Exception:
        return ""
    # Берём только родительские папки (не имя самого .exe), до 3 уровней вверх или до install_dir
    stop_dir = ""
    if install_dir:
        try:
            stop_dir = str(Path(install_dir)).lower().rstrip("\\/")
        except Exception:
            stop_dir = ""
    cur = ep.parent
    for _ in range(4):
        if not cur or cur == cur.parent:
            break
        cur_s = str(cur).lower().rstrip("\\/")
        name = cur.name.strip()
        m = re.fullmatch(r"[vV]?(\d{1,2}\.\d{1,4}(?:\.\d{1,4})?)", name)
        if m:
            return m.group(1)
        if stop_dir and cur_s == stop_dir:
            break
        cur = cur.parent
    return ""


def enrich_local_game_info(meta: GameMeta, fill_dev_from_pe: bool = False) -> Tuple[bool, Dict[str, str]]:
    """
    Заполняет локальные поля игры с диска: корень игры, размер, дата обновления, версия
    (goggame-*.info -> PE .exe -> version.txt), а также подсказки steam_appid и PE CompanyName.
    """
    changed = False
    extras: Dict[str, str] = {"pe_company": "", "steam_appid_hint": ""}

    if meta.executable_path:
        cleaned_exe = _clean_fs_path(meta.executable_path)
        if cleaned_exe != meta.executable_path:
            meta.executable_path = cleaned_exe
            changed = True
    if meta.install_dir:
        cleaned_dir = _clean_fs_path(meta.install_dir)
        if cleaned_dir != meta.install_dir:
            meta.install_dir = cleaned_dir
            changed = True

    if meta.executable_path:
        better_dir = resolve_game_install_dir(meta.executable_path, meta.install_dir)
        if better_dir and better_dir != meta.install_dir:
            meta.install_dir = better_dir
            changed = True

    if meta.install_dir and Path(meta.install_dir).exists():
        sz = _compute_dir_size_bytes(meta.install_dir, max_seconds=2.5)
        if sz > 0 and sz != meta.size_bytes:
            meta.size_bytes = sz
            changed = True

    if meta.executable_path or meta.install_dir:
        lu = _guess_last_updated_from_fs(meta.executable_path, meta.install_dir)
        if lu and lu != meta.last_updated:
            meta.last_updated = lu
            changed = True

    markers = _read_local_marker_info(meta.install_dir)
    if markers.get("steam_appid"):
        extras["steam_appid_hint"] = markers["steam_appid"]

    pe_info = read_pe_version_info(meta.executable_path) if meta.executable_path else {"version": "", "company": "", "product": ""}
    if pe_info.get("company"):
        extras["pe_company"] = pe_info["company"]

    path_ver = _guess_version_from_path(meta.executable_path, meta.install_dir)
    if not meta.version:
        # Приоритет: goggame-*.info/version.txt -> подпапка версии в пути -> PE version
        ver_cand = markers.get("version") or path_ver or pe_info.get("version") or ""
        if ver_cand:
            meta.version = ver_cand
            changed = True
    else:
        # Если локальный маркер/подпапка/PE новее в том же формате X.Y[.Z] (напр. 1.6.0 > 1.5.0 из Epic), обновляем
        best_ver = meta.version
        for cand in (markers.get("version") or "", path_ver, pe_info.get("version") or ""):
            if cand:
                best_ver = _pick_newer_version(best_ver, cand, prefer_candidate_if_incomparable=False)
        if best_ver != meta.version:
            meta.version = best_ver
            changed = True

    if fill_dev_from_pe and not meta.developer and pe_info.get("company"):
        if pe_info["company"].strip().lower() not in _GENERIC_PE_COMPANIES:
            meta.developer = pe_info["company"].strip()
            changed = True

    return changed, extras


def _epic_launch_uri(app_name: str, namespace: str = "", item_id: str = "") -> str:
    if namespace and item_id and app_name:
        return f"com.epicgames.launcher://apps/{namespace}%3A{item_id}%3A{app_name}?action=launch&silent=true"
    return f"com.epicgames.launcher://apps/{app_name}?action=launch&silent=true"


def parse_epic_manifest_file(item_path: Path) -> Optional[ScannedGame]:
    """Парсит один JSON-манифест Epic Games (*.item), включая файлы с UTF-8 BOM."""
    try:
        data = json.loads(item_path.read_text(encoding="utf-8-sig", errors="ignore"))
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
    """Находит все возможные папки Manifests и файлы LauncherInstalled.dat на Windows."""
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

    for cpath in candidates:
        if not cpath.exists():
            continue
        try:
            raw_b64 = cpath.read_bytes()
            decoded = base64.b64decode(raw_b64)
            items = json.loads(decoded.decode("utf-8", errors="ignore"))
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
    try:
        data = json.loads(dat_path.read_text(encoding="utf-8-sig", errors="ignore"))
    except Exception:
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


def _load_gog_galaxy_playtimes(db_path_override: Optional[Path] = None) -> Dict[str, int]:
    """Читает время игры из локальной SQLite-базы GOG Galaxy 2.0 (GameTimes.minutesInGame)."""
    candidates = find_gog_galaxy_db(db_path_override)

    out: Dict[str, int] = {}
    for dbp in candidates:
        if not dbp.exists():
            continue
        try:
            import sqlite3
            uri = f"file:{urllib.parse.quote(str(dbp.resolve()))}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=1.5)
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
        except Exception as e:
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


def scan_all_stores(
    steam_root: Optional[Path] = None,
    epic_manifests: Optional[Path] = None,
    debug_log: Optional[List[str]] = None,
) -> List[ScannedGame]:
    """Сканирует Steam, Epic Games и GOG, сортируя по алфавиту."""
    found: List[ScannedGame] = []
    steam_games = scan_steam_games(steam_root)
    epic_games = scan_epic_games(epic_manifests, debug_log=debug_log)
    gog_games = scan_gog_games()
    if debug_log is not None:
        debug_log.append(
            f"Scan summary: steam={len(steam_games)}, epic={len(epic_games)}, gog={len(gog_games)}"
        )
    found.extend(steam_games)
    found.extend(epic_games)
    found.extend(gog_games)
    found.sort(key=lambda g: g.title.lower())
    return found

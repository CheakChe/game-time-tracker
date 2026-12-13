"""Локальные FS-эвристики, определение .exe и чтение PE-версий игр (слой library)."""

from __future__ import annotations

import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from tracker.io_utils import (
    has_symlink_in_path,
    is_unc_or_control_path,
    loads_json_bounded,
    read_text_bounded,
)
from ..models import GameMeta
from .base import IGNORED_DIRS, IGNORED_EXE_TOKENS, _read_text_bounded

__all__ = [
    "_BINARY_SUBDIR_NAMES",
    "_LIBRARY_ROOT_NAMES",
    "_GENERIC_PE_COMPANIES",
    "_UNINSTALLER_EXE_RE",
    "guess_game_executable",
    "_guess_macos_app",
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
]



def guess_game_executable(install_dir: str, game_title: str = "") -> Tuple[str, str]:
    """
    Ищет наиболее вероятный игровой .exe внутри install_dir.
    Возвращает (full_path, process_name).
    """
    clean_dir = _clean_fs_path(install_dir)
    if not clean_dir:
        return "", ""
    root = Path(clean_dir)
    if has_symlink_in_path(root) or not root.exists() or not root.is_dir():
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


def _guess_macos_app(install_dir: str, game_title: str = "") -> Tuple[str, str]:
    """Ищет бандл .app в корне установки или на один уровень глубже."""
    clean_dir = _clean_fs_path(install_dir)
    if not clean_dir:
        return "", ""
    root = Path(clean_dir)
    if has_symlink_in_path(root) or not root.is_dir():
        return "", ""
    title_tokens = set(re.findall(r"[a-z0-9]{3,}", (game_title or "").lower()))
    found: List[Tuple[int, Path]] = []

    def _consider(app: Path, *, at_root: bool) -> None:
        if app.suffix.lower() != ".app" or not app.is_dir() or app.is_symlink():
            return
        low = app.stem.lower()
        if any(tok in low for tok in IGNORED_EXE_TOKENS):
            return
        score = 20 if at_root else 0
        stem_tokens = set(re.findall(r"[a-z0-9]{3,}", low))
        score += 35 * len(title_tokens & stem_tokens)
        found.append((score, app))

    try:
        children = list(root.iterdir())
    except OSError:
        return "", ""
    for child in children:
        if child.suffix.lower() == ".app":
            _consider(child, at_root=True)
            continue
        if not child.is_dir() or child.is_symlink() or child.name.lower() in IGNORED_DIRS:
            continue
        try:
            nested = list(child.iterdir())
        except OSError:
            continue
        for app in nested:
            _consider(app, at_root=False)
    if not found:
        return "", ""
    found.sort(key=lambda item: item[0], reverse=True)
    best = found[0][1]
    return str(best), best.name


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
    cleaned = str(p_str or "").strip().strip('"').strip("'").strip()
    if not cleaned or is_unc_or_control_path(cleaned):
        return ""
    return cleaned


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
    except (OSError, ValueError):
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
    clean_exe = _clean_fs_path(exe_path)
    if os.name != "nt" or not clean_exe:
        return out
    try:
        exe_p = Path(clean_exe)
        if has_symlink_in_path(exe_p) or not exe_p.is_file():
            return out
        exe_path = clean_exe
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
                data = loads_json_bounded(raw_info, max_bytes=262144, max_depth=16) if raw_info else None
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
        if sa.is_file() and not sa.is_symlink() and sa.stat().st_size <= 64:
            raw = read_text_bounded(sa, max_bytes=64, errors="ignore").strip()
            m = re.search(r"\b(\d{2,9})\b", raw)
            if m:
                out["steam_appid"] = m.group(1)
    except OSError:
        pass
    if not out["version"]:
        for fname in ("version.txt", "VERSION.txt", "build.txt", "BUILD.txt"):
            vf = root / fname
            try:
                if vf.is_file() and not vf.is_symlink() and 0 < vf.stat().st_size <= 1024:
                    for line in read_text_bounded(vf, max_bytes=1024, errors="ignore").splitlines():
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
    except (OSError, ValueError):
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


"""Локальные FS-эвристики, определение .exe и чтение PE-версий игр (слой library)."""

from __future__ import annotations

import os
import plistlib
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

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
    "macos_launch_process_names",
    "_compute_dir_size_bytes",
    "_guess_last_updated_from_fs",
    "_clean_fs_path",
    "_dir_has_game_exe",
    "is_macos_app_bundle",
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


_MACHO_MAGICS = (
    b"\xfe\xed\xfa\xcf",
    b"\xcf\xfa\xed\xfe",
    b"\xfe\xed\xfa\xce",
    b"\xce\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
)
_MAC_SKIP_SUFFIXES = {
    ".dylib", ".so", ".dll", ".json", ".txt", ".xml", ".plist", ".config",
    ".class", ".jar", ".pak", ".bank", ".bin", ".wasm",
}
_MAC_HELPER_TOKENS = (
    "helper", "crash", "updater", "setup", "uninstall", "reporter",
    "overlay", "webhelper", "dedicated", "server", "-ctl", "ffmpeg",
)
_MAC_RUNTIME_NAMES = {"createdump", "dotnet", "apphost"}
_MAC_PROC_NAME_LIMITS = (15, 16)


def _is_macos_bundle(path: Path) -> bool:
    """Папка является бандлом, даже если у неё нет суффикса .app (так устроен Stardew Valley)."""
    return path.is_dir() and not path.is_symlink() and (path / "Contents" / "Info.plist").is_file()


def _is_launcher_process_name(name: str) -> bool:
    """Имя лаунчера, а не игрового процесса: launcher, horizon-launcher."""
    low = str(name or "").strip().lower()
    if low in {"launcher", "java", "javaw"}:
        return True
    return low.endswith("-launcher") or low.endswith(" launcher")


def _stored_name_needs_macos_resolve(stored: str) -> bool:
    """Профиль хранит .exe/.app или имя лаунчера — на macOS его надо заменить процессом игры."""
    low = str(stored or "").strip().lower()
    if not low:
        return True
    if low.endswith((".exe", ".app", ".bat", ".cmd")):
        return True
    return _is_launcher_process_name(low)


def _read_bytes_capped(path: Path, read_len: int, *, max_size: int) -> bytes:
    """Читает начало файла, если он не симлинк и не больше max_size."""
    try:
        size = path.stat().st_size
    except OSError:
        return b""
    if size <= 0 or size > max_size or has_symlink_in_path(path):
        return b""
    try:
        with path.open("rb") as fh:
            return fh.read(read_len)
    except OSError:
        return b""


def _plist_bundle_fields(plist_path: Path) -> Tuple[str, str]:
    """Возвращает (CFBundleExecutable, CFBundleName) либо пустые строки."""
    raw = _read_bytes_capped(plist_path, 512_000, max_size=512_000)
    if not raw:
        return "", ""
    try:
        data = plistlib.loads(raw)
    except (plistlib.InvalidFileException, ValueError, TypeError):
        return "", ""
    if not isinstance(data, dict):
        return "", ""
    executable = str(data.get("CFBundleExecutable") or "").strip()
    bundle_name = str(data.get("CFBundleName") or "").strip()
    return executable, bundle_name


def _is_macho_file(path: Path) -> bool:
    """Первые байты файла — Mach-O или universal binary."""
    raw = _read_bytes_capped(path, 4, max_size=256 * 1024 * 1024)
    return raw in _MACHO_MAGICS


def _non_launcher_dll(script: Path) -> str:
    """Dll, которую shell-скрипт запускает через dotnet. Лаунчерные dll пропускаются."""
    raw = _read_bytes_capped(script, 16_000, max_size=64_000)
    if not raw:
        return ""
    text = raw.decode("utf-8", errors="ignore")
    if "dotnet" not in text.lower():
        return ""
    for dll in re.findall(r"([^\\/\s\"']+\.dll)", text):
        if "launcher" not in dll.lower():
            return dll
    return ""


def _client_dll_marker(bundle: Path, declared: str) -> str:
    """Маркер игрового dotnet-процесса: dll из скрипта бандла или вложенного .app."""
    if declared:
        direct = _non_launcher_dll(bundle / "Contents" / "MacOS" / declared)
        if direct:
            return direct
    resources = bundle / "Contents" / "Resources"
    if not resources.is_dir() or resources.is_symlink():
        return ""
    try:
        children = list(resources.iterdir())
    except OSError:
        return ""
    for child in children:
        if child.suffix.lower() != ".app" or not child.is_dir() or child.is_symlink():
            continue
        inner_declared, _inner_name = _plist_bundle_fields(child / "Contents" / "Info.plist")
        if not inner_declared:
            continue
        marker = _non_launcher_dll(child / "Contents" / "MacOS" / inner_declared)
        if marker:
            return marker
    return ""


def _score_macos_process_name(
    name: str,
    title_tokens: Optional[Set[str]],
    *,
    size: int,
    macho: bool,
    bundle_label: str,
    bundle_name: str,
    declared: str,
) -> int:
    """Чем выше балл, тем вероятнее, что это процесс, который psutil видит во время игры."""
    low = name.lower()
    score = 50 if macho else 10
    if bundle_label and name.casefold() == bundle_label.casefold():
        score += 100
    if bundle_name and name.casefold() == bundle_name.casefold():
        score += 80
    if declared and name.casefold() == declared.casefold():
        score += 40
    tokens = set(re.findall(r"[a-z0-9]{3,}", low))
    if title_tokens:
        score += 25 * len(title_tokens & tokens)
    if low in _MAC_RUNTIME_NAMES or any(tok in low for tok in _MAC_HELPER_TOKENS):
        score -= 120
    if _is_launcher_process_name(name):
        score -= 80
    score += min(max(size, 0) // 100_000, 30)
    return score


def _macos_bundle_process_names(bundle: Path, title_tokens: Optional[Set[str]] = None) -> List[str]:
    """Имена исполняемых файлов бандла: Mach-O игры и CFBundleExecutable, без серверов и хелперов."""
    if has_symlink_in_path(bundle) or not bundle.is_dir():
        return []
    bundle_label = bundle.stem if bundle.suffix.lower() == ".app" else bundle.name
    declared, bundle_name = _plist_bundle_fields(bundle / "Contents" / "Info.plist")
    ranked: List[Tuple[int, str]] = []
    macos_dir = bundle / "Contents" / "MacOS"
    if macos_dir.is_dir() and not macos_dir.is_symlink():
        try:
            entries = list(macos_dir.iterdir())
        except OSError:
            entries = []
        for entry in entries:
            if not entry.is_file() or entry.is_symlink() or entry.suffix.lower() in _MAC_SKIP_SUFFIXES:
                continue
            if entry.name.lower() in _MAC_RUNTIME_NAMES or not _is_macho_file(entry):
                continue
            try:
                size = entry.stat().st_size
            except OSError:
                size = 0
            ranked.append((
                _score_macos_process_name(
                    entry.name, title_tokens, size=size, macho=True,
                    bundle_label=bundle_label, bundle_name=bundle_name, declared=declared,
                ),
                entry.name,
            ))
    client_dll = _client_dll_marker(bundle, declared)
    if client_dll:
        ranked.append((
            _score_macos_process_name(
                client_dll, title_tokens, size=0, macho=True,
                bundle_label=bundle_label, bundle_name=bundle_name, declared=client_dll,
            ) + 60,
            client_dll,
        ))
    elif declared and declared not in {name for _score, name in ranked}:
        ranked.append((
            _score_macos_process_name(
                declared, title_tokens, size=0, macho=False,
                bundle_label=bundle_label, bundle_name=bundle_name, declared=declared,
            ),
            declared,
        ))
    ranked.sort(key=lambda item: item[0], reverse=True)
    positive = [(score, name) for score, name in ranked if score >= 0]
    ordered = positive or ranked[:1]
    unique: List[str] = []
    seen: Set[str] = set()
    for _score, name in ordered:
        low = name.lower()
        if not low or low in seen or _is_launcher_process_name(name):
            continue
        seen.add(low)
        unique.append(name)
        if len(unique) == 2:
            break
    return unique


def _append_proc_alias(names: List[str], seen: Set[str], raw_name: str) -> None:
    """Добавляет имя процесса и усечённые варианты: psutil на macOS режет comm до 15–16 символов."""
    text = str(raw_name or "").strip()
    if not text:
        return
    low = text.lower()
    if low.endswith((".exe", ".app", ".bat", ".cmd", ".dylib", ".so")):
        return
    if low not in seen:
        seen.add(low)
        names.append(text)
    for limit in _MAC_PROC_NAME_LIMITS:
        if len(text) <= limit:
            continue
        short = text[:limit]
        short_low = short.lower()
        if short_low not in seen:
            seen.add(short_low)
            names.append(short)


def _version_jar_names(install_dir: Path) -> List[str]:
    """Jar версии Minecraft в корне папки версии, без библиотек из подкаталогов."""
    if not install_dir.is_dir() or install_dir.is_symlink() or has_symlink_in_path(install_dir):
        return []
    folder = install_dir.name.lower()
    found: List[str] = []
    try:
        entries = list(install_dir.iterdir())
    except OSError:
        return []
    for entry in entries:
        if not entry.is_file() or entry.is_symlink() or entry.suffix.lower() != ".jar":
            continue
        stem = entry.stem.lower()
        if stem in {folder, "client", "minecraft"}:
            found.append(entry.name)
    return found[:4]


def _loose_client_names(install_dir: Path) -> List[str]:
    """Отдельный Mach-O с «client» в имени рядом с папкой версии (клиент Horizon)."""
    if not install_dir.is_dir() or install_dir.is_symlink() or has_symlink_in_path(install_dir):
        return []
    found: List[str] = []
    try:
        entries = list(install_dir.iterdir())
    except OSError:
        return []
    for entry in entries:
        low = entry.name.lower()
        if "client" not in low or any(tok in low for tok in _MAC_HELPER_TOKENS):
            continue
        if not entry.is_file() or entry.is_symlink() or not _is_macho_file(entry):
            continue
        found.append(entry.name)
    return found[:2]


def _macos_names_for_location(raw: str) -> List[str]:
    """Имена процесса для пути установки, .app или бинарника внутри Contents/MacOS."""
    text = str(raw or "").strip()
    if not text:
        return []
    path = Path(text)
    if path.is_file() and path.parent.name == "MacOS":
        path = path.parent.parent.parent
    names: List[str] = []
    seen: Set[str] = set()
    if path.suffix.lower() == ".app" or _is_macos_bundle(path):
        for name in _macos_bundle_process_names(path):
            _append_proc_alias(names, seen, name)
        return names
    if not path.is_dir() or path.is_symlink():
        return []
    for name in _version_jar_names(path):
        _append_proc_alias(names, seen, name)
    bundle, _proc = _guess_macos_app(str(path), "")
    if bundle:
        for name in _macos_bundle_process_names(Path(bundle)):
            _append_proc_alias(names, seen, name)
    for name in _loose_client_names(path):
        _append_proc_alias(names, seen, name)
    return names


def macos_launch_process_names(install_dir: str = "", executable_path: str = "", stored_name: str = "") -> List[str]:
    """Имена процесса игры на macOS, если в профиле лежит .exe, имя .app или лаунчер."""
    if stored_name and not _stored_name_needs_macos_resolve(stored_name):
        return []
    exe_names = _macos_names_for_location(executable_path)
    install_names = _macos_names_for_location(install_dir)

    def _game_only(candidates: List[str]) -> List[str]:
        return [name for name in candidates if not _is_launcher_process_name(name)]

    for candidate in (_game_only(exe_names), _game_only(install_names), exe_names, install_names):
        if candidate:
            return candidate
    return []


def _guess_macos_app(install_dir: str, game_title: str = "") -> Tuple[str, str]:
    """Ищет бандл .app или папку с Contents/Info.plist и имя процесса, которое видит psutil."""
    clean_dir = _clean_fs_path(install_dir)
    if not clean_dir:
        return "", ""
    root = Path(clean_dir)
    if has_symlink_in_path(root) or not root.is_dir():
        return "", ""
    title_tokens = set(re.findall(r"[a-z0-9]{3,}", (game_title or "").lower()))
    found: List[Tuple[int, Path]] = []

    def _consider(bundle: Path, *, at_root: bool) -> None:
        is_app = bundle.suffix.lower() == ".app"
        if (not is_app and not _is_macos_bundle(bundle)) or not bundle.is_dir() or bundle.is_symlink():
            return
        label = bundle.stem if is_app else bundle.name
        low = label.lower()
        if any(tok in low for tok in IGNORED_EXE_TOKENS):
            return
        score = 20 if at_root else 0
        if not is_app:
            score += 15
        stem_tokens = set(re.findall(r"[a-z0-9]{3,}", low))
        score += 35 * len(title_tokens & stem_tokens)
        if _macos_bundle_process_names(bundle, title_tokens):
            score += 25
        found.append((score, bundle))

    if root.suffix.lower() == ".app" or _is_macos_bundle(root):
        _consider(root, at_root=True)
    try:
        children = list(root.iterdir())
    except OSError:
        children = []
    for child in children:
        if child.suffix.lower() == ".app" or _is_macos_bundle(child):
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
    names = _macos_bundle_process_names(best, title_tokens)
    return str(best), (names[0] if names else best.name)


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


def is_macos_app_bundle(path: Path) -> bool:
    """Каталог `.app` или бандл с `Contents/Info.plist`. Симлинк бандлом не считается."""
    try:
        if path.is_symlink() or not path.is_dir():
            return False
        if path.name.lower().endswith(".app"):
            return True
        info = path / "Contents" / "Info.plist"
        return info.is_file() and not info.is_symlink()
    except OSError:
        return False


def _dir_has_macos_app(root: Path, max_depth: int = 2) -> bool:
    """Есть ли в папке игры бандл macOS не глубже max_depth."""
    if is_macos_app_bundle(root):
        return True
    stack = [(root, 0)]
    while stack:
        cur, depth = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                            continue
                        child = Path(entry.path)
                        if is_macos_app_bundle(child):
                            return True
                        if depth < max_depth:
                            stack.append((child, depth + 1))
                    except OSError:
                        continue
        except OSError:
            continue
    return False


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
            exe_p = Path(exe_str)
            if exe_p.is_file() or is_macos_app_bundle(exe_p):
                return True
        except OSError:
            pass
    if dir_str:
        try:
            dp = Path(dir_str)
            if dp.is_dir():
                if exe_str:
                    # Старый путь к бинарнику исчез — игра ещё установлена, если в папке
                    # остался .exe (Windows) или бандл .app (macOS).
                    return _dir_has_game_exe(dp, max_depth=2) or _dir_has_macos_app(dp, max_depth=2)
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


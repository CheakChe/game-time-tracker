"""Бандлы macOS: Mach-O, Info.plist, dotnet и имя процесса, которое видит psutil (слой library).

Общие FS/PE-эвристики остаются в fs_probe.py. Имена jar Minecraft и отдельного
клиента Horizon подставляет store_clients.py — этот модуль только проверяет Mach-O.
"""

from __future__ import annotations

import os
import plistlib
import re
from pathlib import Path
from typing import List, Optional, Set, Tuple

from tracker.io_utils import has_symlink_in_path, read_bytes_bounded
from tracker.system_probe import HOST_PROCESS_NAMES, HOST_RUNTIME_SUFFIXES

from .base import IGNORED_DIRS, IGNORED_EXE_TOKENS, _clean_fs_path
from .store_clients import _loose_client_names, _version_jar_names

__all__ = [
    "_dir_has_macos_app",
    "_guess_macos_app",
    "is_macos_app_bundle",
    "MAC_COMM_LIMITS",
    "macos_bundle_executable",
    "macos_bundle_version",
    "macos_comm_aliases",
    "macos_launch_process_names",
    "stored_name_needs_macos_resolve",
]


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
# psutil на macOS отдаёт comm не длиннее одного из этих пределов.
MAC_COMM_LIMITS = (15, 16)
# Не имя процесса в comm: установщик Windows и бандл, затем библиотека.
_LAUNCH_NAME_SUFFIXES = (".exe", ".app", ".bat", ".cmd")
_NOT_PROCESS_COMM_SUFFIXES = _LAUNCH_NAME_SUFFIXES + (".dylib", ".so")


def _is_macos_bundle(path: Path) -> bool:
    """Папка с Contents/Info.plist, даже без суффикса .app. Симлинк бандлом не считается."""
    try:
        if path.is_symlink() or not path.is_dir():
            return False
        info = path / "Contents" / "Info.plist"
        return info.is_file() and not info.is_symlink()
    except OSError:
        return False


def _is_launcher_process_name(name: str) -> bool:
    """Имя лаунчера или хоста java/javaw/dotnet, а не игрового процесса."""
    low = str(name or "").strip().lower()
    if low == "launcher" or low in HOST_PROCESS_NAMES:
        return True
    return low.endswith("-launcher") or low.endswith(" launcher")


def stored_name_needs_macos_resolve(stored: str) -> bool:
    """Профиль хранит .exe/.app, лаунчер или хост java/javaw/dotnet — на macOS имя заменяется процессом игры."""
    low = str(stored or "").strip().lower()
    if not low:
        return True
    if low.endswith(_LAUNCH_NAME_SUFFIXES):
        return True
    return _is_launcher_process_name(low)


def macos_comm_aliases(name: str) -> List[str]:
    """Усечения comm по MAC_COMM_LIMITS. Пусто, если это имя comm не режет.

    Один список исключений для сканера бандла и для копии профиля в матчинге:
    лаунчер, хост java/javaw/dotnet, .exe/.app/.bat/.cmd, .dylib/.so и jar/dll.
    """
    text = str(name or "").strip()
    if not text or stored_name_needs_macos_resolve(text):
        return []
    low = text.lower()
    # jar/dll из cmdline (HOST_RUNTIME_SUFFIXES) psutil отдаёт целиком: усечение — ложное совпадение.
    if low.endswith(_NOT_PROCESS_COMM_SUFFIXES) or low.endswith(HOST_RUNTIME_SUFFIXES):
        return []
    found: List[str] = []
    seen: Set[str] = set()
    for limit in MAC_COMM_LIMITS:
        if len(text) <= limit:
            continue
        short = text[:limit]
        key = short.lower()
        if key in seen:
            continue
        seen.add(key)
        found.append(short)
    return found


def _read_bounded_prefix(path: Path, read_len: int, *, max_size: int) -> bytes:
    """Начало файла через read_bytes_bounded. Симлинк и ошибка лимита — пустые байты."""
    if has_symlink_in_path(path):
        return b""
    try:
        return read_bytes_bounded(path, max_size, read_len=read_len)
    except (OSError, ValueError):
        return b""


def _plist_dict(plist_path: Path) -> dict:
    """Info.plist как словарь. Битый, пустой или слишком большой файл — пустой словарь."""
    raw = _read_bounded_prefix(plist_path, 512_000, max_size=512_000)
    if not raw:
        return {}
    try:
        data = plistlib.loads(raw)
    except (plistlib.InvalidFileException, ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _plist_bundle_fields(plist_path: Path) -> Tuple[str, str]:
    """Возвращает (CFBundleExecutable, CFBundleName) либо пустые строки."""
    data = _plist_dict(plist_path)
    executable = str(data.get("CFBundleExecutable") or "").strip()
    bundle_name = str(data.get("CFBundleName") or "").strip()
    return executable, bundle_name


def macos_bundle_version(bundle: Path) -> str:
    """Короткая версия бандла: CFBundleShortVersionString, иначе CFBundleVersion."""
    try:
        if bundle.is_symlink() or not bundle.is_dir() or has_symlink_in_path(bundle):
            return ""
    except OSError:
        return ""
    data = _plist_dict(bundle / "Contents" / "Info.plist")
    short = str(data.get("CFBundleShortVersionString") or "").strip()
    if short:
        return short[:48]
    return str(data.get("CFBundleVersion") or "").strip()[:48]


def _is_macho_file(path: Path) -> bool:
    """Первые байты файла — Mach-O или universal binary."""
    raw = _read_bounded_prefix(path, 4, max_size=256 * 1024 * 1024)
    return raw in _MACHO_MAGICS


def _non_launcher_dll(script: Path) -> str:
    """Dll, которую shell-скрипт запускает через dotnet. Лаунчерные dll пропускаются."""
    raw = _read_bounded_prefix(script, 16_000, max_size=64_000)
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
    """Добавляет имя процесса и те же усечения comm, что macos_comm_aliases."""
    text = str(raw_name or "").strip()
    if not text:
        return
    low = text.lower()
    if low.endswith(_NOT_PROCESS_COMM_SUFFIXES):
        return
    if low not in seen:
        seen.add(low)
        names.append(text)
    for short in macos_comm_aliases(text):
        short_low = short.lower()
        if short_low not in seen:
            seen.add(short_low)
            names.append(short)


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
    for name in _loose_client_names(path, _MAC_HELPER_TOKENS, _is_macho_file):
        _append_proc_alias(names, seen, name)
    return names


def macos_launch_process_names(install_dir: str = "", executable_path: str = "", stored_name: str = "") -> List[str]:
    """Имена процесса игры на macOS, если в профиле лежит .exe, имя .app или лаунчер."""
    if stored_name and not stored_name_needs_macos_resolve(stored_name):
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


def is_macos_app_bundle(path: Path) -> bool:
    """Каталог `.app` или бандл с `Contents/Info.plist`. Симлинк бандлом не считается."""
    try:
        if path.is_symlink() or not path.is_dir():
            return False
        if path.name.lower().endswith(".app"):
            return True
    except OSError:
        return False
    return _is_macos_bundle(path)


def _plain_executable_name(name: str) -> str:
    """Имя файла из CFBundleExecutable без путей и `.` / `..`."""
    text = str(name or "").strip()
    if not text or text in {".", ".."} or "/" in text or "\\" in text or text != Path(text).name:
        return ""
    return text


def macos_bundle_executable(app_path: Path) -> str:
    """Файл в Contents/MacOS: сначала CFBundleExecutable, затем имя бандла, затем первый файл."""
    try:
        if app_path.is_symlink() or not app_path.is_dir() or has_symlink_in_path(app_path):
            return ""
        macos_dir = app_path / "Contents" / "MacOS"
        if macos_dir.is_symlink() or not macos_dir.is_dir():
            return ""
    except OSError:
        return ""
    declared, _bundle_name = _plist_bundle_fields(app_path / "Contents" / "Info.plist")
    declared_name = _plain_executable_name(declared)
    if declared_name:
        declared_path = macos_dir / declared_name
        try:
            if declared_path.is_file() and not declared_path.is_symlink():
                return str(declared_path)
        except OSError:
            pass
    files: List[Path] = []
    try:
        children = list(macos_dir.iterdir())
    except OSError:
        return ""
    for child in children:
        try:
            if child.is_file() and not child.is_symlink() and not child.name.startswith("."):
                files.append(child)
        except OSError:
            continue
    if not files:
        return ""
    stem = app_path.stem.lower()
    for child in files:
        if stem and stem in child.name.lower():
            return str(child)
    return str(files[0])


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


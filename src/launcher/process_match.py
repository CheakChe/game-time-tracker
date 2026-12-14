"""Единый резолв запущенных процессов и эффективных имён игры.

Учёт запуска, живой статус и «Закрыть игру» смотрят сюда: на macOS профиль
с .exe, именем .app или лаунчером сопоставляется реальному процессу, а список
процессов на macOS и Linux включает .jar и .dll из командной строки.
"""

from __future__ import annotations

import copy
import threading
import time

import tracker.system_probe as system_probe
from library.scanners.fs_probe import macos_launch_process_names
from tracker.models import GameProfile
from tracker.platform_gate import IS_MACOS, IS_WINDOWS

__all__ = [
    "matching_game_processes",
    "runtime_match_profile",
    "snapshot_running_process_names",
]

_RESOLVE_TTL_SEC = 10.0
_RESOLVE_CACHE_MAX = 256
_ResolveKey = tuple[str, str, str, tuple[str, ...]]
_ResolveNames = tuple[str, tuple[str, ...]]
_RESOLVE_CACHE: dict[_ResolveKey, tuple[float, _ResolveNames | None]] = {}
_RESOLVE_LOCK = threading.Lock()


def _drop_stored_process_name(name: str) -> bool:
    """Старое имя .exe/.app или лаунчера не должно совпадать с чужим процессом."""
    low = str(name or "").strip().lower()
    if low.endswith((".exe", ".app", ".bat", ".cmd")):
        return True
    return low in {"launcher", "java", "javaw"} or low.endswith("-launcher") or low.endswith(" launcher")


def _profile_with_macos_names(meta: object, prof: GameProfile) -> GameProfile:
    """Подменяет .exe / имя .app / лаунчер на процесс игры. Файл профиля не меняется."""
    names = macos_launch_process_names(
        str(getattr(meta, "install_dir", "") or ""),
        str(getattr(meta, "executable_path", "") or ""),
        prof.process_name,
    )
    if not names:
        return prof
    updated = copy.copy(prof)
    updated.process_names = list(prof.process_names or [])
    old = str(prof.process_name or "").strip()
    primary = names[0]
    if primary.lower() != old.lower():
        updated.process_name = primary
        if old and not _drop_stored_process_name(old) and old.lower() not in {n.lower() for n in updated.process_names}:
            updated.process_names.insert(0, old)
    known = {n.lower() for n in updated.all_process_names()}
    for name in names:
        if name.lower() not in known:
            updated.process_names.append(name)
            known.add(name.lower())
    return updated


def _resolve_key(meta: object, prof: GameProfile) -> _ResolveKey:
    return (
        str(getattr(meta, "install_dir", "") or ""),
        str(getattr(meta, "executable_path", "") or ""),
        str(prof.process_name or ""),
        tuple(str(name) for name in (prof.process_names or [])),
    )


def _apply_resolved_names(prof: GameProfile, names: _ResolveNames) -> GameProfile:
    updated = copy.copy(prof)
    updated.process_name = names[0]
    updated.process_names = list(names[1])
    return updated


def _remember_resolved(key: _ResolveKey, names: _ResolveNames | None) -> None:
    now = time.monotonic()
    with _RESOLVE_LOCK:
        _RESOLVE_CACHE[key] = (now, names)
        if len(_RESOLVE_CACHE) <= _RESOLVE_CACHE_MAX:
            return
        oldest = min(_RESOLVE_CACHE, key=lambda item: _RESOLVE_CACHE[item][0])
        _RESOLVE_CACHE.pop(oldest, None)


def runtime_match_profile(meta: object | None, prof: GameProfile, *, fresh: bool = False) -> GameProfile:
    """Профиль с именами процесса, по которым игра видна в списке процессов.

    На macOS .exe, имя бандла и лаунчер заменяются на Mach-O, jar или dll,
    включая усечение comm до 15–16 символов. Файл профиля не меняется.
    Повторный разбор папки игры кэшируется на 10 с; ``fresh=True`` читает диск сразу.
    """
    if not IS_MACOS or meta is None:
        return prof
    key = _resolve_key(meta, prof)
    if not fresh:
        now = time.monotonic()
        with _RESOLVE_LOCK:
            hit = _RESOLVE_CACHE.get(key)
        if hit is not None and (now - hit[0]) < _RESOLVE_TTL_SEC:
            if hit[1] is None:
                return prof
            return _apply_resolved_names(prof, hit[1])
    resolved = _profile_with_macos_names(meta, prof)
    if resolved is prof:
        _remember_resolved(key, None)
        return prof
    _remember_resolved(key, (resolved.process_name, tuple(resolved.process_names or [])))
    return resolved


def _windows_process_names() -> set[str]:
    """Имена процессов Windows без разбора командной строки. psutil читается в момент вызова."""
    psutil_mod = system_probe.psutil
    if psutil_mod is None:
        return set()
    procs: set[str] = set()
    try:
        for proc in psutil_mod.process_iter(["name"]):
            name = proc.info.get("name")
            if name:
                procs.add(str(name).lower())
    except OSError:
        return set()
    return procs


def snapshot_running_process_names() -> set[str]:
    """Имена запущенных процессов в нижнем регистре.

    На Windows это имя процесса, как у WindowsSystemProbe.
    На macOS и Linux PosixProcessProbe добавляет .jar/.dll из cmdline java и dotnet.
    """
    if IS_WINDOWS:
        return _windows_process_names()
    try:
        return system_probe.PosixProcessProbe().get_running_process_names()
    except OSError:
        return set()


def matching_game_processes(meta: object, prof: GameProfile) -> list[object]:
    """psutil-процессы игры: эффективное имя или jar/dll из cmdline java/dotnet."""
    names = set(runtime_match_profile(meta, prof, fresh=True).all_process_names())
    return system_probe.PosixProcessProbe().iter_matching_processes(names)

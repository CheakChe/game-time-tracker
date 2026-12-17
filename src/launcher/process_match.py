"""Единый резолв запущенных процессов и эффективных имён игры.

Учёт запуска, живой статус и «Закрыть игру» смотрят сюда: на macOS профиль
с .exe, именем .app или лаунчером сопоставляется реальному процессу через
process_names. Канонический process_name не меняется — его пишет timeline.jsonl.
Список процессов на macOS и Linux включает .jar и .dll из командной строки.
Общий basename (`client.jar`) дополняется путём от папки установки, только в копии для матчинга.
Если хвост пути есть и у профиля, и у процесса, голое имя в сравнении не участвует.
Имя хоста java, javaw или dotnet само по себе совпадением не является.
"""

from __future__ import annotations

import copy
import time
from pathlib import Path

import tracker.system_probe as system_probe
from library.scanners.fs_probe import macos_launch_process_names
from library.scanners.macos_bundle import macos_comm_aliases, stored_name_needs_macos_resolve
from tracker.io_utils import BoundedStatCache, has_symlink_in_path
from tracker.models import GameProfile
from tracker.platform_gate import IS_MACOS, IS_WINDOWS, SUPPORTS_LIVE_TRACKING

__all__ = [
    "build_tracker_profile",
    "clear_resolve_cache",
    "matching_game_processes",
    "runtime_match_profile",
    "snapshot_running_process_names",
]

_RESOLVE_TTL_SEC = 10.0
_RESOLVE_CACHE_MAX = 256
# Сигнатура постоянная: ключ уже содержит пути и имена, свежесть — по TTL в значении.
_RESOLVE_SIG = None
_ResolveKey = tuple[str, str, str, tuple[str, ...]]
# process_names копии и флаг «не матчить канонический process_name».
_ResolveExtra = tuple[tuple[str, ...], bool]
_RESOLVE_CACHE: BoundedStatCache[_ResolveKey, tuple[float, _ResolveExtra | None]] = BoundedStatCache(
    maxsize=_RESOLVE_CACHE_MAX,
)


def _append_comm_aliases(extras: list[str], known: set[str], raw: str) -> None:
    """Дописывает усечённый comm. Полное имя уже в списке; исключения — в macos_comm_aliases."""
    for short in macos_comm_aliases(raw):
        low = short.lower()
        if low in known:
            continue
        extras.append(short)
        known.add(low)


def _apply_comm_aliases(prof: GameProfile) -> GameProfile:
    """Дописывает усечённый comm в process_names копии. Каноническое имя не меняется."""
    primary = str(prof.process_name or "").strip()
    omit = bool(getattr(prof, "_omit_primary_from_match", False))
    extras = list(prof.process_names or [])
    known = {str(item).strip().lower() for item in extras if str(item).strip()}
    sources: list[str] = []
    if not omit and primary:
        known.add(primary.lower())
        sources.append(primary)
    sources.extend(extras)
    before = list(extras)
    for item in sources:
        _append_comm_aliases(extras, known, item)
    if extras == before:
        return prof
    updated = copy.copy(prof)
    updated.process_names = extras
    if omit:
        updated._omit_primary_from_match = True
    return updated


def _is_real_file(path: Path) -> bool:
    try:
        return path.is_file() and not path.is_symlink()
    except OSError:
        return False


def _locate_runtime_file(root: Path, base: str) -> Path | None:
    """Файл jar/dll с этим именем в папке игры. Два кандидата — ни одного: путь был бы чужим."""
    direct = root / base
    if _is_real_file(direct):
        return direct
    found: list[Path] = []
    visits = 0
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack and len(found) < 2 and visits < 96:
        cur, depth = stack.pop()
        if depth >= 3:
            continue
        try:
            children = list(cur.iterdir())
        except OSError:
            continue
        for child in children:
            visits += 1
            if visits > 96:
                break
            try:
                if child.is_symlink():
                    continue
                if child.is_file() and child.name.lower() == base.lower():
                    found.append(child)
                    if len(found) > 1:
                        return None
                elif child.is_dir() and depth + 1 < 3:
                    stack.append((child, depth + 1))
            except OSError:
                continue
    if len(found) == 1:
        return found[0]
    return None


def _runtime_dir_markers(install_dir: str, names: list[str]) -> list[str]:
    """Путь jar/dll от имени папки установки: `1.20.1/client.jar`. В profile.json не пишется."""
    text = str(install_dir or "").strip()
    if not text:
        return []
    root = Path(text)
    try:
        if not root.is_dir() or root.is_symlink() or root.name in {".", ".."} or has_symlink_in_path(root):
            return []
    except OSError:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for name in names:
        base = Path(str(name)).name
        low = base.lower()
        if "/" in str(name) or not low.endswith(system_probe.HOST_RUNTIME_SUFFIXES) or low in seen:
            continue
        seen.add(low)
        located = _locate_runtime_file(root, base)
        if located is None:
            continue
        try:
            rel = located.relative_to(root).as_posix()
        except ValueError:
            continue
        marker = f"{root.name}/{rel}".lower()
        if marker in seen or "/" not in marker:
            continue
        seen.add(marker)
        found.append(marker)
    return found


def _with_runtime_dir_markers(meta: object, prof: GameProfile) -> GameProfile:
    """Дописывает путь jar/dll в копию для матчинга. Канонический process_name не меняется."""
    markers = _runtime_dir_markers(str(getattr(meta, "install_dir", "") or ""), prof.all_process_names())
    if not markers:
        return prof
    known = set(prof.all_process_names())
    extra = [item for item in markers if item not in known]
    if not extra:
        return prof
    updated = copy.copy(prof)
    updated.process_names = [*list(prof.process_names or []), *extra]
    if getattr(prof, "_omit_primary_from_match", False):
        updated._omit_primary_from_match = True
    return updated


def _profile_with_macos_names(meta: object, prof: GameProfile) -> GameProfile:
    """Дописывает имена процесса macOS в process_names. Канонический process_name не меняется.

    JsonlSessionLogger пишет process_name в timeline.jsonl. .exe, .app, лаунчер и хост
    java/javaw/dotnet остаются в профиле, но не участвуют в матчинге: иначе совпадёт чужой процесс.
    Уже резолвленное длинное имя Mach-O всё равно получает усечённый comm:
    сканер пишет полное имя, а psutil видит 15–16 символов.
    Файл профиля не меняется.
    """
    names = macos_launch_process_names(
        str(getattr(meta, "install_dir", "") or ""),
        str(getattr(meta, "executable_path", "") or ""),
        prof.process_name,
    )
    primary = str(prof.process_name or "").strip()
    omit_primary = bool(primary) and stored_name_needs_macos_resolve(primary)
    if not names:
        base = prof
        # Хост без найденной замены всё равно не матчится по голому имени.
        # .exe без резолва остаётся: это единственное имя, которое видит закрытие.
        if primary.lower() in system_probe.HOST_PROCESS_NAMES:
            base = copy.copy(prof)
            base._omit_primary_from_match = True
        return _with_runtime_dir_markers(meta, _apply_comm_aliases(base))
    extras = list(prof.process_names or [])
    known = {str(item).strip().lower() for item in extras if str(item).strip()}
    if not omit_primary and primary:
        known.add(primary.lower())
    for name in names:
        low = name.lower()
        if low in known:
            continue
        extras.append(name)
        known.add(low)
    if not omit_primary and extras == list(prof.process_names or []):
        return _with_runtime_dir_markers(meta, _apply_comm_aliases(prof))
    updated = copy.copy(prof)
    updated.process_names = extras
    if omit_primary:
        updated._omit_primary_from_match = True
    return _with_runtime_dir_markers(meta, _apply_comm_aliases(updated))


def _resolve_key(meta: object, prof: GameProfile) -> _ResolveKey:
    return (
        str(getattr(meta, "install_dir", "") or ""),
        str(getattr(meta, "executable_path", "") or ""),
        str(prof.process_name or ""),
        tuple(str(name) for name in (prof.process_names or [])),
    )


def _apply_resolved_names(prof: GameProfile, extra: _ResolveExtra) -> GameProfile:
    updated = copy.copy(prof)
    updated.process_names = list(extra[0])
    if extra[1]:
        updated._omit_primary_from_match = True
    return updated


def clear_resolve_cache() -> None:
    """Сбрасывает кэш резолва имён. Вызывается, когда библиотека игр изменилась."""
    _RESOLVE_CACHE.clear()


def _remember_resolved(key: _ResolveKey, extra: _ResolveExtra | None) -> None:
    _RESOLVE_CACHE.set(key, _RESOLVE_SIG, (time.monotonic(), extra), copy_result=False)


def runtime_match_profile(meta: object | None, prof: GameProfile, *, fresh: bool = False) -> GameProfile:
    """Профиль с именами процесса, по которым игра видна в списке процессов.

    Канонический process_name не меняется: его пишет JsonlSessionLogger.
    На macOS Mach-O, jar, dll и усечённый comm (15–16 символов) дописываются
    в process_names, в том числе если в профиле уже лежит полное имя бинарника.
    .exe, .app и имя лаунчера в матчинг не входят.
    Файл профиля не меняется. Повторный разбор папки лежит в BoundedStatCache 10 с;
    ``fresh=True`` читает диск сразу. Смена библиотеки сбрасывает кэш через
    ``clear_resolve_cache()``.
    """
    if not IS_MACOS or meta is None:
        return prof
    key = _resolve_key(meta, prof)
    if not fresh:
        now = time.monotonic()
        hit, cached = _RESOLVE_CACHE.get(key, _RESOLVE_SIG, copy_result=False)
        if hit and cached is not None and (now - cached[0]) < _RESOLVE_TTL_SEC:
            if cached[1] is None:
                return prof
            return _apply_resolved_names(prof, cached[1])
    resolved = _profile_with_macos_names(meta, prof)
    if resolved is prof:
        _remember_resolved(key, None)
        return prof
    _remember_resolved(
        key,
        (tuple(resolved.process_names or []), bool(getattr(resolved, "_omit_primary_from_match", False))),
    )
    return resolved


def build_tracker_profile(
    meta: object | None,
    prof: GameProfile,
    *,
    fresh: bool = False,
    live_tracking: bool | None = None,
) -> GameProfile:
    """Готовит независимую копию профиля для активного GameTimeTracker.

    На macOS добавляет runtime-алиасы процесса через ``runtime_match_profile()``,
    не меняя канонический ``process_name``. Без живого захвата (macOS/Linux)
    сбрасывает ``window_title_filter``, сохраняя ``checkpoint_interval_sec`` профиля —
    одинаково при создании трекера и при обновлении профиля на лету.
    """
    matched = runtime_match_profile(meta, prof, fresh=fresh)
    ready = copy.deepcopy(matched)
    use_live = SUPPORTS_LIVE_TRACKING if live_tracking is None else bool(live_tracking)
    if not use_live:
        ready.window_title_filter = ""
    return ready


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
    return system_probe.iter_matching_processes(names)

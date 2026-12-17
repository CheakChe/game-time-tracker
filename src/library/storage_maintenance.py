"""Диагностика и безопасное обслуживание хранилища библиотеки games/<slug>/ (слой library).

Позволяет:
- оценивать объём и находить очищаемые данные (`inspect_storage`);
- безопасно удалять осиротевшие иконки ачивок (`assets/achievements/*`),
  неиспользуемые файлы обложек (`assets/*`), устаревшие `.tmp`-файлы и битые кэши;
- опционально компактифицировать смежные одинаковые микро-интервалы в архивных
  сессиях `timeline.jsonl` с атомарной перезаписью и сбросом `timeline_cache.json`.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from tracker.io_utils import file_stat_sig, has_symlink_in_path, read_json_file_bounded
from tracker.timeline_cache import (
    TIMELINE_CACHE_FILENAME,
    TIMELINE_CACHE_VERSION,
    invalidate_timeline_cache,
)
from tracker.timeline_crud import compact_timeline_jsonl

from .backup import pending_games_rollback
from .models import validate_slug
from .network import INTEGRATION_HEALTH

__all__ = [
    "TEMP_FILE_MIN_AGE_SEC",
    "inspect_storage",
    "optimize_storage",
]

TEMP_FILE_MIN_AGE_SEC: float = 3600.0  # 1 час: не трогаем свежие .tmp-файлы активной атомарной записи


def _is_safe_regular_file(candidate: Path, allowed_parent: Path) -> bool:
    """Проверяет, что `candidate` — обычный файл (без симлинков в пути) строго внутри `allowed_parent`."""
    try:
        rel = candidate.relative_to(allowed_parent)
        if has_symlink_in_path(rel, stop_at=allowed_parent) or not candidate.is_file():
            return False
        candidate.resolve().relative_to(allowed_parent.resolve())
        return True
    except (OSError, ValueError):
        return False


def _file_size_safe(path: Path) -> int:
    try:
        return int(path.stat().st_size)
    except OSError:
        return 0


def _read_json_dict(path: Path) -> Optional[Dict[str, Any]]:
    if not path.is_file() or path.is_symlink():
        return None
    try:
        raw = read_json_file_bounded(path, max_bytes=16 * 1024 * 1024, max_depth=24)
        return raw if isinstance(raw, dict) else None
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def _referenced_cover_names(gdir: Path) -> Optional[Set[str]]:
    """Возвращает имена файлов в `assets/`, на которые ссылается `meta.json`, или `None`, если `meta.json` повреждён."""
    meta_path = gdir / "meta.json"
    if not meta_path.exists():
        return set()
    meta = _read_json_dict(meta_path)
    if meta is None:
        return None
    names: Set[str] = set()
    for field in ("hero_image", "icon_image"):
        rel = str(meta.get(field) or "").strip().replace("\\", "/")
        if not rel:
            continue
        parts = [p for p in rel.split("/") if p]
        if len(parts) == 2 and parts[0] == "assets" and parts[1] not in (".", ".."):
            names.add(parts[1])
    return names


def _referenced_ach_icon_names(gdir: Path) -> Optional[Set[str]]:
    """Возвращает имена файлов в `assets/achievements/`, на которые ссылается `achievements.json`, или `None` при битом JSON."""
    ach_path = gdir / "achievements.json"
    if not ach_path.exists():
        return set()
    doc = _read_json_dict(ach_path)
    if doc is None:
        return None
    items = doc.get("items")
    if not isinstance(items, list):
        return set()
    names: Set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        rel = str(item.get("icon_local") or "").strip().replace("\\", "/")
        if not rel:
            continue
        parts = [p for p in rel.split("/") if p]
        if len(parts) == 3 and parts[0] == "assets" and parts[1] == "achievements" and parts[2] not in (".", ".."):
            names.add(parts[2])
    return names


def _is_stale_timeline_cache(gdir: Path, cache_path: Path) -> bool:
    """Возвращает True, если `timeline_cache.json` повреждён или не соответствует текущему `timeline.jsonl`."""
    tpath = gdir / "timeline.jsonl"
    sig = list(file_stat_sig(tpath))
    if sig[0] < 0:
        return True
    doc = _read_json_dict(cache_path)
    if not doc:
        return True
    if doc.get("version") != TIMELINE_CACHE_VERSION:
        return True
    if doc.get("timeline_sig") != sig:
        return True
    return not isinstance(doc.get("sessions"), dict)


def _scan_game_dir(
    gdir: Path,
    *,
    now_ts: float,
    exclude_session_ids: Optional[set[str]] = None,
    scan_compaction: bool = True,
) -> Dict[str, Any]:
    """Собирает кандидаты на очистку и статистику для одного каталога игры."""
    total_bytes = 0
    orphaned_icons: List[Tuple[Path, int]] = []
    unused_covers: List[Tuple[Path, int]] = []
    stale_temp_files: List[Tuple[Path, int]] = []
    had_error = False

    try:
        for entry in gdir.rglob("*"):
            if entry.is_symlink() or not entry.is_file():
                continue
            sz = _file_size_safe(entry)
            total_bytes += sz
            if entry.name.startswith(".") and entry.name.endswith(".tmp"):
                try:
                    age = now_ts - float(entry.stat().st_mtime)
                except OSError:
                    age = 0.0
                if age >= TEMP_FILE_MIN_AGE_SEC and _is_safe_regular_file(entry, gdir):
                    stale_temp_files.append((entry, sz))
    except OSError as e:
        had_error = True
        INTEGRATION_HEALTH.record_error(
            "storage_maintenance",
            "io",
            f"Ошибка обхода каталога игры {gdir.name}: {e}",
            context=gdir.name,
        )

    cache_path = gdir / TIMELINE_CACHE_FILENAME
    if _is_safe_regular_file(cache_path, gdir) and _is_stale_timeline_cache(gdir, cache_path):
        stale_temp_files.append((cache_path, _file_size_safe(cache_path)))

    assets_dir = gdir / "assets"
    if assets_dir.is_dir() and not assets_dir.is_symlink():
        ref_covers = _referenced_cover_names(gdir)
        if ref_covers is None:
            had_error = True
            INTEGRATION_HEALTH.record_error(
                "storage_maintenance",
                "corrupt_json",
                f"Пропущена очистка обложек {gdir.name}: meta.json повреждён или не читается",
                context=gdir.name,
            )
        else:
            try:
                for item in assets_dir.iterdir():
                    if item.name == "achievements" or item.is_dir():
                        continue
                    if item.name.startswith(".") and item.name.endswith(".tmp"):
                        continue
                    if item.name not in ref_covers and _is_safe_regular_file(item, assets_dir):
                        unused_covers.append((item, _file_size_safe(item)))
            except OSError as e:
                had_error = True
                INTEGRATION_HEALTH.record_error(
                    "storage_maintenance",
                    "io",
                    f"Ошибка чтения каталога обложек {gdir.name}: {e}",
                    context=gdir.name,
                )

        ach_dir = assets_dir / "achievements"
        if ach_dir.is_dir() and not ach_dir.is_symlink():
            ref_icons = _referenced_ach_icon_names(gdir)
            if ref_icons is None:
                had_error = True
                INTEGRATION_HEALTH.record_error(
                    "storage_maintenance",
                    "corrupt_json",
                    f"Пропущена очистка иконок ачивок {gdir.name}: achievements.json повреждён или не читается",
                    context=gdir.name,
                )
            else:
                try:
                    for item in ach_dir.iterdir():
                        if item.is_dir():
                            continue
                        if item.name.startswith(".") and item.name.endswith(".tmp"):
                            continue
                        if item.name not in ref_icons and _is_safe_regular_file(item, ach_dir):
                            orphaned_icons.append((item, _file_size_safe(item)))
                except OSError as e:
                    had_error = True
                    INTEGRATION_HEALTH.record_error(
                        "storage_maintenance",
                        "io",
                        f"Ошибка чтения кэша иконок ачивок {gdir.name}: {e}",
                        context=gdir.name,
                    )

    tpath = gdir / "timeline.jsonl"
    compact_preview = (
        compact_timeline_jsonl(
            tpath,
            exclude_session_ids=exclude_session_ids,
            dry_run=True,
        )
        if scan_compaction
        else {"merged_intervals": 0, "saved_bytes": 0}
    )

    return {
        "total_bytes": total_bytes,
        "orphaned_icons": orphaned_icons,
        "unused_covers": unused_covers,
        "stale_temp_files": stale_temp_files,
        "timeline_path": tpath,
        "compact_preview": compact_preview,
        "had_error": had_error,
    }


def _iter_valid_game_dirs(games_dir: Path) -> List[Path]:
    root = Path(games_dir).resolve()
    if not root.is_dir():
        return []
    out: List[Path] = []
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return []
    for sub in entries:
        if sub.is_symlink() or not sub.is_dir():
            continue
        try:
            validate_slug(sub.name)
            sub.resolve().relative_to(root)
        except (ValueError, OSError):
            continue
        out.append(sub)
    return out



def _scan_root_extras(games_dir: Path, *, now_ts: float) -> Tuple[List[Tuple[Path, int]], int]:
    """Ищет устаревшие `backup_before_restore*.zip` рядом с `games/` и считает объём `logs/` (read-only)."""
    base_dir = Path(games_dir).resolve().parent
    stale_backups: List[Tuple[Path, int]] = []
    # Пока на диске лежит незавершённый откат `.games_rollback_*`, страховочные
    # архивы `backup_before_restore*.zip` трогать нельзя.
    if not pending_games_rollback(base_dir):
        try:
            for entry in base_dir.iterdir():
                if not entry.name.startswith("backup_before_restore") or not entry.name.endswith(".zip"):
                    continue
                if not _is_safe_regular_file(entry, base_dir):
                    continue
                try:
                    age = now_ts - float(entry.stat().st_mtime)
                except OSError:
                    age = 0.0
                if age >= TEMP_FILE_MIN_AGE_SEC:
                    stale_backups.append((entry, _file_size_safe(entry)))
        except OSError:
            pass

    logs_bytes = 0
    logs_dir = base_dir / "logs"
    if logs_dir.is_dir() and not logs_dir.is_symlink():
        try:
            for entry in logs_dir.iterdir():
                if _is_safe_regular_file(entry, logs_dir):
                    logs_bytes += _file_size_safe(entry)
        except OSError:
            pass
    return stale_backups, logs_bytes


def inspect_storage(
    games_dir: Path,
    *,
    exclude_session_ids: Optional[set[str]] = None,
) -> Dict[str, Any]:
    """Возвращает read-only статистику хранилища библиотеки и объём данных для оптимизации."""
    now_ts = time.time()
    game_dirs = _iter_valid_game_dirs(games_dir)

    total_bytes = 0
    orphaned_icons_count = 0
    orphaned_icons_bytes = 0
    unused_covers_count = 0
    unused_covers_bytes = 0
    stale_temp_count = 0
    stale_temp_bytes = 0
    compactable_games = 0
    compactable_intervals = 0
    compactable_bytes = 0

    had_any_error = False
    for gdir in game_dirs:
        scan = _scan_game_dir(gdir, now_ts=now_ts, exclude_session_ids=exclude_session_ids)
        if scan.get("had_error"):
            had_any_error = True
        total_bytes += scan["total_bytes"]
        orphaned_icons_count += len(scan["orphaned_icons"])
        orphaned_icons_bytes += sum(sz for _, sz in scan["orphaned_icons"])
        unused_covers_count += len(scan["unused_covers"])
        unused_covers_bytes += sum(sz for _, sz in scan["unused_covers"])
        stale_temp_count += len(scan["stale_temp_files"])
        stale_temp_bytes += sum(sz for _, sz in scan["stale_temp_files"])
        cp = scan["compact_preview"]
        if cp["merged_intervals"] > 0:
            compactable_games += 1
            compactable_intervals += cp["merged_intervals"]
            compactable_bytes += cp["saved_bytes"]

    stale_backups, logs_bytes = _scan_root_extras(games_dir, now_ts=now_ts)
    stale_temp_count += len(stale_backups)
    stale_temp_bytes += sum(sz for _, sz in stale_backups)

    reclaimable_bytes = orphaned_icons_bytes + unused_covers_bytes + stale_temp_bytes + compactable_bytes
    if not had_any_error:
        INTEGRATION_HEALTH.record_ok("storage_maintenance", f"inspect:{len(game_dirs)}")
    return {
        "games_count": len(game_dirs),
        "total_bytes": total_bytes,
        "logs_bytes": logs_bytes,
        "orphaned_icons_count": orphaned_icons_count,
        "orphaned_icons_bytes": orphaned_icons_bytes,
        "unused_covers_count": unused_covers_count,
        "unused_covers_bytes": unused_covers_bytes,
        "stale_temp_count": stale_temp_count,
        "stale_temp_bytes": stale_temp_bytes,
        "compactable_games": compactable_games,
        "compactable_intervals": compactable_intervals,
        "compactable_bytes": compactable_bytes,
        "reclaimable_bytes": reclaimable_bytes,
    }


def optimize_storage(
    games_dir: Path,
    *,
    clean_orphaned_icons: bool = True,
    clean_unused_covers: bool = True,
    clean_temp_files: bool = True,
    compact_timelines: bool = False,
    exclude_session_ids: Optional[set[str]] = None,
) -> Dict[str, Any]:
    """Безопасно очищает неиспользуемые ассеты/временные файлы и опционально сжимает `timeline.jsonl`."""
    now_ts = time.time()
    game_dirs = _iter_valid_game_dirs(games_dir)

    removed_icons = 0
    removed_covers = 0
    removed_temp_files = 0
    compacted_games = 0
    merged_intervals = 0
    freed_bytes = 0
    errors: List[str] = []

    def _safe_unlink(target: Path, allowed_parent: Path, size_hint: int) -> bool:
        nonlocal freed_bytes
        if not _is_safe_regular_file(target, allowed_parent):
            return False
        try:
            target.unlink()
            freed_bytes += size_hint
            return True
        except OSError as e:
            err_msg = f"{target.name}: {e}"
            errors.append(err_msg)
            INTEGRATION_HEALTH.record_error(
                "storage_maintenance",
                "io",
                f"Не удалось удалить файл при оптимизации хранилища: {err_msg}",
                context=str(target.parent.name),
            )
            return False

    had_scan_error = False
    for gdir in game_dirs:
        scan = _scan_game_dir(
            gdir,
            now_ts=now_ts,
            exclude_session_ids=exclude_session_ids,
            scan_compaction=False,
        )
        if scan.get("had_error"):
            had_scan_error = True

        if clean_orphaned_icons:
            ach_dir = gdir / "assets" / "achievements"
            for path, sz in scan["orphaned_icons"]:
                if _safe_unlink(path, ach_dir, sz):
                    removed_icons += 1

        if clean_unused_covers:
            assets_dir = gdir / "assets"
            for path, sz in scan["unused_covers"]:
                if _safe_unlink(path, assets_dir, sz):
                    removed_covers += 1

        if clean_temp_files:
            for path, sz in scan["stale_temp_files"]:
                if _safe_unlink(path, gdir, sz):
                    removed_temp_files += 1

        if compact_timelines:
            tpath = scan["timeline_path"]
            try:
                res = compact_timeline_jsonl(
                    tpath,
                    exclude_session_ids=exclude_session_ids,
                    dry_run=False,
                )
                if res["merged_intervals"] > 0:
                    compacted_games += 1
                    merged_intervals += res["merged_intervals"]
                    freed_bytes += res["saved_bytes"]
                    invalidate_timeline_cache(tpath)
            except OSError as e:
                err_msg = f"{gdir.name}/timeline.jsonl: {e}"
                errors.append(err_msg)
                INTEGRATION_HEALTH.record_error(
                    "storage_maintenance",
                    "io",
                    f"Ошибка компактификации timeline.jsonl: {err_msg}",
                    context=gdir.name,
                )

    if clean_temp_files:
        base_dir = Path(games_dir).resolve().parent
        stale_backups, _ = _scan_root_extras(games_dir, now_ts=now_ts)
        for path, sz in stale_backups:
            if _safe_unlink(path, base_dir, sz):
                removed_temp_files += 1

    if not errors and not had_scan_error:
        INTEGRATION_HEALTH.record_ok("storage_maintenance", f"optimize:{len(game_dirs)}")
    return {
        "ok": True,
        "removed_icons": removed_icons,
        "removed_covers": removed_covers,
        "removed_temp_files": removed_temp_files,
        "compacted_games": compacted_games,
        "merged_intervals": merged_intervals,
        "freed_bytes": freed_bytes,
        "errors": errors,
    }

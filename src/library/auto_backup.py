"""Автоматическое периодическое резервное копирование и ротация архивов (слой library)."""

from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from tracker.io_utils import has_symlink_in_path

from .models import is_safe_local_dir_path

__all__ = [
    "AUTO_BACKUP_PREFIX",
    "AUTO_BACKUP_MIN_INTERVAL_HOURS",
    "AUTO_BACKUP_MAX_INTERVAL_HOURS",
    "AUTO_BACKUP_MIN_KEEP",
    "AUTO_BACKUP_MAX_KEEP",
    "default_auto_backup_config",
    "normalize_auto_backup_config",
    "should_run_auto_backup",
    "rotate_auto_backups",
    "run_auto_backup",
]

AUTO_BACKUP_PREFIX = "gtt_auto_backup_"
AUTO_BACKUP_MIN_INTERVAL_HOURS = 1
AUTO_BACKUP_MAX_INTERVAL_HOURS = 720
AUTO_BACKUP_MIN_KEEP = 1
AUTO_BACKUP_MAX_KEEP = 50


def default_auto_backup_config() -> Dict[str, object]:
    return {
        "enabled": False,
        "target_dir": "",
        "interval_hours": 24,
        "keep_count": 5,
        "include_all_covers": False,
        "last_run_ts": 0.0,
        "last_run_at": "",
        "last_archive_path": "",
    }


def normalize_auto_backup_config(raw: Optional[Dict]) -> Dict[str, object]:
    """Нормализует и ограничивает параметры авто-бэкапа."""
    base = default_auto_backup_config()
    if not isinstance(raw, dict):
        return base
    base["enabled"] = bool(raw.get("enabled", False))
    tdir = str(raw.get("target_dir") or "").strip()
    base["target_dir"] = tdir if (tdir and is_safe_local_dir_path(tdir)) else ""
    try:
        ih = int(raw.get("interval_hours", 24))
    except (TypeError, ValueError):
        ih = 24
    base["interval_hours"] = max(AUTO_BACKUP_MIN_INTERVAL_HOURS, min(AUTO_BACKUP_MAX_INTERVAL_HOURS, ih))
    try:
        kc = int(raw.get("keep_count", 5))
    except (TypeError, ValueError):
        kc = 5
    base["keep_count"] = max(AUTO_BACKUP_MIN_KEEP, min(AUTO_BACKUP_MAX_KEEP, kc))
    base["include_all_covers"] = bool(raw.get("include_all_covers", False))
    try:
        base["last_run_ts"] = max(0.0, float(raw.get("last_run_ts") or 0.0))
    except (TypeError, ValueError):
        base["last_run_ts"] = 0.0
    base["last_run_at"] = str(raw.get("last_run_at") or "").strip()[:32]
    base["last_archive_path"] = str(raw.get("last_archive_path") or "").strip()[:512]
    return base


def should_run_auto_backup(cfg: Dict[str, object], *, now_ts: Optional[float] = None) -> bool:
    """Возвращает True, если включён авто-бэкап, задана папка и истёк интервал."""
    norm = normalize_auto_backup_config(cfg)
    if not norm["enabled"] or not norm["target_dir"]:
        return False
    now = time.time() if now_ts is None else float(now_ts)
    interval_sec = int(norm["interval_hours"]) * 3600
    last_ts = float(norm["last_run_ts"] or 0.0)
    return (now - last_ts) >= interval_sec


def rotate_auto_backups(target_dir: Path, keep_count: int) -> List[str]:
    """Удаляет самые старые архивы gtt_auto_backup_*.zip, оставляя keep_count последних."""
    keep = max(AUTO_BACKUP_MIN_KEEP, min(AUTO_BACKUP_MAX_KEEP, int(keep_count)))
    if not target_dir.is_dir():
        return []
    archives: List[Path] = []
    try:
        for entry in target_dir.iterdir():
            if entry.is_symlink() or not entry.is_file():
                continue
            if entry.name.startswith(AUTO_BACKUP_PREFIX) and entry.suffix.lower() == ".zip":
                archives.append(entry)
    except OSError:
        return []
    def _arc_sort_key(p: Path):
        try:
            mtime = p.stat().st_mtime
        except OSError:
            mtime = 0.0
        return (p.name, mtime)

    archives.sort(key=_arc_sort_key, reverse=True)
    removed: List[str] = []
    for old_arc in archives[keep:]:
        try:
            old_arc.unlink()
            removed.append(old_arc.name)
        except OSError:
            continue
    return removed


def run_auto_backup(
    manager,
    cfg: Dict[str, object],
    *,
    now_dt: Optional[datetime] = None,
) -> Dict[str, object]:
    """Создаёт очередной .zip бэкап в target_dir и выполняет ротацию старых архивов."""
    norm = normalize_auto_backup_config(cfg)
    target_str = str(norm["target_dir"] or "").strip()
    if not target_str or not is_safe_local_dir_path(target_str):
        return {"ok": False, "error": "Не указана или небезопасна папка назначения для авто-бэкапов."}
    target_dir = Path(target_str)
    if has_symlink_in_path(target_dir):
        return {"ok": False, "error": "Папка назначения авто-бэкапа не должна содержать символические ссылки."}
    try:
        target_resolved = target_dir.resolve()
        for forbidden_attr in ("games_dir", "base_dir"):
            root = getattr(manager, forbidden_attr, None)
            if root is not None:
                root_resolved = Path(root).resolve()
                if target_resolved == root_resolved or target_resolved.is_relative_to(root_resolved):
                    return {
                        "ok": False,
                        "error": "Папка авто-бэкапа не должна находиться внутри каталога приложения или библиотеки games/.",
                    }
    except OSError as exc:
        return {"ok": False, "error": f"Не удалось проверить папку авто-бэкапов: {exc}"}
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {"ok": False, "error": f"Не удалось создать папку авто-бэкапов: {exc}"}

    dt = now_dt or datetime.now()
    fname = f"{AUTO_BACKUP_PREFIX}{dt.strftime('%Y%m%d_%H%M%S')}.zip"
    dest = target_dir / fname
    counter = 1
    while dest.exists() and counter < 100:
        dest = target_dir / f"{AUTO_BACKUP_PREFIX}{dt.strftime('%Y%m%d_%H%M%S')}_{counter}.zip"
        counter += 1

    export_res = manager.export_backup_zip(dest, include_all_covers=bool(norm["include_all_covers"]))
    if not export_res.get("ok"):
        return {"ok": False, "error": str(export_res.get("error") or export_res.get("message") or "Ошибка создания авто-бэкапа.")}

    rotated = rotate_auto_backups(target_dir, int(norm["keep_count"]))
    return {
        "ok": True,
        "path": str(dest),
        "filename": dest.name,
        "size_bytes": int(export_res.get("archive_bytes") or export_res.get("size_bytes") or (dest.stat().st_size if dest.is_file() else 0)),
        "games_count": int(export_res.get("games_count") or 0),
        "rotated_count": len(rotated),
        "rotated_files": rotated,
        "created_at": dt.isoformat(timespec="seconds"),
        "created_ts": dt.timestamp(),
    }

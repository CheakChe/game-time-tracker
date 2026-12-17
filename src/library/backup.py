"""Ручное резервное копирование и восстановление библиотеки в формате .zip (слой library)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional, Tuple

from tracker.io_utils import (
    atomic_write_bytes,
    has_symlink_in_path,
    is_unc_or_control_path,
    loads_json_bounded,
    read_bytes_bounded,
    read_json_file_bounded,
)

from .backup_merge import (
    BACKUP_MAX_ENTRY_BYTES,
    _sanitize_imported_game_file_bytes,
    merge_achievements_bytes,
    merge_annotations_bytes,
    merge_portable_app_config_bytes,
    merge_preserved_secrets_into_config_bytes,
    merge_timeline_bytes,
    sanitize_app_config_bytes_for_backup,
)
from .models import validate_slug

__all__ = [
    "BACKUP_FORMAT",
    "BACKUP_VERSION",
    "BACKUP_GAME_FILES",
    "STORE_ONLY_EXTS",
    "BACKUP_MAX_ARCHIVE_BYTES",
    "BACKUP_MAX_ENTRY_BYTES",
    "BACKUP_MAX_TOTAL_UNCOMPRESSED_BYTES",
    "BACKUP_MAX_ENTRIES",
    "sha256_bytes",
    "sanitize_app_config_bytes_for_backup",
    "merge_preserved_secrets_into_config_bytes",
    "merge_portable_app_config_bytes",
    "validate_backup_arcname",
    "collect_backup_files",
    "get_backup_stats",
    "export_backup_zip",
    "read_zip_member_bounded",
    "inspect_backup_zip",
    "merge_timeline_bytes",
    "merge_annotations_bytes",
    "merge_achievements_bytes",
    "pending_games_rollback",
    "import_backup_zip",
]

BACKUP_FORMAT = "gtt-backup"
BACKUP_VERSION = 1
BACKUP_GAME_FILES = ("meta.json", "profile.json", "annotations.json", "achievements.json", "timeline.jsonl")
STORE_ONLY_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif"})

BACKUP_MAX_ARCHIVE_BYTES = 512 * 1024 * 1024              # 512 МиБ
BACKUP_MAX_TOTAL_UNCOMPRESSED_BYTES = 1024 * 1024 * 1024  # 1 ГиБ суммарно
BACKUP_MAX_ENTRIES = 10000

_ASSET_NAME_RE = re.compile(r"[A-Za-z0-9._-]{1,120}")
_BACKUP_ALLOWED_ASSET_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".ico"})


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _ensure_within_root(target: Path, root: Path) -> Path:
    resolved_root = root.resolve()
    resolved_target = target.resolve()
    resolved_target.relative_to(resolved_root)
    return target


def validate_backup_arcname(arcname: str) -> Optional[Tuple[str, Optional[str], str]]:
    """Проверяет путь внутри zip-архива (защита от Zip-Slip и посторонних файлов)."""
    if not isinstance(arcname, str) or not arcname or "\\" in arcname or arcname.startswith("/"):
        return None
    parts = arcname.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    if parts == ["app_config.json"]:
        return ("config", None, "app_config.json")
    if len(parts) == 3 and parts[0] == "games" and parts[2] in BACKUP_GAME_FILES:
        try:
            slug = validate_slug(parts[1])
        except ValueError:
            return None
        return ("game_file", slug, parts[2])
    if len(parts) == 4 and parts[0] == "games" and parts[2] == "assets":
        try:
            slug = validate_slug(parts[1])
        except ValueError:
            return None
        fname = parts[3]
        if not _ASSET_NAME_RE.fullmatch(fname):
            return None
        if Path(fname).suffix.lower() not in _BACKUP_ALLOWED_ASSET_EXTS:
            return None
        return ("asset", slug, fname)
    return None


def collect_backup_files(
    games_dir: Path,
    app_config_path: Path,
    include_all_covers: bool = False,
) -> Tuple[List[Tuple[str, Path]], List[Dict]]:
    """Собирает список (arcname, abs_path) и метаданные игр для упаковки в .zip."""
    entries: List[Tuple[str, Path]] = []
    games_summary: List[Dict] = []

    if app_config_path.is_file() and not app_config_path.is_symlink():
        entries.append(("app_config.json", app_config_path))

    if games_dir.is_dir() and not games_dir.is_symlink():
        for child in sorted(games_dir.iterdir(), key=lambda x: x.name.lower()):
            if child.is_symlink() or not child.is_dir():
                continue
            try:
                slug = validate_slug(child.name)
            except ValueError:
                continue

            meta_path = child / "meta.json"
            title = slug
            custom_cover = False
            custom_icon = False
            hero_rel = ""
            icon_rel = ""
            if meta_path.is_file():
                try:
                    mdata = read_json_file_bounded(meta_path, max_bytes=2 * 1024 * 1024)
                    if isinstance(mdata, dict):
                        title = str(mdata.get("title") or slug)
                        custom_cover = bool(mdata.get("custom_cover", False))
                        custom_icon = bool(mdata.get("custom_icon", False))
                        hero_rel = str(mdata.get("hero_image") or "").strip().replace("\\", "/")
                        icon_rel = str(mdata.get("icon_image") or "").strip().replace("\\", "/")
                except (OSError, json.JSONDecodeError, UnicodeDecodeError, ValueError):
                    pass

            game_added = False
            for fname in BACKUP_GAME_FILES:
                fpath = child / fname
                if fpath.is_file() and not fpath.is_symlink():
                    entries.append((f"games/{slug}/{fname}", fpath))
                    game_added = True

            assets_dir = child / "assets"
            if (include_all_covers or custom_cover or custom_icon) and assets_dir.is_dir() and not assets_dir.is_symlink():
                allowed_custom_names: Optional[set[str]] = None
                if not include_all_covers:
                    allowed_custom_names = set()
                    if custom_cover and hero_rel.startswith("assets/"):
                        allowed_custom_names.add(hero_rel.split("/", 1)[1])
                    if custom_icon and icon_rel.startswith("assets/"):
                        allowed_custom_names.add(icon_rel.split("/", 1)[1])
                for af in sorted(assets_dir.iterdir(), key=lambda x: x.name.lower()):
                    if (
                        af.is_file()
                        and not af.is_symlink()
                        and _ASSET_NAME_RE.fullmatch(af.name)
                        and af.suffix.lower() in _BACKUP_ALLOWED_ASSET_EXTS
                    ):
                        if allowed_custom_names is not None and allowed_custom_names and af.name not in allowed_custom_names:
                            continue
                        entries.append((f"games/{slug}/assets/{af.name}", af))
                        game_added = True

            if game_added:
                games_summary.append({"slug": slug, "title": title})

    return entries, games_summary


def get_backup_stats(
    games_dir: Path,
    app_config_path: Path,
    include_all_covers: bool = False,
) -> Dict:
    """Возвращает оценку объёма и количества файлов для бэкапа."""
    entries, games_summary = collect_backup_files(
        games_dir,
        app_config_path,
        include_all_covers=include_all_covers,
    )
    raw_bytes = 0
    for _, fpath in entries:
        try:
            raw_bytes += fpath.stat().st_size
        except OSError:
            pass
    return {
        "games_count": len(games_summary),
        "files_count": len(entries),
        "raw_bytes": raw_bytes,
        "include_all_covers": bool(include_all_covers),
    }


def export_backup_zip(
    games_dir: Path,
    app_config_path: Path,
    dest_path: Path,
    include_all_covers: bool = False,
) -> Dict:
    """Создаёт атомарный .zip-бэкап библиотеки и настроек с manifest.json, SHA-256 и fsync()."""
    if is_unc_or_control_path(str(dest_path or "")):
        return {"ok": False, "message": "Недопустимый путь для сохранения бэкапа (сетевые UNC-пути запрещены)."}
    dest = Path(dest_path)
    if has_symlink_in_path(dest):
        return {"ok": False, "message": "Символические ссылки не поддерживаются в пути сохранения бэкапа."}
    dest.parent.mkdir(parents=True, exist_ok=True)
    entries, games_summary = collect_backup_files(
        games_dir,
        app_config_path,
        include_all_covers=include_all_covers,
    )

    checksums: Dict[str, str] = {}
    raw_bytes = 0
    tmp_path = dest.with_name(f".{dest.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with tmp_path.open("wb") as raw_fh:
            with zipfile.ZipFile(raw_fh, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
                for arcname, fpath in entries:
                    data = read_bytes_bounded(fpath, max_bytes=BACKUP_MAX_ENTRY_BYTES)
                    if arcname == "app_config.json":
                        data = sanitize_app_config_bytes_for_backup(data)
                    raw_bytes += len(data)
                    checksums[arcname] = sha256_bytes(data)
                    comp = zipfile.ZIP_STORED if fpath.suffix.lower() in STORE_ONLY_EXTS else zipfile.ZIP_DEFLATED
                    zi = zipfile.ZipInfo(arcname)
                    try:
                        st = fpath.stat()
                        tm = time.localtime(st.st_mtime)[:6]
                        zi.date_time = tm if tm[0] >= 1980 else (1980, 1, 1, 0, 0, 0)
                    except (OSError, ValueError):
                        pass
                    zi.compress_type = comp
                    zf.writestr(zi, data)

                manifest = {
                    "format": BACKUP_FORMAT,
                    "version": BACKUP_VERSION,
                    "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                    "include_all_covers": bool(include_all_covers),
                    "games_count": len(games_summary),
                    "files_count": len(entries),
                    "games": games_summary,
                    "checksums": checksums,
                }
                zf.writestr(
                    "manifest.json",
                    json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"),
                    compress_type=zipfile.ZIP_DEFLATED,
                )
            raw_fh.flush()
            os.fsync(raw_fh.fileno())
        os.replace(tmp_path, dest)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise

    archive_bytes = dest.stat().st_size if dest.exists() else 0
    return {
        "ok": True,
        "path": str(dest),
        "filename": dest.name,
        "games_count": len(games_summary),
        "files_count": len(entries),
        "raw_bytes": raw_bytes,
        "archive_bytes": archive_bytes,
        "include_all_covers": bool(include_all_covers),
    }


def read_zip_member_bounded(zf: zipfile.ZipFile, arcname: str, max_bytes: int) -> bytes:
    """Безопасно читает файл из ZIP с жёстким лимитом байт (защита от zip-бомб)."""
    info = zf.getinfo(arcname)
    if info.file_size > max_bytes:
        raise ValueError(f"Файл {arcname} превышает допустимый размер ({info.file_size} > {max_bytes} байт).")
    chunks: List[bytes] = []
    total = 0
    with zf.open(info, "r") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f"Распакованный файл {arcname} превышает допустимый размер ({max_bytes} байт).")
            chunks.append(chunk)
    return b"".join(chunks)


def inspect_backup_zip(
    src_path: Path,
    *,
    max_archive_bytes: int = BACKUP_MAX_ARCHIVE_BYTES,
    max_entry_bytes: int = BACKUP_MAX_ENTRY_BYTES,
    max_total_uncompressed_bytes: int = BACKUP_MAX_TOTAL_UNCOMPRESSED_BYTES,
    max_entries: int = BACKUP_MAX_ENTRIES,
) -> Dict:
    """Проверяет целостность .zip-бэкапа, размеры, отсутствие дубликатов, manifest.json, пути и SHA-256."""
    raw_src = str(src_path or "").strip()
    if is_unc_or_control_path(raw_src):
        return {"ok": False, "message": "Недопустимый путь к файлу бэкапа (сетевые UNC-пути запрещены)."}
    src = Path(raw_src)
    if has_symlink_in_path(src):
        return {"ok": False, "message": "Символические ссылки не поддерживаются для файла бэкапа."}
    if not src.is_file():
        return {"ok": False, "message": "Файл бэкапа не найден."}
    archive_size = src.stat().st_size
    if archive_size > max_archive_bytes:
        return {
            "ok": False,
            "message": f"Архив превышает максимальный допустимый размер ({max_archive_bytes // (1024 * 1024)} МБ).",
        }
    try:
        with zipfile.ZipFile(src, mode="r") as zf:
            infos = zf.infolist()
            if len(infos) > max_entries:
                return {"ok": False, "message": f"Слишком много файлов в архиве (максимум {max_entries})."}
            declared_total = 0
            for zi in infos:
                if zi.file_size > max_entry_bytes:
                    return {
                        "ok": False,
                        "message": f"Файл {zi.filename} превышает допустимый размер ({max_entry_bytes // (1024 * 1024)} МБ).",
                    }
                declared_total += max(0, int(zi.file_size))
                if declared_total > max_total_uncompressed_bytes:
                    return {
                        "ok": False,
                        "message": f"Суммарный распакованный размер архива превышает лимит ({max_total_uncompressed_bytes // (1024 * 1024)} МБ).",
                    }

            names = [zi.filename for zi in infos]
            if len(names) != len(set(names)):
                return {"ok": False, "message": "Архив содержит дублирующиеся пути файлов и отклонён из соображений безопасности."}
            if "manifest.json" not in names:
                return {"ok": False, "message": "В архиве отсутствует manifest.json — это не бэкап Game Time Tracker."}
            try:
                manifest_raw = read_zip_member_bounded(zf, "manifest.json", min(max_entry_bytes, 16 * 1024 * 1024))
                manifest = loads_json_bounded(manifest_raw.decode("utf-8"), max_bytes=16 * 1024 * 1024, max_depth=16)
            except ValueError as ve:
                return {"ok": False, "message": str(ve)}
            except (UnicodeDecodeError, json.JSONDecodeError):
                return {"ok": False, "message": "Не удалось прочитать manifest.json."}
            if not isinstance(manifest, dict) or manifest.get("format") != BACKUP_FORMAT:
                return {"ok": False, "message": "Неподдерживаемый формат архива."}
            ver = int(manifest.get("version") or 0)
            if ver != BACKUP_VERSION:
                return {"ok": False, "message": f"Неподдерживаемая версия бэкапа: {ver}."}

            checksums = manifest.get("checksums")
            if not isinstance(checksums, dict):
                return {"ok": False, "message": "В manifest.json отсутствуют контрольные суммы."}

            data_names = [n for n in names if n != "manifest.json"]
            actual_total = len(manifest_raw)
            for arcname in data_names:
                if validate_backup_arcname(arcname) is None:
                    return {"ok": False, "message": f"Небезопасный или неизвестный путь в архиве: {arcname}"}
                expected = checksums.get(arcname)
                if not isinstance(expected, str):
                    return {"ok": False, "message": f"Файл {arcname} отсутствует в списке контрольных сумм."}
                remaining = max_total_uncompressed_bytes - actual_total
                if remaining < 0:
                    return {"ok": False, "message": "Суммарный распакованный размер архива превышает допустимый лимит."}
                raw = read_zip_member_bounded(zf, arcname, min(max_entry_bytes, remaining))
                actual_total += len(raw)
                actual = sha256_bytes(raw)
                if actual != expected:
                    return {"ok": False, "message": f"Нарушена контрольная сумма SHA-256 для {arcname}."}

            for arcname in checksums:
                if arcname not in data_names:
                    return {"ok": False, "message": f"В архиве не хватает файла из манифеста: {arcname}."}

            games = manifest.get("games") if isinstance(manifest.get("games"), list) else []
            return {
                "ok": True,
                "path": str(src),
                "filename": src.name,
                "created_at": str(manifest.get("created_at") or ""),
                "include_all_covers": bool(manifest.get("include_all_covers", False)),
                "games_count": int(manifest.get("games_count") or len(games)),
                "files_count": len(data_names),
                "archive_bytes": archive_size,
                "uncompressed_bytes": actual_total,
                "checksums_ok": True,
                "has_app_config": "app_config.json" in data_names,
                "games": games,
            }
    except zipfile.BadZipFile:
        return {"ok": False, "message": "Выбранный файл не является корректным ZIP-архивом."}
    except ValueError as ve:
        return {"ok": False, "message": str(ve)}
    except Exception as e:
        return {"ok": False, "message": f"Ошибка чтения бэкапа: {e}"}


def _iter_validated_backup_members(
    zf: zipfile.ZipFile,
    *,
    max_entry_bytes: int,
    max_total_uncompressed_bytes: int,
) -> Iterator[Tuple[str, Optional[str], str, bytes]]:
    """Последовательно читает и валидирует файлы данных из открытого ZIP с учётом общего лимита."""
    data_names = [n for n in zf.namelist() if n != "manifest.json"]
    total_read = 0
    for arcname in data_names:
        parsed = validate_backup_arcname(arcname)
        if not parsed:
            continue
        kind, slug, fname = parsed
        rem = max_total_uncompressed_bytes - total_read
        raw = read_zip_member_bounded(zf, arcname, min(max_entry_bytes, max(0, rem)))
        total_read += len(raw)
        yield kind, slug, fname, raw


def _config_bytes_for_import(app_config_path: Path, config_bytes: bytes, *, portable: bool) -> bytes:
    """Готовит app_config.json к записи. Неразобранный документ сюда не проходит."""
    if portable:
        return merge_portable_app_config_bytes(app_config_path, config_bytes)
    safe_cfg = sanitize_app_config_bytes_for_backup(config_bytes)
    if app_config_path.is_file():
        return merge_preserved_secrets_into_config_bytes(app_config_path, safe_cfg)
    return safe_cfg


def pending_games_rollback(base_dir: Path) -> str:
    """Имя каталога `.games_rollback_*`, если прошлый откат замены не завершился."""
    try:
        entries = list(base_dir.iterdir())
    except OSError:
        return ""
    for entry in entries:
        if entry.name.startswith(".games_rollback_") and not entry.is_symlink() and entry.is_dir():
            return entry.name
    return ""


_pending_games_rollback = pending_games_rollback


def _safety_backup_path(base_dir: Path) -> Path:
    """Куда писать страховочную копию перед заменой.

    Пока на диске лежит незавершённый откат, уже существующий
    `backup_before_restore.zip` не перезаписывается: в нём прежняя библиотека.
    """
    canonical = base_dir / "backup_before_restore.zip"
    if not pending_games_rollback(base_dir):
        return canonical
    try:
        if canonical.is_file() and canonical.stat().st_size > 0:
            return base_dir / f"backup_before_restore_{uuid.uuid4().hex[:8]}.zip"
    except OSError:
        return canonical
    return canonical


class _GamesReplaceRollbackError(OSError):
    """Прежний каталог games/ не удалось вернуть после сбоя записи."""

    def __init__(self, cause: BaseException, rollback_name: str) -> None:
        self.rollback_name = rollback_name
        super().__init__(str(cause))


def _restore_previous_games_dir(games_dir: Path, rollback_dir: Path) -> None:
    """Кладёт прежний games/ на место и убирает уже подложенный каталог из архива."""
    if not rollback_dir.is_dir():
        raise OSError(f"нет каталога {rollback_dir.name}")
    discarded = games_dir.parent / f".games_discard_{uuid.uuid4().hex[:8]}"
    moved_new = False
    try:
        if games_dir.exists():
            os.replace(games_dir, discarded)
            moved_new = True
        os.replace(rollback_dir, games_dir)
    except OSError:
        if moved_new and discarded.exists() and not games_dir.exists():
            try:
                os.replace(discarded, games_dir)
            except OSError:
                pass
        raise
    finally:
        if discarded.exists() and games_dir.is_dir():
            shutil.rmtree(discarded, ignore_errors=True)


def _rollback_games_swap(
    games_dir: Path,
    rollback_dir: Path,
    *,
    moved_old: bool,
    swapped: bool,
) -> None:
    """Возвращает библиотеку, если подмена или запись конфига не завершились."""
    if swapped and moved_old:
        try:
            _restore_previous_games_dir(games_dir, rollback_dir)
        except OSError as exc:
            raise _GamesReplaceRollbackError(exc, rollback_dir.name) from exc
        return
    if swapped and not moved_old:
        if games_dir.exists():
            shutil.rmtree(games_dir, ignore_errors=True)
        if games_dir.exists():
            raise _GamesReplaceRollbackError(OSError(games_dir.name), "")
        return
    if moved_old and rollback_dir.exists() and not games_dir.exists():
        try:
            os.replace(rollback_dir, games_dir)
        except OSError as exc:
            raise _GamesReplaceRollbackError(exc, rollback_dir.name) from exc


def _commit_replaced_games(
    games_dir: Path,
    stage_dir: Path,
    rollback_dir: Path,
    app_config_path: Path,
    merged_cfg: Optional[bytes],
) -> bool:
    """Подменяет games/ и пишет конфиг. Прежний каталог удаляется только после записи.

    Сбой записи возвращает прежний games/. `_GamesReplaceRollbackError` значит,
    что на диске уже каталог из архива, а прежний вернуть не удалось.
    """
    moved_old = False
    swapped = False
    try:
        if games_dir.exists():
            os.replace(games_dir, rollback_dir)
            moved_old = True
        os.replace(stage_dir, games_dir)
        swapped = True
        if merged_cfg is None:
            wrote = False
        else:
            atomic_write_bytes(app_config_path, merged_cfg)
            wrote = True
    except Exception:
        _rollback_games_swap(games_dir, rollback_dir, moved_old=moved_old, swapped=swapped)
        raise
    if moved_old and rollback_dir.exists():
        shutil.rmtree(rollback_dir, ignore_errors=True)
    return wrote


def _preflight_merge_game_json(
    games_dir: Path,
    by_slug: Dict[str, List[Tuple[str, str, bytes]]],
    *,
    max_entry_bytes: int,
) -> None:
    """Разбирает JSON, который merge запишет целиком, до любой записи на диск.

    Уже лежащий файл уходит в слияние и здесь не читается: битый журнал или
    каталог ачивок слияние пропускает и локальную копию не затирает. Новая игра
    и отсутствующий файл проходят тот же санитайзер, что и последующая запись.
    """
    for slug, items in by_slug.items():
        safe_slug = validate_slug(slug)
        gdir = _ensure_within_root(games_dir / safe_slug, games_dir)
        existed = gdir.is_dir() and any(gdir.iterdir())
        for kind, fname, raw in items:
            if kind != "game_file":
                continue
            if existed and (gdir / fname).is_file():
                continue
            _sanitize_imported_game_file_bytes(fname, raw, max_entry_bytes=max_entry_bytes)


def import_backup_zip(
    base_dir: Path,
    games_dir: Path,
    app_config_path: Path,
    src_path: Path,
    mode: str = "merge",
    *,
    apply_app_config: bool = False,
    export_fn: Optional[Callable[..., Dict]] = None,
    max_archive_bytes: int = BACKUP_MAX_ARCHIVE_BYTES,
    max_entry_bytes: int = BACKUP_MAX_ENTRY_BYTES,
    max_total_uncompressed_bytes: int = BACKUP_MAX_TOTAL_UNCOMPRESSED_BYTES,
    max_entries: int = BACKUP_MAX_ENTRIES,
) -> Dict:
    """Восстанавливает библиотеку из .zip-бэкапа в режиме 'merge' или 'replace'."""
    if mode not in ("merge", "replace"):
        return {"ok": False, "message": f"Неизвестный режим восстановления: {mode}"}

    info = inspect_backup_zip(
        src_path,
        max_archive_bytes=max_archive_bytes,
        max_entry_bytes=max_entry_bytes,
        max_total_uncompressed_bytes=max_total_uncompressed_bytes,
        max_entries=max_entries,
    )
    if not info.get("ok"):
        return info

    safety_backup = ""
    if mode == "replace":
        stats = get_backup_stats(games_dir, app_config_path, include_all_covers=False)
        if stats["files_count"] > 0:
            safety_path = _safety_backup_path(base_dir)
            try:
                if export_fn is not None:
                    safety_res = export_fn(safety_path, include_all_covers=False)
                else:
                    safety_res = export_backup_zip(games_dir, app_config_path, safety_path, include_all_covers=False)
                if isinstance(safety_res, dict) and not safety_res.get("ok"):
                    reason = str(safety_res.get("message") or safety_res.get("error") or "ошибка экспорта")
                    return {
                        "ok": False,
                        "message": f"Не удалось создать страховочную копию перед заменой ({reason}). Текущие данные не изменены.",
                    }
                if not safety_path.is_file() or safety_path.stat().st_size == 0:
                    return {
                        "ok": False,
                        "message": "Не удалось создать страховочную копию перед заменой (пустой файл). Текущие данные не изменены.",
                    }
                safety_backup = safety_path.name
            except Exception as e:
                return {
                    "ok": False,
                    "message": f"Не удалось создать страховочную копию перед заменой: {e}. Текущие данные не изменены.",
                }

    games_added = 0
    games_merged = 0
    games_replaced = 0
    timeline_lines_added = 0
    annotations_added = 0
    achievements_added = 0
    config_restored = False



    with zipfile.ZipFile(Path(src_path), mode="r") as zf:
        members = _iter_validated_backup_members(
            zf,
            max_entry_bytes=max_entry_bytes,
            max_total_uncompressed_bytes=max_total_uncompressed_bytes,
        )

        if mode == "replace":
            stage_dir = base_dir / f".games_restore_{uuid.uuid4().hex[:8]}"
            rollback_dir = base_dir / f".games_rollback_{uuid.uuid4().hex[:8]}"
            config_bytes: Optional[bytes] = None
            seen_slugs = set()
            try:
                stage_dir.mkdir(parents=True, exist_ok=True)
                for kind, slug, fname, raw in members:
                    if kind == "config":
                        config_bytes = raw
                    elif kind == "game_file" and slug:
                        target = _ensure_within_root(stage_dir / slug / fname, stage_dir)
                        payload = _sanitize_imported_game_file_bytes(fname, raw, max_entry_bytes=max_entry_bytes)
                        atomic_write_bytes(target, payload)
                        seen_slugs.add(slug)
                    elif kind == "asset" and slug:
                        target = _ensure_within_root(stage_dir / slug / "assets" / fname, stage_dir)
                        atomic_write_bytes(target, raw)
                        seen_slugs.add(slug)

                # Разбор до подмены games/: неразобранный документ не пишется.
                # Прежний каталог удаляется только после успешной записи конфига.
                merged_cfg: Optional[bytes] = None
                if config_bytes is not None:
                    merged_cfg = _config_bytes_for_import(app_config_path, config_bytes, portable=False)

                config_restored = _commit_replaced_games(
                    games_dir,
                    stage_dir,
                    rollback_dir,
                    app_config_path,
                    merged_cfg,
                )
                games_replaced = len(seen_slugs)
            except _GamesReplaceRollbackError as e:
                if stage_dir.exists():
                    shutil.rmtree(stage_dir, ignore_errors=True)
                where = f" Прежний каталог: {e.rollback_name}." if e.rollback_name else ""
                safety = f" Страховочная копия: {safety_backup}." if safety_backup else ""
                return {
                    "ok": False,
                    "code": "restore_rollback_incomplete",
                    "message": (
                        f"Ошибка восстановления в режиме замены: {e}.{where}{safety} "
                        "Каталог игр уже заменён архивом. Восстановите прежнюю библиотеку из страховочной копии."
                    ),
                }
            except Exception as e:
                if stage_dir.exists():
                    shutil.rmtree(stage_dir, ignore_errors=True)
                return {"ok": False, "message": f"Ошибка восстановления в режиме замены: {e}. Текущие данные сохранены."}
        else:
            # merge: группируем файлы по играм
            by_slug: Dict[str, List[Tuple[str, str, bytes]]] = {}
            config_bytes = None
            for kind, slug, fname, raw in members:
                if kind == "config":
                    config_bytes = raw
                elif slug:
                    by_slug.setdefault(slug, []).append((kind, fname, raw))

            # Разбор до записи конфига и каталогов: неразобранный JSON не оставляет хвост.
            try:
                _preflight_merge_game_json(
                    games_dir,
                    by_slug,
                    max_entry_bytes=max_entry_bytes,
                )
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                return {
                    "ok": False,
                    "message": f"{exc}. Текущие данные не изменены.",
                }

            if config_bytes is not None and (not app_config_path.is_file() or apply_app_config):
                try:
                    merged_cfg = _config_bytes_for_import(
                        app_config_path,
                        config_bytes,
                        portable=app_config_path.is_file() and apply_app_config,
                    )
                except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                    return {
                        "ok": False,
                        "message": f"{exc}. Текущие данные не изменены.",
                    }
                atomic_write_bytes(app_config_path, merged_cfg)
                config_restored = True

            for slug, items in by_slug.items():
                safe_slug = validate_slug(slug)
                gdir = _ensure_within_root(games_dir / safe_slug, games_dir)
                existed = gdir.is_dir() and any(gdir.iterdir())
                if not existed:
                    for kind, fname, raw in items:
                        target = _ensure_within_root(
                            (gdir / "assets" / fname) if kind == "asset" else (gdir / fname),
                            gdir,
                        )
                        payload = _sanitize_imported_game_file_bytes(fname, raw, max_entry_bytes=max_entry_bytes) if kind == "game_file" else raw
                        atomic_write_bytes(target, payload)
                    games_added += 1
                else:
                    for kind, fname, raw in items:
                        if kind == "asset":
                            target = _ensure_within_root(gdir / "assets" / fname, gdir)
                            if not target.is_file():
                                atomic_write_bytes(target, raw)
                        elif fname == "timeline.jsonl":
                            timeline_lines_added += merge_timeline_bytes(gdir / fname, raw)
                        elif fname == "annotations.json":
                            annotations_added += merge_annotations_bytes(gdir / fname, raw)
                        elif fname == "achievements.json":
                            achievements_added += merge_achievements_bytes(gdir / fname, raw)
                        else:
                            target = _ensure_within_root(gdir / fname, gdir)
                            if not target.is_file():
                                payload = _sanitize_imported_game_file_bytes(fname, raw, max_entry_bytes=max_entry_bytes)
                                atomic_write_bytes(target, payload)
                    games_merged += 1

    return {
        "ok": True,
        "mode": mode,
        "games_added": games_added,
        "games_merged": games_merged,
        "games_replaced": games_replaced,
        "timeline_lines_added": timeline_lines_added,
        "annotations_added": annotations_added,
        "achievements_added": achievements_added,
        "config_restored": config_restored,
        "safety_backup": safety_backup,
    }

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

from tracker.io_utils import atomic_write_bytes, atomic_write_json, iter_jsonl_records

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
    "validate_backup_arcname",
    "collect_backup_files",
    "get_backup_stats",
    "export_backup_zip",
    "read_zip_member_bounded",
    "inspect_backup_zip",
    "merge_timeline_bytes",
    "merge_annotations_bytes",
    "merge_achievements_bytes",
    "import_backup_zip",
]

BACKUP_FORMAT = "gtt-backup"
BACKUP_VERSION = 1
BACKUP_GAME_FILES = ("meta.json", "profile.json", "annotations.json", "achievements.json", "timeline.jsonl")
STORE_ONLY_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif"})

BACKUP_MAX_ARCHIVE_BYTES = 512 * 1024 * 1024              # 512 МиБ
BACKUP_MAX_ENTRY_BYTES = 64 * 1024 * 1024                 # 64 МиБ на один файл
BACKUP_MAX_TOTAL_UNCOMPRESSED_BYTES = 1024 * 1024 * 1024  # 1 ГиБ суммарно
BACKUP_MAX_ENTRIES = 10000

_ASSET_NAME_RE = re.compile(r"[A-Za-z0-9._-]{1,120}")
_CONFIG_SECRET_KEYS = ("ra_api_key", "cloud_token", "access_token", "refresh_token", "api_key")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sanitize_app_config_bytes_for_backup(raw: bytes) -> bytes:
    """Очищает чувствительные API-ключи и токены из app_config.json перед упаковкой в .zip."""
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return raw
    if not isinstance(doc, dict):
        return raw
    net = doc.get("network")
    if not isinstance(net, dict):
        return raw
    changed = False
    net_copy = dict(net)
    for secret_key in _CONFIG_SECRET_KEYS:
        if secret_key in net_copy and net_copy[secret_key]:
            net_copy[secret_key] = ""
            changed = True
    if not changed:
        return raw
    out = dict(doc)
    out["network"] = net_copy
    return json.dumps(out, ensure_ascii=False, indent=2).encode("utf-8")


def merge_preserved_secrets_into_config_bytes(existing_config_path: Path, incoming_bytes: bytes) -> bytes:
    """Сохраняет локальные API-ключи при восстановлении app_config.json, если в бэкапе они пусты."""
    if not existing_config_path.is_file():
        return incoming_bytes
    try:
        existing = json.loads(existing_config_path.read_text(encoding="utf-8"))
        incoming = json.loads(incoming_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return incoming_bytes
    if not isinstance(existing, dict) or not isinstance(incoming, dict):
        return incoming_bytes
    ex_net = existing.get("network")
    if not isinstance(ex_net, dict):
        return incoming_bytes
    inc_net = dict(incoming.get("network") or {}) if isinstance(incoming.get("network"), dict) else {}
    changed = False
    for secret_key in _CONFIG_SECRET_KEYS:
        ex_val = str(ex_net.get(secret_key) or "").strip()
        inc_val = str(inc_net.get(secret_key) or "").strip()
        if ex_val and not inc_val:
            inc_net[secret_key] = ex_val
            changed = True
    if not changed:
        return incoming_bytes
    out = dict(incoming)
    out["network"] = inc_net
    return json.dumps(out, ensure_ascii=False, indent=2).encode("utf-8")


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

    if app_config_path.is_file():
        entries.append(("app_config.json", app_config_path))

    if games_dir.is_dir():
        for child in sorted(games_dir.iterdir(), key=lambda x: x.name.lower()):
            if not child.is_dir():
                continue
            try:
                slug = validate_slug(child.name)
            except ValueError:
                continue

            meta_path = child / "meta.json"
            title = slug
            custom_cover = False
            if meta_path.is_file():
                try:
                    mdata = json.loads(meta_path.read_text(encoding="utf-8"))
                    if isinstance(mdata, dict):
                        title = str(mdata.get("title") or slug)
                        custom_cover = bool(mdata.get("custom_cover", False))
                except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                    pass

            game_added = False
            for fname in BACKUP_GAME_FILES:
                fpath = child / fname
                if fpath.is_file():
                    entries.append((f"games/{slug}/{fname}", fpath))
                    game_added = True

            assets_dir = child / "assets"
            if (include_all_covers or custom_cover) and assets_dir.is_dir():
                for af in sorted(assets_dir.iterdir(), key=lambda x: x.name.lower()):
                    if af.is_file() and _ASSET_NAME_RE.fullmatch(af.name):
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
    dest = Path(dest_path)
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
                    data = fpath.read_bytes()
                    if arcname == "app_config.json":
                        data = sanitize_app_config_bytes_for_backup(data)
                    raw_bytes += len(data)
                    checksums[arcname] = sha256_bytes(data)
                    comp = zipfile.ZIP_STORED if fpath.suffix.lower() in STORE_ONLY_EXTS else zipfile.ZIP_DEFLATED
                    zi = zipfile.ZipInfo(arcname)
                    try:
                        st = fpath.stat()
                        zi.date_time = time.localtime(st.st_mtime)[:6]
                    except OSError:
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
    src = Path(src_path)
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
                manifest = json.loads(manifest_raw.decode("utf-8"))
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


def merge_timeline_bytes(local_path: Path, incoming_bytes: bytes) -> int:
    """Объединяет две timeline.jsonl с дедупликацией записей и сортировкой по времени."""
    def _parse_incoming(raw: bytes) -> List[Dict]:
        out: List[Dict] = []
        for line in raw.decode("utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    out.append(obj)
            except json.JSONDecodeError:
                continue
        return out

    def _rec_key(obj: Dict) -> str:
        rtype = str(obj.get("type") or "")
        if rtype == "interval" and obj.get("start") and obj.get("end"):
            return json.dumps(
                [
                    "interval",
                    str(obj.get("start") or ""),
                    str(obj.get("end") or ""),
                    str(obj.get("state") or ""),
                    str(obj.get("proc") or obj.get("process") or ""),
                ],
                ensure_ascii=False,
                separators=(",", ":"),
            )
        return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    def _sort_key(obj: Dict) -> str:
        return str(obj.get("start") or obj.get("at") or obj.get("ts") or obj.get("time") or obj.get("end") or "")

    local_recs = list(iter_jsonl_records(local_path)) if local_path.is_file() else []
    incoming_recs = _parse_incoming(incoming_bytes)

    seen: Dict[str, Dict] = {}
    for rec in local_recs:
        seen[_rec_key(rec)] = rec
    added = 0
    for rec in incoming_recs:
        k = _rec_key(rec)
        if k not in seen:
            seen[k] = rec
            added += 1

    if added > 0 or not local_path.is_file():
        merged = sorted(seen.values(), key=_sort_key)
        payload = ("\n".join(json.dumps(r, ensure_ascii=False) for r in merged) + ("\n" if merged else "")).encode("utf-8")
        atomic_write_bytes(local_path, payload)
    return added


def merge_annotations_bytes(local_path: Path, incoming_bytes: bytes) -> int:
    """Объединяет annotations.json по id (без потери существующих локальных меток)."""
    def _parse_list(raw: bytes) -> List[Dict]:
        try:
            data = json.loads(raw.decode("utf-8", errors="replace"))
            if isinstance(data, list):
                return [x for x in data if isinstance(x, dict)]
        except (UnicodeDecodeError, json.JSONDecodeError):
            pass
        return []

    def _ann_key(item: Dict) -> str:
        aid = str(item.get("id") or "").strip()
        if aid:
            return f"id:{aid}"
        return json.dumps(
            [str(item.get("label") or ""), str(item.get("start") or ""), str(item.get("end") or "")],
            ensure_ascii=False,
            separators=(",", ":"),
        )

    local_list = _parse_list(local_path.read_bytes()) if local_path.is_file() else []
    incoming_list = _parse_list(incoming_bytes)

    existing_keys = {_ann_key(x) for x in local_list}
    added = 0
    for item in incoming_list:
        k = _ann_key(item)
        if k not in existing_keys:
            local_list.append(item)
            existing_keys.add(k)
            added += 1

    if added > 0 or not local_path.is_file():
        atomic_write_json(local_path, local_list)
    return added


def merge_achievements_bytes(local_path: Path, incoming_bytes: bytes) -> int:
    """Умно объединяет achievements.json по id/name без потери ручного прогресса, заметок и кастомных ачивок."""
    def _parse_doc(raw: bytes) -> Optional[Dict]:
        try:
            data = json.loads(raw.decode("utf-8", errors="replace"))
            if isinstance(data, dict):
                return data
        except (UnicodeDecodeError, json.JSONDecodeError):
            pass
        return None

    incoming_doc = _parse_doc(incoming_bytes)
    if incoming_doc is None:
        return 0
    incoming_items = [x for x in (incoming_doc.get("items") or []) if isinstance(x, dict)]

    if not local_path.is_file():
        atomic_write_bytes(local_path, incoming_bytes)
        return len(incoming_items)

    local_doc = _parse_doc(local_path.read_bytes())
    if local_doc is None:
        atomic_write_bytes(local_path, incoming_bytes)
        return len(incoming_items)

    local_items = [dict(x) for x in (local_doc.get("items") or []) if isinstance(x, dict)]
    by_id: Dict[str, Dict] = {}
    by_name: Dict[str, Dict] = {}
    for it in local_items:
        iid = str(it.get("id") or "").strip().lower()
        nm = str(it.get("name") or "").strip().lower()
        if iid:
            by_id[iid] = it
        if nm:
            by_name[nm] = it

    added = 0
    changed = False

    # Метаданные каталога: дополняем, если локально пусты
    for hdr_key in ("source_mode", "source_ref", "active_source", "active_source_label", "synced_at", "note"):
        if not local_doc.get(hdr_key) and incoming_doc.get(hdr_key):
            local_doc[hdr_key] = incoming_doc[hdr_key]
            changed = True

    for inc in incoming_items:
        iid = str(inc.get("id") or "").strip().lower()
        nm = str(inc.get("name") or "").strip().lower()
        loc = (by_id.get(iid) if iid else None) or (by_name.get(nm) if nm else None)
        if loc is None:
            new_item = dict(inc)
            local_items.append(new_item)
            if iid:
                by_id[iid] = new_item
            if nm:
                by_name[nm] = new_item
            added += 1
            changed = True
            continue

        # Объединяем прогресс и пользовательские поля
        for flag in ("manual_unlocked", "auto_unlocked", "unlocked", "custom", "imported"):
            if inc.get(flag) and not loc.get(flag):
                loc[flag] = True
                changed = True
        if loc.get("manual_unlocked") or loc.get("auto_unlocked"):
            if not loc.get("unlocked"):
                loc["unlocked"] = True
                changed = True

        if not loc.get("unlocked_at") and inc.get("unlocked_at") and loc.get("unlocked"):
            loc["unlocked_at"] = inc["unlocked_at"]
            changed = True

        inc_cur = inc.get("progress_current")
        loc_cur = loc.get("progress_current")
        if isinstance(inc_cur, (int, float)):
            if not isinstance(loc_cur, (int, float)) or inc_cur > loc_cur:
                loc["progress_current"] = inc_cur
                changed = True

        for meta_key in ("progress_target", "ach_type", "confidence", "user_note", "icon_local"):
            if not loc.get(meta_key) and inc.get(meta_key):
                loc[meta_key] = inc[meta_key]
                changed = True

    if changed:
        local_doc["items"] = local_items
        atomic_write_json(local_path, local_doc)
    return added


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


def import_backup_zip(
    base_dir: Path,
    games_dir: Path,
    app_config_path: Path,
    src_path: Path,
    mode: str = "merge",
    *,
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
            safety_path = base_dir / "backup_before_restore.zip"
            try:
                if export_fn is not None:
                    export_fn(safety_path, include_all_covers=False)
                else:
                    export_backup_zip(games_dir, app_config_path, safety_path, include_all_covers=False)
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
                        atomic_write_bytes(target, raw)
                        seen_slugs.add(slug)
                    elif kind == "asset" and slug:
                        target = _ensure_within_root(stage_dir / slug / "assets" / fname, stage_dir)
                        atomic_write_bytes(target, raw)
                        seen_slugs.add(slug)

                # Атомарная подмена каталога games/ с откатом при сбое
                moved_old = False
                try:
                    if games_dir.exists():
                        os.replace(games_dir, rollback_dir)
                        moved_old = True
                    os.replace(stage_dir, games_dir)
                except OSError:
                    if moved_old and rollback_dir.exists() and not games_dir.exists():
                        try:
                            os.replace(rollback_dir, games_dir)
                        except OSError:
                            pass
                    raise
                if moved_old and rollback_dir.exists():
                    shutil.rmtree(rollback_dir, ignore_errors=True)
                if config_bytes is not None:
                    merged_cfg = merge_preserved_secrets_into_config_bytes(app_config_path, config_bytes)
                    atomic_write_bytes(app_config_path, merged_cfg)
                    config_restored = True
                games_replaced = len(seen_slugs)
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

            if config_bytes is not None and not app_config_path.is_file():
                atomic_write_bytes(app_config_path, config_bytes)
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
                        atomic_write_bytes(target, raw)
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
                                atomic_write_bytes(target, raw)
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

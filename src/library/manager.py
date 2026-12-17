"""Менеджер каталога games/<slug>/ (слой library). Медиа, ачивки и старт процесса — в соседних модулях."""

from __future__ import annotations

import copy
import json
import re
import shutil
import uuid
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from tracker.io_utils import (
    BoundedStatCache,
    atomic_write_bytes,
    atomic_write_json,
    file_stat_sig,
    read_bytes_bounded,
    read_json_file_bounded,
)
from tracker.models import GameProfile

from .achievement_store import AchievementStoreMixin, read_json_file_safe as _read_json_file_safe
from .backup import (
    BACKUP_FORMAT,
    BACKUP_GAME_FILES,
    BACKUP_MAX_ARCHIVE_BYTES,
    BACKUP_MAX_ENTRIES,
    BACKUP_MAX_ENTRY_BYTES,
    BACKUP_MAX_TOTAL_UNCOMPRESSED_BYTES,
    BACKUP_VERSION,
    STORE_ONLY_EXTS,
    collect_backup_files as _backup_collect_files,
    export_backup_zip as _backup_export_zip,
    get_backup_stats as _backup_get_stats,
    import_backup_zip as _backup_import_zip,
    inspect_backup_zip as _backup_inspect_zip,
    merge_achievements_bytes as _backup_merge_achievements_bytes,
    merge_annotations_bytes as _backup_merge_annotations_bytes,
    merge_timeline_bytes as _backup_merge_timeline_bytes,
    read_zip_member_bounded as _backup_read_zip_member_bounded,
    sha256_bytes as _backup_sha256_bytes,
    validate_backup_arcname as _backup_validate_arcname,
)
from .backup_merge import (
    META_JSON_MAX_BYTES,
    META_JSON_MAX_DEPTH,
    merge_game_directories as _backup_merge_game_directories,
)
from .custom_media import CUSTOM_COVER_MAX_BYTES, CustomMediaMixin
from .game_launch import format_launch_os_error, launch_exe_elevated, start_game_process
from .models import (
    GameMeta,
    is_launch_uri_compatible_with_store,
    is_safe_launch_uri,
    is_safe_local_dir_path,
    is_safe_local_executable_path,
    slugify,
    stores_conflict,
    validate_slug,
)
from .network import INTEGRATION_HEALTH
from .scanners import normalize_title_key
from .storage_maintenance import (
    inspect_storage as _storage_inspect,
    optimize_storage as _storage_optimize,
)

__all__ = [
    "CUSTOM_COVER_MAX_BYTES",
    "GameLibraryManager",
]


class GameLibraryManager(AchievementStoreMixin, CustomMediaMixin):
    """Управляет структурой games/<slug>/ и автоматической миграцией старого формата."""

    def __init__(self, base_dir: Path):
        self.base_dir = Path(base_dir).resolve()
        self.games_dir = self.base_dir / "games"
        self.app_config_path = self.base_dir / "app_config.json"
        INTEGRATION_HEALTH.set_log_path(self.base_dir / "logs" / "integration_errors.log")
        self.games_dir.mkdir(parents=True, exist_ok=True)
        # Потокобезопасный LRU-кэш (meta_dict, prof_dict) по slug с валидацией по (size, mtime_ns)
        self._game_cache: BoundedStatCache[str, Tuple[Dict[str, Any], Dict[str, Any]]] = BoundedStatCache(
            maxsize=512,
            copy_fn=copy.deepcopy,
        )
        # Потокобезопасный LRU-кэш achievements.json по slug с валидацией по (size, mtime_ns)
        self._achievements_cache: BoundedStatCache[str, Dict[str, Any]] = BoundedStatCache(
            maxsize=256,
            copy_fn=copy.deepcopy,
        )
        self._migrate_legacy_if_needed()

    @staticmethod
    def _validate_slug(slug: str) -> str:
        return validate_slug(slug)

    def game_dir(self, slug: str) -> Path:
        safe = self._validate_slug(slug)
        root = self.games_dir.resolve()
        cand = (root / safe).resolve()
        if cand.parent != root:
            raise ValueError(f"Путь выходит за пределы каталога games: {slug!r}")
        return cand

    def _unique_slug(self, base_name: str) -> str:
        s = slugify(base_name)
        if not (self.games_dir / s).exists():
            return s

        def _with_suffix(suffix: str) -> str:
            max_base = max(1, 64 - len(suffix))
            prefix = s[:max_base].rstrip("_-") or "game"
            return f"{prefix}{suffix}"

        for i in range(2, 999):
            cand = _with_suffix(f"_{i}")
            if not (self.games_dir / cand).exists():
                return cand
        return _with_suffix(f"_{uuid.uuid4().hex[:4]}")

    def _migrate_legacy_if_needed(self) -> None:
        """
        Мягко переносит игры из старого tracker_config.json + annotations.json
        в games/<slug>/, если папка games/ ещё пуста. Исходные файлы НЕ удаляются.
        """
        if any(self.games_dir.iterdir()):
            return
        legacy_cfg = self.base_dir / "tracker_config.json"
        if not legacy_cfg.exists():
            return
        data = _read_json_file_safe(legacy_cfg)
        if not isinstance(data, dict):
            return

        legacy_ann: List[Dict] = []
        legacy_ann_path = self.base_dir / "annotations.json"
        raw_ann = _read_json_file_safe(legacy_ann_path)
        if isinstance(raw_ann, list):
            legacy_ann = [a for a in raw_ann if isinstance(a, dict)]

        for item in data.get("profiles", []):
            if not isinstance(item, dict) or not item.get("process_name"):
                continue
            prof = GameProfile.from_dict(item)
            title = Path(prof.process_name).stem
            slug = self._unique_slug(title)
            gdir = self.game_dir(slug)
            gdir.mkdir(parents=True, exist_ok=True)

            # Копируем существующий .jsonl в папку игры (оригинал остаётся нетронутым)
            new_jsonl = gdir / "timeline.jsonl"
            old_jsonl = Path(prof.jsonl_log_file) if prof.jsonl_log_file else None
            if old_jsonl and old_jsonl.is_file() and not old_jsonl.is_symlink() and not new_jsonl.exists():
                try:
                    atomic_write_bytes(new_jsonl, read_bytes_bounded(old_jsonl, max_bytes=128 * 1024 * 1024))
                except (OSError, ValueError):
                    pass
            prof.jsonl_log_file = str(new_jsonl)
            prof.output_file = str(gdir / "session_last.json")

            meta = GameMeta(
                slug=slug,
                title=title,
                process_name=prof.process_name,
                store="manual",
            )
            self.save_game(meta, prof)

            # Переносим относящиеся к игре метки
            proc_low = prof.process_name.lower()
            game_anns = [a for a in legacy_ann if str(a.get("process", "")).lower() == proc_low]
            if game_anns:
                self.save_annotations(slug, game_anns)

    def _invalidate_game_cache(self, slug: Optional[str] = None) -> None:
        """Сбрасывает кэш meta.json/profile.json/achievements.json для одной игры или целиком."""
        if slug is None:
            self._game_cache.clear()
            self._achievements_cache.clear()
        else:
            self._game_cache.invalidate(slug)
            self._achievements_cache.invalidate(slug)

    def _load_game_from_dir(self, slug: str, gdir: Path) -> Optional[Tuple[GameMeta, GameProfile]]:
        """Единый загрузчик пары (GameMeta, GameProfile) из каталога игры с BoundedStatCache."""
        meta_path = gdir / "meta.json"
        prof_path = gdir / "profile.json"
        meta_sig = file_stat_sig(meta_path)
        prof_sig = file_stat_sig(prof_path)
        if meta_sig[0] < 0 and prof_sig[0] < 0:
            self._game_cache.invalidate(slug)
            return None

        stat_sig = (meta_sig, prof_sig)
        hit, cached = self._game_cache.get(slug, stat_sig)
        if hit and cached is not None:
            return GameMeta.from_dict(cached[0]), GameProfile.from_dict(cached[1])

        try:
            if meta_sig[0] >= 0:
                meta_raw = read_json_file_bounded(
                    meta_path, max_bytes=META_JSON_MAX_BYTES, max_depth=META_JSON_MAX_DEPTH,
                )
                if not isinstance(meta_raw, dict):
                    return None
                meta = GameMeta.from_dict(meta_raw)
            else:
                meta = GameMeta(slug=slug, title=slug, process_name=f"{slug}.exe")
            meta.slug = slug
            if prof_sig[0] >= 0:
                prof = GameProfile.from_json(prof_path)
            else:
                prof = GameProfile(process_name=meta.process_name)
            # Всегда привязываем журналы к текущему каталогу игры (портативность и защита от подмены)
            prof.jsonl_log_file = str(gdir / "timeline.jsonl")
            prof.output_file = str(gdir / "session_last.json")
            self._game_cache.set(slug, stat_sig, (meta.to_dict(), prof.to_dict()))
            return meta, prof
        except (OSError, json.JSONDecodeError, ValueError, TypeError, KeyError):
            self._game_cache.invalidate(slug)
            return None

    def list_games(self) -> List[Tuple[GameMeta, GameProfile]]:
        items: List[Tuple[GameMeta, GameProfile]] = []
        if not self.games_dir.exists():
            return items
        for sub in sorted(self.games_dir.iterdir()):
            if sub.is_symlink() or not sub.is_dir():
                continue
            try:
                safe_slug = validate_slug(sub.name)
            except ValueError:
                continue
            pair = self._load_game_from_dir(safe_slug, sub)
            if pair is not None:
                items.append(pair)
        items.sort(key=lambda pair: (not pair[0].favorite, pair[0].title.lower()))
        return items

    def get_game(self, slug: str) -> Optional[Tuple[GameMeta, GameProfile]]:
        try:
            gdir = self.game_dir(slug)
        except ValueError:
            return None
        if not gdir.exists():
            return None
        return self._load_game_from_dir(slug, gdir)

    def find_by_process(self, process_name: str) -> Optional[Tuple[GameMeta, GameProfile]]:
        target = (process_name or "").strip().lower()
        if not target:
            return None
        for meta, prof in self.list_games():
            if prof.matches_process(target) or meta.process_name.lower() == target:
                return meta, prof
        return None

    @staticmethod
    def _clean_proc_key(proc_name: str) -> str:
        stem = Path(proc_name or "").stem.lower()
        stem = re.sub(r"[-_ ]?(win64|win32|x64|x86)[-_ ]?(shipping|retail|dx11|dx12)?$", "", stem)
        stem = re.sub(r"[-_ ]?(shipping|launcher)$", "", stem)
        return normalize_title_key(stem)

    def find_matching_game(
        self,
        store: str,
        app_id: str,
        process_name: str,
        title: str,
        install_dir: str = "",
        *,
        games: Optional[List[Tuple[GameMeta, GameProfile]]] = None,
    ) -> Optional[Tuple[GameMeta, GameProfile]]:
        """Ищет уже добавленную игру по (store, app_id), install_dir, имени процесса (с учётом UE Win64-Shipping) или нормализованному названию."""
        proc_low = (process_name or "").strip().lower()
        proc_key = self._clean_proc_key(proc_low)
        title_key = normalize_title_key(title)
        dir_key = str(Path(install_dir)).lower().rstrip("\\/") if install_dir else ""
        if games is None:
            games = self.list_games()
        store_low = str(store or "").strip().lower()
        app_id_low = str(app_id or "").strip().lower()
        if app_id_low:
            for meta, prof in games:
                if meta.store.lower() == store_low and meta.app_id and meta.app_id.lower() == app_id_low:
                    return meta, prof
        # Для ROM-игр эмуляторов один и тот же процесс (retroarch.exe/pcsx2/rpcs3) и каталог ROM
        # используются разными играми, поэтому сопоставляем их только по (store, app_id) или точному названию.
        if store_low == "emulator":
            if title_key:
                for meta, prof in games:
                    if meta.store.lower() == "emulator" and normalize_title_key(meta.title) == title_key:
                        if not app_id_low or not meta.app_id or meta.app_id.lower() == app_id_low:
                            return meta, prof
            return None
        if dir_key:
            for meta, prof in games:
                if meta.store.lower() == "emulator" or stores_conflict(meta.store, store_low):
                    continue
                if app_id_low and meta.store.lower() == store_low and meta.app_id and meta.app_id.lower() != app_id_low:
                    continue
                if meta.install_dir and str(Path(meta.install_dir)).lower().rstrip("\\/") == dir_key:
                    return meta, prof
        if proc_low and proc_low != "game.exe":
            for meta, prof in games:
                if meta.store.lower() == "emulator" or stores_conflict(meta.store, store_low):
                    continue
                if app_id_low and meta.store.lower() == store_low and meta.app_id and meta.app_id.lower() != app_id_low:
                    continue
                if prof.matches_process(proc_low) or meta.process_name.lower() == proc_low:
                    return meta, prof
        keys_to_match = {k for k in (title_key, proc_key) if k and len(k) >= 4}
        if keys_to_match:
            for meta, prof in games:
                if stores_conflict(meta.store, store_low):
                    continue
                if app_id_low and meta.store.lower() == store_low and meta.app_id and meta.app_id.lower() != app_id_low:
                    continue
                existing_keys = {
                    normalize_title_key(meta.title),
                    normalize_title_key(meta.slug),
                    self._clean_proc_key(prof.process_name),
                    self._clean_proc_key(meta.process_name),
                }
                if keys_to_match & existing_keys:
                    return meta, prof
        return None

    def update_game_from_scan(
        self,
        slug: str,
        item: Dict,
        *,
        current_launched_sec: float = 0.0,
    ) -> Optional[Tuple[GameMeta, GameProfile]]:
        """Обновляет привязку к магазину/путям существующей игры, сохраняя её профиль OCR, логи и метки."""
        pair = self.get_game(slug)
        if not pair:
            return None
        meta, prof = pair
        incoming_store = str(item.get("store") or "").strip()
        if incoming_store and stores_conflict(meta.store, incoming_store):
            return None
        if item.get("title"):
            meta.title = str(item["title"]).strip()
        if incoming_store:
            meta.store = incoming_store
        if item.get("app_id"):
            meta.app_id = str(item["app_id"]).strip()
        raw_idir = str(item.get("install_dir") or "").strip()
        if raw_idir and is_safe_local_dir_path(raw_idir):
            meta.install_dir = raw_idir
        raw_exe = str(item.get("executable_path") or "").strip()
        if raw_exe and is_safe_local_executable_path(raw_exe):
            meta.executable_path = raw_exe
        raw_uri = str(item.get("launch_uri") or "").strip()
        if raw_uri and is_safe_launch_uri(raw_uri) and is_launch_uri_compatible_with_store(raw_uri, meta.store):
            meta.launch_uri = raw_uri
        elif meta.launch_uri and not is_launch_uri_compatible_with_store(meta.launch_uri, meta.store):
            meta.launch_uri = ""
        if int(item.get("size_bytes") or 0) > 0:
            meta.size_bytes = int(item["size_bytes"])
        if item.get("version"):
            meta.version = str(item["version"]).strip()
        if item.get("last_updated"):
            meta.last_updated = str(item["last_updated"]).strip()
        new_sp = float(item.get("store_playtime_sec") or 0.0)
        if new_sp > 0.0:
            launched = max(0.0, float(current_launched_sec or 0.0))
            cur_base = float(meta.store_playtime_sec or 0.0)
            cur_eff = (cur_base + max(0.0, launched - float(meta.store_playtime_anchor_sec or 0.0))) if cur_base > 0.0 else 0.0
            if new_sp >= cur_eff:
                meta.store_playtime_sec = new_sp
                meta.store_playtime_anchor_sec = launched
        if (not prof.process_name or prof.process_name.lower() == "game.exe") and item.get("process_name"):
            prof.process_name = str(item["process_name"]).strip()
        return self.save_game(meta, prof)

    def save_game(self, meta: GameMeta, profile: GameProfile) -> Tuple[GameMeta, GameProfile]:
        gdir = self.game_dir(meta.slug)
        gdir.mkdir(parents=True, exist_ok=True)
        meta.process_name = profile.process_name
        profile.jsonl_log_file = str(gdir / "timeline.jsonl")
        profile.output_file = str(gdir / "session_last.json")

        atomic_write_json(gdir / "meta.json", meta.to_dict())
        prof_dict = profile.to_dict()
        # На диске не фиксируем машинно-специфичные абсолютные пути ради портативности и бэкапов
        prof_dict["jsonl_log_file"] = ""
        prof_dict["output_file"] = ""
        atomic_write_json(gdir / "profile.json", prof_dict)
        self._invalidate_game_cache(meta.slug)
        return meta, profile

    def add_game(
        self,
        title: str,
        process_name: str,
        store: str = "manual",
        app_id: str = "",
        install_dir: str = "",
        executable_path: str = "",
        launch_uri: str = "",
        launch_args: str = "",
        size_bytes: int = 0,
        version: str = "",
        last_updated: str = "",
        store_playtime_sec: float = 0.0,
        profile: Optional[GameProfile] = None,
    ) -> Tuple[GameMeta, GameProfile]:
        slug = self._unique_slug(title or Path(process_name).stem)
        gdir = self.game_dir(slug)
        gdir.mkdir(parents=True, exist_ok=True)

        prof = profile or GameProfile(process_name=process_name)
        prof.process_name = process_name
        prof.jsonl_log_file = str(gdir / "timeline.jsonl")
        prof.output_file = str(gdir / "session_last.json")

        meta = GameMeta(
            slug=slug,
            title=title.strip() or Path(process_name).stem,
            process_name=process_name,
            store=store,
            app_id=app_id,
            install_dir=install_dir,
            executable_path=executable_path,
            launch_uri=launch_uri,
            launch_args=launch_args,
            size_bytes=size_bytes,
            version=version,
            last_updated=last_updated,
            store_playtime_sec=float(store_playtime_sec or 0.0),
        )
        return self.save_game(meta, prof)

    def delete_game(self, slug: str) -> bool:
        try:
            gdir = self.game_dir(slug)
        except ValueError:
            return False
        root = self.games_dir.resolve()
        if gdir.resolve() == root or gdir.resolve().parent != root:
            return False
        if gdir.is_symlink() or not gdir.exists() or not gdir.is_dir():
            return False
        shutil.rmtree(gdir, ignore_errors=True)
        self._invalidate_game_cache(slug)
        return not gdir.exists()

    # --- Метки (annotations.json внутри папки каждой игры) ---

    def load_annotations(self, slug: str) -> List[Dict]:
        ann_path = self.game_dir(slug) / "annotations.json"
        raw = _read_json_file_safe(ann_path, backup_on_corrupt=True)
        if isinstance(raw, list):
            return [a for a in raw if isinstance(a, dict)]
        return []

    def save_annotations(self, slug: str, annotations: List[Dict]) -> None:
        ann_path = self.game_dir(slug) / "annotations.json"
        atomic_write_json(ann_path, annotations)

    def load_all_annotations(self) -> List[Dict]:
        all_anns: List[Dict] = []
        for meta, _ in self.list_games():
            for ann in self.load_annotations(meta.slug):
                item = dict(ann)
                item.setdefault("process", meta.process_name)
                item["slug"] = meta.slug
                all_anns.append(item)
        return all_anns

    def launch_game(self, slug: str) -> Tuple[bool, str]:
        pair = self.get_game(slug)
        if not pair:
            return False, "Игра не найдена."
        meta, prof = pair
        try:
            ok, message = start_game_process(meta, elevated_launcher=self._launch_exe_elevated)
            if not ok:
                return False, message
            meta.last_played = datetime.now().isoformat(timespec="seconds")
            self.save_game(meta, prof)
            return True, message
        except OSError as e:
            return False, self._format_launch_os_error(e)
        except ValueError as e:
            return False, f"Ошибка запуска: {e}"

    @staticmethod
    def _launch_exe_elevated(exe_path: str, args: List[str], cwd: str) -> Tuple[bool, str]:
        """Запускает локальный .exe через Windows UAC (ShellExecuteW 'runas') при WinError 740."""
        return launch_exe_elevated(exe_path, args, cwd)

    @staticmethod
    def _format_launch_os_error(exc: OSError) -> str:
        """Преобразует системные ошибки запуска (включая WinError 740/1223/5) в понятное русское сообщение."""
        return format_launch_os_error(exc)

    # --- Ручное резервное копирование (.zip) — реализация в library/backup.py ---

    BACKUP_FORMAT = BACKUP_FORMAT
    BACKUP_VERSION = BACKUP_VERSION
    _BACKUP_GAME_FILES = BACKUP_GAME_FILES
    _STORE_ONLY_EXTS = STORE_ONLY_EXTS
    BACKUP_MAX_ARCHIVE_BYTES = BACKUP_MAX_ARCHIVE_BYTES
    BACKUP_MAX_ENTRY_BYTES = BACKUP_MAX_ENTRY_BYTES
    BACKUP_MAX_TOTAL_UNCOMPRESSED_BYTES = BACKUP_MAX_TOTAL_UNCOMPRESSED_BYTES
    BACKUP_MAX_ENTRIES = BACKUP_MAX_ENTRIES

    @staticmethod
    def _sha256_bytes(data: bytes) -> str:
        return _backup_sha256_bytes(data)

    @classmethod
    def _validate_backup_arcname(cls, arcname: str) -> Optional[Tuple[str, Optional[str], str]]:
        return _backup_validate_arcname(arcname)

    def _collect_backup_files(self, include_all_covers: bool = False) -> Tuple[List[Tuple[str, Path]], List[Dict]]:
        return _backup_collect_files(self.games_dir, self.app_config_path, include_all_covers=include_all_covers)

    def get_backup_stats(self, include_all_covers: bool = False) -> Dict:
        return _backup_get_stats(self.games_dir, self.app_config_path, include_all_covers=include_all_covers)

    def export_backup_zip(self, dest_path: Path, include_all_covers: bool = False) -> Dict:
        return _backup_export_zip(self.games_dir, self.app_config_path, dest_path, include_all_covers=include_all_covers)

    @classmethod
    def _read_zip_member_bounded(cls, zf: zipfile.ZipFile, arcname: str, max_bytes: int) -> bytes:
        return _backup_read_zip_member_bounded(zf, arcname, max_bytes)

    def inspect_backup_zip(self, src_path: Path) -> Dict:
        return _backup_inspect_zip(
            src_path,
            max_archive_bytes=self.BACKUP_MAX_ARCHIVE_BYTES,
            max_entry_bytes=self.BACKUP_MAX_ENTRY_BYTES,
            max_total_uncompressed_bytes=self.BACKUP_MAX_TOTAL_UNCOMPRESSED_BYTES,
            max_entries=self.BACKUP_MAX_ENTRIES,
        )

    @staticmethod
    def _write_bytes_atomic(target: Path, data: bytes) -> None:
        atomic_write_bytes(target, data)

    @classmethod
    def _merge_timeline_bytes(cls, local_path: Path, incoming_bytes: bytes) -> int:
        return _backup_merge_timeline_bytes(local_path, incoming_bytes)

    @classmethod
    def _merge_annotations_bytes(cls, local_path: Path, incoming_bytes: bytes) -> int:
        return _backup_merge_annotations_bytes(local_path, incoming_bytes)

    @classmethod
    def _merge_achievements_bytes(cls, local_path: Path, incoming_bytes: bytes) -> int:
        return _backup_merge_achievements_bytes(local_path, incoming_bytes)

    def import_backup_zip(self, src_path: Path, mode: str = "merge", apply_app_config: bool = False) -> Dict:
        try:
            return _backup_import_zip(
                self.base_dir,
                self.games_dir,
                self.app_config_path,
                src_path,
                mode=mode,
                apply_app_config=bool(apply_app_config),
                export_fn=self.export_backup_zip,
                max_archive_bytes=self.BACKUP_MAX_ARCHIVE_BYTES,
                max_entry_bytes=self.BACKUP_MAX_ENTRY_BYTES,
                max_total_uncompressed_bytes=self.BACKUP_MAX_TOTAL_UNCOMPRESSED_BYTES,
                max_entries=self.BACKUP_MAX_ENTRIES,
            )
        finally:
            self._invalidate_game_cache()

    def inspect_storage(self, *, exclude_session_ids: Optional[set[str]] = None) -> Dict[str, Any]:
        return _storage_inspect(self.games_dir, exclude_session_ids=exclude_session_ids)

    def optimize_storage(
        self,
        *,
        clean_orphaned_icons: bool = True,
        clean_unused_covers: bool = True,
        clean_temp_files: bool = True,
        compact_timelines: bool = False,
        exclude_session_ids: Optional[set[str]] = None,
    ) -> Dict[str, Any]:
        return _storage_optimize(
            self.games_dir,
            clean_orphaned_icons=clean_orphaned_icons,
            clean_unused_covers=clean_unused_covers,
            clean_temp_files=clean_temp_files,
            compact_timelines=compact_timelines,
            exclude_session_ids=exclude_session_ids,
        )

    def merge_games(
        self,
        source_slug: str,
        target_slug: str,
        *,
        merge_achievements: bool = False,
        add_store_playtime: bool = False,
        create_demo_annotation: bool = False,
        annotation_label: str = "",
    ) -> Dict[str, Any]:
        """Объединяет данные игры `source_slug` в `target_slug` и удаляет `source_slug`."""
        src_safe = self._validate_slug(source_slug)
        dst_safe = self._validate_slug(target_slug)
        if src_safe == dst_safe:
            raise ValueError("Нельзя объединить игру саму с собой.")
        src_dir = self.game_dir(src_safe)
        dst_dir = self.game_dir(dst_safe)
        try:
            return _backup_merge_game_directories(
                src_dir,
                dst_dir,
                merge_achievements=bool(merge_achievements),
                add_store_playtime=bool(add_store_playtime),
                create_demo_annotation=bool(create_demo_annotation),
                annotation_label=annotation_label,
            )
        finally:
            self._invalidate_game_cache(src_safe)
            self._invalidate_game_cache(dst_safe)

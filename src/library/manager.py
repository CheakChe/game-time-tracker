"""Менеджер библиотеки игр (games/<slug>/), меток, ачивок, запуска и делегатов бэкапов (слой library)."""

from __future__ import annotations

import copy
import json
import os
import re
import shlex
import shutil
import subprocess
import uuid
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from tracker.io_utils import atomic_write_bytes, atomic_write_json
from tracker.models import GameProfile

from .achievements_import import parse_achievements_import
from .achievements_sources import (
    _parse_ra_game_id,
    cache_achievement_icons,
    fetch_epic_web_achievements,
    fetch_retroachievements_web,
    fetch_steam_web_achievements,
    load_gog_galaxy_achievements,
    load_steam_local_achievements,
    resolve_steam_app_id,
    search_epic_achievement_games,
    search_retroachievements_games,
)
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
from .models import (
    IS_WINDOWS,
    VALID_ACH_CONFIDENCES,
    VALID_ACH_TYPES,
    GameMeta,
    _clamp_ach_progress,
    is_safe_launch_uri,
    make_achievement_item,
    slugify,
    validate_slug,
)
from .network import INTEGRATION_HEALTH, _detect_image_ext
from .scanners import normalize_title_key

__all__ = [
    "CUSTOM_COVER_MAX_BYTES",
    "GameLibraryManager",
]

CUSTOM_COVER_MAX_BYTES = 32 * 1024 * 1024  # 32 MiB


def _read_json_file_safe(path: Path, *, backup_on_corrupt: bool = False) -> Any:
    """Читает JSON с диска; при повреждении JSON опционально сохраняет копию .json.bak."""
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        if backup_on_corrupt:
            try:
                path.replace(path.with_suffix(".json.bak"))
            except OSError:
                pass
        return None
    except OSError:
        return None


class GameLibraryManager:
    """Управляет структурой games/<slug>/ и автоматической миграцией старого формата."""

    def __init__(self, base_dir: Path):
        self.base_dir = Path(base_dir).resolve()
        self.games_dir = self.base_dir / "games"
        self.app_config_path = self.base_dir / "app_config.json"
        INTEGRATION_HEALTH.set_log_path(self.base_dir / "logs" / "integration_errors.log")
        self.games_dir.mkdir(parents=True, exist_ok=True)
        # Кэш (meta_mtime_ns, prof_mtime_ns, meta_dict, prof_dict) по slug для быстрого list_games()/get_game()
        self._game_cache: Dict[str, Tuple[int, int, Dict[str, Any], Dict[str, Any]]] = {}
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
        for i in range(2, 999):
            cand = f"{s}_{i}"
            if not (self.games_dir / cand).exists():
                return cand
        return f"{s}_{uuid.uuid4().hex[:4]}"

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
            if old_jsonl and old_jsonl.exists() and not new_jsonl.exists():
                try:
                    shutil.copy2(old_jsonl, new_jsonl)
                except OSError:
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
        """Сбрасывает кэш meta.json/profile.json для одной игры или целиком."""
        if slug is None:
            self._game_cache.clear()
        else:
            self._game_cache.pop(slug, None)

    def _load_game_from_dir(self, slug: str, gdir: Path) -> Optional[Tuple[GameMeta, GameProfile]]:
        """Единый загрузчик пары (GameMeta, GameProfile) из каталога игры с mtime_ns-кэшем."""
        meta_path = gdir / "meta.json"
        prof_path = gdir / "profile.json"
        try:
            meta_mtime = meta_path.stat().st_mtime_ns if meta_path.exists() else -1
            prof_mtime = prof_path.stat().st_mtime_ns if prof_path.exists() else -1
        except OSError:
            return None
        if meta_mtime < 0 and prof_mtime < 0:
            self._game_cache.pop(slug, None)
            return None

        cached = self._game_cache.get(slug)
        if cached is not None and cached[0] == meta_mtime and cached[1] == prof_mtime:
            return (
                GameMeta.from_dict(copy.deepcopy(cached[2])),
                GameProfile.from_dict(copy.deepcopy(cached[3])),
            )

        try:
            if meta_mtime >= 0:
                meta_raw = json.loads(meta_path.read_text(encoding="utf-8"))
                if not isinstance(meta_raw, dict):
                    return None
                meta = GameMeta.from_dict(meta_raw)
            else:
                meta = GameMeta(slug=slug, title=slug, process_name=f"{slug}.exe")
            meta.slug = slug
            if prof_mtime >= 0:
                prof = GameProfile.from_json(prof_path)
            else:
                prof = GameProfile(process_name=meta.process_name)
            if not prof.jsonl_log_file:
                prof.jsonl_log_file = str(gdir / "timeline.jsonl")
            if not prof.output_file:
                prof.output_file = str(gdir / "session_last.json")
            self._game_cache[slug] = (meta_mtime, prof_mtime, meta.to_dict(), prof.to_dict())
            return meta, prof
        except (OSError, json.JSONDecodeError, ValueError, TypeError, KeyError):
            self._game_cache.pop(slug, None)
            return None

    def list_games(self) -> List[Tuple[GameMeta, GameProfile]]:
        items: List[Tuple[GameMeta, GameProfile]] = []
        if not self.games_dir.exists():
            return items
        for sub in sorted(self.games_dir.iterdir()):
            if not sub.is_dir():
                continue
            pair = self._load_game_from_dir(sub.name, sub)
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
        for meta, prof in self.list_games():
            if prof.process_name.lower() == target or meta.process_name.lower() == target:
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
    ) -> Optional[Tuple[GameMeta, GameProfile]]:
        """Ищет уже добавленную игру по (store, app_id), install_dir, имени процесса (с учётом UE Win64-Shipping) или нормализованному названию."""
        proc_low = (process_name or "").strip().lower()
        proc_key = self._clean_proc_key(proc_low)
        title_key = normalize_title_key(title)
        dir_key = str(Path(install_dir)).lower().rstrip("\\/") if install_dir else ""
        games = self.list_games()
        if app_id:
            for meta, prof in games:
                if meta.store == store and meta.app_id and meta.app_id.lower() == app_id.lower():
                    return meta, prof
        if dir_key:
            for meta, prof in games:
                if meta.install_dir and str(Path(meta.install_dir)).lower().rstrip("\\/") == dir_key:
                    return meta, prof
        if proc_low and proc_low != "game.exe":
            for meta, prof in games:
                if prof.process_name.lower() == proc_low or meta.process_name.lower() == proc_low:
                    return meta, prof
        keys_to_match = {k for k in (title_key, proc_key) if k and len(k) >= 4}
        if keys_to_match:
            for meta, prof in games:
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
    ) -> Optional[Tuple[GameMeta, GameProfile]]:
        """Обновляет привязку к магазину/путям существующей игры, сохраняя её профиль OCR, логи и метки."""
        pair = self.get_game(slug)
        if not pair:
            return None
        meta, prof = pair
        if item.get("title"):
            meta.title = str(item["title"]).strip()
        if item.get("store"):
            meta.store = str(item["store"]).strip()
        if item.get("app_id"):
            meta.app_id = str(item["app_id"]).strip()
        if item.get("install_dir"):
            meta.install_dir = str(item["install_dir"]).strip()
        if item.get("executable_path"):
            meta.executable_path = str(item["executable_path"]).strip()
        if item.get("launch_uri"):
            meta.launch_uri = str(item["launch_uri"]).strip()
        if int(item.get("size_bytes") or 0) > 0:
            meta.size_bytes = int(item["size_bytes"])
        if item.get("version"):
            meta.version = str(item["version"]).strip()
        if item.get("last_updated"):
            meta.last_updated = str(item["last_updated"]).strip()
        if float(item.get("store_playtime_sec") or 0.0) > 0:
            meta.store_playtime_sec = float(item["store_playtime_sec"])
        if (not prof.process_name or prof.process_name.lower() == "game.exe") and item.get("process_name"):
            prof.process_name = str(item["process_name"]).strip()
        return self.save_game(meta, prof)

    def save_game(self, meta: GameMeta, profile: GameProfile) -> Tuple[GameMeta, GameProfile]:
        gdir = self.game_dir(meta.slug)
        gdir.mkdir(parents=True, exist_ok=True)
        meta.process_name = profile.process_name
        if not profile.jsonl_log_file:
            profile.jsonl_log_file = str(gdir / "timeline.jsonl")
        if not profile.output_file:
            profile.output_file = str(gdir / "session_last.json")

        atomic_write_json(gdir / "meta.json", meta.to_dict())
        atomic_write_json(gdir / "profile.json", profile.to_dict())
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
        if not gdir.exists() or not gdir.is_dir():
            return False
        shutil.rmtree(gdir, ignore_errors=True)
        self._invalidate_game_cache(slug)
        return True

    def set_custom_cover(self, slug: str, image_path: str) -> Optional[GameMeta]:
        pair = self.get_game(slug)
        if not pair:
            return None
        meta, prof = pair
        src = Path(image_path)
        if not src.is_file():
            return None
        try:
            if src.stat().st_size > CUSTOM_COVER_MAX_BYTES:
                return None
            raw = src.read_bytes()
        except OSError:
            return None
        ext = _detect_image_ext(raw, strict=True)
        if not ext:
            return None
        assets_dir = self.game_dir(slug) / "assets"
        dest = assets_dir / f"hero{ext}"
        atomic_write_bytes(dest, raw)
        for old_ext in (".jpg", ".jpeg", ".png", ".webp"):
            if old_ext != ext:
                old_file = assets_dir / f"hero{old_ext}"
                if old_file.is_file():
                    try:
                        old_file.unlink()
                    except OSError:
                        pass
        meta.hero_image = f"assets/hero{ext}"
        meta.icon_image = meta.hero_image
        meta.custom_cover = True
        self.save_game(meta, prof)
        return meta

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

    # --- Ачивки (achievements.json внутри папки каждой игры) ---
    @staticmethod
    def _default_achievements_doc() -> Dict:
        return {
            "version": 1,
            "source_mode": "auto",
            "source_ref": None,
            "active_source": "",
            "active_source_label": "",
            "auto_progress": False,
            "synced_at": "",
            "note": "",
            "items": [],
        }

    def load_achievements(self, slug: str) -> Dict:
        path = self.game_dir(slug) / "achievements.json"
        base = self._default_achievements_doc()
        raw = _read_json_file_safe(path, backup_on_corrupt=True)
        if isinstance(raw, dict):
            base.update(raw)
            if not isinstance(base.get("items"), list):
                base["items"] = []
            return base
        return base

    def save_achievements(self, slug: str, doc: Dict) -> Dict:
        path = self.game_dir(slug) / "achievements.json"
        out = self._default_achievements_doc()
        out.update(doc or {})
        out["items"] = list(out.get("items") or [])
        atomic_write_json(path, out)
        return out

    def get_achievements_summary(self, slug: str) -> Dict:
        path = self.game_dir(slug) / "achievements.json"
        if not path.is_file():
            return {"unlocked": 0, "total": 0, "auto_progress": False, "active_source_label": ""}
        doc = self.load_achievements(slug)
        items = doc.get("items") or []
        unlocked = sum(1 for it in items if it.get("unlocked"))
        return {
            "unlocked": unlocked,
            "total": len(items),
            "auto_progress": bool(doc.get("auto_progress")),
            "active_source_label": str(doc.get("active_source_label") or ""),
        }

    @staticmethod
    def _merge_achievement_items(existing_items: List[Dict], fetched_items: List[Dict]) -> List[Dict]:
        """
        Объединяет существующие ачивки с обновлённым каталогом:
        - сохраняет ручной прогресс, заметки, тип/уверенность/счётчик и кэш иконки;
        - сохраняет пользовательские (custom: True) ачивки;
        - сохраняет уникальные импортированные (imported: True) ачивки, не дублируя совпавшие.
        """
        prev_by_id: Dict[str, Tuple[int, Dict]] = {}
        prev_by_name: Dict[str, Tuple[int, Dict]] = {}
        custom_items: List[Dict] = []
        imported_entries: List[Tuple[int, Dict]] = []

        for idx, it in enumerate(existing_items or []):
            if not isinstance(it, dict):
                continue
            if it.get("custom"):
                custom_items.append(dict(it))
                continue
            iid = str(it.get("id") or "").strip().lower()
            nm = str(it.get("name") or "").strip().lower()
            if iid and iid not in prev_by_id:
                prev_by_id[iid] = (idx, it)
            if nm and nm not in prev_by_name:
                prev_by_name[nm] = (idx, it)
            if it.get("imported"):
                imported_entries.append((idx, it))

        matched_existing_indices = set()
        merged: List[Dict] = []
        for raw in fetched_items or []:
            it = dict(raw)
            match = (
                prev_by_id.get(str(it.get("id") or "").strip().lower())
                or prev_by_name.get(str(it.get("name") or "").strip().lower())
            )
            prev = None
            if match is not None:
                prev_idx, prev = match
                matched_existing_indices.add(prev_idx)
            manual_u = bool(prev.get("manual_unlocked")) if prev else False
            auto_u = bool(it.get("auto_unlocked"))
            it["manual_unlocked"] = manual_u
            it["unlocked"] = bool(auto_u or manual_u)
            if not it.get("unlocked_at") and prev and prev.get("unlocked_at") and it["unlocked"]:
                it["unlocked_at"] = prev.get("unlocked_at", "")
            if not it.get("icon_local") and prev and prev.get("icon_local"):
                it["icon_local"] = prev.get("icon_local", "")
            if prev:
                if prev.get("imported") and not it.get("imported"):
                    it["imported"] = True
                for meta_key in ("ach_type", "confidence", "progress_current", "progress_target", "user_note"):
                    if meta_key in prev and meta_key not in it:
                        it[meta_key] = prev[meta_key]
            merged.append(it)

        for idx, imp_item in imported_entries:
            if idx not in matched_existing_indices:
                merged.append(dict(imp_item))
        merged.extend(custom_items)
        return merged

    def _cache_achievement_icons(self, slug: str, items: List[Dict]) -> int:
        return cache_achievement_icons(self.game_dir(slug), items)

    def sync_game_achievements(
        self,
        slug: str,
        source_mode: Optional[str] = None,
        source_ref: Optional[Dict] = None,
    ) -> Dict:
        pair = self.get_game(slug)
        if not pair:
            return {"ok": False, "message": "Игра не найдена"}
        meta, _ = pair
        doc = self.load_achievements(slug)

        if source_mode is not None:
            doc["source_mode"] = str(source_mode or "auto").strip().lower()
        if source_ref is not None:
            doc["source_ref"] = source_ref if source_ref else None
        elif source_mode == "auto":
            doc["source_ref"] = None

        mode = doc.get("source_mode") or "auto"
        ref = doc.get("source_ref") if isinstance(doc.get("source_ref"), dict) else {}

        fetched: List[Dict] = []
        auto_prog = False
        active_src = ""
        active_lbl = ""
        note = ""

        if mode == "manual":
            active_src = "manual"
            active_lbl = "Ручной список"
            auto_prog = False
            note = "Ручной режим — добавляйте и отмечайте ачивки самостоятельно."
            doc["active_source"] = active_src
            doc["active_source_label"] = active_lbl
            doc["auto_progress"] = False
            doc["synced_at"] = datetime.now().isoformat(timespec="seconds")
            doc["note"] = note
            saved = self.save_achievements(slug, doc)
            return {"ok": True, "data": saved, "message": note}

        if mode == "steam_local":
            aid = resolve_steam_app_id(meta, ref=ref, allow_search=False)
            fetched, auto_prog, note = load_steam_local_achievements(aid)
            active_src = "steam_local"
            active_lbl = "Steam (локальный кэш)"
        elif mode == "steam_web":
            aid = resolve_steam_app_id(meta, ref=ref, allow_search=True)
            fetched, note = fetch_steam_web_achievements(aid)
            auto_prog = False
            active_src = "steam_web"
            active_lbl = "Steam Community"
            if aid and not ref.get("app_id"):
                doc["source_ref"] = {"source": "steam_web", "app_id": aid, "title": meta.title}
        elif mode == "gog_local":
            fetched, auto_prog, note = load_gog_galaxy_achievements(meta)
            active_src = "gog_local"
            active_lbl = "GOG Galaxy (локальная БД)"
        elif mode == "epic_web":
            ep_id = str(ref.get("app_id") or "").strip()
            ep_slug = str(ref.get("slug") or "").strip()
            if not ep_id and not ep_slug and meta.title:
                ep_cands = search_epic_achievement_games(meta.title)
                if ep_cands:
                    ep_id = str(ep_cands[0].get("app_id") or "")
                    ep_slug = str(ep_cands[0].get("slug") or "")
            fetched, note = fetch_epic_web_achievements(ep_id or ep_slug, slug_hint=ep_slug)
            auto_prog = False
            active_src = "epic_web"
            active_lbl = "Epic Games Store"
            if (ep_id or ep_slug) and not ref.get("app_id"):
                doc["source_ref"] = {"source": "epic_web", "app_id": ep_id or ep_slug, "slug": ep_slug, "title": meta.title}
        elif mode == "retroachievements":
            ra_id = _parse_ra_game_id(str(ref.get("app_id") or ""))
            if not ra_id and meta.title:
                ra_cands = search_retroachievements_games(meta.title)
                if ra_cands:
                    ra_id = str(ra_cands[0].get("app_id") or "")
            fetched, note = fetch_retroachievements_web(ra_id)
            auto_prog = False
            active_src = "retroachievements"
            active_lbl = "RetroAchievements"
            if ra_id and not ref.get("app_id"):
                doc["source_ref"] = {"source": "retroachievements", "app_id": ra_id, "title": meta.title}
        else:
            if meta.store == "steam":
                aid = resolve_steam_app_id(meta, ref=ref, allow_search=False)
                if aid:
                    fetched, auto_prog, note = load_steam_local_achievements(aid)
                    if fetched:
                        active_src = "steam_local"
                        active_lbl = "Steam (локальный кэш)"
                    else:
                        fetched, note = fetch_steam_web_achievements(aid)
                        if fetched:
                            active_src = "steam_web"
                            active_lbl = "Steam Community"
                            auto_prog = False
            elif meta.store == "gog":
                fetched, auto_prog, note = load_gog_galaxy_achievements(meta)
                if fetched:
                    active_src = "gog_local"
                    active_lbl = "GOG Galaxy (локальная БД)"
                else:
                    aid = resolve_steam_app_id(meta, ref=ref, allow_search=True)
                    if aid:
                        fetched, note = fetch_steam_web_achievements(aid)
                        if fetched:
                            active_src = "steam_web"
                            active_lbl = "Steam Community"
                            auto_prog = False
            else:
                if meta.store == "epic" and meta.title:
                    ep_cands = search_epic_achievement_games(meta.title)
                    if ep_cands:
                        ep_id = str(ep_cands[0].get("app_id") or "")
                        ep_slug = str(ep_cands[0].get("slug") or "")
                        fetched, note = fetch_epic_web_achievements(ep_id or ep_slug, slug_hint=ep_slug)
                        if fetched:
                            active_src = "epic_web"
                            active_lbl = "Epic Games Store"
                            auto_prog = False
                if not fetched:
                    aid = resolve_steam_app_id(meta, ref=ref, allow_search=True)
                    if aid:
                        fetched, note = fetch_steam_web_achievements(aid)
                        if fetched:
                            active_src = "steam_web"
                            active_lbl = "Steam Community"
                            auto_prog = False

            if not fetched:
                active_src = "manual"
                active_lbl = "Ручной список"
                auto_prog = False
                if not note:
                    note = "Ачивки не найдены автоматически — выберите источник вручную или добавьте свои."

        if fetched:
            doc["items"] = self._merge_achievement_items(doc.get("items") or [], fetched)
        if doc.get("items"):
            self._cache_achievement_icons(slug, doc["items"])
        doc["active_source"] = active_src
        doc["active_source_label"] = active_lbl
        doc["auto_progress"] = auto_prog
        doc["synced_at"] = datetime.now().isoformat(timespec="seconds")
        doc["note"] = note
        saved = self.save_achievements(slug, doc)
        msg = f"Загружено ачивок: {len(saved['items'])} ({active_lbl})" if fetched else note
        return {"ok": True, "data": saved, "message": msg}

    def toggle_achievement(self, slug: str, ach_id: str, unlocked: Optional[bool] = None) -> Dict:
        doc = self.load_achievements(slug)
        found = False
        for it in doc.get("items") or []:
            if str(it.get("id") or "") == str(ach_id):
                new_val = (not bool(it.get("unlocked"))) if unlocked is None else bool(unlocked)
                it["manual_unlocked"] = new_val
                if not new_val:
                    it["auto_unlocked"] = False
                it["unlocked"] = new_val
                it["unlocked_at"] = datetime.now().isoformat(timespec="seconds") if new_val else ""
                found = True
                break
        if not found:
            return {"ok": False, "message": "Ачивка не найдена"}
        saved = self.save_achievements(slug, doc)
        return {"ok": True, "data": saved}

    _VALID_ACH_TYPES = VALID_ACH_TYPES
    _VALID_ACH_CONFIDENCES = VALID_ACH_CONFIDENCES

    def update_achievement_meta(
        self,
        slug: str,
        ach_id: str,
        ach_type: Optional[str] = None,
        confidence: Optional[str] = None,
        progress_current: Optional[int] = None,
        progress_target: Optional[int] = None,
        user_note: Optional[str] = None,
        auto_unlock_on_target: bool = False,
    ) -> Dict:
        doc = self.load_achievements(slug)
        found = False
        for it in doc.get("items") or []:
            if str(it.get("id") or "") == str(ach_id):
                if ach_type is not None:
                    t_val = str(ach_type).strip().lower()
                    if t_val not in self._VALID_ACH_TYPES:
                        return {"ok": False, "message": f"Недопустимый тип ачивки: {ach_type}"}
                    it["ach_type"] = t_val
                if confidence is not None:
                    c_val = str(confidence).strip().lower()
                    if c_val not in self._VALID_ACH_CONFIDENCES:
                        return {"ok": False, "message": f"Недопустимая уверенность: {confidence}"}
                    it["confidence"] = c_val
                if progress_target is not None:
                    it["progress_target"] = _clamp_ach_progress(progress_target)
                if progress_current is not None:
                    it["progress_current"] = _clamp_ach_progress(progress_current)
                if user_note is not None:
                    it["user_note"] = str(user_note).strip()[:300]
                if auto_unlock_on_target:
                    tgt_now = int(it.get("progress_target") or 0)
                    cur_now = int(it.get("progress_current") or 0)
                    if tgt_now > 0 and cur_now >= tgt_now and not it.get("unlocked"):
                        it["manual_unlocked"] = True
                        it["unlocked"] = True
                        it["unlocked_at"] = datetime.now().isoformat(timespec="seconds")
                        if not it.get("confidence"):
                            it["confidence"] = "certain"
                found = True
                break
        if not found:
            return {"ok": False, "message": "Ачивка не найдена"}
        saved = self.save_achievements(slug, doc)
        return {"ok": True, "data": saved}

    def add_custom_achievement(
        self,
        slug: str,
        name: str,
        description: str = "",
        ach_type: str = "",
        progress_target: int = 0,
    ) -> Dict:
        clean_name = str(name or "").strip()
        if not clean_name:
            return {"ok": False, "message": "Введите название ачивки"}
        t_val = str(ach_type or "").strip().lower()
        if t_val not in self._VALID_ACH_TYPES:
            t_val = ""
        tgt = _clamp_ach_progress(progress_target)
        doc = self.load_achievements(slug)
        items = list(doc.get("items") or [])
        item = make_achievement_item(
            ach_id=f"custom_{uuid.uuid4().hex[:8]}",
            name=clean_name,
            description=str(description or "").strip(),
            custom=True,
            ach_type=t_val,
            confidence="",
            progress_current=0,
            progress_target=tgt,
            user_note="",
        )
        items.append(item)
        doc["items"] = items
        if not doc.get("active_source"):
            doc["active_source"] = "manual"
            doc["active_source_label"] = "Ручной список"
        saved = self.save_achievements(slug, doc)
        return {"ok": True, "data": saved, "item": item}

    def delete_custom_achievement(self, slug: str, ach_id: str) -> Dict:
        doc = self.load_achievements(slug)
        before = len(doc.get("items") or [])
        doc["items"] = [it for it in (doc.get("items") or []) if not (str(it.get("id") or "") == str(ach_id) and it.get("custom"))]
        if len(doc["items"]) == before:
            return {"ok": False, "message": "Пользовательская ачивка не найдена"}
        saved = self.save_achievements(slug, doc)
        return {"ok": True, "data": saved}

    def import_achievements_data(
        self,
        slug: str,
        raw_text: str,
        filename: str = "",
        mode: str = "merge",
    ) -> Dict:
        if not self.get_game(slug):
            return {"ok": False, "message": "Игра не найдена в библиотеке.", "warnings": []}
        parsed = parse_achievements_import(raw_text, filename=filename)
        if not parsed.get("ok"):
            return {
                "ok": False,
                "message": parsed.get("error") or "Не удалось распознать файл ачивок.",
                "warnings": parsed.get("warnings") or [],
                "format": parsed.get("format") or "",
            }
        imported_items = parsed["items"]
        warnings = list(parsed.get("warnings") or [])
        fmt = str(parsed.get("format") or "Импорт")

        doc = self.load_achievements(slug)
        if str(mode or "merge").lower() == "replace":
            doc["items"] = imported_items
        else:
            doc["items"] = self._merge_achievement_items(doc.get("items") or [], imported_items)

        if doc.get("items"):
            self._cache_achievement_icons(slug, doc["items"])

        doc["active_source"] = "import_ta" if "trueachievements" in fmt.lower() else "import_file"
        doc["active_source_label"] = f"Импорт ({fmt})"
        doc["auto_progress"] = False
        doc["synced_at"] = datetime.now().isoformat(timespec="seconds")
        note_parts = [f"Импортировано ачивок: {len(imported_items)} ({fmt})"]
        if warnings:
            note_parts.append("Предупреждения: " + "; ".join(warnings[:2]))
        doc["note"] = " · ".join(note_parts)
        saved = self.save_achievements(slug, doc)

        msg = f"Импортировано ачивок: {len(imported_items)} ({fmt})."
        if warnings:
            msg += " " + " ".join(warnings[:2])
        return {
            "ok": True,
            "data": saved,
            "imported_count": len(imported_items),
            "warnings": warnings,
            "format": fmt,
            "message": msg,
        }

    def load_all_annotations(self) -> List[Dict]:
        all_anns: List[Dict] = []
        for meta, _ in self.list_games():
            for ann in self.load_annotations(meta.slug):
                item = dict(ann)
                item.setdefault("process", meta.process_name)
                item["slug"] = meta.slug
                all_anns.append(item)
        return all_anns

    # --- Запуск игры ---

    def launch_game(self, slug: str) -> Tuple[bool, str]:
        pair = self.get_game(slug)
        if not pair:
            return False, "Игра не найдена."
        meta, prof = pair
        try:
            if meta.launch_uri:
                if not is_safe_launch_uri(meta.launch_uri):
                    return False, f"Недопустимый URI запуска (разрешены только игровые схемы, например steam://): {meta.launch_uri}"
                if IS_WINDOWS:
                    os.startfile(meta.launch_uri)  # type: ignore[attr-defined]
                else:
                    return False, f"URI-запуск ({meta.launch_uri}) поддерживается только на Windows."
            elif meta.executable_path and Path(meta.executable_path).exists():
                cmd = [meta.executable_path]
                if meta.launch_args.strip():
                    try:
                        parsed_args = [
                            a[1:-1] if (len(a) >= 2 and a[0] == a[-1] and a[0] in ('"', "'")) else a
                            for a in shlex.split(meta.launch_args.strip(), posix=False)
                        ]
                    except ValueError:
                        parsed_args = meta.launch_args.strip().split()
                    cmd.extend(parsed_args)
                cwd = meta.install_dir if (meta.install_dir and Path(meta.install_dir).exists()) else str(Path(meta.executable_path).parent)
                subprocess.Popen(cmd, cwd=cwd)
            else:
                return False, "Не указан путь к .exe или URI запуска. Укажите .exe в настройках игры."

            meta.last_played = datetime.now().isoformat(timespec="seconds")
            self.save_game(meta, prof)
            return True, f"Запускаю «{meta.title}»..."
        except (OSError, ValueError) as e:
            return False, f"Ошибка запуска: {e}"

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

    def import_backup_zip(self, src_path: Path, mode: str = "merge") -> Dict:
        try:
            return _backup_import_zip(
                self.base_dir,
                self.games_dir,
                self.app_config_path,
                src_path,
                mode=mode,
                export_fn=self.export_backup_zip,
                max_archive_bytes=self.BACKUP_MAX_ARCHIVE_BYTES,
                max_entry_bytes=self.BACKUP_MAX_ENTRY_BYTES,
                max_total_uncompressed_bytes=self.BACKUP_MAX_TOTAL_UNCOMPRESSED_BYTES,
                max_entries=self.BACKUP_MAX_ENTRIES,
            )
        finally:
            self._invalidate_game_cache()

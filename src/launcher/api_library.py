"""Доменный миксин LauncherApi: библиотека игр, сканеры, профили, метаданные, обложки, запуск/закрытие."""

from __future__ import annotations

import copy
import json
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Dict, List, Optional

from launcher.api_helpers import (
    PROFILE_JSON_MAX_BYTES,
    annotate_scanned_games,
    api_err,
    api_ok,
    apply_scanned_games,
    effective_store_playtime_sec,
    open_file_dialog,
    save_file_dialog,
)
from launcher.runtime import boot_log, open_path_in_os, send_win32_wm_close
from library.metadata import (
    _title_match_score,
    apply_hltb_only_candidate,
    apply_selected_candidate,
    fetch_and_cache_metadata,
    search_hltb_candidates,
    search_metadata_candidates,
)
from library.models import is_safe_launch_uri, slugify
from library.network import INTEGRATION_HEALTH, is_offline_mode
from library.scanners import (
    _pick_newer_version,
    enrich_local_game_info,
    normalize_title_key,
    resolve_game_install_dir,
    scan_all_stores,
    scan_epic_games,
    scan_gog_games,
    scan_steam_games,
)
from tracker.capture import IS_WINDOWS
from tracker.io_utils import atomic_write_json
from tracker.models import parse_imported_profile_json

__all__ = ["LibraryApiMixin"]


class LibraryApiMixin:
    def _set_scan_progress(
        self,
        *,
        active: bool,
        phase: str,
        current: int = 0,
        total: int = 0,
        percent: Optional[int] = None,
        message: str = "",
        detail: str = "",
        result: Optional[Dict[str, Any]] = None,
    ) -> None:
        if percent is None:
            pct = int(round((current / total) * 100)) if total > 0 else 0
        else:
            pct = int(percent)
        with self._lock:
            self._scan_job = {
                "active": bool(active),
                "phase": phase,
                "current": int(current),
                "total": int(total),
                "percent": max(0, min(100, pct)),
                "message": message,
                "detail": detail,
                "result": result,
            }

    def scan_installed_games(self) -> Dict[str, Any]:
        diag: List[str] = []
        scanned = scan_all_stores(debug_log=diag)
        for line in diag:
            boot_log(f"[SCAN] {line}")
        return api_ok(games=annotate_scanned_games(self._lib, scanned))

    def add_scanned_games(self, selected: List[Dict[str, Any]], fetch_covers: bool = True) -> Dict[str, Any]:
        _added, _updated, msg = apply_scanned_games(self._lib, list(selected or []), fetch_covers=fetch_covers)
        self._games_dirty = True
        self._reload_history_totals()
        return api_ok(message=msg)

    def get_scan_progress(self) -> Dict[str, Any]:
        with self._lock:
            return api_ok(**dict(self._scan_job))

    def start_scan_installed_games(self) -> Dict[str, Any]:
        with self._lock:
            if self._scan_job.get("active"):
                return api_err("Сканирование или импорт уже выполняется.")
        self._set_scan_progress(
            active=True,
            phase="scanning",
            current=0,
            total=4,
            percent=8,
            message="Сканирую Steam...",
            detail="Поиск библиотек и манифестов appmanifest_*.acf",
        )

        def _worker() -> None:
            try:
                diag: List[str] = []
                steam_games = scan_steam_games()
                self._set_scan_progress(
                    active=True,
                    phase="scanning",
                    current=1,
                    total=4,
                    percent=32,
                    message="Сканирую Epic Games...",
                    detail=f"Steam: найдено {len(steam_games)}. Читаю манифесты и размеры Epic...",
                )
                epic_games = scan_epic_games(debug_log=diag)
                self._set_scan_progress(
                    active=True,
                    phase="scanning",
                    current=2,
                    total=4,
                    percent=68,
                    message="Сканирую GOG...",
                    detail=f"Steam: {len(steam_games)}, Epic: {len(epic_games)}",
                )
                gog_games = scan_gog_games()
                for line in diag:
                    boot_log(f"[SCAN] {line}")

                scanned = list(steam_games) + list(epic_games) + list(gog_games)
                scanned.sort(key=lambda g: g.title.lower())

                self._set_scan_progress(
                    active=True,
                    phase="scanning",
                    current=3,
                    total=4,
                    percent=88,
                    message="Сопоставляю с библиотекой...",
                    detail=f"Найдено игр: {len(scanned)}",
                )
                out = annotate_scanned_games(self._lib, scanned)
                self._set_scan_progress(
                    active=False,
                    phase="scan_done",
                    current=4,
                    total=4,
                    percent=100,
                    message=f"Сканирование завершено: найдено {len(out)}",
                    detail="",
                    result={"games": out},
                )
            except Exception as e:
                boot_log(f"[SCAN] ERROR: {traceback.format_exc()}")
                self._set_scan_progress(
                    active=False,
                    phase="error",
                    percent=0,
                    message=f"Ошибка сканирования: {e}",
                )

        threading.Thread(target=_worker, daemon=True).start()
        return api_ok()

    def start_add_scanned_games(self, selected: List[Dict[str, Any]], fetch_covers: bool = True) -> Dict[str, Any]:
        items = list(selected or [])
        if not items:
            return api_ok(message="Ничего не выбрано.")
        with self._lock:
            if self._scan_job.get("active"):
                return api_err("Операция уже выполняется.")
        total = len(items)
        self._set_scan_progress(
            active=True,
            phase="importing",
            current=0,
            total=total,
            percent=2,
            message=f"Подготовка ({total} игр)...",
            detail="",
        )

        def _worker() -> None:
            try:
                def _on_item(idx: int, tot: int, title_lbl: str) -> None:
                    base_pct = int(((idx - 1) / tot) * 100)
                    self._set_scan_progress(
                        active=True,
                        phase="importing",
                        current=idx,
                        total=tot,
                        percent=max(3, base_pct),
                        message=f"Обработка ({idx}/{tot}): {title_lbl}",
                        detail="Сохраняю профиль и привязку к магазину...",
                    )

                def _on_cover(idx: int, tot: int, title_lbl: str) -> None:
                    mid_pct = int(((idx - 0.5) / tot) * 100)
                    self._set_scan_progress(
                        active=True,
                        phase="importing",
                        current=idx,
                        total=tot,
                        percent=max(5, mid_pct),
                        message=f"Загружаю метаданные ({idx}/{tot}): {title_lbl}",
                        detail="Запросы: Steam, Epic, GOG, Wikipedia, HLTB и HD-обложки...",
                    )

                _added, _updated, msg = apply_scanned_games(
                    self._lib,
                    items,
                    fetch_covers=fetch_covers,
                    on_item_start=_on_item,
                    on_cover_start=_on_cover,
                )
                self._games_dirty = True
                self._reload_history_totals()
                self._set_scan_progress(
                    active=False,
                    phase="import_done",
                    current=total,
                    total=total,
                    percent=100,
                    message=msg,
                    detail="",
                    result=api_ok(message=msg),
                )
            except Exception as e:
                boot_log(f"[IMPORT] ERROR: {traceback.format_exc()}")
                self._set_scan_progress(
                    active=False,
                    phase="error",
                    percent=0,
                    message=f"Ошибка импорта: {e}",
                )

        threading.Thread(target=_worker, daemon=True).start()
        return api_ok()

    def pick_exe_file(self) -> Dict[str, Any]:
        p = open_file_dialog(
            self._window,
            self._webview,
            ("Исполняемые файлы (*.exe)", "Все файлы (*.*)"),
        )
        if p is None:
            return api_err(cancelled=True)
        return api_ok(path=str(p), process_name=p.name, stem=p.stem)

    def search_game_candidates(self, title: str) -> Dict[str, Any]:
        q = str(title or "").strip()
        if not q:
            return api_err("Введите название игры для поиска.", candidates=[])
        return api_ok(candidates=search_metadata_candidates(q))

    def search_hltb_candidates(self, title: str) -> Dict[str, Any]:
        q = str(title or "").strip()
        if not q:
            return api_err("Введите название игры для поиска в HLTB.", candidates=[])
        return api_ok(candidates=search_hltb_candidates(q))

    def add_manual_game(
        self,
        title: str,
        exe_path: str,
        process_name: str,
        launch_args: str = "",
        fetch_cover: bool = True,
        selected_candidate: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        clean_exe = str(exe_path or "").strip().strip('"').strip("'").strip()
        proc = (process_name or (Path(clean_exe).name if clean_exe else "") or f"{slugify(title)}.exe").strip()

        matched_store_game = None
        if not clean_exe:
            try:
                t_norm = normalize_title_key(title or Path(proc).stem)
                p_low = proc.lower()
                for sg in scan_all_stores():
                    if (sg.process_name and sg.process_name.lower() == p_low) or (
                        t_norm and _title_match_score(title or Path(proc).stem, sg.title) >= 0.88
                    ):
                        matched_store_game = sg
                        if sg.executable_path:
                            clean_exe = sg.executable_path
                        break
            except Exception as e:
                boot_log(f"[ADD_MANUAL] store lookup failed for {title!r}: {e}")
        if not clean_exe and proc:
            try:
                import psutil
                p_low = proc.lower()
                for pr in psutil.process_iter(["name", "exe"]):
                    if (pr.info.get("name") or "").lower() == p_low and pr.info.get("exe"):
                        clean_exe = str(pr.info["exe"]).strip()
                        break
            except (ImportError, OSError):
                pass

        smart_dir = ""
        if matched_store_game and matched_store_game.install_dir:
            smart_dir = matched_store_game.install_dir
        elif clean_exe:
            smart_dir = resolve_game_install_dir(clean_exe)

        meta, prof = self._lib.add_game(
            title=title or Path(proc).stem,
            process_name=proc,
            store=matched_store_game.store if matched_store_game else "manual",
            app_id=matched_store_game.app_id if matched_store_game else "",
            executable_path=clean_exe,
            install_dir=smart_dir,
            launch_uri=matched_store_game.launch_uri if matched_store_game else "",
            launch_args=launch_args.strip(),
            size_bytes=matched_store_game.size_bytes if matched_store_game else 0,
            version=matched_store_game.version if matched_store_game else "",
            last_updated=matched_store_game.last_updated if matched_store_game else "",
        )
        local_changed, _ = enrich_local_game_info(meta, fill_dev_from_pe=not fetch_cover)
        if fetch_cover:
            if isinstance(selected_candidate, dict) and selected_candidate.get("source"):
                updated_meta, ok, _ = apply_selected_candidate(meta, self._lib.game_dir(meta.slug), selected_candidate)
            else:
                updated_meta, ok, _ = fetch_and_cache_metadata(meta, self._lib.game_dir(meta.slug))
            if ok or local_changed:
                self._lib.save_game(updated_meta, prof)
        elif local_changed:
            self._lib.save_game(meta, prof)
        self._games_dirty = True
        self._reload_history_totals(meta.slug)
        return api_ok(slug=meta.slug, message=f"Игра «{meta.title}» добавлена.")

    def save_game_settings(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        slug = payload.get("slug", "")
        pair = self._lib.get_game(slug)
        if not pair:
            return api_err("Игра не найдена.")
        meta, prof = pair

        m_in = payload.get("meta") or {}
        if "launch_uri" in m_in:
            new_uri = str(m_in["launch_uri"] or "").strip()
            if new_uri and not is_safe_launch_uri(new_uri):
                return api_err("Недопустимый launch_uri (разрешены только игровые схемы: steam://, com.epicgames.launcher://, goggalaxy:// и т. п.).")
            meta.launch_uri = new_uri
        if m_in.get("title"):
            meta.title = str(m_in["title"]).strip()
        exe_changed = False
        if "executable_path" in m_in:
            new_exe = str(m_in["executable_path"]).strip().strip('"').strip("'").strip()
            if new_exe != meta.executable_path:
                meta.executable_path = new_exe
                exe_changed = True
                if new_exe:
                    meta.install_dir = resolve_game_install_dir(new_exe, "")
        if "developer" in m_in:
            meta.developer = str(m_in["developer"] or "").strip()
        if "publisher" in m_in:
            meta.publisher = str(m_in["publisher"] or "").strip()
        if "release_date" in m_in:
            meta.release_date = str(m_in["release_date"] or "").strip()[:32]
        if "version" in m_in:
            meta.version = str(m_in["version"] or "").strip()[:48]
        if "description" in m_in:
            meta.description = str(m_in["description"] or "").strip()[:1200]
        if "genres" in m_in:
            raw_g = m_in["genres"]
            if isinstance(raw_g, list):
                meta.genres = [str(x).strip() for x in raw_g if str(x).strip()][:8]
            elif isinstance(raw_g, str):
                meta.genres = [x.strip() for x in raw_g.split(",") if x.strip()][:8]
        for hk in ("hltb_main_hours", "hltb_extra_hours", "hltb_complete_hours"):
            if hk in m_in:
                try:
                    setattr(meta, hk, round(max(0.0, float(m_in[hk] or 0)), 1))
                except (TypeError, ValueError):
                    pass

        p_in = payload.get("profile") or {}
        merged_json = json.dumps(p_in, ensure_ascii=False)
        new_prof, warns = parse_imported_profile_json(
            merged_json,
            process_override=p_in.get("process_name") or prof.process_name,
            existing_profile=prof,
        )
        if meta.executable_path and (exe_changed or meta.size_bytes <= 0 or not meta.last_updated or not meta.version):
            enrich_local_game_info(meta, fill_dev_from_pe=False)
        self._lib.save_game(meta, new_prof)
        with self._lock:
            if slug in self._trackers:
                self._trackers[slug].update_profile(copy.deepcopy(new_prof))
        self._games_dirty = True
        self._reload_history_totals(slug)
        msg = f"Профиль «{meta.title}» сохранён."
        if warns:
            msg += f" ({warns[0]})"
        return api_ok(message=msg)

    def read_json_file_dialog(self) -> Dict[str, Any]:
        src_path = open_file_dialog(
            self._window,
            self._webview,
            ("JSON файлы (*.json)", "Текстовые файлы (*.txt;*.md)", "Все файлы (*.*)"),
        )
        if src_path is None:
            return api_err(cancelled=True)
        try:
            size_b = src_path.stat().st_size
            if size_b > PROFILE_JSON_MAX_BYTES:
                msg = f"Файл «{src_path.name}» слишком большой (лимит — {PROFILE_JSON_MAX_BYTES // (1024 * 1024)} МБ)."
                return api_err(msg, error=msg)
            return api_ok(content=src_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError) as e:
            return api_err(str(e), error=str(e))

    def import_profile_json(self, raw_text: str, target_slug: str = "", merge_defaults: bool = False) -> Dict[str, Any]:
        existing_pair = self._lib.get_game(target_slug) if target_slug else None
        existing_prof = existing_pair[1] if existing_pair else None
        override_proc = existing_prof.process_name if existing_prof else None
        try:
            prof, warns = parse_imported_profile_json(
                raw_text,
                process_override=override_proc,
                existing_profile=existing_prof,
                merge_default_keywords=bool(merge_defaults),
            )
        except Exception as e:
            return api_err(str(e))

        if existing_pair:
            meta, _ = existing_pair
            self._lib.save_game(meta, prof)
            slug = meta.slug
            action = "обновлён"
        else:
            found = self._lib.find_by_process(prof.process_name)
            if found:
                meta, old_prof = found
                prof, warns = parse_imported_profile_json(
                    raw_text,
                    existing_profile=old_prof,
                    merge_default_keywords=bool(merge_defaults),
                )
                self._lib.save_game(meta, prof)
                slug = meta.slug
                action = "обновлён"
            else:
                meta, prof = self._lib.add_game(
                    title=Path(prof.process_name).stem,
                    process_name=prof.process_name,
                    store="manual",
                    profile=prof,
                )
                slug = meta.slug
                action = "добавлен"

        with self._lock:
            if slug in self._trackers:
                self._trackers[slug].update_profile(copy.deepcopy(prof))
        self._games_dirty = True
        self._reload_history_totals(slug)
        msg = f"Профиль «{prof.process_name}» {action}."
        if warns:
            msg += " Замечания: " + "; ".join(warns[:2])
        return api_ok(slug=slug, message=msg)

    def export_profile_json(self, slug: str) -> Dict[str, Any]:
        pair = self._lib.get_game(slug)
        if not pair or not self._window or self._webview is None:
            return api_err("Игра не найдена.")
        _meta, prof = pair
        out_path = save_file_dialog(
            self._window,
            self._webview,
            f"profile_{slug}.json",
            ("JSON файлы (*.json)", "Все файлы (*.*)"),
        )
        if out_path is None:
            return api_err(cancelled=True)
        payload = prof.to_dict()
        payload["jsonl_log_file"] = ""
        payload["output_file"] = ""
        try:
            atomic_write_json(out_path, payload, indent=2)
        except OSError as e:
            return api_err(f"Не удалось сохранить профиль: {e}")
        return api_ok(message=f"Профиль экспортирован в {out_path.name}")

    def fetch_game_metadata(
        self,
        slug: str,
        selected_candidate: Optional[Dict[str, Any]] = None,
        force_cover: bool = False,
    ) -> Dict[str, Any]:
        """Обновляет локальный манифест магазина и онлайн-метаданные/обложки игры."""
        pair = self._lib.get_game(slug)
        if not pair:
            return api_err("Игра не найдена.")
        meta, prof = pair
        local_updated = False

        try:
            if meta.store == "steam":
                scanned = scan_steam_games()
            elif meta.store == "epic":
                scanned = scan_epic_games()
            elif meta.store == "gog":
                scanned = scan_gog_games()
            else:
                scanned = scan_all_stores()

            matched_sg = None
            for sg in scanned:
                m_pair = self._lib.find_matching_game(sg.store, sg.app_id, sg.process_name, sg.title, sg.install_dir)
                if m_pair and m_pair[0].slug == slug:
                    matched_sg = sg
                    break

            if matched_sg is not None:
                if matched_sg.version:
                    meta.version = _pick_newer_version(
                        meta.version, matched_sg.version, prefer_candidate_if_incomparable=True
                    )
                if matched_sg.size_bytes > 0:
                    meta.size_bytes = matched_sg.size_bytes
                if matched_sg.last_updated:
                    meta.last_updated = matched_sg.last_updated
                if matched_sg.install_dir:
                    meta.install_dir = matched_sg.install_dir
                if matched_sg.executable_path:
                    meta.executable_path = matched_sg.executable_path
                if matched_sg.launch_uri:
                    meta.launch_uri = matched_sg.launch_uri
                if matched_sg.store and meta.store == "manual":
                    meta.store = matched_sg.store
                if matched_sg.app_id and not meta.app_id:
                    meta.app_id = matched_sg.app_id
                if matched_sg.store_playtime_sec > 0:
                    comb = self._combined_totals(slug)
                    cur_eff = effective_store_playtime_sec(meta, comb.get("launched_sec", 0.0))
                    if matched_sg.store_playtime_sec >= cur_eff:
                        meta.store_playtime_sec = float(matched_sg.store_playtime_sec)
                        meta.store_playtime_anchor_sec = float(comb.get("launched_sec", 0.0))
                local_updated = True
        except Exception as e:
            boot_log(f"[REFRESH] local scan error for {slug}: {e}")

        if isinstance(selected_candidate, dict) and selected_candidate.get("mode") == "hltb_only":
            updated, ok, msg = apply_hltb_only_candidate(meta, selected_candidate)
            if ok:
                self._lib.save_game(updated, prof)
                self._games_dirty = True
            return {"ok": ok, "message": msg}

        fc = bool(force_cover) or (isinstance(selected_candidate, dict) and bool(selected_candidate.get("force_cover")))
        if isinstance(selected_candidate, dict) and selected_candidate.get("source") == "__auto__":
            meta.metadata_source_ref = {}
            updated, ok, msg = fetch_and_cache_metadata(meta, self._lib.game_dir(slug), force_cover=fc)
        elif isinstance(selected_candidate, dict) and selected_candidate.get("source"):
            updated, ok, msg = apply_selected_candidate(meta, self._lib.game_dir(slug), selected_candidate, force_cover=fc)
        elif isinstance(meta.metadata_source_ref, dict) and meta.metadata_source_ref.get("source"):
            updated, ok, msg = apply_selected_candidate(meta, self._lib.game_dir(slug), meta.metadata_source_ref, force_cover=fc)
        else:
            updated, ok, msg = fetch_and_cache_metadata(meta, self._lib.game_dir(slug), force_cover=fc)

        loc_changed, _ = enrich_local_game_info(updated, fill_dev_from_pe=True)
        if ok or local_updated or loc_changed:
            self._lib.save_game(updated, prof)
            self._games_dirty = True
            if not ok and (local_updated or loc_changed):
                msg = f"«{updated.title}»: локальные данные (версия/размер/дата) обновлены."
                ok = True
        return {"ok": ok, "message": msg}

    def pick_cover_image(self, slug: str) -> Dict[str, Any]:
        src = open_file_dialog(
            self._window,
            self._webview,
            ("Изображения (*.jpg;*.jpeg;*.png;*.webp)", "Все файлы (*.*)"),
        )
        if src is None:
            return api_err(cancelled=True)
        updated = self._lib.set_custom_cover(slug, str(src))
        if not updated:
            return api_err("Не удалось установить обложку.")
        self._games_dirty = True
        return api_ok(message="Своя обложка установлена (защищена от перезаписи при обновлении данных).")

    def reset_custom_cover(self, slug: str) -> Dict[str, Any]:
        pair = self._lib.get_game(slug)
        if not pair:
            return api_err("Игра не найдена.")
        meta, prof = pair
        meta.custom_cover = False
        self._lib.save_game(meta, prof)
        return self.fetch_game_metadata(slug, force_cover=True)

    def open_game_folder(self, slug: str) -> Dict[str, Any]:
        try:
            gdir = self._lib.game_dir(slug)
        except ValueError:
            return api_err("Некорректный идентификатор игры.")
        if not gdir.exists():
            return api_err("Папка игры не найдена.")
        try:
            open_path_in_os(gdir)
        except OSError as e:
            return api_err(f"Не удалось открыть папку: {e}")
        return api_ok()

    def open_install_folder(self, slug: str) -> Dict[str, Any]:
        pair = self._lib.get_game(slug)
        if not pair:
            return api_err("Игра не найдена.")
        meta, _ = pair
        target_dir: Optional[Path] = None
        if meta.install_dir:
            p = Path(meta.install_dir)
            if p.exists() and p.is_dir():
                target_dir = p
        if target_dir is None and meta.executable_path:
            p = Path(meta.executable_path).parent
            if p.exists() and p.is_dir():
                target_dir = p
        if target_dir is None:
            return api_err("Папка установки игры не указана или не найдена.")
        try:
            open_path_in_os(target_dir)
        except OSError as e:
            return api_err(f"Не удалось открыть папку: {e}")
        return api_ok()

    def toggle_favorite(self, slug: str) -> Dict[str, Any]:
        pair = self._lib.get_game(slug)
        if not pair:
            return api_err("Игра не найдена.")
        meta, prof = pair
        meta.favorite = not meta.favorite
        self._lib.save_game(meta, prof)
        return api_ok(favorite=meta.favorite)

    def toggle_completed(self, slug: str) -> Dict[str, Any]:
        pair = self._lib.get_game(slug)
        if not pair:
            return api_err("Игра не найдена.")
        meta, prof = pair
        meta.completed = not bool(meta.completed)
        self._lib.save_game(meta, prof)
        return api_ok(
            completed=meta.completed,
            message="Отмечена как завершённая." if meta.completed else "Отметка о завершении снята.",
        )

    def set_game_review(self, slug: str, rating: Any, review: str, completed: bool) -> Dict[str, Any]:
        pair = self._lib.get_game(slug)
        if not pair:
            return api_err("Игра не найдена.")
        meta, prof = pair
        parsed_rating = None
        if rating is not None and str(rating).strip() != "":
            try:
                rv = round(float(str(rating).replace(",", ".")), 1)
                if rv < 0.1 or rv > 10.0:
                    return api_err("Оценка должна быть от 0.1 до 10.0.")
                parsed_rating = rv
            except (TypeError, ValueError):
                return api_err("Некорректный формат оценки (ожидается число от 0.1 до 10.0).")
        meta.rating = parsed_rating
        meta.review = str(review or "").strip()
        meta.completed = bool(completed)
        self._lib.save_game(meta, prof)
        return api_ok(
            rating=meta.rating,
            review=meta.review,
            completed=meta.completed,
            message="Оценка и отзыв сохранены.",
        )

    def set_store_playtime(self, slug: str, seconds: float) -> Dict[str, Any]:
        pair = self._lib.get_game(slug)
        if not pair:
            return api_err("Игра не найдена.")
        meta, prof = pair
        try:
            sec = max(0.0, float(seconds or 0.0))
        except (TypeError, ValueError):
            sec = 0.0
        comb = self._combined_totals(slug)
        meta.store_playtime_sec = sec
        meta.store_playtime_anchor_sec = float(comb.get("launched_sec", 0.0)) if sec > 0 else 0.0
        self._lib.save_game(meta, prof)
        return api_ok(store_playtime_sec=sec, message="Время в магазине сохранено.")

    def delete_game(self, slug: str) -> Dict[str, Any]:
        with self._lock:
            tr = self._trackers.pop(slug, None)
        if tr is not None:
            try:
                tr.finalize()
            except Exception as e:
                boot_log(f"[DELETE_GAME] finalize error for {slug}: {e}")
        ok = self._lib.delete_game(slug)
        self._games_dirty = True
        self._reload_history_totals(slug)
        return {"ok": ok, "message": "Игра удалена." if ok else "Не удалось удалить игру."}

    def launch_game(self, slug: str) -> Dict[str, Any]:
        ok, msg = self._lib.launch_game(slug)
        if ok and not self._tracking_running:
            res = self._start_tracking_internal(auto_started=True)
            if res.get("ok"):
                msg += " Трекинг запущен автоматически (выключится после закрытия игр)."
        elif ok and self._tracking_running and self._tracking_auto_started:
            self._tracker_ctrl.auto_start_ts = time.monotonic()
        return {"ok": ok, "message": msg}

    def close_game(self, slug: str, force: bool = False) -> Dict[str, Any]:
        pair = self._lib.get_game(slug)
        if not pair:
            return api_err("Игра не найдена.")
        meta, prof = pair
        target = prof.process_name.lower()
        try:
            import psutil
            matched = [
                p for p in psutil.process_iter(["pid", "name"])
                if (p.info.get("name") or "").lower() == target
            ]
            if not matched:
                self._tracker_ctrl.invalidate_procs_cache()
                return api_err(f"Процесс {prof.process_name} уже не запущен.")

            if not force:
                if IS_WINDOWS:
                    send_win32_wm_close({p.pid for p in matched})
                else:
                    for p in matched:
                        try:
                            p.terminate()
                        except (psutil.Error, OSError):
                            pass
                _, alive = psutil.wait_procs(matched, timeout=5.0)
                self._tracker_ctrl.invalidate_procs_cache()
                if not alive:
                    return api_ok(still_running=False, message=f"Игра «{meta.title}» корректно закрыта.")
                return api_err(
                    f"«{meta.title}» не закрылась за 5 сек (возможно, открыто окно подтверждения сохранения).",
                    still_running=True,
                )

            for p in matched:
                try:
                    p.terminate()
                except (psutil.Error, OSError):
                    pass
            _, alive = psutil.wait_procs(matched, timeout=3.0)
            for p in alive:
                try:
                    p.kill()
                except (psutil.Error, OSError):
                    pass
            self._tracker_ctrl.invalidate_procs_cache()
            return api_ok(still_running=False, message=f"Игра «{meta.title}» принудительно завершена.")
        except Exception as e:
            self._tracker_ctrl.invalidate_procs_cache()
            return api_err(f"Не удалось закрыть игру: {e}")


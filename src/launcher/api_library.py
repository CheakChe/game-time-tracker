"""Доменный миксин LauncherApi: библиотека игр, профили, метаданные, обложки, запуск/закрытие."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from launcher.api_helpers import (
    build_llm_profile_prompt,
    copy_text_to_clipboard,
    PROFILE_JSON_MAX_BYTES,
    api_err,
    api_from_result,
    api_ok,
    apply_meta_settings_update,
    close_game_processes,
    merge_local_scan_into_meta,
    open_file_dialog,
    require_valid_slug,
    validate_api_slug,
    save_file_dialog,
    validate_dialog_path,
)
from launcher.process_match import build_tracker_profile
from launcher.runtime import boot_log, open_path_in_os
from library.controls import detect_game_controls as _detect_game_controls
from library.metadata import (
    _title_match_score,
    apply_hltb_only_candidate,
    apply_selected_candidate,
    fetch_and_cache_metadata,
    search_hltb_candidates,
    search_media_candidates,
    search_metadata_candidates,
)
from library.models import (
    is_safe_launch_uri,
    is_safe_local_dir_path,
    is_safe_local_executable_path,
    normalize_tags,
    slugify,
    sync_play_status_and_completed,
)
from library.scanners import (
    enrich_local_game_info,
    get_store_scanner,
    normalize_title_key,
    resolve_game_install_dir,
    scan_all_stores,
)
from tracker.debug_log import SESSION_DEBUG_LOG_FILENAME
from tracker.platform_gate import IS_MACOS
from tracker.io_utils import atomic_write_json, has_symlink_in_path, read_text_bounded
from tracker.models import parse_imported_profile_json, sanitize_profile_dict
from tracker.ocr_sandbox import run_ocr_sandbox

__all__ = ["LibraryApiMixin"]


class LibraryApiMixin:
    def pick_exe_file(self) -> Dict[str, Any]:
        win_err = self._require_window()
        if win_err:
            return win_err
        file_types = (
            ("Исполняемый файл (*.app)", "Все файлы (*.*)")
            if IS_MACOS
            else ("Исполняемый файл (*.exe)", "Все файлы (*.*)")
        )
        p = open_file_dialog(
            self._window,
            self._webview,
            file_types,
        )
        if p is None:
            return api_err(cancelled=True)
        if (path_err := validate_dialog_path(
            p,
            message="Недопустимый путь к исполняемому файлу (UNC-пути и символические ссылки запрещены).",
        )):
            return path_err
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
        if (maint_err := self._reject_if_maintenance()):
            return maint_err
        clean_exe = str(exe_path or "").strip().strip('"').strip("'").strip()
        if clean_exe and not is_safe_local_executable_path(clean_exe):
            return api_err(
                "Недопустимый путь к исполняемому файлу (сетевые UNC-пути, скрипты и системные интерпретаторы запрещены)."
            )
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
        if clean_exe and not is_safe_local_executable_path(clean_exe):
            clean_exe = ""

        smart_dir = ""
        if matched_store_game and matched_store_game.install_dir:
            smart_dir = matched_store_game.install_dir
        elif clean_exe:
            smart_dir = resolve_game_install_dir(clean_exe)
        if smart_dir and not is_safe_local_dir_path(smart_dir):
            smart_dir = ""

        raw_launch_uri = matched_store_game.launch_uri if matched_store_game else ""
        safe_launch_uri = raw_launch_uri if (raw_launch_uri and is_safe_launch_uri(raw_launch_uri)) else ""

        meta, prof = self._lib.add_game(
            title=title or Path(proc).stem,
            process_name=proc,
            store=matched_store_game.store if matched_store_game else "manual",
            app_id=matched_store_game.app_id if matched_store_game else "",
            executable_path=clean_exe,
            install_dir=smart_dir,
            launch_uri=safe_launch_uri,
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
        self._invalidate_game_caches(meta.slug)
        self._reload_history_totals(meta.slug)
        return api_ok(slug=meta.slug, message=f"Игра «{meta.title}» добавлена.")

    @require_valid_slug("payload", payload_key="slug")
    def save_game_settings(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if (maint_err := self._reject_if_maintenance()):
            return maint_err
        slug = str(payload.get("slug") or "")
        pair, err = self._require_game(slug)
        if err:
            return err
        meta, prof = pair

        m_in = payload.get("meta") or {}
        exe_changed, meta_err = apply_meta_settings_update(meta, m_in)
        if meta_err is not None:
            return meta_err

        p_in = payload.get("profile") or {}
        merged_json = json.dumps(p_in, ensure_ascii=False)
        try:
            new_prof, warns = parse_imported_profile_json(
                merged_json,
                process_override=p_in.get("process_name") or prof.process_name,
                existing_profile=prof,
            )
        except ValueError as e:
            msg = str(e)
            code = "import_limit_exceeded" if ("лимит" in msg.lower() or "глубин" in msg.lower()) else "invalid_profile"
            return api_err(msg, code=code)
        if meta.executable_path and (exe_changed or meta.size_bytes <= 0 or not meta.last_updated or not meta.version):
            enrich_local_game_info(meta, fill_dev_from_pe=False)
        self._lib.save_game(meta, new_prof)
        with self._lock:
            if slug in self._trackers:
                self._trackers[slug].update_profile(build_tracker_profile(meta, new_prof, fresh=True))
        self._games_dirty = True
        self._invalidate_game_caches(slug)
        self._reload_history_totals(slug)
        msg = f"Профиль «{meta.title}» сохранён."
        if warns:
            msg += f" ({warns[0]})"
        return api_ok(message=msg)

    def read_json_file_dialog(self) -> Dict[str, Any]:
        win_err = self._require_window()
        if win_err:
            return win_err
        src_path = open_file_dialog(
            self._window,
            self._webview,
            ("JSON файлы (*.json)", "Текстовые файлы (*.txt;*.md)", "Все файлы (*.*)"),
        )
        if src_path is None:
            return api_err(cancelled=True)
        if (path_err := validate_dialog_path(src_path)):
            return path_err
        try:
            content = read_text_bounded(src_path, PROFILE_JSON_MAX_BYTES, encodings=("utf-8-sig", "utf-8"))
            return api_ok(content=content)
        except (OSError, ValueError) as e:
            return api_err(str(e))

    @require_valid_slug("target_slug", allow_empty=True)
    def import_profile_json(self, raw_text: str, target_slug: str = "", merge_defaults: bool = False) -> Dict[str, Any]:
        if (maint_err := self._reject_if_maintenance()):
            return maint_err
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
        except ValueError as e:
            msg = str(e)
            code = "import_limit_exceeded" if ("лимит" in msg.lower() or "глубин" in msg.lower()) else "invalid_profile"
            return api_err(msg, code=code)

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
                self._trackers[slug].update_profile(build_tracker_profile(meta, prof, fresh=True))
        self._games_dirty = True
        self._invalidate_game_caches(slug)
        self._reload_history_totals(slug)
        msg = f"Профиль «{prof.process_name}» {action}."
        if warns:
            msg += " Замечания: " + "; ".join(warns[:2])
        return api_ok(slug=slug, message=msg)

    @require_valid_slug()
    def detect_game_controls(self, slug: str) -> Dict[str, Any]:
        pair, err = self._require_game(slug)
        if err:
            return err
        meta, prof = pair
        detected = _detect_game_controls(meta)
        cur_ip = dict(getattr(prof, "input_profile", None) or {})
        input_profile = {
            "enabled": True,
            "source": detected.source,
            "use_as_ocr_trigger": bool(cur_ip.get("use_as_ocr_trigger", True)),
            "use_as_state_fallback": bool(cur_ip.get("use_as_state_fallback", True)),
            "bindings": detected.bindings,
        }
        msg = f"Управление определено: {detected.source_label}."
        return api_ok(
            message=msg,
            source=detected.source,
            parser_id=detected.parser_id,
            source_label=detected.source_label,
            config_path=detected.config_path,
            confidence=detected.confidence,
            warnings=list(detected.warnings),
            input_profile=input_profile,
        )

    @require_valid_slug()
    def get_llm_profile_prompt(self, slug: str) -> Dict[str, Any]:
        pair, err = self._require_game(slug)
        if err:
            return err
        meta, prof = pair
        try:
            prompt = build_llm_profile_prompt(meta, prof)
        except OSError as e:
            return api_err(f"Не удалось подготовить промпт: {e}")
        copied = copy_text_to_clipboard(prompt)
        return api_ok(prompt=prompt, title=meta.title, copied=copied)

    @require_valid_slug()
    def export_profile_json(self, slug: str) -> Dict[str, Any]:
        pair, err = self._require_game(slug)
        if err:
            return err
        win_err = self._require_window()
        if win_err:
            return win_err
        _meta, prof = pair
        out_path = save_file_dialog(
            self._window,
            self._webview,
            f"profile_{slug}.json",
            ("JSON файлы (*.json)", "Все файлы (*.*)"),
        )
        if out_path is None:
            return api_err(cancelled=True)
        if (path_err := validate_dialog_path(
            out_path,
            message="Недопустимый путь сохранения (UNC-пути и символические ссылки запрещены).",
        )):
            return path_err
        payload, _ = sanitize_profile_dict(
            prof.to_dict(),
            strip_log_watch_path=True,
            strip_absolute_templates=True,
        )
        try:
            atomic_write_json(out_path, payload, indent=2)
        except OSError as e:
            return api_err(f"Не удалось сохранить профиль: {e}")
        return api_ok(message=f"Профиль экспортирован в {out_path.name}")

    @require_valid_slug()
    def fetch_game_metadata(
        self,
        slug: str,
        selected_candidate: Optional[Dict[str, Any]] = None,
        force_cover: bool = False,
        force_icon: bool = False,
    ) -> Dict[str, Any]:
        """Обновляет локальный манифест магазина и онлайн-метаданные/обложки игры."""
        if (maint_err := self._reject_if_maintenance()):
            return maint_err
        pair, err = self._require_game(slug)
        if err:
            return err
        meta, prof = pair
        local_updated = False

        try:
            scanner = get_store_scanner(meta.store)
            scanned = scanner.scan() if scanner is not None else scan_all_stores()

            matched_sg = None
            for sg in scanned:
                m_pair = self._lib.find_matching_game(sg.store, sg.app_id, sg.process_name, sg.title, sg.install_dir)
                if m_pair and m_pair[0].slug == slug:
                    matched_sg = sg
                    break

            if matched_sg is not None:
                launched_sec = float(self._combined_totals(slug).get("launched_sec", 0.0))
                local_updated = merge_local_scan_into_meta(meta, matched_sg, launched_sec=launched_sec)
        except Exception as e:
            boot_log(f"[REFRESH] local scan error for {slug}: {e}")

        if isinstance(selected_candidate, dict) and selected_candidate.get("mode") == "hltb_only":
            updated, ok, msg = apply_hltb_only_candidate(meta, selected_candidate)
            if ok:
                self._lib.save_game(updated, prof)
                self._invalidate_game_caches(slug)
                self._games_dirty = True
            return api_from_result(ok, msg)

        fc = bool(force_cover) or (isinstance(selected_candidate, dict) and bool(selected_candidate.get("force_cover")))
        fi = bool(force_icon) or (isinstance(selected_candidate, dict) and bool(selected_candidate.get("force_icon")))
        if isinstance(selected_candidate, dict) and selected_candidate.get("source") == "__auto__":
            meta.metadata_source_ref = {}
            updated, ok, msg = fetch_and_cache_metadata(meta, self._lib.game_dir(slug), force_cover=fc, force_icon=fi)
        elif isinstance(selected_candidate, dict) and selected_candidate.get("source"):
            updated, ok, msg = apply_selected_candidate(meta, self._lib.game_dir(slug), selected_candidate, force_cover=fc, force_icon=fi)
        elif isinstance(meta.metadata_source_ref, dict) and meta.metadata_source_ref.get("source"):
            updated, ok, msg = apply_selected_candidate(meta, self._lib.game_dir(slug), meta.metadata_source_ref, force_cover=fc, force_icon=fi)
        else:
            updated, ok, msg = fetch_and_cache_metadata(meta, self._lib.game_dir(slug), force_cover=fc, force_icon=fi)

        loc_changed, _ = enrich_local_game_info(updated, fill_dev_from_pe=True)
        if ok or local_updated or loc_changed:
            self._lib.save_game(updated, prof)
            self._invalidate_game_caches(slug)
            self._games_dirty = True
            if not ok and (local_updated or loc_changed):
                msg = f"«{updated.title}»: локальные данные (версия/размер/дата) обновлены."
                ok = True
        return api_from_result(ok, msg)

    def _pick_media_image(self, slug: str, kind: str) -> Dict[str, Any]:
        if (maint_err := self._reject_if_maintenance()):
            return maint_err
        _, err = self._require_game(slug)
        if err:
            return err
        win_err = self._require_window()
        if win_err:
            return win_err
        src = open_file_dialog(
            self._window,
            self._webview,
            ("Изображения (*.jpg;*.jpeg;*.png;*.webp)", "Все файлы (*.*)"),
        )
        if src is None:
            return api_err(cancelled=True)
        if (path_err := validate_dialog_path(
            src,
            message="Недопустимый путь к изображению (UNC-пути и символические ссылки запрещены).",
        )):
            return path_err
        if (maint_err := self._reject_if_maintenance()):
            return maint_err
        setter = self._lib.set_custom_icon if kind == "icon" else self._lib.set_custom_cover
        updated = setter(slug, str(src))
        if not updated:
            lbl = "иконку" if kind == "icon" else "обложку"
            return api_err(f"Не удалось установить {lbl}.")
        self._invalidate_game_caches(slug)
        self._games_dirty = True
        msg = (
            "Своя иконка установлена (защищена от перезаписи при обновлении данных)."
            if kind == "icon"
            else "Своя обложка установлена (защищена от перезаписи при обновлении данных)."
        )
        return api_ok(message=msg)

    @require_valid_slug()
    def pick_cover_image(self, slug: str) -> Dict[str, Any]:
        return self._pick_media_image(slug, "cover")

    @require_valid_slug()
    def pick_icon_image(self, slug: str) -> Dict[str, Any]:
        return self._pick_media_image(slug, "icon")

    @require_valid_slug()
    def search_game_media_candidates(
        self,
        slug: str,
        query: str = "",
        kind: str = "cover",
        limit: int = 12,
    ) -> Dict[str, Any]:
        pair, err = self._require_game(slug)
        if err:
            return err
        meta, _ = pair
        q = str(query or "").strip() or str(meta.title or "").strip()
        media_kind = "icon" if str(kind or "").strip().lower() == "icon" else "cover"
        if not q:
            return api_err("Введите название игры для поиска.", candidates=[])
        return api_ok(candidates=search_media_candidates(q, kind=media_kind, limit=limit), kind=media_kind)

    @require_valid_slug()
    def apply_game_media_candidate(self, slug: str, kind: str, url: str) -> Dict[str, Any]:
        if (maint_err := self._reject_if_maintenance()):
            return maint_err
        _, err = self._require_game(slug)
        if err:
            return err
        media_kind = str(kind or "").strip().lower()
        if media_kind not in ("cover", "icon"):
            return api_err("Недопустимый тип медиа (ожидается cover или icon).")
        updated, err_msg = self._lib.set_custom_media_from_url(slug, media_kind, url)
        if not updated:
            return api_err(err_msg or "Не удалось применить выбранное изображение.")
        self._invalidate_game_caches(slug)
        self._games_dirty = True
        msg = "Иконка обновлена и защищена от перезаписи." if media_kind == "icon" else "Обложка обновлена и защищена от перезаписи."
        return api_ok(message=msg)

    @require_valid_slug()
    def reset_custom_media(self, slug: str, kind: str = "cover") -> Dict[str, Any]:
        if (maint_err := self._reject_if_maintenance()):
            return maint_err
        media_kind = str(kind or "").strip().lower()
        if media_kind not in ("cover", "icon"):
            return api_err("Недопустимый тип медиа (ожидается cover или icon).")
        updated = self._lib.reset_custom_media(slug, media_kind)
        if not updated:
            return api_err("Игра не найдена.")
        self._invalidate_game_caches(slug)
        self._games_dirty = True
        return self.fetch_game_metadata(slug, force_cover=(media_kind == "cover"), force_icon=(media_kind == "icon"))

    @require_valid_slug()
    def reset_custom_cover(self, slug: str) -> Dict[str, Any]:
        return self.reset_custom_media(slug, "cover")

    @require_valid_slug()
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

    @require_valid_slug()
    def open_session_debug_log(self, slug: str) -> Dict[str, Any]:
        try:
            gdir = self._lib.game_dir(slug)
        except ValueError:
            return api_err("Некорректный идентификатор игры.")
        if not gdir.is_dir() or gdir.is_symlink():
            return api_err("Папка игры не найдена.")
        log_path = gdir / SESSION_DEBUG_LOG_FILENAME
        if has_symlink_in_path(Path(SESSION_DEBUG_LOG_FILENAME), stop_at=gdir) or log_path.is_symlink():
            return api_err("Символические ссылки не поддерживаются для лога сессии.")
        try:
            log_path.resolve().relative_to(gdir.resolve())
        except (OSError, ValueError):
            return api_err("Некорректный путь к логу сессии.")
        if not log_path.is_file():
            return api_err("Лог сессии ещё не создан — запустите игру с включённым трекингом.")
        try:
            open_path_in_os(log_path)
        except OSError as e:
            return api_err(f"Не удалось открыть лог сессии: {e}", path=str(log_path))
        return api_ok(path=str(log_path))

    @require_valid_slug()
    def open_install_folder(self, slug: str) -> Dict[str, Any]:
        pair, err = self._require_game(slug)
        if err:
            return err
        meta, _ = pair
        target_dir: Optional[Path] = None
        if meta.install_dir and is_safe_local_dir_path(meta.install_dir):
            p = Path(meta.install_dir)
            if p.exists() and p.is_dir():
                target_dir = p
        if target_dir is None and meta.executable_path and is_safe_local_dir_path(meta.executable_path):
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

    @require_valid_slug()
    def toggle_favorite(self, slug: str) -> Dict[str, Any]:
        if (maint_err := self._reject_if_maintenance()):
            return maint_err
        pair, err = self._require_game(slug)
        if err:
            return err
        meta, prof = pair
        meta.favorite = not meta.favorite
        self._lib.save_game(meta, prof)
        self._games_dirty = True
        self._invalidate_game_caches(slug)
        return api_ok(favorite=meta.favorite)

    @require_valid_slug()
    def set_game_hidden(self, slug: str, hidden: bool) -> Dict[str, Any]:
        if (maint_err := self._reject_if_maintenance()):
            return maint_err
        pair, err = self._require_game(slug)
        if err:
            return err
        meta, prof = pair
        meta.hidden = bool(hidden)
        self._lib.save_game(meta, prof)
        self._games_dirty = True
        self._invalidate_game_caches(slug)
        return api_ok(
            hidden=meta.hidden,
            message="Игра скрыта из списка." if meta.hidden else "Игра возвращена в список.",
        )

    @require_valid_slug()
    def toggle_completed(self, slug: str) -> Dict[str, Any]:
        if (maint_err := self._reject_if_maintenance()):
            return maint_err
        pair, err = self._require_game(slug)
        if err:
            return err
        meta, prof = pair
        sync_play_status_and_completed(meta, completed=not bool(meta.completed))
        self._lib.save_game(meta, prof)
        self._games_dirty = True
        self._invalidate_game_caches(slug)
        return api_ok(
            completed=meta.completed,
            play_status=meta.play_status,
            message="Отмечена как завершённая." if meta.completed else "Отметка о завершении снята.",
        )

    @require_valid_slug()
    def set_game_review(
        self,
        slug: str,
        rating: Any,
        review: str,
        completed: bool = False,
        play_status: Optional[str] = None,
    ) -> Dict[str, Any]:
        if (maint_err := self._reject_if_maintenance()):
            return maint_err
        pair, err = self._require_game(slug)
        if err:
            return err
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
        if play_status is not None:
            sync_play_status_and_completed(meta, play_status=str(play_status))
        else:
            sync_play_status_and_completed(meta, completed=bool(completed))
        self._lib.save_game(meta, prof)
        self._games_dirty = True
        self._invalidate_game_caches(slug)
        return api_ok(
            rating=meta.rating,
            review=meta.review,
            completed=meta.completed,
            play_status=meta.play_status,
            message="Оценка и отзыв сохранены.",
        )

    @require_valid_slug()
    def set_store_playtime(self, slug: str, seconds: float) -> Dict[str, Any]:
        if (maint_err := self._reject_if_maintenance()):
            return maint_err
        pair, err = self._require_game(slug)
        if err:
            return err
        meta, prof = pair
        try:
            sec = max(0.0, float(seconds or 0.0))
        except (TypeError, ValueError):
            sec = 0.0
        comb = self._combined_totals(slug)
        meta.store_playtime_sec = sec
        meta.store_playtime_anchor_sec = float(comb.get("launched_sec", 0.0)) if sec > 0 else 0.0
        self._lib.save_game(meta, prof)
        self._games_dirty = True
        self._invalidate_game_caches(slug)
        return api_ok(store_playtime_sec=sec, message="Время в магазине сохранено.")

    @require_valid_slug()
    def delete_game(self, slug: str) -> Dict[str, Any]:
        with self._maintenance_guard(
            reject_if_tracking=True,
            tracking_msg="Остановите трекинг перед удалением игры.",
            busy_msg="Нельзя удалить игру во время операции обслуживания или бэкапа.",
            on_acquire=lambda: self._trackers.pop(slug, None),
        ) as (acquired, guard_err, tr):
            if not acquired:
                return guard_err
            self._games_dirty = True
            if tr is not None:
                try:
                    tr.finalize()
                except Exception as e:
                    boot_log(f"[DELETE_GAME] finalize error for {slug}: {e}")
            ok = self._lib.delete_game(slug)
        self._games_dirty = True
        self._invalidate_game_caches(slug)
        self._reload_history_totals(slug)
        return api_from_result(ok, "Игра удалена." if ok else "Не удалось удалить игру.")

    @require_valid_slug("source_slug")
    def merge_games(
        self,
        source_slug: str,
        target_slug: str,
        options: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        safe_target, err = validate_api_slug(target_slug)
        if err is not None:
            return err
        assert safe_target is not None
        if source_slug == safe_target:
            return api_err("Нельзя объединить игру саму с собой.", code="same_slug")
        src_pair = self._lib.get_game(source_slug)
        dst_pair = self._lib.get_game(safe_target)
        if not src_pair or not dst_pair:
            return api_err("Исходная или целевая игра не найдена.", code="not_found")

        opts = options if isinstance(options, dict) else {}
        merge_ach = bool(opts.get("merge_achievements", False))
        add_store_pt = bool(opts.get("add_store_playtime", False))
        create_ann = bool(opts.get("create_demo_annotation", False))
        ann_label = str(opts.get("annotation_label") or src_pair[0].title or "Demo").strip()[:80]

        def _pop_trackers() -> Tuple[Any, Any]:
            return self._trackers.pop(source_slug, None), self._trackers.pop(safe_target, None)

        with self._maintenance_guard(
            reject_if_tracking=True,
            tracking_msg="Остановите трекинг перед объединением игр.",
            busy_msg="Нельзя объединять игры во время операции обслуживания или бэкапа.",
            on_acquire=_pop_trackers,
        ) as (acquired, guard_err, popped):
            if not acquired:
                return guard_err
            self._games_dirty = True
            for sl, tr in zip((source_slug, safe_target), popped or (None, None)):
                if tr is not None:
                    try:
                        tr.finalize()
                    except Exception as e:
                        boot_log(f"[MERGE_GAMES] finalize error for {sl}: {e}")
            try:
                res = self._lib.merge_games(
                    source_slug,
                    safe_target,
                    merge_achievements=merge_ach,
                    add_store_playtime=add_store_pt,
                    create_demo_annotation=create_ann,
                    annotation_label=ann_label,
                )
            except (ValueError, OSError) as e:
                return api_err(f"Не удалось объединить игры: {e}", code="merge_failed")

        self._games_dirty = True
        self._invalidate_game_caches(source_slug)
        self._invalidate_game_caches(safe_target)
        self._reload_history_totals(source_slug)
        self._reload_history_totals(safe_target)
        return api_ok(
            source_slug=source_slug,
            target_slug=safe_target,
            timeline_records_added=int(res.get("timeline_records_added", 0)),
            annotations_added=int(res.get("annotations_added", 0)),
            achievements_added=int(res.get("achievements_added", 0)),
            demo_annotation_created=bool(res.get("demo_annotation_created", False)),
            store_playtime_added_sec=float(res.get("store_playtime_added_sec", 0.0)),
            message=f"История «{src_pair[0].title}» перенесена в «{dst_pair[0].title}».",
        )

    @require_valid_slug()
    def launch_game(self, slug: str) -> Dict[str, Any]:
        if (maint_err := self._reject_if_maintenance()):
            return maint_err
        ok, msg = self._lib.launch_game(slug)
        if ok:
            self._games_dirty = True
        if ok and not self._tracking_running:
            res = self._start_tracking_internal(auto_started=True)
            if res.get("ok"):
                msg += " Трекинг запущен автоматически (выключится после закрытия игр)."
        elif ok and self._tracking_running and self._tracking_auto_started:
            self._tracker_ctrl.auto_start_ts = time.monotonic()
        return api_from_result(ok, msg)

    @require_valid_slug()
    def close_game(self, slug: str, force: bool = False) -> Dict[str, Any]:
        pair, err = self._require_game(slug)
        if err:
            return err
        meta, prof = pair
        return close_game_processes(
            meta,
            prof,
            force=force,
            invalidate_procs_cb=self._tracker_ctrl.invalidate_procs_cache,
        )


    @require_valid_slug()
    def set_game_status(self, slug: str, status: str) -> Dict[str, Any]:
        if (maint_err := self._reject_if_maintenance()):
            return maint_err
        pair, err = self._require_game(slug)
        if err:
            return err
        meta, prof = pair
        sync_play_status_and_completed(meta, play_status=status)
        self._lib.save_game(meta, prof)
        self._games_dirty = True
        self._invalidate_game_caches(slug)
        return api_ok(
            play_status=meta.play_status,
            completed=meta.completed,
            message="Статус прохождения обновлён.",
        )

    @require_valid_slug()
    def set_game_tags(self, slug: str, tags: Any) -> Dict[str, Any]:
        if (maint_err := self._reject_if_maintenance()):
            return maint_err
        pair, err = self._require_game(slug)
        if err:
            return err
        meta, prof = pair
        meta.tags = normalize_tags(tags)
        self._lib.save_game(meta, prof)
        self._games_dirty = True
        self._invalidate_game_caches(slug)
        return api_ok(tags=meta.tags, message="Теги игры обновлены.")

    @require_valid_slug()
    def test_ocr_profile(
        self,
        slug: str,
        mode: str = "text",
        sample_text: str = "",
        image_path: str = "",
    ) -> Dict[str, Any]:
        pair, err = self._require_game(slug)
        if err:
            return err
        _meta, prof = pair
        res = run_ocr_sandbox(
            prof,
            mode=str(mode or "text"),
            sample_text=str(sample_text or ""),
            image_path=str(image_path or ""),
        )
        if not res.get("ok"):
            return api_err(str(res.get("error") or "Ошибка песочницы OCR."))
        return api_ok(**{k: v for k, v in res.items() if k != "ok"})

    def pick_ocr_sample_image(self) -> Dict[str, Any]:
        win_err = self._require_window()
        if win_err:
            return win_err
        src_path = open_file_dialog(
            self._window,
            self._webview,
            ("Изображения (*.png;*.jpg;*.jpeg;*.bmp;*.webp)", "Все файлы (*.*)"),
        )
        if src_path is None:
            return api_err(cancelled=True)
        if (path_err := validate_dialog_path(
            src_path,
            message="Недопустимый путь к изображению (UNC-пути и символические ссылки запрещены).",
        )):
            return path_err
        return api_ok(path=str(src_path))

"""Доменный миксин LauncherApi: ачивки, синхронизация источников, офлайн-иконки и импорт."""

from __future__ import annotations

from typing import Any, Dict, Optional

from launcher.api_helpers import (
    api_err,
    api_ok,
    normalize_api_result,
    open_file_dialog,
    require_valid_slug,
    validate_dialog_path,
)
from library.achievements_import import ACH_IMPORT_MAX_BYTES
from library.achievements import search_achievement_sources
from library.media_preview import PREVIEW_MAX_BYTES, fetch_image_previews_batch
from tracker.io_utils import read_text_bounded

__all__ = ["AchievementsApiMixin"]


class AchievementsApiMixin:
    def _hydrate_achievement_urls(self, slug: str, doc: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if not isinstance(doc, dict):
            return doc
        out = dict(doc)
        hydrated = []
        for raw_it in (doc.get("items") or []):
            it = dict(raw_it) if isinstance(raw_it, dict) else {}
            loc = str(it.get("icon_local") or "").strip()
            it["icon_url"] = self._asset_url(slug, loc) if loc else ""
            hydrated.append(it)
        out["items"] = hydrated
        return out

    def _with_hydrated_achievements(self, slug: str, res: Dict[str, Any]) -> Dict[str, Any]:
        norm = normalize_api_result(res)
        if norm.get("data"):
            norm["data"] = self._hydrate_achievement_urls(slug, norm["data"])
        return norm

    @require_valid_slug()
    def get_game_achievements(self, slug: str) -> Dict[str, Any]:
        doc = self._lib.load_achievements(slug)
        return api_ok(data=self._hydrate_achievement_urls(slug, doc))

    @require_valid_slug()
    def sync_game_achievements(
        self,
        slug: str,
        source_mode: Optional[str] = None,
        source_ref: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        if (maint_err := self._reject_if_maintenance()):
            return maint_err
        try:
            res = self._lib.sync_game_achievements(slug, source_mode=source_mode, source_ref=source_ref)
            return self._with_hydrated_achievements(slug, res)
        except Exception as e:
            return api_err(f"Ошибка синхронизации ачивок: {e}")

    @require_valid_slug()
    def search_achievement_sources(self, slug: str, query: str = "", provider: str = "steam_web") -> Dict[str, Any]:
        pair, err = self._require_game(slug)
        if err:
            return err
        meta, _ = pair
        try:
            raw_res = search_achievement_sources(meta, query=query, provider=provider)
            cands = raw_res.get("web_candidates") if isinstance(raw_res, dict) else None
            if isinstance(cands, list) and cands:
                urls = [str(c.get("icon") or "").strip() for c in cands if isinstance(c, dict) and c.get("icon")]
                previews = fetch_image_previews_batch(urls, max_bytes=PREVIEW_MAX_BYTES, timeout=4.0, max_workers=4)
                hydrated = []
                for c in cands:
                    if not isinstance(c, dict):
                        continue
                    item = dict(c)
                    raw_icon = str(item.get("icon") or "").strip()
                    data_uri, _, _ = previews.get(raw_icon, ("", 0, 0)) if raw_icon else ("", 0, 0)
                    item["icon"] = data_uri
                    hydrated.append(item)
                raw_res = dict(raw_res)
                raw_res["web_candidates"] = hydrated
            return normalize_api_result(raw_res)
        except Exception as e:
            return api_err(f"Ошибка поиска источников: {e}")

    @require_valid_slug()
    def toggle_achievement(self, slug: str, ach_id: str, unlocked: Optional[bool] = None) -> Dict[str, Any]:
        if (maint_err := self._reject_if_maintenance()):
            return maint_err
        return self._with_hydrated_achievements(slug, self._lib.toggle_achievement(slug, ach_id, unlocked=unlocked))

    @require_valid_slug()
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
    ) -> Dict[str, Any]:
        if (maint_err := self._reject_if_maintenance()):
            return maint_err
        res = self._lib.update_achievement_meta(
            slug,
            ach_id,
            ach_type=ach_type,
            confidence=confidence,
            progress_current=progress_current,
            progress_target=progress_target,
            user_note=user_note,
            auto_unlock_on_target=bool(auto_unlock_on_target),
        )
        return self._with_hydrated_achievements(slug, res)

    @require_valid_slug()
    def add_custom_achievement(
        self,
        slug: str,
        name: str,
        description: str = "",
        ach_type: str = "",
        progress_target: int = 0,
    ) -> Dict[str, Any]:
        if (maint_err := self._reject_if_maintenance()):
            return maint_err
        res = self._lib.add_custom_achievement(
            slug,
            name,
            description=description,
            ach_type=ach_type,
            progress_target=progress_target,
        )
        return self._with_hydrated_achievements(slug, res)

    @require_valid_slug()
    def delete_custom_achievement(self, slug: str, ach_id: str) -> Dict[str, Any]:
        if (maint_err := self._reject_if_maintenance()):
            return maint_err
        return self._with_hydrated_achievements(slug, self._lib.delete_custom_achievement(slug, ach_id))

    @require_valid_slug(extra_err={"warnings": []})
    def import_achievements_text(
        self,
        slug: str,
        raw_text: str,
        filename: str = "",
        mode: str = "merge",
    ) -> Dict[str, Any]:
        if (maint_err := self._reject_if_maintenance(warnings=[])):
            return maint_err
        try:
            res = self._lib.import_achievements_data(slug, raw_text, filename=filename, mode=mode)
        except Exception as e:
            return api_err(f"Ошибка импорта ачивок: {e}", warnings=[])
        return self._with_hydrated_achievements(slug, res)

    @require_valid_slug(extra_err={"warnings": []})
    def import_achievements_file(self, slug: str, mode: str = "merge") -> Dict[str, Any]:
        if (maint_err := self._reject_if_maintenance(warnings=[])):
            return maint_err
        _, err = self._require_game(slug)
        if err:
            return api_err(str(err.get("error") or "Игра не найдена."), warnings=[])
        win_err = self._require_window("Окно лаунчера недоступно для выбора файла.", warnings=[])
        if win_err:
            return win_err
        src_path = open_file_dialog(
            self._window,
            self._webview,
            ("Файлы ачивок (*.csv;*.tsv;*.json;*.html;*.htm;*.txt)", "Все файлы (*.*)"),
        )
        if src_path is None:
            return api_err(cancelled=True, warnings=[])
        if (path_err := validate_dialog_path(
            src_path,
            message="Недопустимый путь к файлу ачивок (UNC-пути и символические ссылки запрещены).",
            warnings=[],
        )):
            return path_err
        try:
            raw_text = read_text_bounded(
                src_path,
                ACH_IMPORT_MAX_BYTES,
                encodings=("utf-8-sig", "utf-8", "cp1251"),
            )
        except UnicodeDecodeError:
            return api_err(
                f"Не удалось определить кодировку файла «{src_path.name}» (поддерживаются UTF-8 и Windows-1251).",
                warnings=[],
            )
        except ValueError as e:
            return api_err(str(e), code="import_limit_exceeded", warnings=[])
        except OSError as e:
            return api_err(f"Не удалось прочитать файл «{src_path.name}»: {e}", warnings=[])
        return self.import_achievements_text(slug, raw_text, filename=src_path.name, mode=mode)


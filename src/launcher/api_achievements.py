"""Доменный миксин LauncherApi: ачивки, синхронизация источников, офлайн-иконки и импорт."""

from __future__ import annotations

from typing import Any, Dict, Optional

from launcher.api_helpers import api_err, api_ok, open_file_dialog
from library.achievements_import import ACH_IMPORT_MAX_BYTES
from library.achievements_sources import search_achievement_sources
from library.models import validate_slug
from library.network import is_offline_mode

__all__ = ["AchievementsApiMixin"]


class AchievementsApiMixin:
    def _hydrate_achievement_urls(self, slug: str, doc: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if not isinstance(doc, dict):
            return doc
        offline = is_offline_mode()
        out = dict(doc)
        hydrated = []
        for raw_it in (doc.get("items") or []):
            it = dict(raw_it) if isinstance(raw_it, dict) else {}
            loc = str(it.get("icon_local") or "").strip()
            local_url = self._asset_url(slug, loc) if loc else ""
            if local_url:
                it["icon_url"] = local_url
            elif not offline:
                it["icon_url"] = str(it.get("icon") or it.get("icon_gray") or "").strip()
            else:
                it["icon_url"] = ""
            hydrated.append(it)
        out["items"] = hydrated
        return out

    def _with_hydrated_achievements(self, slug: str, res: Dict[str, Any]) -> Dict[str, Any]:
        if isinstance(res, dict) and res.get("data"):
            res["data"] = self._hydrate_achievement_urls(slug, res["data"])
        return res

    def get_game_achievements(self, slug: str) -> Dict[str, Any]:
        doc = self._lib.load_achievements(slug)
        return api_ok(data=self._hydrate_achievement_urls(slug, doc))

    def sync_game_achievements(
        self,
        slug: str,
        source_mode: Optional[str] = None,
        source_ref: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        try:
            res = self._lib.sync_game_achievements(slug, source_mode=source_mode, source_ref=source_ref)
            return self._with_hydrated_achievements(slug, res)
        except Exception as e:
            return api_err(f"Ошибка синхронизации ачивок: {e}")

    def search_achievement_sources(self, slug: str, query: str = "", provider: str = "steam_web") -> Dict[str, Any]:
        pair = self._lib.get_game(slug)
        if not pair:
            return api_err("Игра не найдена")
        meta, _ = pair
        try:
            return search_achievement_sources(meta, query=query, provider=provider)
        except Exception as e:
            return api_err(f"Ошибка поиска источников: {e}")

    def toggle_achievement(self, slug: str, ach_id: str, unlocked: Optional[bool] = None) -> Dict[str, Any]:
        return self._with_hydrated_achievements(slug, self._lib.toggle_achievement(slug, ach_id, unlocked=unlocked))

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

    def add_custom_achievement(
        self,
        slug: str,
        name: str,
        description: str = "",
        ach_type: str = "",
        progress_target: int = 0,
    ) -> Dict[str, Any]:
        res = self._lib.add_custom_achievement(
            slug,
            name,
            description=description,
            ach_type=ach_type,
            progress_target=progress_target,
        )
        return self._with_hydrated_achievements(slug, res)

    def delete_custom_achievement(self, slug: str, ach_id: str) -> Dict[str, Any]:
        return self._with_hydrated_achievements(slug, self._lib.delete_custom_achievement(slug, ach_id))

    def import_achievements_text(
        self,
        slug: str,
        raw_text: str,
        filename: str = "",
        mode: str = "merge",
    ) -> Dict[str, Any]:
        try:
            res = self._lib.import_achievements_data(slug, raw_text, filename=filename, mode=mode)
        except Exception as e:
            return api_err(f"Ошибка импорта ачивок: {e}", warnings=[])
        return self._with_hydrated_achievements(slug, res)

    def import_achievements_file(self, slug: str, mode: str = "merge") -> Dict[str, Any]:
        try:
            slug = validate_slug(slug)
        except ValueError as e:
            return api_err(str(e), warnings=[])
        if not self._window or self._webview is None:
            return api_err("Окно лаунчера недоступно для выбора файла.", warnings=[])
        src_path = open_file_dialog(
            self._window,
            self._webview,
            ("Файлы ачивок (*.csv;*.tsv;*.json;*.html;*.htm;*.txt)", "Все файлы (*.*)"),
        )
        if src_path is None:
            return api_err(cancelled=True, warnings=[])
        try:
            size_b = src_path.stat().st_size
            if size_b > ACH_IMPORT_MAX_BYTES:
                return api_err(
                    f"Файл «{src_path.name}» слишком большой ({size_b // (1024 * 1024)} МБ). Лимит — 10 МБ.",
                    warnings=[],
                )
            raw_bytes = src_path.read_bytes()
        except OSError as e:
            return api_err(f"Не удалось прочитать файл «{src_path.name}»: {e}", warnings=[])

        raw_text = None
        for enc in ("utf-8-sig", "utf-8", "cp1251"):
            try:
                raw_text = raw_bytes.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if raw_text is None:
            return api_err(
                f"Не удалось определить кодировку файла «{src_path.name}» (поддерживаются UTF-8 и Windows-1251).",
                warnings=[],
            )
        return self.import_achievements_text(slug, raw_text, filename=src_path.name, mode=mode)


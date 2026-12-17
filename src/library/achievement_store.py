"""Чтение и запись achievements.json библиотеки (слой library)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from tracker.io_utils import atomic_write_json, file_stat_sig, read_json_file_bounded

from .achievements import (
    add_custom_achievement_in_doc,
    cache_achievement_icons,
    default_achievements_doc,
    delete_custom_achievement_in_doc,
    import_achievements_into_doc,
    merge_achievement_items,
    sync_achievements_for_game,
    toggle_achievement_in_doc,
    update_achievement_meta_in_doc,
)
from .backup_merge import GAME_JSON_MAX_BYTES, GAME_JSON_MAX_DEPTH
from .models import VALID_ACH_CONFIDENCES, VALID_ACH_TYPES

__all__ = [
    "AchievementStoreMixin",
    "read_json_file_safe",
]


def read_json_file_safe(path: Path, *, backup_on_corrupt: bool = False) -> Any:
    """Читает JSON с диска с лимитами размера/глубины; при повреждении опционально сохраняет .json.bak."""
    if not path.is_file() or path.is_symlink():
        return None
    try:
        return read_json_file_bounded(
            path, max_bytes=GAME_JSON_MAX_BYTES, max_depth=GAME_JSON_MAX_DEPTH,
        )
    except (json.JSONDecodeError, ValueError):
        if backup_on_corrupt:
            try:
                path.replace(path.with_suffix(".json.bak"))
            except OSError:
                pass
        return None
    except OSError:
        return None


class AchievementStoreMixin:
    """Файл ачивок игры и кэш по slug. Хост создаёт _achievements_cache и game_dir."""

    # --- Ачивки (achievements.json внутри папки каждой игры — сервис в library/achievements/service.py) ---
    @staticmethod
    def _default_achievements_doc() -> Dict:
        return default_achievements_doc()

    def _load_achievements_internal(self, slug: str, *, copy_result: bool = True) -> Dict:
        path = self.game_dir(slug) / "achievements.json"
        sig = file_stat_sig(path)
        if sig[0] < 0:
            self._achievements_cache.invalidate(slug)
            return self._default_achievements_doc()
        hit, cached = self._achievements_cache.get(slug, sig, copy_result=copy_result)
        if hit and isinstance(cached, dict):
            return cached
        base = self._default_achievements_doc()
        raw = read_json_file_safe(path, backup_on_corrupt=True)
        if isinstance(raw, dict):
            base.update(raw)
            if not isinstance(base.get("items"), list):
                base["items"] = []
            return self._achievements_cache.set(slug, sig, base, copy_result=copy_result)
        self._achievements_cache.invalidate(slug)
        return base

    def load_achievements(self, slug: str) -> Dict:
        return self._load_achievements_internal(slug, copy_result=True)

    def save_achievements(self, slug: str, doc: Dict) -> Dict:
        path = self.game_dir(slug) / "achievements.json"
        out = self._default_achievements_doc()
        out.update(doc or {})
        out["items"] = list(out.get("items") or [])
        atomic_write_json(path, out)
        self._achievements_cache.invalidate(slug)
        return out

    def get_achievements_summary(self, slug: str) -> Dict:
        path = self.game_dir(slug) / "achievements.json"
        if not path.is_file():
            return {"unlocked": 0, "total": 0, "auto_progress": False, "active_source_label": ""}
        doc = self._load_achievements_internal(slug, copy_result=False)
        items = doc.get("items") or []
        unlocked = sum(1 for it in items if it.get("unlocked"))
        return {
            "unlocked": unlocked,
            "total": len(items),
            "auto_progress": bool(doc.get("auto_progress")),
            "active_source_label": str(doc.get("active_source_label") or ""),
        }

    @staticmethod
    def _merge_achievement_items(old_items: List[Dict], new_items: List[Dict]) -> List[Dict]:
        """Сливает новый список ачивок со старым, сохраняя ручной статус и пользовательские/импортированные ачивки."""
        return merge_achievement_items(old_items, new_items)

    def _cache_achievement_icons(self, slug: str, items: List[Dict]) -> int:
        return cache_achievement_icons(self.game_dir(slug), items)

    _VALID_ACH_TYPES = VALID_ACH_TYPES
    _VALID_ACH_CONFIDENCES = VALID_ACH_CONFIDENCES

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
        return sync_achievements_for_game(
            meta,
            doc,
            source_mode=source_mode,
            source_ref=source_ref,
            cache_icons_cb=lambda items: self._cache_achievement_icons(slug, items),
            save_cb=lambda updated: self.save_achievements(slug, updated),
        )

    def toggle_achievement(self, slug: str, ach_id: str, unlocked: Optional[bool] = None) -> Dict:
        doc = self.load_achievements(slug)
        return toggle_achievement_in_doc(
            doc,
            ach_id,
            unlocked,
            save_cb=lambda updated: self.save_achievements(slug, updated),
        )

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
        return update_achievement_meta_in_doc(
            doc,
            ach_id,
            ach_type=ach_type,
            confidence=confidence,
            progress_current=progress_current,
            progress_target=progress_target,
            user_note=user_note,
            auto_unlock_on_target=auto_unlock_on_target,
            save_cb=lambda updated: self.save_achievements(slug, updated),
        )

    def add_custom_achievement(
        self,
        slug: str,
        name: str,
        description: str = "",
        ach_type: str = "",
        progress_target: int = 0,
    ) -> Dict:
        doc = self.load_achievements(slug)
        return add_custom_achievement_in_doc(
            doc,
            name,
            description=description,
            ach_type=ach_type,
            progress_target=progress_target,
            save_cb=lambda updated: self.save_achievements(slug, updated),
        )

    def delete_custom_achievement(self, slug: str, ach_id: str) -> Dict:
        doc = self.load_achievements(slug)
        return delete_custom_achievement_in_doc(
            doc,
            ach_id,
            save_cb=lambda updated: self.save_achievements(slug, updated),
        )

    def import_achievements_data(
        self,
        slug: str,
        raw_text: str,
        filename: str = "",
        mode: str = "merge",
    ) -> Dict:
        if not self.get_game(slug):
            return {"ok": False, "message": "Игра не найдена в библиотеке.", "warnings": []}
        doc = self.load_achievements(slug)
        return import_achievements_into_doc(
            doc,
            raw_text,
            filename=filename,
            mode=mode,
            cache_icons_cb=lambda items: self._cache_achievement_icons(slug, items),
            save_cb=lambda updated: self.save_achievements(slug, updated),
        )

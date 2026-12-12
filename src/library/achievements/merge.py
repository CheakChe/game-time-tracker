"""Чистая логика слияния каталогов достижений с сохранением пользовательского прогресса (слой library)."""

from __future__ import annotations

from typing import Dict, List, Tuple

__all__ = [
    "merge_achievement_items",
]


def merge_achievement_items(existing_items: List[Dict], fetched_items: List[Dict]) -> List[Dict]:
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


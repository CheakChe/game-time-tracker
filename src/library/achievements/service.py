"""Сервисный слой операций над достижениями игры (синхронизация, CRUD, импорт, слой library)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Callable, Dict, List, Optional

from ..achievements_import import parse_achievements_import
from ..models import (
    VALID_ACH_CONFIDENCES,
    VALID_ACH_TYPES,
    GameMeta,
    _clamp_ach_progress,
    make_achievement_item,
)
from ..network import get_ra_api_key, is_offline_mode, is_source_enabled
from .merge import merge_achievement_items
from .orchestrator import get_achievement_source
from .retroachievements import _parse_ra_game_id
from .steam import (
    load_steam_local_achievements,
    resolve_steam_app_id,
)

__all__ = [
    "default_achievements_doc",
    "sync_achievements_for_game",
    "toggle_achievement_in_doc",
    "update_achievement_meta_in_doc",
    "add_custom_achievement_in_doc",
    "delete_custom_achievement_in_doc",
    "import_achievements_into_doc",
]


def default_achievements_doc() -> Dict:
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


def _fetch_by_mode(
    meta: GameMeta,
    mode: str,
    ref: Dict,
    doc: Dict,
) -> tuple[List[Dict], bool, str, str, str]:
    """Выбирает и опрашивает источник достижений согласно режиму `mode`."""
    fetched: List[Dict] = []
    auto_prog = False
    note = ""

    if mode == "steam_local":
        aid = resolve_steam_app_id(meta, ref=ref, allow_search=False)
        fetched, auto_prog, note = load_steam_local_achievements(aid)
        return fetched, auto_prog, "steam_local", "Steam (локальный кэш)", note

    steam_src = get_achievement_source("steam")
    gog_src = get_achievement_source("gog")
    epic_src = get_achievement_source("epic")
    ra_src = get_achievement_source("retroachievements")

    if mode == "steam_web":
        aid = resolve_steam_app_id(meta, ref=ref, allow_search=True)
        fetched, note = steam_src.fetch(aid) if steam_src else ([], "")
        if aid and not ref.get("app_id"):
            doc["source_ref"] = {"source": "steam_web", "app_id": aid, "title": meta.title}
        return fetched, False, "steam_web", "Steam Community", note

    if mode == "gog_local":
        fetched, note = gog_src.fetch(meta) if gog_src else ([], "")
        return fetched, bool(fetched), "gog_local", "GOG Galaxy (локальная БД)", note

    if mode == "epic_web":
        ep_id = str(ref.get("app_id") or "").strip()
        ep_slug = str(ref.get("slug") or "").strip()
        if not ep_id and not ep_slug and meta.title and epic_src:
            ep_cands = epic_src.search(meta.title)
            if ep_cands:
                ep_id = str(ep_cands[0].get("app_id") or "")
                ep_slug = str(ep_cands[0].get("slug") or "")
        fetched, note = epic_src.fetch(ep_id or ep_slug, slug_hint=ep_slug) if epic_src else ([], "")
        if (ep_id or ep_slug) and not ref.get("app_id"):
            doc["source_ref"] = {"source": "epic_web", "app_id": ep_id or ep_slug, "slug": ep_slug, "title": meta.title}
        return fetched, False, "epic_web", "Epic Games Store", note

    if mode == "retroachievements":
        ra_id = _parse_ra_game_id(str(ref.get("app_id") or ""))
        if not ra_id and meta.title and ra_src:
            ra_cands = ra_src.search(meta.title)
            if ra_cands:
                ra_id = str(ra_cands[0].get("app_id") or "")
        fetched, note = ra_src.fetch(ra_id) if ra_src else ([], "")
        if ra_id and not ref.get("app_id"):
            doc["source_ref"] = {"source": "retroachievements", "app_id": ra_id, "title": meta.title}
        return fetched, False, "retroachievements", "RetroAchievements", note

    # Режим auto: каскад по магазину игры
    if meta.store == "steam":
        aid = resolve_steam_app_id(meta, ref=ref, allow_search=False)
        if aid:
            fetched, auto_prog, note = load_steam_local_achievements(aid)
            if fetched:
                return fetched, auto_prog, "steam_local", "Steam (локальный кэш)", note
            fetched, note = steam_src.fetch(aid) if steam_src else ([], "")
            if fetched:
                return fetched, False, "steam_web", "Steam Community", note
    elif meta.store == "gog":
        fetched, note = gog_src.fetch(meta) if gog_src else ([], "")
        if fetched:
            return fetched, True, "gog_local", "GOG Galaxy (локальная БД)", note
        aid = resolve_steam_app_id(meta, ref=ref, allow_search=True)
        if aid:
            fetched, note = steam_src.fetch(aid) if steam_src else ([], "")
            if fetched:
                return fetched, False, "steam_web", "Steam Community", note
    elif meta.store == "emulator":
        if ra_src is not None and not is_offline_mode() and is_source_enabled("retroachievements") and get_ra_api_key():
            ra_id = _parse_ra_game_id(str(ref.get("app_id") or ""))
            if not ra_id and meta.title:
                ra_cands = ra_src.search(meta.title)
                if ra_cands:
                    ra_id = str(ra_cands[0].get("app_id") or "")
            if ra_id:
                fetched, note = ra_src.fetch(ra_id)
                if fetched:
                    if not ref.get("app_id"):
                        doc["source_ref"] = {"source": "retroachievements", "app_id": ra_id, "title": meta.title}
                    return fetched, False, "retroachievements", "RetroAchievements", note
        aid = resolve_steam_app_id(meta, ref=ref, allow_search=True)
        if aid:
            fetched, note = steam_src.fetch(aid) if steam_src else ([], "")
            if fetched:
                return fetched, False, "steam_web", "Steam Community", note
    else:
        if meta.store == "epic" and meta.title and epic_src:
            ep_cands = epic_src.search(meta.title)
            if ep_cands:
                ep_id = str(ep_cands[0].get("app_id") or "")
                ep_slug = str(ep_cands[0].get("slug") or "")
                fetched, note = epic_src.fetch(ep_id or ep_slug, slug_hint=ep_slug)
                if fetched:
                    return fetched, False, "epic_web", "Epic Games Store", note
        aid = resolve_steam_app_id(meta, ref=ref, allow_search=True)
        if aid:
            fetched, note = steam_src.fetch(aid) if steam_src else ([], "")
            if fetched:
                return fetched, False, "steam_web", "Steam Community", note

    if not note:
        note = "Ачивки не найдены автоматически — выберите источник вручную или добавьте свои."
    return [], False, "manual", "Ручной список", note


def sync_achievements_for_game(
    meta: GameMeta,
    doc: Dict,
    *,
    source_mode: Optional[str] = None,
    source_ref: Optional[Dict] = None,
    cache_icons_cb: Optional[Callable[[List[Dict]], int]] = None,
    save_cb: Optional[Callable[[Dict], Dict]] = None,
) -> Dict:
    """Синхронизирует достижения игры с выбранным или автоматическим источником."""
    if source_mode is not None:
        doc["source_mode"] = str(source_mode or "auto").strip().lower()
    if source_ref is not None:
        doc["source_ref"] = source_ref if source_ref else None
    elif source_mode == "auto":
        doc["source_ref"] = None

    mode = doc.get("source_mode") or "auto"
    ref = doc.get("source_ref") if isinstance(doc.get("source_ref"), dict) else {}

    if mode == "manual":
        note = "Ручной режим — добавляйте и отмечайте ачивки самостоятельно."
        doc["active_source"] = "manual"
        doc["active_source_label"] = "Ручной список"
        doc["auto_progress"] = False
        doc["synced_at"] = datetime.now().isoformat(timespec="seconds")
        doc["note"] = note
        saved = save_cb(doc) if save_cb else doc
        return {"ok": True, "data": saved, "message": note}

    fetched, auto_prog, active_src, active_lbl, note = _fetch_by_mode(meta, mode, ref, doc)
    if fetched:
        doc["items"] = merge_achievement_items(doc.get("items") or [], fetched)
    if doc.get("items") and cache_icons_cb:
        cache_icons_cb(doc["items"])
    doc["active_source"] = active_src
    doc["active_source_label"] = active_lbl
    doc["auto_progress"] = auto_prog
    doc["synced_at"] = datetime.now().isoformat(timespec="seconds")
    doc["note"] = note
    saved = save_cb(doc) if save_cb else doc
    msg = f"Загружено ачивок: {len(saved['items'])} ({active_lbl})" if fetched else note
    return {"ok": True, "data": saved, "message": msg}


def toggle_achievement_in_doc(
    doc: Dict,
    ach_id: str,
    unlocked: Optional[bool] = None,
    *,
    save_cb: Optional[Callable[[Dict], Dict]] = None,
) -> Dict:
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
    saved = save_cb(doc) if save_cb else doc
    return {"ok": True, "data": saved}


def update_achievement_meta_in_doc(
    doc: Dict,
    ach_id: str,
    *,
    ach_type: Optional[str] = None,
    confidence: Optional[str] = None,
    progress_current: Optional[int] = None,
    progress_target: Optional[int] = None,
    user_note: Optional[str] = None,
    auto_unlock_on_target: bool = False,
    save_cb: Optional[Callable[[Dict], Dict]] = None,
) -> Dict:
    found = False
    for it in doc.get("items") or []:
        if str(it.get("id") or "") == str(ach_id):
            if ach_type is not None:
                t_val = str(ach_type).strip().lower()
                if t_val not in VALID_ACH_TYPES:
                    return {"ok": False, "message": f"Недопустимый тип ачивки: {ach_type}"}
                it["ach_type"] = t_val
            if confidence is not None:
                c_val = str(confidence).strip().lower()
                if c_val not in VALID_ACH_CONFIDENCES:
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
    saved = save_cb(doc) if save_cb else doc
    return {"ok": True, "data": saved}


def add_custom_achievement_in_doc(
    doc: Dict,
    name: str,
    description: str = "",
    ach_type: str = "",
    progress_target: int = 0,
    *,
    save_cb: Optional[Callable[[Dict], Dict]] = None,
) -> Dict:
    clean_name = str(name or "").strip()
    if not clean_name:
        return {"ok": False, "message": "Введите название ачивки"}
    t_val = str(ach_type or "").strip().lower()
    if t_val not in VALID_ACH_TYPES:
        t_val = ""
    tgt = _clamp_ach_progress(progress_target)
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
    saved = save_cb(doc) if save_cb else doc
    return {"ok": True, "data": saved, "item": item}


def delete_custom_achievement_in_doc(
    doc: Dict,
    ach_id: str,
    *,
    save_cb: Optional[Callable[[Dict], Dict]] = None,
) -> Dict:
    before = len(doc.get("items") or [])
    doc["items"] = [
        it for it in (doc.get("items") or [])
        if not (str(it.get("id") or "") == str(ach_id) and it.get("custom"))
    ]
    if len(doc["items"]) == before:
        return {"ok": False, "message": "Пользовательская ачивка не найдена"}
    saved = save_cb(doc) if save_cb else doc
    return {"ok": True, "data": saved}


def import_achievements_into_doc(
    doc: Dict,
    raw_text: str,
    *,
    filename: str = "",
    mode: str = "merge",
    cache_icons_cb: Optional[Callable[[List[Dict]], int]] = None,
    save_cb: Optional[Callable[[Dict], Dict]] = None,
) -> Dict:
    parsed = parse_achievements_import(raw_text, filename=filename)
    if not parsed.get("ok"):
        err_out: Dict = {
            "ok": False,
            "message": parsed.get("error") or "Не удалось распознать файл ачивок.",
            "warnings": parsed.get("warnings") or [],
            "format": parsed.get("format") or "",
        }
        if parsed.get("code"):
            err_out["code"] = str(parsed["code"])
        return err_out
    imported_items = parsed["items"]
    warnings = list(parsed.get("warnings") or [])
    fmt = str(parsed.get("format") or "Импорт")

    if str(mode or "merge").lower() == "replace":
        doc["items"] = imported_items
    else:
        doc["items"] = merge_achievement_items(doc.get("items") or [], imported_items)

    if doc.get("items") and cache_icons_cb:
        cache_icons_cb(doc["items"])

    doc["active_source"] = "import_ta" if "trueachievements" in fmt.lower() else "import_file"
    doc["active_source_label"] = f"Импорт ({fmt})"
    doc["auto_progress"] = False
    doc["synced_at"] = datetime.now().isoformat(timespec="seconds")
    note_parts = [f"Импортировано ачивок: {len(imported_items)} ({fmt})"]
    if warnings:
        note_parts.append("Предупреждения: " + "; ".join(warnings[:2]))
    doc["note"] = " · ".join(note_parts)
    saved = save_cb(doc) if save_cb else doc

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

"""
Общие хелперы слоя launcher для LauncherApi:
- единые фабрики ответов `api_ok` / `api_err` (`{"ok": bool, ...}`);
- унифицированные файловые диалоги `pywebview` (`open_file_dialog` / `save_file_dialog`);
- сборка карт профилей для аналитики (`build_analytics_context`);
- дедуплицированная обработка сканирования и импорта игр (`annotate_scanned_games`, `apply_scanned_games`);
- вычисление `effective_store_playtime_sec` и live-статуса игры.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from library.manager import GameLibraryManager
from library.metadata import fetch_and_cache_metadata
from library.models import GameMeta, ScannedGame
from tracker.engine import GameTimeTracker
from tracker.models import GameProfile
from tracker.state import GameState, state_str

__all__ = [
    "PROFILE_JSON_MAX_BYTES",
    "annotate_scanned_games",
    "api_err",
    "api_ok",
    "apply_scanned_games",
    "build_analytics_context",
    "compute_live_game_status",
    "effective_store_playtime_sec",
    "open_file_dialog",
    "save_file_dialog",
]

PROFILE_JSON_MAX_BYTES = 5 * 1024 * 1024  # 5 МБ лимит для диалога чтения JSON-профиля


def api_ok(**extra: Any) -> Dict[str, Any]:
    """Единый успешный JSON-ответ JS-API."""
    return {"ok": True, **extra}


def api_err(message: str = "", **extra: Any) -> Dict[str, Any]:
    """Единый ответ об ошибке JS-API."""
    out: Dict[str, Any] = {"ok": False}
    if message:
        out["message"] = message
    out.update(extra)
    return out


def _resolve_dialog_mode(webview_mod: Any, mode: str) -> Any:
    fd = getattr(webview_mod, "FileDialog", None)
    if mode == "SAVE":
        return getattr(fd, "SAVE", getattr(webview_mod, "SAVE_DIALOG", 30))
    return getattr(fd, "OPEN", getattr(webview_mod, "OPEN_DIALOG", 10))


def open_file_dialog(
    window: Any,
    webview_mod: Any,
    file_types: Tuple[str, ...],
    *,
    allow_multiple: bool = False,
) -> Optional[Path]:
    """Открывает системный диалог выбора файла через pywebview и возвращает Path или None."""
    if not window or webview_mod is None:
        return None
    kwargs: Dict[str, Any] = {"file_types": file_types}
    if allow_multiple:
        kwargs["allow_multiple"] = True
    res = window.create_file_dialog(_resolve_dialog_mode(webview_mod, "OPEN"), **kwargs)
    if not res:
        return None
    raw = res if isinstance(res, str) else res[0]
    return Path(raw) if raw else None


def save_file_dialog(
    window: Any,
    webview_mod: Any,
    save_filename: str,
    file_types: Tuple[str, ...],
) -> Optional[Path]:
    """Открывает системный диалог сохранения файла через pywebview и возвращает Path или None."""
    if not window or webview_mod is None:
        return None
    res = window.create_file_dialog(
        _resolve_dialog_mode(webview_mod, "SAVE"),
        save_filename=save_filename,
        file_types=file_types,
    )
    if not res:
        return None
    raw = res if isinstance(res, str) else res[0]
    return Path(raw) if raw else None


def effective_store_playtime_sec(meta: GameMeta, launched_sec: float) -> float:
    """Считает эффективное время в магазине с учётом дельты после последнего якоря."""
    base = float(getattr(meta, "store_playtime_sec", 0.0) or 0.0)
    if base <= 0.0:
        return 0.0
    anchor = float(getattr(meta, "store_playtime_anchor_sec", 0.0) or 0.0)
    delta = max(0.0, float(launched_sec or 0.0) - anchor)
    return base + delta


def compute_live_game_status(
    prof: GameProfile,
    tr: Optional[GameTimeTracker],
    tracking_running: bool,
    running_procs: Set[str],
) -> Tuple[str, bool]:
    """Возвращает (live_state_label, is_running) для игры."""
    if tr is not None:
        live_st = state_str(tr.current_state)
    elif not prof.enabled:
        live_st = "ВЫКЛ"
    elif tracking_running:
        live_st = "NOT_RUNNING"
    else:
        live_st = "—"
    is_run = (
        (tr is not None and tr.current_state != GameState.NOT_RUNNING)
        or (prof.process_name.lower() in running_procs)
    )
    return live_st, is_run


def build_analytics_context(
    lib: GameLibraryManager,
    pairs: Iterable[Tuple[GameMeta, GameProfile]],
    *,
    only_existing: bool = True,
) -> Tuple[List[Path], Dict[str, bool], Dict[str, bool], Dict[str, Dict[str, bool]]]:
    """Строит (paths, inv_map, cut_map, cs_map) для функций аналитики tracker.analytics."""
    paths: List[Path] = []
    inv_map: Dict[str, bool] = {}
    cut_map: Dict[str, bool] = {}
    cs_map: Dict[str, Dict[str, bool]] = {}
    for m, p in pairs:
        jl = Path(p.jsonl_log_file) if p.jsonl_log_file else (lib.game_dir(m.slug) / "timeline.jsonl")
        if not only_existing or jl.exists():
            paths.append(jl)
        inv_map[p.process_name] = p.count_inventory_as_play
        cut_map[p.process_name] = p.count_cutscenes_as_play
        cs_map[p.process_name] = {
            cs["name"]: bool(cs.get("count_as_play", True))
            for cs in (p.custom_states or [])
            if cs.get("name")
        }
    return paths, inv_map, cut_map, cs_map


def annotate_scanned_games(lib: GameLibraryManager, scanned: Sequence[ScannedGame]) -> List[Dict[str, Any]]:
    """Сопоставляет найденные игры с библиотекой и выставляет флаги already_added / needs_relink."""
    out: List[Dict[str, Any]] = []
    for g in scanned:
        d = g.to_dict()
        matched = lib.find_matching_game(g.store, g.app_id, g.process_name, g.title, g.install_dir)
        if matched:
            m_meta, _ = matched
            d["already_added"] = True
            d["existing_slug"] = m_meta.slug
            d["existing_store"] = m_meta.store
            d["can_update"] = True
            d["needs_relink"] = (
                (m_meta.store != g.store)
                or (not m_meta.launch_uri and bool(g.launch_uri))
                or (not m_meta.install_dir and bool(g.install_dir))
                or (m_meta.size_bytes <= 0 and g.size_bytes > 0)
                or (not m_meta.last_updated and bool(g.last_updated))
                or (m_meta.store_playtime_sec <= 0 and g.store_playtime_sec > 0)
                or (not m_meta.hero_image)
                or (not m_meta.description)
            )
        else:
            d["already_added"] = False
            d["existing_slug"] = ""
            d["existing_store"] = ""
            d["can_update"] = False
            d["needs_relink"] = False
        out.append(d)
    return out


def apply_scanned_games(
    lib: GameLibraryManager,
    items: Sequence[Dict[str, Any]],
    *,
    fetch_covers: bool = True,
    on_item_start: Optional[Callable[[int, int, str], None]] = None,
    on_cover_start: Optional[Callable[[int, int, str], None]] = None,
) -> Tuple[int, int, str]:
    """Добавляет/обновляет выбранные игры из сканера и возвращает (added, updated, message)."""
    total = len(items)
    added = 0
    updated = 0
    for idx, item in enumerate(items, 1):
        title_lbl = str(item.get("title") or item.get("process_name") or f"Игра #{idx}")
        if on_item_start is not None:
            on_item_start(idx, total, title_lbl)

        ex_slug = str(item.get("existing_slug") or "").strip()
        if not ex_slug:
            matched = lib.find_matching_game(
                str(item.get("store") or ""),
                str(item.get("app_id") or ""),
                str(item.get("process_name") or ""),
                str(item.get("title") or ""),
                str(item.get("install_dir") or ""),
            )
            if matched:
                ex_slug = matched[0].slug

        if ex_slug:
            res_pair = lib.update_game_from_scan(ex_slug, item)
            if not res_pair:
                continue
            meta, prof = res_pair
            updated += 1
        else:
            meta, prof = lib.add_game(
                title=item.get("title", ""),
                process_name=item.get("process_name", "Game.exe"),
                store=item.get("store", "manual"),
                app_id=item.get("app_id", ""),
                install_dir=item.get("install_dir", ""),
                executable_path=item.get("executable_path", ""),
                launch_uri=item.get("launch_uri", ""),
                size_bytes=int(item.get("size_bytes") or 0),
                version=item.get("version", ""),
                last_updated=item.get("last_updated", ""),
                store_playtime_sec=float(item.get("store_playtime_sec") or 0.0),
            )
            added += 1

        if fetch_covers:
            if on_cover_start is not None:
                on_cover_start(idx, total, meta.title)
            updated_meta, ok, _ = fetch_and_cache_metadata(meta, lib.game_dir(meta.slug))
            if ok:
                lib.save_game(updated_meta, prof)

    parts: List[str] = []
    if added:
        parts.append(f"добавлено: {added}")
    if updated:
        parts.append(f"обновлено: {updated}")
    msg = "Готово (" + ", ".join(parts) + ")" if parts else "Ничего не изменено."
    return added, updated, msg

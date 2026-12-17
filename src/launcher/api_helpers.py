"""
Общие хелперы слоя launcher для LauncherApi:
- единые фабрики ответов `api_ok` / `api_err` / `api_from_result` / `normalize_api_result` (`{"ok": bool, ...}`);
- единая валидация `slug` на границе API (`validate_api_slug`, `require_valid_slug`);
- унифицированные файловые диалоги `pywebview` (`open_file_dialog` / `save_file_dialog`);
- сборка карт профилей для аналитики (`build_analytics_context`);
- дедуплицированная обработка сканирования и импорта игр (`annotate_scanned_games`, `apply_scanned_games`);
- вычисление `effective_store_playtime_sec` и live-статуса игры.
"""

from __future__ import annotations

import functools
import inspect
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from library.manager import GameLibraryManager
from library.metadata import fetch_and_cache_metadata
from launcher.process_match import matching_game_processes, runtime_match_profile
from launcher.runtime import boot_log, send_win32_wm_close
from library.models import (
    GameMeta,
    ScannedGame,
    is_launch_uri_compatible_with_store,
    is_safe_launch_uri,
    stores_conflict,
    is_safe_local_dir_path,
    is_safe_local_executable_path,
    normalize_tags,
    sync_play_status_and_completed,
    validate_slug,
)
from library.scanners import _pick_newer_version, resolve_game_install_dir
from tracker.platform_gate import IS_MACOS, IS_WINDOWS
from tracker.engine import GameTimeTracker
from tracker.io_utils import read_text_bounded, has_symlink_in_path, is_unc_or_control_path
from tracker.models import PROFILE_JSON_MAX_BYTES, GameProfile
from tracker.state import GameState, state_str
from tracker.system_probe import process_names_match

__all__ = [
    "copy_text_to_clipboard",
    "build_llm_profile_prompt",
    "PROFILE_JSON_MAX_BYTES",
    "annotate_scanned_games",
    "api_err",
    "api_from_result",
    "api_ok",
    "apply_meta_settings_update",
    "apply_scanned_games",
    "build_analytics_context",
    "close_game_processes",
    "compute_live_game_status",
    "effective_store_playtime_sec",
    "merge_local_scan_into_meta",
    "normalize_api_result",
    "open_file_dialog",
    "open_folder_dialog",
    "require_valid_slug",
    "save_file_dialog",
    "validate_api_slug",
    "validate_dialog_path",
]



def api_ok(**extra: Any) -> Dict[str, Any]:
    """Единый успешный JSON-ответ JS-API."""
    return {"ok": True, **extra}


def api_err(message: str = "", *, code: str = "", **extra: Any) -> Dict[str, Any]:
    """
    Единый ответ об ошибке JS-API.

    Контракт v3.1:
    - всегда содержит `"ok": False`;
    - при наличии текста ошибки заполняет `"error"` и `"message"` (для обратной совместимости);
    - при наличии машинного кода ошибки добавляет `"code"`.
    """
    out: Dict[str, Any] = {"ok": False}
    msg = str(message or extra.get("error") or extra.get("message") or "").strip()
    if msg:
        out["error"] = msg
        out["message"] = msg
    if code:
        out["code"] = str(code).strip()
    out.update(extra)
    if msg:
        out.setdefault("error", msg)
        out.setdefault("message", msg)
    return out


def api_from_result(
    ok: bool,
    message: str = "",
    *,
    code: str = "",
    **extra: Any,
) -> Dict[str, Any]:
    """Строит унифицированный ответ `api_ok` / `api_err` из булевого флага и сообщения."""
    if ok:
        if message:
            return api_ok(message=message, **extra)
        return api_ok(**extra)
    return api_err(message, code=code, **extra)


def normalize_api_result(res: Any, *, fallback_error: str = "") -> Dict[str, Any]:
    """
    Приводит словарь, возвращённый слоем `library/`, к единому контракту LauncherApi:
    при `ok is False` (и не `cancelled`) гарантирует синхронные ключи `error` и `message`.
    """
    if not isinstance(res, dict):
        return api_err(fallback_error or "Некорректный ответ внутренней операции.")
    out = dict(res)
    ok_val = bool(out.get("ok", False))
    out["ok"] = ok_val
    if not ok_val and not out.get("cancelled"):
        msg = str(out.get("error") or out.get("message") or fallback_error).strip()
        if msg:
            out["error"] = msg
            out["message"] = msg
    return out


def validate_api_slug(
    slug: Any,
    *,
    allow_empty: bool = False,
) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """
    Валидирует `slug` на границе LauncherApi через `library.models.validate_slug`.

    Возвращает `(safe_slug, None)` при успехе либо `(None, api_err(..., code="invalid_slug"))`.
    """
    raw = str(slug or "").strip()
    if not raw:
        if allow_empty:
            return "", None
        return None, api_err("Некорректный идентификатор игры.", code="invalid_slug")
    try:
        return validate_slug(raw), None
    except ValueError:
        return None, api_err("Некорректный идентификатор игры.", code="invalid_slug")


def require_valid_slug(
    param: str = "slug",
    *,
    payload_key: Optional[str] = None,
    allow_empty: bool = False,
    extra_err: Optional[Dict[str, Any]] = None,
) -> Callable[[Callable[..., Dict[str, Any]]], Callable[..., Dict[str, Any]]]:
    """
    Декоратор для публичных методов LauncherApi, единообразно валидирующий `slug`
    (напрямую или внутри dict-аргумента через `payload_key`) до бизнес-логики и диалогов.
    """
    def _decorator(fn: Callable[..., Dict[str, Any]]) -> Callable[..., Dict[str, Any]]:
        sig = inspect.signature(fn)

        @functools.wraps(fn)
        def _wrapper(*args: Any, **kwargs: Any) -> Dict[str, Any]:
            try:
                bound = sig.bind(*args, **kwargs)
            except TypeError:
                return fn(*args, **kwargs)
            bound.apply_defaults()
            if param in bound.arguments:
                raw_val = bound.arguments[param]
                if payload_key is not None:
                    if not isinstance(raw_val, dict):
                        return api_err("Некорректные данные запроса.", code="invalid_payload")
                    safe_slug, err = validate_api_slug(raw_val.get(payload_key, ""), allow_empty=allow_empty)
                    if err is not None:
                        if extra_err:
                            err = dict(err, **extra_err)
                        return err
                    updated_payload = dict(raw_val)
                    updated_payload[payload_key] = safe_slug
                    bound.arguments[param] = updated_payload
                else:
                    safe_slug, err = validate_api_slug(raw_val, allow_empty=allow_empty)
                    if err is not None:
                        if extra_err:
                            err = dict(err, **extra_err)
                        return err
                    bound.arguments[param] = safe_slug
            return fn(*bound.args, **bound.kwargs)

        return _wrapper

    return _decorator


def validate_dialog_path(
    path: Path,
    *,
    message: str = "Недопустимый путь (UNC-пути и символические ссылки запрещены).",
    **extra_err: Any,
) -> Optional[Dict[str, Any]]:
    """Единообразно проверяет путь, выбранный пользователем в системном диалоге, на UNC/control-символы и симлинки."""
    if is_unc_or_control_path(str(path)) or has_symlink_in_path(path):
        return api_err(message, code="unsafe_path", **extra_err)
    return None


def _resolve_dialog_mode(webview_mod: Any, mode: str) -> Any:
    fd = getattr(webview_mod, "FileDialog", None)
    if mode == "SAVE":
        return getattr(fd, "SAVE", getattr(webview_mod, "SAVE_DIALOG", 30))
    if mode == "FOLDER":
        return getattr(fd, "FOLDER", getattr(webview_mod, "FOLDER_DIALOG", 20))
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


def open_folder_dialog(window: Any, webview_mod: Any) -> Optional[Path]:
    """Открывает нативный диалог выбора папки через pywebview."""
    if not window or not webview_mod:
        return None
    mode = _resolve_dialog_mode(webview_mod, "FOLDER")
    if mode is None:
        return None
    try:
        res = window.create_file_dialog(mode)
    except Exception:
        return None
    if not res:
        return None
    first = res[0] if isinstance(res, (list, tuple)) else res
    return Path(str(first)) if first else None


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
    meta: object | None = None,
) -> Tuple[str, bool]:
    """Возвращает (live_state_label, is_running) для игры.

    Имена процесса те же, что у учёта запуска: на macOS .exe и лаунчер
    сопоставляются Mach-O, jar или dll. Общий basename не включает чужую
    версию, если у обеих сторон есть хвост пути.
    """
    match_prof = runtime_match_profile(meta, prof)
    if tr is not None:
        live_st = state_str(tr.current_state)
    elif not prof.enabled:
        live_st = "ВЫКЛ"
    elif tracking_running:
        live_st = "NOT_RUNNING"
    else:
        live_st = "—"
    has_title_filter = bool(str(getattr(prof, "window_title_filter", "") or "").strip())
    is_run = (
        (tr is not None and tr.current_state != GameState.NOT_RUNNING)
        or (not has_title_filter and process_names_match(match_prof.all_process_names(), running_procs))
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
        cs_entry = {
            cs["name"]: bool(cs.get("count_as_play", True))
            for cs in (p.custom_states or [])
            if cs.get("name")
        }
        inv_map[m.slug] = p.count_inventory_as_play
        cut_map[m.slug] = p.count_cutscenes_as_play
        cs_map[m.slug] = cs_entry
        proc_names = p.all_process_names() if hasattr(p, "all_process_names") else [p.process_name]
        for pname in proc_names:
            inv_map[pname] = p.count_inventory_as_play
            cut_map[pname] = p.count_cutscenes_as_play
            cs_map[pname] = cs_entry
    return paths, inv_map, cut_map, cs_map


def annotate_scanned_games(lib: GameLibraryManager, scanned: Sequence[ScannedGame]) -> List[Dict[str, Any]]:
    """Сопоставляет найденные игры с библиотекой и выставляет флаги already_added / needs_relink."""
    existing_games = lib.list_games() if hasattr(lib, "list_games") else None
    out: List[Dict[str, Any]] = []
    for g in scanned:
        d = g.to_dict()
        if existing_games is not None:
            matched = lib.find_matching_game(
                g.store, g.app_id, g.process_name, g.title, g.install_dir, games=existing_games
            )
        else:
            matched = lib.find_matching_game(g.store, g.app_id, g.process_name, g.title, g.install_dir)
        if matched:
            m_meta, _ = matched
            d["already_added"] = True
            d["existing_slug"] = m_meta.slug
            d["existing_store"] = m_meta.store
            reasons: List[str] = []
            if m_meta.store != g.store:
                reasons.append("привязка магазина")
            if m_meta.launch_uri and not is_launch_uri_compatible_with_store(m_meta.launch_uri, g.store):
                reasons.append("исправление URI запуска")
            elif (
                not m_meta.launch_uri
                and bool(g.launch_uri)
                and is_safe_launch_uri(g.launch_uri)
                and is_launch_uri_compatible_with_store(g.launch_uri, g.store)
            ):
                reasons.append("URI запуска")
            if not m_meta.install_dir and bool(g.install_dir) and is_safe_local_dir_path(g.install_dir):
                reasons.append("папка установки")
            if not m_meta.executable_path and bool(g.executable_path) and is_safe_local_executable_path(g.executable_path):
                reasons.append("путь к исполняемому файлу")
            if m_meta.size_bytes <= 0 and g.size_bytes > 0:
                reasons.append("размер на диске")
            if not m_meta.last_updated and bool(g.last_updated):
                reasons.append("дата обновления")
            if g.store_playtime_sec > 0 and (
                m_meta.store_playtime_sec <= 0
                or float(g.store_playtime_sec) >= float(m_meta.store_playtime_sec) + 60.0
            ):
                reasons.append("время в магазине")
            meta_already_checked = bool(m_meta.metadata_checked_at) or bool(m_meta.metadata_sources)
            if not meta_already_checked:
                if not m_meta.hero_image:
                    reasons.append("поиск обложки")
                if not m_meta.description:
                    reasons.append("поиск описания")
            d["can_update"] = True
            d["update_reasons"] = reasons
            d["needs_relink"] = bool(reasons)
        else:
            d["already_added"] = False
            d["existing_slug"] = ""
            d["existing_store"] = ""
            d["can_update"] = False
            d["update_reasons"] = []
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
    get_launched_sec: Optional[Callable[[str], float]] = None,
) -> Tuple[int, int, str]:
    """Добавляет/обновляет выбранные игры из сканера и возвращает (added, updated, message)."""
    total = len(items)
    added = 0
    updated = 0
    for idx, item in enumerate(items, 1):
        title_lbl = str(item.get("title") or item.get("process_name") or f"Игра #{idx}")
        if on_item_start is not None:
            on_item_start(idx, total, title_lbl)

        incoming_store = str(item.get("store") or "manual").strip() or "manual"
        ex_slug = str(item.get("existing_slug") or "").strip()
        if ex_slug:
            existing_pair = lib.get_game(ex_slug)
            if not existing_pair or stores_conflict(existing_pair[0].store, incoming_store):
                ex_slug = ""
        if not ex_slug:
            matched = lib.find_matching_game(
                incoming_store,
                str(item.get("app_id") or ""),
                str(item.get("process_name") or ""),
                str(item.get("title") or ""),
                str(item.get("install_dir") or ""),
            )
            if matched:
                ex_slug = matched[0].slug

        if ex_slug:
            cur_launched = float(get_launched_sec(ex_slug)) if get_launched_sec is not None else 0.0
            res_pair = lib.update_game_from_scan(ex_slug, item, current_launched_sec=cur_launched)
            if not res_pair:
                continue
            meta, prof = res_pair
            updated += 1
        else:
            raw_idir = str(item.get("install_dir") or "").strip()
            safe_idir = raw_idir if raw_idir and is_safe_local_dir_path(raw_idir) else ""
            raw_exe = str(item.get("executable_path") or "").strip()
            safe_exe = raw_exe if raw_exe and is_safe_local_executable_path(raw_exe) else ""
            raw_uri = str(item.get("launch_uri") or "").strip()
            safe_uri = (
                raw_uri
                if (raw_uri and is_safe_launch_uri(raw_uri) and is_launch_uri_compatible_with_store(raw_uri, incoming_store))
                else ""
            )
            meta, prof = lib.add_game(
                title=item.get("title", ""),
                process_name=item.get("process_name", "Game.exe"),
                store=item.get("store", "manual"),
                app_id=item.get("app_id", ""),
                install_dir=safe_idir,
                executable_path=safe_exe,
                launch_uri=safe_uri,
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
            target_meta = updated_meta if ok else meta
            target_meta.metadata_checked_at = datetime.now().isoformat(timespec="seconds")
            lib.save_game(target_meta, prof)

    parts: List[str] = []
    if added:
        parts.append(f"добавлено: {added}")
    if updated:
        parts.append(f"обновлено: {updated}")
    msg = "Готово (" + ", ".join(parts) + ")" if parts else "Ничего не изменено."
    return added, updated, msg


def merge_local_scan_into_meta(
    meta: GameMeta,
    matched_sg: ScannedGame,
    *,
    launched_sec: float = 0.0,
) -> bool:
    """Обновляет локальные поля `GameMeta` из найденного манифеста сканера с валидацией путей."""
    if stores_conflict(meta.store, matched_sg.store):
        return False
    if matched_sg.store and meta.store == "manual":
        meta.store = matched_sg.store
    if matched_sg.app_id and not meta.app_id:
        meta.app_id = matched_sg.app_id
    if matched_sg.version:
        meta.version = _pick_newer_version(
            meta.version, matched_sg.version, prefer_candidate_if_incomparable=True
        )
    if matched_sg.size_bytes > 0:
        meta.size_bytes = matched_sg.size_bytes
    if matched_sg.last_updated:
        meta.last_updated = matched_sg.last_updated
    if matched_sg.install_dir and is_safe_local_dir_path(matched_sg.install_dir):
        meta.install_dir = matched_sg.install_dir
    if matched_sg.executable_path and is_safe_local_executable_path(matched_sg.executable_path):
        meta.executable_path = matched_sg.executable_path
    if (
        matched_sg.launch_uri
        and is_safe_launch_uri(matched_sg.launch_uri)
        and is_launch_uri_compatible_with_store(matched_sg.launch_uri, meta.store)
    ):
        meta.launch_uri = matched_sg.launch_uri
    elif meta.launch_uri and not is_launch_uri_compatible_with_store(meta.launch_uri, meta.store):
        meta.launch_uri = ""
    if matched_sg.store_playtime_sec > 0:
        cur_eff = effective_store_playtime_sec(meta, launched_sec)
        if matched_sg.store_playtime_sec >= cur_eff:
            meta.store_playtime_sec = float(matched_sg.store_playtime_sec)
            meta.store_playtime_anchor_sec = float(launched_sec)
    return True


def apply_meta_settings_update(meta: GameMeta, m_in: Dict[str, Any]) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """Валидирует и применяет пользовательские изменения метаданных из save_game_settings()."""
    if "launch_uri" in m_in:
        new_uri = str(m_in["launch_uri"] or "").strip()
        if new_uri and not is_safe_launch_uri(new_uri):
            return False, api_err(
                "Недопустимый launch_uri (разрешены только игровые схемы: steam://, com.epicgames.launcher://, goggalaxy:// и т. п.)."
            )
        meta.launch_uri = new_uri
    if m_in.get("title"):
        meta.title = str(m_in["title"]).strip()
    exe_changed = False
    if "executable_path" in m_in:
        new_exe = str(m_in["executable_path"]).strip().strip('"').strip("'").strip()
        if new_exe and not is_safe_local_executable_path(new_exe):
            return False, api_err(
                "Недопустимый путь к исполняемому файлу (сетевые UNC-пути, скрипты и системные интерпретаторы запрещены).",
                code="invalid_path",
            )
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
    if "play_status" in m_in:
        sync_play_status_and_completed(meta, play_status=m_in.get("play_status"))
    if "tags" in m_in:
        meta.tags = normalize_tags(m_in.get("tags"))
    for hk in ("hltb_main_hours", "hltb_extra_hours", "hltb_complete_hours"):
        if hk in m_in:
            try:
                setattr(meta, hk, round(max(0.0, float(m_in[hk] or 0)), 1))
            except (TypeError, ValueError):
                pass
    return exe_changed, None


def close_game_processes(
    meta: GameMeta,
    prof: GameProfile,
    *,
    force: bool = False,
    invalidate_procs_cb: Optional[Callable[[], None]] = None,
) -> Dict[str, Any]:
    """Мягко (WM_CLOSE/terminate) или принудительно (kill) завершает процессы игры.

    Совпадение то же, что у живого статуса: эффективное имя и jar/dll из cmdline.
    Хвост пути не даёт закрыть чужую версию с тем же basename.
    """
    try:
        from tracker import system_probe

        psutil_mod = system_probe.psutil
        if psutil_mod is None:
            return api_err("Модуль psutil недоступен.")
        matched = matching_game_processes(meta, prof)
        if not matched:
            if invalidate_procs_cb is not None:
                invalidate_procs_cb()
            return api_err(f"Процесс {prof.process_name} уже не запущен.")

        if not force:
            if IS_WINDOWS:
                send_win32_wm_close({p.pid for p in matched})
            else:
                for p in matched:
                    try:
                        p.terminate()
                    except (psutil_mod.Error, OSError):
                        pass
            _, alive = psutil_mod.wait_procs(matched, timeout=5.0)
            if invalidate_procs_cb is not None:
                invalidate_procs_cb()
            if not alive:
                return api_ok(still_running=False, message=f"Игра «{meta.title}» корректно закрыта.")
            return api_err(
                f"«{meta.title}» не закрылась за 5 сек (возможно, открыто окно подтверждения сохранения).",
                still_running=True,
            )

        for p in matched:
            try:
                p.terminate()
            except (psutil_mod.Error, OSError):
                pass
        _, alive = psutil_mod.wait_procs(matched, timeout=3.0)
        for p in alive:
            try:
                p.kill()
            except (psutil_mod.Error, OSError):
                pass
        if invalidate_procs_cb is not None:
            invalidate_procs_cb()
        return api_ok(still_running=False, message=f"Игра «{meta.title}» принудительно завершена.")
    except Exception as e:
        if invalidate_procs_cb is not None:
            invalidate_procs_cb()
        return api_err(f"Не удалось закрыть игру: {e}")


_STORE_DISPLAY_RU = {
    "steam": "Steam",
    "epic": "Epic Games",
    "gog": "GOG",
    "xbox": "Xbox / Game Pass",
    "ubisoft": "Ubisoft Connect",
    "ea": "EA App",
    "itch": "Itch.io",
    "minecraft": "Minecraft",
    "horizon": "Horizon",
    "emulator": "Эмулятор",
    "manual": "Вручную (локальная установка)",
}


def _load_master_prompt_template() -> str:
    """Читает шаблон мастер-промпта из master_prompt.md (внутри блока ```` ... ````)."""
    candidates = [
        Path(__file__).resolve().parents[2] / "master_prompt.md",
        Path.cwd() / "master_prompt.md",
    ]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.insert(0, Path(meipass) / "master_prompt.md")
    raw = ""
    for p in candidates:
        try:
            if p.is_file():
                raw = read_text_bounded(p, max_bytes=256 * 1024)
                break
        except OSError:
            continue
    if not raw:
        return ""
    m = re.search(r"````\s*\n(.*?)\n````", raw, re.S)
    return m.group(1).strip() if m else raw.strip()


def build_llm_profile_prompt(meta: GameMeta, prof: GameProfile) -> str:
    """Формирует готовый к вставке промпт для LLM с подставленными данными конкретной игры."""
    tpl = _load_master_prompt_template()
    if not tpl:
        raise FileNotFoundError("Файл master_prompt.md не найден.")

    title = str(meta.title or meta.slug).strip()
    year_m = re.search(r"\b(19\d{2}|20\d{2})\b", str(meta.release_date or ""))
    title_parts = [title]
    if year_m and year_m.group(1) not in title:
        title_parts.append(f"({year_m.group(1)})")
    if meta.developer:
        title_parts.append(f"— {str(meta.developer).strip()}")
    game_line = " ".join(title_parts)

    langs = [str(x).lower() for x in (prof.ocr_languages or []) if str(x).strip()]
    if len(langs) == 1 and langs[0].startswith("ru"):
        lang_line = "ru"
    elif len(langs) == 1 and langs[0].startswith("en"):
        lang_line = "en"
    else:
        lang_line = "ru+en"

    input_line = (
        "клавиатура+мышь"
        if bool(getattr(prof, "ocr_only_when_cursor_visible", False))
        else "смешанное (клавиатура+мышь / геймпад)"
    )

    plat_parts: List[str] = [_STORE_DISPLAY_RU.get(str(meta.store or "manual"), str(meta.store or "manual"))]
    if meta.app_id:
        plat_parts.append(f"AppID: {meta.app_id}")
    proc = str(prof.process_name or meta.process_name or "").strip()
    if proc:
        plat_parts.append(f"процесс: {proc}")
    extra_procs = [str(p).strip() for p in (prof.process_names or []) if str(p).strip() and str(p).strip().lower() != proc.lower()]
    if extra_procs:
        plat_parts.append("доп. процессы: " + ", ".join(extra_procs))
    if prof.window_title_filter:
        plat_parts.append(f"фильтр окна: {prof.window_title_filter}")
    if meta.version:
        plat_parts.append(f"версия: {meta.version}")
    plat_line = "; ".join(plat_parts)

    prompt = tpl
    prompt = prompt.replace("- **Игра:** [НАЗВАНИЕ ИГРЫ]", f"- **Игра:** {game_line}", 1)
    prompt = prompt.replace("- **Язык интерфейса в игре:** [ru / en / ru+en]", f"- **Язык интерфейса в игре:** {lang_line}", 1)
    prompt = prompt.replace("- **Устройство ввода:** [клавиатура+мышь / геймпад / смешанное]", f"- **Устройство ввода:** {input_line}", 1)
    prompt = prompt.replace(
        "- **Платформа / особенности (если есть):** [Steam / GOG / EGS / моды / кастомный лаунчер]",
        f"- **Платформа / особенности (если есть):** {plat_line}",
        1,
    )
    return prompt


def copy_text_to_clipboard(text: str) -> bool:
    """Кладёт Unicode-текст в системный буфер обмена.

    Windows — CF_UNICODETEXT. macOS — NSPasteboard; если AppKit недоступен
    или запись не удалась, текст уходит в /usr/bin/pbcopy. На остальных ОС
    возвращает False: фронтенд тогда пробует navigator.clipboard.
    """
    payload = str(text or "")
    if IS_WINDOWS:
        return _copy_text_to_windows_clipboard(payload)
    if IS_MACOS:
        if _copy_text_to_macos_pasteboard(payload):
            return True
        return _copy_text_via_pbcopy(payload)
    return False


def _copy_text_to_macos_pasteboard(text: str) -> bool:
    """Пишет текст в общий NSPasteboard. False — повод вызвать pbcopy."""
    try:
        from AppKit import NSPasteboard
        from Foundation import NSString
    except ImportError as exc:
        boot_log(f"[CLIP] AppKit недоступен, буфер через pbcopy: {exc.__class__.__name__}")
        return False
    try:
        pasteboard = NSPasteboard.generalPasteboard()
        pasteboard.clearContents()
        wrote = pasteboard.writeObjects_([NSString.stringWithString_(text)])
        return bool(wrote)
    except Exception as exc:
        boot_log(f"[CLIP] NSPasteboard не записал текст: {exc.__class__.__name__}")
        return False


def _copy_text_via_pbcopy(text: str) -> bool:
    """Кладёт UTF-8 в буфер через /usr/bin/pbcopy, без shell."""
    import subprocess

    try:
        proc = subprocess.run(
            ["/usr/bin/pbcopy"],
            input=text.encode("utf-8"),
            check=False,
            capture_output=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        boot_log(f"[CLIP] pbcopy не выполнен: {exc.__class__.__name__}")
        return False
    if proc.returncode != 0:
        boot_log(f"[CLIP] pbcopy завершился с кодом {proc.returncode}")
        return False
    return True


def _copy_text_to_windows_clipboard(text: str) -> bool:
    """Копирует Unicode-текст напрямую в системный буфер обмена Windows (CF_UNICODETEXT)."""
    import ctypes

    cf_unicodetext = 13
    gmem_moveable = 0x0002
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32

    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.restype = ctypes.c_int
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = ctypes.c_int
    user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = ctypes.c_int

    kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = ctypes.c_int
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.restype = ctypes.c_void_p

    data = (str(text or "") + "\0").encode("utf-16-le")
    if not user32.OpenClipboard(None):
        return False
    hglobal = None
    try:
        user32.EmptyClipboard()
        hglobal = kernel32.GlobalAlloc(gmem_moveable, len(data))
        if not hglobal:
            return False
        ptr = kernel32.GlobalLock(hglobal)
        if not ptr:
            kernel32.GlobalFree(hglobal)
            return False
        try:
            ctypes.memmove(ptr, data, len(data))
        finally:
            kernel32.GlobalUnlock(hglobal)
        if not user32.SetClipboardData(cf_unicodetext, hglobal):
            kernel32.GlobalFree(hglobal)
            return False
        hglobal = None
        return True
    except OSError:
        if hglobal:
            kernel32.GlobalFree(hglobal)
        return False
    finally:
        user32.CloseClipboard()

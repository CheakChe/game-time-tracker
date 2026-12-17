"""Доменный миксин LauncherApi: CRUD-операции по сессиям (удаление, объединение, обновление сегментов)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

from launcher.api_helpers import api_err, api_ok, require_valid_slug
from tracker.session_crud import (
    delete_session as _delete_session_file,
    merge_sessions as _merge_sessions_file,
    update_session_segments as _update_session_segments_file,
)

__all__ = ["SessionsApiMixin"]


class SessionsApiMixin:
    def _mutate_session_timeline_locked(
        self,
        slug: str,
        mutate_fn: Callable[[Path, Any], Dict[str, Any]],
        *,
        forbid_session_ids: Iterable[str] = (),
    ) -> Dict[str, Any]:
        pair, err = self._require_game(slug)
        if err:
            return err
        _meta, prof = pair
        try:
            with self._timeline_write_lock(slug, forbid_session_ids=forbid_session_ids) as (_tr, lock_err):
                if lock_err is not None:
                    return lock_err
                res = mutate_fn(Path(prof.jsonl_log_file), prof)
        except ValueError as e:
            return api_err(str(e))
        except OSError as e:
            return api_err(f"Ошибка записи журнала сессий: {e}")

        if not res.get("ok"):
            return api_err(str(res.get("error") or "Не удалось обновить сессию."))

        self._invalidate_game_caches(slug)
        self._reload_history_totals(slug)
        res_out = dict(res)
        res_out.pop("ok", None)
        return api_ok(totals=self._combined_totals(slug), **res_out)

    @require_valid_slug()
    def delete_session(self, slug: str, session_id: str) -> Dict[str, Any]:
        """Удаляет выбранную завершённую сессию игры из timeline.jsonl."""
        sid = str(session_id or "").strip()
        if not sid:
            return api_err("Не указан идентификатор сессии.")
        res = self._mutate_session_timeline_locked(
            slug,
            lambda path, _prof: _delete_session_file(path, sid),
            forbid_session_ids=(sid,),
        )
        if res.get("ok"):
            res["message"] = "Сессия удалена."
        return res

    @require_valid_slug()
    def merge_sessions(
        self,
        slug: str,
        session_ids: List[str],
        bridge_gap_state: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Объединяет две и более завершённые сессии игры в один session_id."""
        if not isinstance(session_ids, list):
            return api_err("Передайте список идентификаторов сессий для объединения.")
        clean_ids = [str(s or "").strip() for s in session_ids if str(s or "").strip()]
        if len(set(clean_ids)) < 2:
            return api_err("Для объединения выберите минимум 2 сессии.")
        gap_state = str(bridge_gap_state or "").strip() or None
        res = self._mutate_session_timeline_locked(
            slug,
            lambda path, _prof: _merge_sessions_file(path, clean_ids, bridge_gap_state=gap_state),
            forbid_session_ids=clean_ids,
        )
        if res.get("ok"):
            res["message"] = f"Объединено сессий: {len(res.get('merged_session_ids') or clean_ids)}."
        return res

    @require_valid_slug()
    def update_session_segments(
        self,
        slug: str,
        session_id: str,
        segments: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Заменяет интервалы завершённой сессии нормализованным списком сегментов."""
        sid = str(session_id or "").strip()
        if not sid:
            return api_err("Не указан идентификатор сессии.")
        if not isinstance(segments, list) or not segments:
            return api_err("Список сегментов сессии не может быть пустым.")

        def _do_update(path: Path, prof: Any) -> Dict[str, Any]:
            custom_names = [
                str(cs.get("name") or "").strip()
                for cs in (prof.custom_states or [])
                if isinstance(cs, dict) and str(cs.get("name") or "").strip()
            ]
            return _update_session_segments_file(
                path,
                sid,
                segments,
                allowed_custom_states=custom_names,
            )

        res = self._mutate_session_timeline_locked(
            slug,
            _do_update,
            forbid_session_ids=(sid,),
        )
        if res.get("ok"):
            res["message"] = "Сессия обновлена."
        return res

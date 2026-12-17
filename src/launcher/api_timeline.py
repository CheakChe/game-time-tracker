"""Доменный миксин LauncherApi: аналитика, детали сессий и меток, CRUD меток и смертей."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from launcher.api_helpers import (
    api_err,
    api_ok,
    build_analytics_context,
    require_valid_slug,
    save_file_dialog,
    validate_dialog_path,
    validate_api_slug,
)
from tracker.analytics import load_annotation_detail, load_jsonl_analytics, load_session_detail
from tracker.platform_gate import activity_heatmap_color
from tracker.analytics_reports import (
    build_nested_annotations_comparison,
    build_period_summary,
    export_game_markdown_card,
    export_sessions_csv,
)
from tracker.io_utils import atomic_write_text, file_stat_sig
from tracker.timeline_crud import (
    _normalize_iso_timestamp,
    _parse_iso_safe,
    add_death_event,
    delete_death_event,
    now_iso,
    update_death_event,
)

__all__ = ["TimelineApiMixin"]


class TimelineApiMixin:
    @require_valid_slug("slug", allow_empty=True)
    def get_session_detail(self, session_id: str, process_name: str = "", slug: str = "") -> Dict[str, Any]:
        sid = str(session_id or "").strip()
        if not sid:
            return api_err("Не указан идентификатор сессии.")
        games: Optional[List[Any]] = None

        def _all_games() -> List[Any]:
            nonlocal games
            if games is None:
                games = self._lib.list_games()
            return games

        target_pair = self._lib.get_game(slug) if slug else None
        if not target_pair and process_name:
            p_low = process_name.strip().lower()
            for m, p in _all_games():
                if p.matches_process(p_low):
                    target_pair = (m, p)
                    break

        pairs = [target_pair] if target_pair else _all_games()
        paths, inv_map, cut_map, cs_map = build_analytics_context(self._lib, pairs, only_existing=True)
        game_key_by_path: Dict[Path, str] = {}
        for m_pair, p_pair in pairs:
            jl_p = Path(p_pair.jsonl_log_file) if p_pair.jsonl_log_file else (self._lib.game_dir(m_pair.slug) / "timeline.jsonl")
            if jl_p.exists():
                game_key_by_path[jl_p] = m_pair.slug

        detail = load_session_detail(
            paths,
            session_id=sid,
            process_filter=process_name or None,
            count_inventory_map=inv_map,
            count_cutscenes_map=cut_map,
            custom_states_map=cs_map,
            process_names=target_pair[1].all_process_names() if target_pair else None,
            game_key_by_path=game_key_by_path,
        )
        if not detail and target_pair:
            detail = load_session_detail(
                paths,
                session_id=sid,
                process_filter=None,
                count_inventory_map=inv_map,
                count_cutscenes_map=cut_map,
                custom_states_map=cs_map,
                process_names=None,
                game_key_by_path=game_key_by_path,
            )
        if not detail:
            return api_err("Данные сессии не найдены в журнале.")

        if not target_pair and detail.get("process"):
            p_low = str(detail["process"]).lower()
            for m, p in _all_games():
                if p.matches_process(p_low):
                    target_pair = (m, p)
                    break

        is_live = False
        if target_pair:
            m, p = target_pair
            detail["game_title"] = m.title
            detail["slug"] = m.slug
            detail["custom_states"] = p.custom_states or []
            tr = self._tracker_ctrl.get_tracker(m.slug)
            if tr is not None and str(getattr(tr.jsonl_logger, "session_id", "") or "").strip() == sid:
                is_live = True
        else:
            detail["game_title"] = detail.get("process") or "Игра"
            detail["slug"] = ""
            detail["custom_states"] = []
        detail["is_active_live"] = is_live

        return api_ok(session=detail)

    @require_valid_slug("slug", allow_empty=True)
    def get_annotation_detail(self, slug: str = "", ann_id: str = "", process_name: str = "") -> Dict[str, Any]:
        aid = str(ann_id or "").strip()
        if not aid:
            return api_err("Не указан идентификатор метки.")
        games: Optional[List[Any]] = None

        def _all_games() -> List[Any]:
            nonlocal games
            if games is None:
                games = self._lib.list_games()
            return games

        target_pair = self._lib.get_game(slug) if slug else None
        target_ann = None

        if target_pair:
            for a in self._load_annotations_cached(target_pair[0].slug):
                if str(a.get("id") or "") == aid:
                    target_ann = a
                    break

        if not target_ann:
            p_low = str(process_name or "").strip().lower()
            for m, p in _all_games():
                if p_low and not p.matches_process(p_low):
                    continue
                for a in self._load_annotations_cached(m.slug):
                    if str(a.get("id") or "") == aid:
                        target_pair = (m, p)
                        target_ann = a
                        break
                if target_ann:
                    break

        if not target_ann and process_name:
            for m, p in _all_games():
                for a in self._load_annotations_cached(m.slug):
                    if str(a.get("id") or "") == aid:
                        target_pair = (m, p)
                        target_ann = a
                        break
                if target_ann:
                    break

        if not target_pair or not target_ann:
            return api_err("Метка не найдена.")

        m, p = target_pair
        paths, inv_map, cut_map, cs_map = build_analytics_context(self._lib, [(m, p)], only_existing=False)
        game_key_by_path = {tp: m.slug for tp in paths}
        detail = load_annotation_detail(
            paths,
            annotation=target_ann,
            process_filter=p.process_name,
            count_inventory_map=inv_map,
            count_cutscenes_map=cut_map,
            custom_states_map=cs_map,
            process_names=p.all_process_names(),
            game_key_by_path=game_key_by_path,
            filter_by_process=False,
        )
        if not detail:
            return api_err("Не удалось построить сводку по метке.")

        detail["game_title"] = m.title
        detail["slug"] = m.slug
        detail["custom_states"] = p.custom_states or []
        return api_ok(session=detail)

    @require_valid_slug("slug", allow_empty=True)
    def get_analytics(
        self,
        slug: str = "",
        exclude_tests: bool = False,
        days: int = 0,
        slugs: Optional[List[str]] = None,
        date_from: str = "",
        date_to: str = "",
    ) -> Dict[str, Any]:
        return self._get_analytics_impl(
            slug=slug,
            exclude_tests=exclude_tests,
            days=days,
            slugs=slugs,
            date_from=date_from,
            date_to=date_to,
            skip_flush=False,
        )

    def _get_analytics_impl(
        self,
        slug: str = "",
        exclude_tests: bool = False,
        days: int = 0,
        slugs: Optional[List[str]] = None,
        date_from: str = "",
        date_to: str = "",
        *,
        skip_flush: bool = False,
    ) -> Dict[str, Any]:
        if not skip_flush:
            self._tracker_ctrl.flush_live_trackers_for_analytics()
        df = str(date_from or "").strip()[:10] or None
        dt = str(date_to or "").strip()[:10] or None
        if df and dt and df > dt:
            df, dt = dt, df
        today_iso = datetime.now().strftime("%Y-%m-%d")
        if df is None and dt is None and days and days > 0:
            df = (datetime.now() - timedelta(days=max(0, int(days) - 1))).strftime("%Y-%m-%d")

        if slug:
            pair, err = self._require_game(slug)
            if err:
                return err
            meta, prof = pair
            anns = self._load_annotations_cached(slug)
            paths, inv_map, cut_map, cs_play_map = build_analytics_context(self._lib, [(meta, prof)], only_existing=False)
            tpath = paths[0] if paths else Path(prof.jsonl_log_file)
            t_sig = file_stat_sig(tpath)
            a_sig = file_stat_sig(self._lib.game_dir(slug) / "annotations.json")
            cs_sig = tuple(
                sorted((str(c.get("name", "")), bool(c.get("count_as_play", True))) for c in (prof.custom_states or []))
            )
            prof_sig = (
                tuple(prof.all_process_names()),
                bool(prof.count_inventory_as_play),
                bool(prof.count_cutscenes_as_play),
                cs_sig,
            )
            cache_key = (slug, df, dt, bool(exclude_tests), today_iso if dt is None else None)
            cache_sig = (t_sig, a_sig, prof_sig)
            hit, cached = self._analytics_cache.get(cache_key, cache_sig)
            if hit and cached is not None:
                return cached
            data = load_jsonl_analytics(
                paths,
                date_from=df,
                date_to=dt,
                count_inventory_map=inv_map,
                count_cutscenes_map=cut_map,
                annotations=anns,
                exclude_tests=bool(exclude_tests),
                custom_states_map=cs_play_map,
                game_key_by_path={tpath: slug},
                heatmap_color=activity_heatmap_color(),
            )
            data["annotations"] = anns
            data["custom_states"] = list(prof.custom_states or [])
            return self._analytics_cache.set(cache_key, cache_sig, api_ok(**data))

        selected_set: set[str] = set()
        for raw_s in (slugs or []):
            if not str(raw_s or "").strip():
                continue
            safe_s, s_err = validate_api_slug(raw_s)
            if s_err is not None or safe_s is None:
                return s_err or api_err("Некорректный идентификатор игры.", code="invalid_slug")
            selected_set.add(safe_s)

        all_games = self._lib.list_games()
        games = [pair for pair in all_games if (not selected_set or pair[0].slug in selected_set)]
        paths, inv_map, cut_map, cs_play_map = build_analytics_context(self._lib, games, only_existing=False)

        global_sigs: List[Any] = []
        for idx, (m, p) in enumerate(games):
            tp = paths[idx] if idx < len(paths) else Path(p.jsonl_log_file)
            t_sig = file_stat_sig(tp)
            a_sig = file_stat_sig(self._lib.game_dir(m.slug) / "annotations.json")
            cs_sig = tuple(sorted((str(c.get("name", "")), bool(c.get("count_as_play", True))) for c in (p.custom_states or [])))
            global_sigs.append((
                m.slug,
                m.title,
                m.store,
                tuple(m.genres or ()),
                tuple(p.all_process_names()),
                bool(p.count_inventory_as_play),
                bool(p.count_cutscenes_as_play),
                cs_sig,
                t_sig,
                a_sig,
            ))
        g_cache_key = ("__global__", tuple(sorted(selected_set)), df, dt, bool(exclude_tests), today_iso if dt is None else None)
        g_cache_sig = tuple(global_sigs)
        g_hit, g_cached = self._analytics_cache.get(g_cache_key, g_cache_sig)
        if g_hit and g_cached is not None:
            return g_cached

        all_custom_states: List[Dict[str, Any]] = []
        seen_cs: set[str] = set()
        for _, p in games:
            for cs in (p.custom_states or []):
                if cs["name"].lower() not in seen_cs:
                    seen_cs.add(cs["name"].lower())
                    all_custom_states.append(cs)

        all_anns: List[Dict[str, Any]] = []
        for m, _ in games:
            for ann in self._load_annotations_cached(m.slug):
                item = dict(ann)
                item.setdefault("process", m.process_name)
                item["slug"] = m.slug
                all_anns.append(item)

        game_key_by_path: Dict[Path, str] = {
            paths[idx]: m.slug for idx, (m, _) in enumerate(games) if idx < len(paths)
        }
        data = load_jsonl_analytics(
            paths,
            date_from=df,
            date_to=dt,
            count_inventory_map=inv_map,
            count_cutscenes_map=cut_map,
            annotations=all_anns,
            exclude_tests=bool(exclude_tests),
            custom_states_map=cs_play_map,
            game_key_by_path=game_key_by_path,
            heatmap_color=activity_heatmap_color(),
        )
        data["custom_states"] = all_custom_states
        meta_by_slug: Dict[str, Any] = {m.slug: m for m, _ in games}
        meta_by_proc: Dict[str, Any] = {}
        for m, p in games:
            for pn in p.all_process_names():
                meta_by_proc.setdefault(pn.lower(), m)
        by_genre: Dict[str, float] = {}
        by_store: Dict[str, float] = {}
        for row in data.get("by_game", []):
            row_slug = str(row.get("slug") or "")
            m = meta_by_slug.get(row_slug) if row_slug else None
            if m is None:
                m = meta_by_proc.get(str(row.get("process") or "").lower())
            if m:
                row["title"] = m.title
                row["slug"] = m.slug
                row["store"] = m.store
                row["genres"] = list(m.genres)
                st = m.store or "manual"
                by_store[st] = by_store.get(st, 0.0) + float(row.get("real_play_sec") or 0.0)
                for gn in (m.genres or []):
                    by_genre[gn] = by_genre.get(gn, 0.0) + float(row.get("real_play_sec") or 0.0)
            else:
                row["title"] = row.get("process", "")
                row["slug"] = ""
                row["store"] = "manual"
                row["genres"] = []
        data["by_genre"] = [
            {"genre": k, "real_play_sec": round(v, 1)}
            for k, v in sorted(by_genre.items(), key=lambda kv: kv[1], reverse=True)[:10]
        ]
        data["by_store"] = [
            {"store": k, "real_play_sec": round(v, 1)}
            for k, v in sorted(by_store.items(), key=lambda kv: kv[1], reverse=True)
        ]
        return self._analytics_cache.set(g_cache_key, g_cache_sig, api_ok(**data))

    @require_valid_slug()
    def add_annotation(
        self,
        slug: str,
        label: str,
        start: str,
        end: str,
        is_test: bool = False,
        parent_id: str = "",
    ) -> Dict[str, Any]:
        if (maint_err := self._reject_if_maintenance()):
            return maint_err
        pair, err = self._require_game(slug)
        if err:
            return err
        lbl = str(label or "").strip()
        if not lbl:
            return api_err("Введите название метки.")
        st_dt = _parse_iso_safe(start)
        en_dt = _parse_iso_safe(end)
        if not st_dt or not en_dt or en_dt <= st_dt:
            return api_err("Укажите корректные начало и конец (конец позже начала).")
        _meta, prof = pair
        anns = self._lib.load_annotations(slug)
        pid = str(parent_id or "").strip() or None
        if pid and not any(a.get("id") == pid for a in anns):
            pid = None
        new_id = uuid.uuid4().hex[:10]
        anns.append({
            "id": new_id,
            "process": prof.process_name,
            "label": lbl,
            "parent_id": pid,
            "active": False,
            "start": start,
            "end": end,
            "segments": [{"start": start, "end": end}],
            "is_test": bool(is_test),
        })
        self._lib.save_annotations(slug, anns)
        self._invalidate_game_caches(slug)
        return api_ok(id=new_id, message=f"Метка «{lbl}» сохранена.")

    @require_valid_slug()
    def start_annotation(
        self,
        slug: str,
        label: str,
        parent_id: str = "",
        is_test: bool = False,
    ) -> Dict[str, Any]:
        if (maint_err := self._reject_if_maintenance()):
            return maint_err
        pair, err = self._require_game(slug, "Сначала выберите игру.")
        if err:
            return err
        lbl = str(label or "").strip() or "Этап"
        _meta, prof = pair
        anns = self._lib.load_annotations(slug)
        pid = str(parent_id or "").strip() or None
        if pid and not any(a.get("id") == pid for a in anns):
            pid = None
        now_s = now_iso()
        new_id = uuid.uuid4().hex[:10]
        anns.append({
            "id": new_id,
            "process": prof.process_name,
            "label": lbl,
            "parent_id": pid,
            "active": True,
            "start": now_s,
            "end": None,
            "segments": [{"start": now_s, "end": None}],
            "is_test": bool(is_test),
        })
        self._lib.save_annotations(slug, anns)
        self._invalidate_game_caches(slug)
        return api_ok(id=new_id, message=f"Метка «{lbl}» запущена.")

    @require_valid_slug()
    def stop_annotation(self, slug: str, ann_id: str) -> Dict[str, Any]:
        if (maint_err := self._reject_if_maintenance()):
            return maint_err
        pair, err = self._require_game(slug)
        if err:
            return err
        anns = self._lib.load_annotations(slug)
        now_s = now_iso()
        found = None
        for a in anns:
            if a.get("id") == ann_id:
                found = a
                segs = a.get("segments")
                if isinstance(segs, list) and segs:
                    for seg in segs:
                        if not seg.get("end"):
                            seg["end"] = now_s
                else:
                    a["segments"] = [{"start": a.get("start") or now_s, "end": now_s}]
                a["end"] = now_s
                a["active"] = False
                break
        if not found:
            return api_err("Метка не найдена.")
        self._lib.save_annotations(slug, anns)
        self._invalidate_game_caches(slug)
        return api_ok(message=f"Метка «{found.get('label', '')}» завершена.")

    @require_valid_slug()
    def resume_annotation(self, slug: str, ann_id: str) -> Dict[str, Any]:
        if (maint_err := self._reject_if_maintenance()):
            return maint_err
        pair, err = self._require_game(slug)
        if err:
            return err
        anns = self._lib.load_annotations(slug)
        now_s = now_iso()
        found = None
        for a in anns:
            if a.get("id") == ann_id:
                found = a
                segs = a.get("segments")
                if not isinstance(segs, list) or not segs:
                    segs = []
                    if a.get("start"):
                        segs.append({"start": a["start"], "end": a.get("end") or now_s})
                if segs and not segs[-1].get("end"):
                    return api_ok(message=f"Метка «{a.get('label', '')}» уже активна.")
                segs.append({"start": now_s, "end": None})
                a["segments"] = segs
                a["active"] = True
                a["end"] = None
                break
        if not found:
            return api_err("Метка не найдена.")
        self._lib.save_annotations(slug, anns)
        self._invalidate_game_caches(slug)
        return api_ok(message=f"Метка «{found.get('label', '')}» продолжена.")

    @require_valid_slug()
    def update_annotation(
        self,
        slug: str,
        ann_id: str,
        label: str,
        start: str = "",
        end: str = "",
        is_test: bool = False,
        parent_id: str = "",
    ) -> Dict[str, Any]:
        if (maint_err := self._reject_if_maintenance()):
            return maint_err
        pair, err = self._require_game(slug)
        if err:
            return err
        lbl = str(label or "").strip()
        if not lbl:
            return api_err("Введите название метки.")
        anns = self._lib.load_annotations(slug)
        by_id = {a.get("id"): a for a in anns}
        target = by_id.get(ann_id)
        if not target:
            return api_err("Метка не найдена.")

        pid = str(parent_id or "").strip() or None
        if pid == ann_id or (pid and pid not in by_id):
            pid = None
        cur_p = pid
        visited = {ann_id}
        while cur_p:
            if cur_p in visited:
                pid = None
                break
            visited.add(cur_p)
            cur_p = (by_id.get(cur_p) or {}).get("parent_id")

        target["label"] = lbl
        target["is_test"] = bool(is_test)
        target["parent_id"] = pid

        segs = target.get("segments")
        if start and (not isinstance(segs, list) or len(segs) <= 1):
            st_dt = _parse_iso_safe(start)
            if not st_dt:
                return api_err("Некорректная дата начала.")
            if end:
                en_dt = _parse_iso_safe(end)
                if not en_dt or en_dt <= st_dt:
                    return api_err("Конец должен быть позже начала.")
                target["start"] = start
                target["end"] = end
                target["active"] = False
                target["segments"] = [{"start": start, "end": end}]
            else:
                target["start"] = start
                target["end"] = None
                target["active"] = True
                target["segments"] = [{"start": start, "end": None}]
        elif start and isinstance(segs, list) and len(segs) > 1:
            if _parse_iso_safe(start):
                segs[0]["start"] = start
                target["start"] = start
            if end and not target.get("active") and _parse_iso_safe(end):
                segs[-1]["end"] = end
                target["end"] = end

        self._lib.save_annotations(slug, anns)
        self._invalidate_game_caches(slug)
        return api_ok(message=f"Метка «{lbl}» обновлена.")

    @require_valid_slug()
    def delete_annotation(self, slug: str, ann_id: str) -> Dict[str, Any]:
        if (maint_err := self._reject_if_maintenance()):
            return maint_err
        anns = []
        for a in self._lib.load_annotations(slug):
            if a.get("id") == ann_id:
                continue
            if a.get("parent_id") == ann_id:
                a["parent_id"] = None
            anns.append(a)
        self._lib.save_annotations(slug, anns)
        self._invalidate_game_caches(slug)
        return api_ok()

    @require_valid_slug()
    def add_death(
        self,
        slug: str,
        at_iso: str = "",
        matched: str = "",
        note: str = "",
        session_id: str = "",
    ) -> Dict[str, Any]:
        pair, err = self._require_game(slug)
        if err:
            return err
        _meta, prof = pair
        ts_val = str(at_iso or "").strip() or now_iso()
        sid = str(session_id or "").strip()
        try:
            with self._timeline_write_lock(slug) as (tr, lock_err):
                if lock_err is not None:
                    return lock_err
                if tr is not None and not sid:
                    norm_check = _normalize_iso_timestamp(ts_val)
                    if norm_check and norm_check >= str(tr.accumulator.started_at or ""):
                        sid = tr.jsonl_logger.session_id
                rec = add_death_event(
                    Path(prof.jsonl_log_file),
                    prof.process_name,
                    ts_val,
                    matched=matched,
                    session_id=sid,
                    note=note,
                )
                if tr is not None and rec.get("session_id") == tr.jsonl_logger.session_id:
                    tr.accumulator.record_death(
                        at=rec["at"],
                        matched=rec["matched"],
                        event_id=rec["event_id"],
                        note=str(rec.get("note") or ""),
                        manual=True,
                    )
        except ValueError as e:
            return api_err(str(e))
        except OSError as e:
            return api_err(f"Ошибка записи лога: {e}")

        self._invalidate_game_caches(slug)
        self._reload_history_totals(slug)
        return api_ok(death=rec, totals=self._combined_totals(slug), message="Смерть добавлена.")

    @require_valid_slug()
    def update_death(
        self,
        slug: str,
        event_id: str,
        at_iso: str = "",
        matched: str = "",
        note: str = "",
    ) -> Dict[str, Any]:
        pair, err = self._require_game(slug)
        if err:
            return err
        _meta, prof = pair
        eid = str(event_id or "").strip()
        if not eid:
            return api_err("Не указан ID записи о смерти.")
        try:
            with self._timeline_write_lock(slug) as (tr, lock_err):
                if lock_err is not None:
                    return lock_err
                rec = update_death_event(
                    Path(prof.jsonl_log_file),
                    eid,
                    at_iso=(str(at_iso or "").strip() or None),
                    matched=str(matched or ""),
                    note=str(note or ""),
                )
                if rec is None:
                    return api_err("Запись о смерти не найдена.")
                if tr is not None:
                    tr.accumulator.update_death(
                        eid,
                        at=rec["at"],
                        matched=rec["matched"],
                        note=str(rec.get("note") or ""),
                    )
        except ValueError as e:
            return api_err(str(e))
        except OSError as e:
            return api_err(f"Ошибка записи лога: {e}")

        self._invalidate_game_caches(slug)
        self._reload_history_totals(slug)
        return api_ok(death=rec, totals=self._combined_totals(slug), message="Смерть обновлена.")

    @require_valid_slug()
    def delete_death(self, slug: str, event_id: str) -> Dict[str, Any]:
        pair, err = self._require_game(slug)
        if err:
            return err
        _meta, prof = pair
        eid = str(event_id or "").strip()
        if not eid:
            return api_err("Не указан ID записи о смерти.")
        try:
            with self._timeline_write_lock(slug) as (tr, lock_err):
                if lock_err is not None:
                    return lock_err
                rec = delete_death_event(Path(prof.jsonl_log_file), eid)
                if rec is None:
                    return api_err("Запись о смерти не найдена.")
                if tr is not None:
                    tr.accumulator.delete_death(
                        eid,
                        session_id=str(rec.get("session_id") or ""),
                        active_session_id=tr.jsonl_logger.session_id,
                    )
        except OSError as e:
            return api_err(f"Ошибка записи лога: {e}")

        self._invalidate_game_caches(slug)
        self._reload_history_totals(slug)
        return api_ok(totals=self._combined_totals(slug), message="Смерть удалена.")

    @require_valid_slug()
    def toggle_live_mark(self, slug: str, label: str, is_test: bool) -> Dict[str, Any]:
        """Обратная совместимость: запускает новую постоянную метку."""
        return self.start_annotation(slug, label, "", is_test)



    def _load_single_game_analytics(self, slug: str, prof: Any, *, skip_flush: bool = False) -> Dict[str, Any]:
        an = self._get_analytics_impl(slug=slug, skip_flush=skip_flush)
        if not an or not an.get("ok"):
            return {
                "total_play_sec": 0.0,
                "total_wall_sec": 0.0,
                "total_deaths": 0,
                "sessions": [],
                "annotations": self._load_annotations_cached(slug),
            }
        totals = an.get("totals") or {}
        raw_sessions = (an.get("sessions") or {}).get("list") or (an.get("sessions") or {}).get("items") or []
        norm_sessions: List[Dict[str, Any]] = []
        for s in raw_sessions:
            item = dict(s)
            if "play_sec" not in item:
                item["play_sec"] = float(item.get("real_play_sec") or 0.0)
            if "wall_sec" not in item:
                item["wall_sec"] = float(item.get("launched_sec") or 0.0)
            norm_sessions.append(item)
        raw_anns = an.get("by_annotation") or self._load_annotations_cached(slug)
        norm_anns: List[Dict[str, Any]] = []
        for a in raw_anns:
            item = dict(a)
            if "title" not in item:
                item["title"] = str(item.get("label") or "Без названия")
            if "play_sec" not in item:
                item["play_sec"] = float(item.get("real_play_sec") or 0.0)
            if "wall_sec" not in item:
                item["wall_sec"] = float(item.get("launched_sec") or 0.0)
            norm_anns.append(item)
        return {
            "total_play_sec": float(totals.get("real_play_sec") or 0.0),
            "total_wall_sec": float(totals.get("launched_sec") or 0.0),
            "total_deaths": int((an.get("deaths_analytics") or an.get("deaths_analysis") or {}).get("total") or 0),
            "sessions": norm_sessions,
            "annotations": norm_anns,
        }

    def get_period_summary(self, period: str = "month", year: int = 0, month: int = 0) -> Dict[str, Any]:
        self._tracker_ctrl.flush_live_trackers_for_analytics()
        games_data: List[Dict[str, Any]] = []
        for meta, prof in self._lib.list_games():
            an = self._load_single_game_analytics(meta.slug, prof, skip_flush=True)
            games_data.append({
                "slug": meta.slug,
                "name": meta.title,
                "play_status": meta.play_status,
                "tags": list(meta.tags or []),
                "sessions": an.get("sessions") or [],
            })
        summary = build_period_summary(
            games_data,
            period=str(period or "month"),
            year=int(year or 0),
            month=int(month or 0),
        )
        return api_ok(**summary)

    @require_valid_slug()
    def get_nested_annotations_comparison(self, slug: str) -> Dict[str, Any]:
        pair, err = self._require_game(slug)
        if err:
            return err
        _meta, prof = pair
        self._tracker_ctrl.flush_live_trackers_for_analytics()
        an = self._load_single_game_analytics(slug, prof, skip_flush=True)
        comp = build_nested_annotations_comparison(an)
        return api_ok(**comp)

    @require_valid_slug()
    def export_game_report(self, slug: str, fmt: str = "markdown", save_to_disk: bool = True) -> Dict[str, Any]:
        pair, err = self._require_game(slug)
        if err:
            return err
        meta, prof = pair
        self._tracker_ctrl.flush_live_trackers_for_analytics()
        an = self._load_single_game_analytics(slug, prof, skip_flush=True)
        norm_fmt = str(fmt or "markdown").strip().lower()
        if norm_fmt == "csv":
            content = export_sessions_csv(an, game_name=meta.title)
            default_name = f"{slug}_sessions.csv"
            ftypes = ("CSV таблица (*.csv)", "Все файлы (*.*)")
        elif norm_fmt in ("markdown", "md"):
            ach_sum = self._lib.get_achievements_summary(slug)
            content = export_game_markdown_card(meta.to_dict(), an, achievements_summary=ach_sum)
            default_name = f"{slug}_card.md"
            ftypes = ("Markdown документ (*.md)", "Текстовые файлы (*.txt)", "Все файлы (*.*)")
        else:
            return api_err(f"Неподдерживаемый формат экспорта: {norm_fmt}")

        if not save_to_disk:
            return api_ok(format=norm_fmt, filename=default_name, content=content)

        win_err = self._require_window()
        if win_err:
            return win_err
        dest_path = save_file_dialog(self._window, self._webview, default_name, ftypes)
        if dest_path is None:
            return api_err(cancelled=True)
        if (path_err := validate_dialog_path(
            dest_path,
            message="Недопустимый путь сохранения отчёта (UNC-пути и символические ссылки запрещены).",
        )):
            return path_err
        try:
            atomic_write_text(dest_path, content)
        except OSError as e:
            return api_err(f"Не удалось сохранить файл отчёта: {e}")
        return api_ok(
            format=norm_fmt,
            path=str(dest_path),
            filename=dest_path.name,
            message=f"Отчёт сохранён: {dest_path.name}",
        )

"""Доменный миксин LauncherApi: аналитика, детали сессий и меток, CRUD меток и смертей."""

from __future__ import annotations

import copy
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from launcher.api_helpers import api_err, api_ok, build_analytics_context
from tracker.analytics import load_annotation_detail, load_jsonl_analytics, load_session_detail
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
    def get_session_detail(self, session_id: str, process_name: str = "", slug: str = "") -> Dict[str, Any]:
        sid = str(session_id or "").strip()
        if not sid:
            return api_err("Не указан идентификатор сессии.")
        games = self._lib.list_games()
        target_pair = self._lib.get_game(slug) if slug else None
        if not target_pair and process_name:
            p_low = process_name.strip().lower()
            for m, p in games:
                if p.process_name.lower() == p_low:
                    target_pair = (m, p)
                    break

        pairs = [target_pair] if target_pair else games
        paths, inv_map, cut_map, cs_map = build_analytics_context(self._lib, pairs, only_existing=True)

        detail = load_session_detail(
            paths,
            session_id=sid,
            process_filter=process_name or None,
            count_inventory_map=inv_map,
            count_cutscenes_map=cut_map,
            custom_states_map=cs_map,
        )
        if not detail:
            return api_err("Данные сессии не найдены в журнале.")

        if not target_pair and detail.get("process"):
            p_low = str(detail["process"]).lower()
            for m, p in games:
                if p.process_name.lower() == p_low:
                    target_pair = (m, p)
                    break

        if target_pair:
            m, p = target_pair
            detail["game_title"] = m.title
            detail["slug"] = m.slug
            detail["custom_states"] = p.custom_states or []
        else:
            detail["game_title"] = detail.get("process") or "Игра"
            detail["slug"] = ""
            detail["custom_states"] = []

        return api_ok(session=detail)

    def get_annotation_detail(self, slug: str = "", ann_id: str = "", process_name: str = "") -> Dict[str, Any]:
        aid = str(ann_id or "").strip()
        if not aid:
            return api_err("Не указан идентификатор метки.")
        games = self._lib.list_games()
        target_pair = self._lib.get_game(slug) if slug else None
        target_ann = None

        if target_pair:
            for a in self._lib.load_annotations(target_pair[0].slug):
                if str(a.get("id") or "") == aid:
                    target_ann = a
                    break

        if not target_ann:
            p_low = str(process_name or "").strip().lower()
            for m, p in games:
                if p_low and p.process_name.lower() != p_low:
                    continue
                for a in self._lib.load_annotations(m.slug):
                    if str(a.get("id") or "") == aid:
                        target_pair = (m, p)
                        target_ann = a
                        break
                if target_ann:
                    break

        if not target_ann and process_name:
            for m, p in games:
                for a in self._lib.load_annotations(m.slug):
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
        detail = load_annotation_detail(
            paths,
            annotation=target_ann,
            process_filter=p.process_name,
            count_inventory_map=inv_map,
            count_cutscenes_map=cut_map,
            custom_states_map=cs_map,
        )
        if not detail:
            return api_err("Не удалось построить сводку по метке.")

        detail["game_title"] = m.title
        detail["slug"] = m.slug
        detail["custom_states"] = p.custom_states or []
        return api_ok(session=detail)

    def get_analytics(
        self,
        slug: str = "",
        exclude_tests: bool = False,
        days: int = 0,
        slugs: Optional[List[str]] = None,
        date_from: str = "",
        date_to: str = "",
    ) -> Dict[str, Any]:
        self._tracker_ctrl.flush_live_trackers_for_analytics()
        df = str(date_from or "").strip()[:10] or None
        dt = str(date_to or "").strip()[:10] or None
        if df and dt and df > dt:
            df, dt = dt, df
        if df is None and dt is None and days and days > 0:
            df = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")

        if slug:
            pair = self._lib.get_game(slug)
            if not pair:
                return api_err("Игра не найдена.")
            meta, prof = pair
            anns = self._load_annotations_cached(slug)
            paths, inv_map, cut_map, cs_play_map = build_analytics_context(self._lib, [(meta, prof)], only_existing=False)
            tpath = paths[0] if paths else Path(prof.jsonl_log_file)
            try:
                st = tpath.stat()
                t_sig = (st.st_size, st.st_mtime_ns)
            except OSError:
                t_sig = (-1, -1)
            try:
                apath = self._lib.game_dir(slug) / "annotations.json"
                a_mtime = apath.stat().st_mtime_ns if apath.exists() else -1
            except (OSError, ValueError):
                a_mtime = -1
            prof_sig = (
                prof.process_name,
                bool(prof.count_inventory_as_play),
                bool(prof.count_cutscenes_as_play),
                tuple(sorted((str(k), bool(v)) for k, v in cs_play_map.items())),
            )
            cache_key = (slug, t_sig, a_mtime, prof_sig, df, dt, bool(exclude_tests))
            with self._lock:
                cached = self._analytics_cache.get(cache_key)
            if cached is not None:
                return copy.deepcopy(cached)
            data = load_jsonl_analytics(
                paths,
                date_from=df,
                date_to=dt,
                count_inventory_map=inv_map,
                count_cutscenes_map=cut_map,
                annotations=anns,
                exclude_tests=bool(exclude_tests),
                custom_states_map=cs_play_map,
            )
            data["annotations"] = anns
            data["custom_states"] = list(prof.custom_states or [])
            data["ok"] = True
            with self._lock:
                if len(self._analytics_cache) >= 32:
                    self._analytics_cache.pop(next(iter(self._analytics_cache)), None)
                self._analytics_cache[cache_key] = copy.deepcopy(data)
            return data

        all_games = self._lib.list_games()
        selected_set = {str(s) for s in (slugs or []) if str(s)}
        games = [pair for pair in all_games if (not selected_set or pair[0].slug in selected_set)]
        paths, inv_map, cut_map, cs_play_map = build_analytics_context(self._lib, games, only_existing=False)

        global_sigs: List[Any] = []
        for idx, (m, p) in enumerate(games):
            tp = paths[idx] if idx < len(paths) else Path(p.jsonl_log_file)
            try:
                st = tp.stat()
                t_sig = (st.st_size, st.st_mtime_ns)
            except OSError:
                t_sig = (-1, -1)
            try:
                ap = self._lib.game_dir(m.slug) / "annotations.json"
                a_mt = ap.stat().st_mtime_ns if ap.exists() else -1
            except (OSError, ValueError):
                a_mt = -1
            cs_sig = tuple(sorted((str(c.get("name", "")), bool(c.get("count_as_play", False))) for c in (p.custom_states or [])))
            global_sigs.append((
                m.slug,
                m.title,
                m.store,
                tuple(m.genres or ()),
                p.process_name,
                bool(p.count_inventory_as_play),
                bool(p.count_cutscenes_as_play),
                cs_sig,
                t_sig,
                a_mt,
            ))
        g_cache_key = ("__global__", tuple(global_sigs), df, dt, bool(exclude_tests))
        with self._lock:
            g_cached = self._analytics_cache.get(g_cache_key)
        if g_cached is not None:
            return copy.deepcopy(g_cached)

        all_custom_states: List[Dict[str, Any]] = []
        seen_cs: set[str] = set()
        for _, p in games:
            for cs in (p.custom_states or []):
                if cs["name"].lower() not in seen_cs:
                    seen_cs.add(cs["name"].lower())
                    all_custom_states.append(cs)

        all_anns = self._lib.load_all_annotations()
        if selected_set:
            all_anns = [a for a in all_anns if a.get("slug") in selected_set]

        data = load_jsonl_analytics(
            paths,
            date_from=df,
            date_to=dt,
            count_inventory_map=inv_map,
            count_cutscenes_map=cut_map,
            annotations=all_anns,
            exclude_tests=bool(exclude_tests),
            custom_states_map=cs_play_map,
        )
        data["custom_states"] = all_custom_states
        meta_by_proc = {p.process_name.lower(): m for m, p in games}
        by_genre: Dict[str, float] = {}
        by_store: Dict[str, float] = {}
        for row in data.get("by_game", []):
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
        data["ok"] = True
        with self._lock:
            if len(self._analytics_cache) >= 32:
                self._analytics_cache.pop(next(iter(self._analytics_cache)), None)
            self._analytics_cache[g_cache_key] = copy.deepcopy(data)
        return data

    def add_annotation(
        self,
        slug: str,
        label: str,
        start: str,
        end: str,
        is_test: bool = False,
        parent_id: str = "",
    ) -> Dict[str, Any]:
        pair = self._lib.get_game(slug)
        if not pair:
            return api_err("Игра не найдена.")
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
        return api_ok(id=new_id, message=f"Метка «{lbl}» сохранена.")

    def start_annotation(
        self,
        slug: str,
        label: str,
        parent_id: str = "",
        is_test: bool = False,
    ) -> Dict[str, Any]:
        pair = self._lib.get_game(slug)
        if not pair:
            return api_err("Сначала выберите игру.")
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
        return api_ok(id=new_id, message=f"Метка «{lbl}» запущена.")

    def stop_annotation(self, slug: str, ann_id: str) -> Dict[str, Any]:
        pair = self._lib.get_game(slug)
        if not pair:
            return api_err("Игра не найдена.")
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
        return api_ok(message=f"Метка «{found.get('label', '')}» завершена.")

    def resume_annotation(self, slug: str, ann_id: str) -> Dict[str, Any]:
        pair = self._lib.get_game(slug)
        if not pair:
            return api_err("Игра не найдена.")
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
        return api_ok(message=f"Метка «{found.get('label', '')}» продолжена.")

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
        pair = self._lib.get_game(slug)
        if not pair:
            return api_err("Игра не найдена.")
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
        return api_ok(message=f"Метка «{lbl}» обновлена.")

    def delete_annotation(self, slug: str, ann_id: str) -> Dict[str, Any]:
        anns = []
        for a in self._lib.load_annotations(slug):
            if a.get("id") == ann_id:
                continue
            if a.get("parent_id") == ann_id:
                a["parent_id"] = None
            anns.append(a)
        self._lib.save_annotations(slug, anns)
        return api_ok()

    def add_death(
        self,
        slug: str,
        at_iso: str = "",
        matched: str = "",
        note: str = "",
        session_id: str = "",
    ) -> Dict[str, Any]:
        pair = self._lib.get_game(slug)
        if not pair:
            return api_err("Игра не найдена.")
        _meta, prof = pair
        ts_val = str(at_iso or "").strip() or now_iso()
        sid = str(session_id or "").strip()
        try:
            with self._lock:
                tr = self._tracker_ctrl.get_tracker(slug)
                if tr is not None:
                    tr.jsonl_logger.close_in_place_interval()
                    if not sid:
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

        self._reload_history_totals(slug)
        return api_ok(death=rec, totals=self._combined_totals(slug), message="Смерть добавлена.")

    def update_death(
        self,
        slug: str,
        event_id: str,
        at_iso: str = "",
        matched: str = "",
        note: str = "",
    ) -> Dict[str, Any]:
        pair = self._lib.get_game(slug)
        if not pair:
            return api_err("Игра не найдена.")
        _meta, prof = pair
        eid = str(event_id or "").strip()
        if not eid:
            return api_err("Не указан ID записи о смерти.")
        try:
            with self._lock:
                tr = self._tracker_ctrl.get_tracker(slug)
                if tr is not None:
                    tr.jsonl_logger.close_in_place_interval()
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
                    for ev in tr.accumulator.death_events:
                        if str(ev.get("event_id") or "") == eid:
                            ev["at"] = rec["at"]
                            ev["matched"] = rec["matched"]
                            if rec.get("note"):
                                ev["note"] = rec["note"]
                            else:
                                ev.pop("note", None)
                            break
        except ValueError as e:
            return api_err(str(e))
        except OSError as e:
            return api_err(f"Ошибка записи лога: {e}")

        self._reload_history_totals(slug)
        return api_ok(death=rec, totals=self._combined_totals(slug), message="Смерть обновлена.")

    def delete_death(self, slug: str, event_id: str) -> Dict[str, Any]:
        pair = self._lib.get_game(slug)
        if not pair:
            return api_err("Игра не найдена.")
        _meta, prof = pair
        eid = str(event_id or "").strip()
        if not eid:
            return api_err("Не указан ID записи о смерти.")
        try:
            with self._lock:
                tr = self._tracker_ctrl.get_tracker(slug)
                if tr is not None:
                    tr.jsonl_logger.close_in_place_interval()
                rec = delete_death_event(Path(prof.jsonl_log_file), eid)
                if rec is None:
                    return api_err("Запись о смерти не найдена.")
                if tr is not None:
                    before_n = len(tr.accumulator.death_events)
                    tr.accumulator.death_events = [
                        ev for ev in tr.accumulator.death_events
                        if str(ev.get("event_id") or "") != eid
                    ]
                    if len(tr.accumulator.death_events) != before_n:
                        tr.accumulator.deaths = len(tr.accumulator.death_events)
                    elif rec.get("session_id") == tr.jsonl_logger.session_id and tr.accumulator.deaths > 0:
                        tr.accumulator.deaths -= 1
        except OSError as e:
            return api_err(f"Ошибка записи лога: {e}")

        self._reload_history_totals(slug)
        return api_ok(totals=self._combined_totals(slug), message="Смерть удалена.")

    def toggle_live_mark(self, slug: str, label: str, is_test: bool) -> Dict[str, Any]:
        """Обратная совместимость: запускает новую постоянную метку."""
        return self.start_annotation(slug, label, "", is_test)


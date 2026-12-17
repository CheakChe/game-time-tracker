"""
Регрессионные проверки ядра Game Time Tracker (stdlib unittest + numpy).

Запуск (из папки проекта):
    python -m unittest tests.test_regression_checks -v

Что это: сценарии, на которых я проверял ядро в ходе ревью. Windows, DXGI и WinRT OCR
здесь ЗАМЕНЕНЫ заглушками (P — система, S — экран/OCR), поэтому тесты проверяют только
логику ядра: учёт времени, лог, смерти, аналитику, защиту путей. Реальный захват экрана
и распознавание они не проверяют.
"""
from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import numpy as np

import tracker as g

G = g.GameState


def blocks(lo=60, hi=200):
    """Кадр 360x640 из случайных блоков 10x10 (выживает уменьшение до 64x36)."""
    small = np.random.randint(lo, hi, (36, 64), np.uint8)
    return np.kron(small, np.ones((10, 10), np.uint8))[:, :, None].repeat(3, 2)


class FakeProbe:
    """Заглушка системы: простой ввода и курсор задаются вручную."""

    def __init__(self):
        self.idle = 0.0
        self.cur = False

    def get_idle_seconds(self):
        return self.idle

    def is_cursor_visible(self):
        return self.cur

    def get_foreground_info(self):
        return None, None

    def is_process_running(self, name):
        return True


class FakeScreen:
    """Заглушка экрана: кадр и «распознанное» состояние задаются вручную."""

    _camera = None
    _prev_thumb = None
    _prev_mean_luma = None
    _prev_red_tint = False
    compute_frame_metrics = g.ScreenAnalyzer.compute_frame_metrics

    def __init__(self):
        self.vis = None
        self.frame = None
        self.n = 0

    def capture(self, bounds, monitors=None, monitors_named=None):
        return self.frame

    def match_templates(self, frame, paths):
        return None

    async def recognize_and_classify(self, frame, pipeline, classifier, enhance_dark=False):
        self.n += 1
        text = "you died" if self.vis == G.DEATH else None
        return self.vis, text, ""


class CoreCase(unittest.TestCase):
    def setUp(self):
        self.clk = [1000.0]
        patcher = mock.patch.object(time, "monotonic", lambda: self.clk[0])
        patcher.start()
        self.addCleanup(patcher.stop)

    def make(self, **profile_kwargs):
        probe, screen = FakeProbe(), FakeScreen()
        tracker = g.GameTimeTracker(
            g.GameProfile("a.exe", **profile_kwargs),
            probe=probe, screen=screen, log_callback=lambda m: None,
        )
        return tracker, probe, screen

    def tick(self, tracker, n=1, fg="a.exe", dt=1.0, running=None):
        running = {"a.exe"} if running is None else running

        async def run():
            state = None
            for _ in range(n):
                self.clk[0] += dt
                state = await tracker.step(fg_proc=fg, bounds=(0, 0, 1, 1), running_procs=running)
                tracker.accumulator.add(state, dt)
            return state

        return asyncio.run(run())

    @staticmethod
    def seconds(tracker):
        return {str(getattr(k, "value", k)): v for k, v in tracker.accumulator.seconds.items() if v}


class TestLogMatchesCounter(CoreCase):
    """Сумма в JSONL-логе совпадает со счётчиком в памяти (раньше удваивалась)."""

    def _run(self, finish):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "x.jsonl"
            tracker, probe, screen = self.make(jsonl_log_file=str(log))
            screen.frame = blocks()
            self.tick(tracker, 600)
            finish(tracker, probe, screen)
            tracker.finalize()
            analytics = g.load_jsonl_analytics([log])
            return tracker.accumulator.real_play_time, analytics["totals"]["real_play_sec"]

    def test_after_death(self):
        def finish(t, p, s):
            s.vis = G.DEATH
            self.tick(t, 3)
        live, logged = self._run(finish)
        self.assertAlmostEqual(live, logged, delta=0.5)

    def test_after_game_exit(self):
        live, logged = self._run(lambda t, p, s: self.tick(t, 1, fg="explorer.exe", running=set()))
        self.assertAlmostEqual(live, logged, delta=0.5)

    def test_after_afk(self):
        def finish(t, p, s):
            p.idle = 1000
            self.tick(t, 5)
        live, logged = self._run(finish)
        self.assertAlmostEqual(live, logged, delta=0.5)


class TestDeathScreen(CoreCase):
    def test_static_death_screen_counts_as_death_with_hidden_cursor(self):
        tracker, _, screen = self.make(ocr_only_when_cursor_visible=True)
        screen.frame = blocks()
        self.tick(tracker, 5)
        red = blocks().copy()
        red[:, :, 0] //= 4
        red[:, :, 1] //= 4
        screen.frame = red
        screen.vis = G.DEATH
        self.tick(tracker, 30)
        self.assertEqual(tracker.accumulator.deaths, 1)
        self.assertGreaterEqual(self.seconds(tracker).get("DEATH", 0), 29)

    def test_late_death_text_is_still_caught(self):
        tracker, _, screen = self.make(ocr_only_when_cursor_visible=True)
        screen.frame = blocks()
        self.tick(tracker, 5)
        # randint(0, 40) даёт std около 11.5, а окно смерти снимается со std >= 12.
        # На другом OpenCV кадр уже «светлый», опрос гаснет до надписи.
        screen.frame = blocks(0, 8)
        self.tick(tracker, 5)
        screen.vis = G.DEATH
        self.tick(tracker, 10)
        self.assertEqual(tracker.accumulator.deaths, 1)


class TestDeathProbeCancel(CoreCase):
    """Быстрый опрос смерти гаснет на светлом кадре, только если игрок жмёт кнопки."""

    def _armed_after_bright(self, idle):
        tracker, probe, screen = self.make(ocr_only_when_cursor_visible=True)
        screen.frame = blocks(0, 40)
        self.tick(tracker, 3)
        tracker._death_probe_until = self.clk[0] + 9.0
        screen.frame = blocks(60, 200)
        probe.idle = idle
        self.tick(tracker, 4)
        return tracker._death_probe_until > self.clk[0]

    def test_player_active_cancels(self):
        self.assertFalse(self._armed_after_bright(idle=0.2))

    def test_player_idle_keeps_window(self):
        self.assertTrue(self._armed_after_bright(idle=3.0))


class TestAnalytics(unittest.TestCase):
    def _write(self, rows):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        f = Path(d) / "x.jsonl"
        f.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
        return f

    @staticmethod
    def _iv(start, end, dur, iid="1", sid="S", state="GAMEPLAY"):
        return dict(type="interval", interval_id=iid, session_id=sid, process="a.exe", state=state,
                    start=start, end=end, duration_sec=dur)

    def test_legacy_duplicate_intervals_take_max_duration(self):
        f = self._write([
            dict(self._iv("2026-12-09T10:00:00", "2026-12-09T10:09:00", 540), interval_id=None),
            dict(self._iv("2026-12-09T10:00:00", "2026-12-09T10:10:00", 600), interval_id=None),
        ])
        self.assertEqual(g.load_jsonl_analytics([f])["totals"]["real_play_sec"], 600)

    def _test_period(self, a, b):
        return [dict(id="t", process="a.exe", label="T", is_test=True,
                     start="2026-12-09T" + a, end="2026-12-09T" + b)]

    def test_exclude_tests_subtracts_only_the_overlap(self):
        f = self._write([self._iv("2026-12-09T10:00:00", "2026-12-09T11:00:00", 3600)])
        inside = g.load_jsonl_analytics([f], annotations=self._test_period("10:20:00", "10:30:00"),
                                        exclude_tests=True)
        self.assertEqual(inside["totals"]["real_play_sec"], 3000)
        edge = g.load_jsonl_analytics([f], annotations=self._test_period("09:59:00", "10:01:00"),
                                      exclude_tests=True)
        self.assertEqual(edge["totals"]["real_play_sec"], 3540)

    def test_timezone_aware_annotation_does_not_crash(self):
        f = self._write([self._iv("2026-12-09T10:00:00", "2026-12-09T11:00:00", 3600)])
        ann = [dict(id="t", label="T", start="2026-12-09T10:00:00+02:00", end="2026-12-09T11:00:00+02:00")]
        g.load_jsonl_analytics([f], annotations=ann)

    def test_interval_across_midnight_is_split_by_day_and_hour(self):
        start = datetime(2026, 12, 9, 23, 50, 0)
        f = self._write([self._iv(start.isoformat(), (start + timedelta(seconds=1200)).isoformat(), 1200)])
        analytics = g.load_jsonl_analytics([f])
        hours = {x["hour"]: x["real_play_sec"] for x in analytics["habits"]["by_hour"] if x["real_play_sec"]}
        self.assertEqual(hours, {23: 600.0, 0: 600.0})
        self.assertEqual(analytics["totals"]["real_play_sec"], 1200)

    def test_adjacent_same_state_intervals_do_not_inflate_by_hour_or_sessions(self):
        """Регрессия: _merge_adjacent_recent_records не должен мутировать recent_records и завышать by_hour/by_weekday/sessions."""
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "timeline.jsonl"
            recs = [
                {
                    "type": "interval", "session_id": "s1", "interval_id": "i1",
                    "process": "g.exe", "state": "GAMEPLAY",
                    "start": "2026-12-09T10:00:00", "end": "2026-12-09T10:10:00", "duration_sec": 600.0,
                },
                {
                    "type": "interval", "session_id": "s1", "interval_id": "i2",
                    "process": "g.exe", "state": "GAMEPLAY",
                    "start": "2026-12-09T10:10:00", "end": "2026-12-09T10:20:00", "duration_sec": 600.0,
                },
                {
                    "type": "interval", "session_id": "s1", "interval_id": "i3",
                    "process": "g.exe", "state": "GAMEPLAY",
                    "start": "2026-12-09T10:20:00", "end": "2026-12-09T10:30:00", "duration_sec": 600.0,
                },
            ]
            p.write_text("\n".join(json.dumps(r) for r in recs) + "\n", encoding="utf-8")
            from tracker.analytics import load_jsonl_analytics
            res = load_jsonl_analytics([p])
            self.assertAlmostEqual(res["totals"]["real_play_sec"], 1800.0, places=1)
            self.assertAlmostEqual(sum(h["real_play_sec"] for h in res["habits"]["by_hour"]), 1800.0, places=1)
            self.assertAlmostEqual(sum(w["real_play_sec"] for w in res["habits"]["by_weekday"]), 1800.0, places=1)
            self.assertEqual(len(res["sessions"]["list"]), 1)
            self.assertAlmostEqual(res["sessions"]["list"][0]["real_play_sec"], 1800.0, places=1)


class TestSlugSafety(unittest.TestCase):
    def test_bad_slugs_never_delete_anything(self):
        import library as gl
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            (base / "keep.txt").write_text("x")
            lib = gl.GameLibraryManager(base)
            for title in ("Alpha", "Beta"):
                lib.add_game(title=title, process_name=title + ".exe")
            for bad in ("", "..", "../..", ".", "a/b", "a\\b", "C:/Windows", "/etc", "ALPHA", "al\x00pha"):
                self.assertFalse(lib.delete_game(bad), repr(bad))
            self.assertEqual(sorted(p.name for p in lib.games_dir.iterdir()), ["alpha", "beta"])
            self.assertTrue((base / "keep.txt").exists())
            with self.assertRaises(ValueError):
                lib.save_annotations("../escape", [{"id": "1"}])
            self.assertFalse((base / "escape").exists())




class TestSessionReliabilityAndCrud(unittest.TestCase):
    def _sample_records(self):
        return [
            {
                "type": "event", "event_id": "e1", "session_id": "s1",
                "process": "oldgame.exe", "event": "game_launched", "at": "2026-12-10T10:00:00",
            },
            {
                "type": "interval", "interval_id": "i1", "session_id": "s1",
                "process": "oldgame.exe", "state": "GAMEPLAY",
                "start": "2026-12-10T10:00:00", "end": "2026-12-10T10:10:00", "duration_sec": 600.0,
            },
            {
                "type": "event", "event_id": "d1", "session_id": "s1",
                "process": "oldgame.exe", "event": "death", "at": "2026-12-10T10:05:00", "matched": "YOU DIED",
            },
            {
                "type": "event", "event_id": "e2", "session_id": "s1",
                "process": "oldgame.exe", "event": "game_exited", "at": "2026-12-10T10:10:00",
            },
            {
                "type": "event", "event_id": "e3", "session_id": "s2",
                "process": "newgame.exe", "event": "game_launched", "at": "2026-12-10T10:15:00",
            },
            {
                "type": "interval", "interval_id": "i2", "session_id": "s2",
                "process": "newgame.exe", "state": "GAMEPLAY",
                "start": "2026-12-10T10:15:00", "end": "2026-12-10T10:25:00", "duration_sec": 600.0,
            },
            {
                "type": "event", "event_id": "e4", "session_id": "s2",
                "process": "newgame.exe", "event": "game_exited", "at": "2026-12-10T10:25:00",
            },
        ]

    def test_merge_timeline_bytes_aborts_on_local_read_oserror(self):
        from unittest import mock
        from library import backup_merge as bm

        with tempfile.TemporaryDirectory() as td:
            local_path = Path(td) / "timeline.jsonl"
            original = json.dumps(self._sample_records()[1]) + "\n"
            local_path.write_text(original, encoding="utf-8")
            incoming = (json.dumps(self._sample_records()[5]) + "\n").encode("utf-8")

            with mock.patch.object(bm, "read_jsonl_records_strict", side_effect=OSError("locked")):
                with self.assertRaises(OSError):
                    bm.merge_timeline_bytes(local_path, incoming)

            self.assertEqual(local_path.read_text(encoding="utf-8"), original)

    def test_session_crud_delete_merge_and_update_segments(self):
        from tracker.analytics import load_jsonl_analytics
        from tracker.session_crud import delete_session, merge_sessions, update_session_segments

        with tempfile.TemporaryDirectory() as td:
            jl = Path(td) / "timeline.jsonl"
            jl.write_text("\n".join(json.dumps(r) for r in self._sample_records()) + "\n", encoding="utf-8")

            # Merge with gap bridge
            m_res = merge_sessions(jl, ["s2", "s1"], bridge_gap_state="UNFOCUSED")
            self.assertTrue(m_res["ok"], m_res)
            self.assertEqual(m_res["session_id"], "s1")
            self.assertEqual(m_res["bridge_intervals_added"], 1)

            an = load_jsonl_analytics([jl])
            self.assertEqual(len(an["sessions"]["list"]), 1)
            self.assertAlmostEqual(an["totals"]["real_play_sec"], 1200.0, places=1)
            self.assertAlmostEqual(an["totals"]["launched_sec"], 1500.0, places=1)
            self.assertEqual(an["deaths_analytics"]["total"], 1)

            # Update segments: adjacent same-state merge + death preservation
            u_res = update_session_segments(
                jl,
                "s1",
                [
                    {"start": "2026-12-10T10:00:00", "end": "2026-12-10T10:05:00", "state": "GAMEPLAY"},
                    {"start": "2026-12-10T10:05:00", "end": "2026-12-10T10:10:00", "state": "GAMEPLAY"},
                    {"start": "2026-12-10T10:10:00", "end": "2026-12-10T10:15:00", "state": "AFK"},
                ],
            )
            self.assertTrue(u_res["ok"], u_res)
            self.assertEqual(u_res["intervals_count"], 2)

            # Overlapping segments rejected
            bad_u = update_session_segments(
                jl,
                "s1",
                [
                    {"start": "2026-12-10T10:00:00", "end": "2026-12-10T10:06:00", "state": "GAMEPLAY"},
                    {"start": "2026-12-10T10:05:00", "end": "2026-12-10T10:10:00", "state": "AFK"},
                ],
            )
            self.assertFalse(bad_u["ok"])

            # Delete session
            d_res = delete_session(jl, "s1")
            self.assertTrue(d_res["ok"], d_res)
            self.assertFalse(delete_session(jl, "s1")["ok"])
            an_after = load_jsonl_analytics([jl])
            self.assertEqual(len(an_after["sessions"]["list"]), 0)

    def test_launcher_api_session_crud_active_lock_and_renamed_process(self):
        from types import SimpleNamespace
        from unittest import mock
        from launcher.api import LauncherApi

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            api = LauncherApi(base, asset_port=0)
            meta, prof = api._lib.add_game(title="My Game", process_name="newgame.exe")
            jl = Path(prof.jsonl_log_file)
            jl.write_text("\n".join(json.dumps(r) for r in self._sample_records()) + "\n", encoding="utf-8")

            # Историческая сессия под старым process_name (oldgame.exe) учитывается и открывается
            api._reload_history_totals(meta.slug)
            self.assertAlmostEqual(api._history_totals[meta.slug]["real_play_sec"], 1200.0, places=1)
            det = api.get_session_detail("s1", slug=meta.slug)
            self.assertTrue(det["ok"], det)
            self.assertEqual(det["session"]["session_id"], "s1")
            self.assertFalse(det["session"]["is_active_live"])

            # Активная live-сессия защищена от удаления/объединения/редактирования
            fake_tr = SimpleNamespace(
                jsonl_logger=SimpleNamespace(
                    session_id="s2",
                    io_lock=__import__("threading").RLock(),
                    close_in_place_interval=lambda: None,
                )
            )
            with mock.patch.object(api._tracker_ctrl, "get_tracker", return_value=fake_tr):
                blocked = api.delete_session(meta.slug, "s2")
                self.assertFalse(blocked["ok"])
                self.assertEqual(blocked.get("code"), "session_active")
                blocked_merge = api.merge_sessions(meta.slug, ["s1", "s2"])
                self.assertFalse(blocked_merge["ok"])
                self.assertEqual(blocked_merge.get("code"), "session_active")

            # После завершения трекинга merge + delete работают и обновляют итоги
            m_res = api.merge_sessions(meta.slug, ["s1", "s2"])
            self.assertTrue(m_res["ok"], m_res)
            self.assertAlmostEqual(m_res["totals"]["real_play_sec"], 1200.0, places=1)

            d_res = api.delete_session(meta.slug, m_res["session_id"])
            self.assertTrue(d_res["ok"], d_res)
            self.assertAlmostEqual(d_res["totals"]["real_play_sec"], 0.0, places=1)

            # get_app_settings возвращает app_dir и is_frozen
            app_st = api.get_app_settings()
            self.assertTrue(app_st["ok"])
            self.assertEqual(app_st["app_dir"], str(base))
            self.assertIn("is_frozen", app_st)

    def test_tray_shutdown_and_sleep_poll_stop_event(self):
        import asyncio
        import threading
        from launcher.tray import TrayController
        from tracker.input_patterns import sleep_with_toggle_poll
        from tracker.models import GameProfile

        self.assertEqual(GameProfile(process_name="game.exe").checkpoint_interval_sec, 15.0)

        called = []
        tray = TrayController(on_system_shutdown=lambda: called.append("flush"))
        tray.handle_system_shutdown()
        self.assertEqual(called, ["flush"])

        evt = threading.Event()
        evt.set()
        t0 = __import__("time").monotonic()
        asyncio.run(sleep_with_toggle_poll(None, 5.0, (), stop_evt=evt))
        self.assertLess(__import__("time").monotonic() - t0, 0.5)


    def test_session_editor_segments_with_unfocused_gaps_custom_states_and_collision(self):
        from tracker.analytics import load_jsonl_analytics
        from tracker.session_crud import update_session_segments

        with tempfile.TemporaryDirectory() as td:
            jl = Path(td) / "timeline.jsonl"
            jl.write_text("\n".join(json.dumps(r) for r in self._sample_records()) + "\n", encoding="utf-8")

            # Замена сегментов s1 с внутренним UNFOCUSED-промежутком и кастомным состоянием
            res = update_session_segments(
                jl,
                "s1",
                [
                    {"start": "2026-12-10T10:01:00", "end": "2026-12-10T10:04:00", "state": "GAMEPLAY"},
                    {"start": "2026-12-10T10:04:00", "end": "2026-12-10T10:06:00", "state": "UNFOCUSED"},
                    {"start": "2026-12-10T10:06:00", "end": "2026-12-10T10:09:00", "state": "BOSS"},
                ],
                allowed_custom_states=["BOSS"],
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["start"], "2026-12-10T10:01:00")
            self.assertEqual(res["end"], "2026-12-10T10:09:00")
            self.assertEqual(res["intervals_count"], 3)

            # Пересечение s1 с соседней сессией s2 (10:15..10:25) должно отклоняться
            coll = update_session_segments(
                jl,
                "s1",
                [{"start": "2026-12-10T10:00:00", "end": "2026-12-10T10:20:00", "state": "GAMEPLAY"}],
            )
            self.assertFalse(coll["ok"])

            an = load_jsonl_analytics([jl], custom_states_map={"oldgame.exe": {"BOSS": True}})
            self.assertEqual(len(an["sessions"]["list"]), 2)
            # s1: 3m GAMEPLAY + 2m UNFOCUSED + 3m BOSS = 8m launched (480s), 6m real play (360s)
            # s2: 10m GAMEPLAY = 600s
            self.assertAlmostEqual(an["totals"]["real_play_sec"], 960.0, places=1)
            self.assertAlmostEqual(an["totals"]["launched_sec"], 1080.0, places=1)


    def test_merge_sessions_rejects_non_adjacent_overlap_and_editor_rejects_focused(self):
        from tracker.session_crud import merge_sessions, update_session_segments

        with tempfile.TemporaryDirectory() as td:
            jl = Path(td) / "timeline.jsonl"
            recs = [
                {"type": "interval", "session_id": "s1", "process": "game.exe", "state": "GAMEPLAY", "start": "2026-12-10T10:00:00", "end": "2026-12-10T11:00:00", "duration_sec": 3600.0},
                {"type": "interval", "session_id": "s2", "process": "game.exe", "state": "GAMEPLAY", "start": "2026-12-10T12:00:00", "end": "2026-12-10T13:00:00", "duration_sec": 3600.0},
                {"type": "interval", "session_id": "s3", "process": "game.exe", "state": "GAMEPLAY", "start": "2026-12-10T14:00:00", "end": "2026-12-10T15:00:00", "duration_sec": 3600.0},
            ]
            jl.write_text("\n".join(json.dumps(r) for r in recs) + "\n", encoding="utf-8")
            before = jl.read_text(encoding="utf-8")

            # Объединение s1 и s3 через невыбранную s2 должно отклоняться (и с bridge_gap_state, и без него)
            res_bridge = merge_sessions(jl, ["s1", "s3"], bridge_gap_state="GAMEPLAY")
            self.assertFalse(res_bridge["ok"])
            self.assertIn("s2", res_bridge["error"])

            res_no_bridge = merge_sessions(jl, ["s1", "s3"], bridge_gap_state=None)
            self.assertFalse(res_no_bridge["ok"])
            self.assertIn("s2", res_no_bridge["error"])
            self.assertEqual(jl.read_text(encoding="utf-8"), before)

            # Новые интервалы с устаревшим состоянием FOCUSED не допускаются
            res_focused = update_session_segments(
                jl,
                "s1",
                [{"start": "2026-12-10T10:00:00", "end": "2026-12-10T11:00:00", "state": "FOCUSED"}],
            )
            self.assertFalse(res_focused["ok"])

    def test_update_session_segments_preserves_historical_custom_state_and_case_insensitive(self):
        from tracker.io_utils import read_jsonl_records_strict
        from tracker.session_crud import update_session_segments

        with tempfile.TemporaryDirectory() as td:
            jl = Path(td) / "timeline.jsonl"
            recs = [
                {"type": "interval", "session_id": "s1", "process": "game.exe", "state": "FOCUSED", "start": "2026-12-10T10:00:00", "end": "2026-12-10T10:05:00", "duration_sec": 300.0},
                {"type": "interval", "session_id": "s1", "process": "game.exe", "state": "OLD_RAID", "start": "2026-12-10T10:05:00", "end": "2026-12-10T10:15:00", "duration_sec": 600.0},
            ]
            jl.write_text("\n".join(json.dumps(r) for r in recs) + "\n", encoding="utf-8")

            # Исторический OLD_RAID не в текущем профиле, но сохраняется; boss нормализуется к BOSS
            res = update_session_segments(
                jl,
                "s1",
                [
                    {"start": "2026-12-10T10:00:00", "end": "2026-12-10T10:05:00", "state": "boss"},
                    {"start": "2026-12-10T10:05:00", "end": "2026-12-10T10:15:00", "state": "old_raid"},
                ],
                allowed_custom_states=["BOSS"],
            )
            self.assertTrue(res["ok"], res)
            saved_ivs = [r for r in read_jsonl_records_strict(jl) if r.get("type") == "interval"]
            self.assertEqual([r["state"] for r in saved_ivs], ["BOSS", "OLD_RAID"])

            # Даже если FOCUSED был в истории сессии, повторно писать FOCUSED запрещено
            res_focused = update_session_segments(
                jl,
                "s1",
                [{"start": "2026-12-10T10:00:00", "end": "2026-12-10T10:15:00", "state": "FOCUSED"}],
                allowed_custom_states=["BOSS"],
            )
            self.assertFalse(res_focused["ok"])

    def test_session_editor_preserves_edge_unfocused_and_guards_input_undo(self):
        editor_src = (Path(__file__).resolve().parent.parent / "src" / "ui" / "js" / "session_editor.js").read_text(encoding="utf-8")
        # _buildSavePayload обязан сохранять крайние UNFOCUSED-интервалы (viewStart..segs[0] и last..viewEnd)
        self.assertIn("segs[0].startMs - viewStart >= _MIN_SEG_MS", editor_src)
        self.assertIn("viewEnd - last.endMs >= _MIN_SEG_MS", editor_src)
        # _allStateOptions подмешивает исторические состояния из _ed.segments
        self.assertIn("for (const seg of (_ed.segments || []))", editor_src)
        # Ctrl+Z не перехватывается при фокусе в input/textarea/select
        self.assertIn('closest("input, textarea, select")', editor_src)

    def test_session_editor_undo_bounds_custom_play_and_split_preserve(self):
        """Регрессия: Undo откатывает viewStartMs/viewEndMs, сводка учитывает custom_states, а split не склеивается при правке границы."""
        import subprocess

        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node не установлен в окружении")

        import re

        ui_js_dir = Path(__file__).resolve().parent.parent / "src" / "ui" / "js"
        for js_file in sorted(ui_js_dir.glob("*.js")):
            txt = js_file.read_text(encoding="utf-8")
            self.assertIsNone(
                re.search(r"withBusyButton\s*\([^,]+,\s*(?:async\s*)?\(", txt),
                msg=f"{js_file.name}: withBusyButton требует 3 аргумента (btnOrId, busyText, asyncFn)",
            )
        with tempfile.TemporaryDirectory() as td:
            js_copy = Path(td) / "js"
            shutil.copytree(ui_js_dir, js_copy)
            (Path(td) / "package.json").write_text('{"type": "module"}', encoding="utf-8")
            runner = Path(td) / "run_editor_test.mjs"
            runner.write_text(
                """import assert from "node:assert/strict";

const els = new Map();
function makeEl(id = "") {
  const classes = new Set();
  return {
    id,
    value: "",
    textContent: "",
    innerHTML: "",
    disabled: false,
    dataset: {},
    style: { setProperty() {}, removeProperty() {} },
    classList: {
      add(c) { classes.add(c); },
      remove(c) { classes.delete(c); },
      contains(c) { return classes.has(c); },
      toggle(c, f) { if (f === undefined) { if (classes.has(c)) classes.delete(c); else classes.add(c); } else if (f) classes.add(c); else classes.delete(c); },
    },
    focus() {},
    closest() { return null; },
    hasAttribute() { return false; },
    setAttribute() {},
    removeAttribute() {},
    querySelector() { return null; },
    querySelectorAll() { return []; },
    addEventListener() {},
  };
}
for (const id of [
  "sessionEditorModal", "sessEditTitle", "seTrackWrap", "seLane", "seRuler",
  "seSummary", "seUndoBtn", "seZoomLabel", "seSegInspector", "seGapInspector",
  "seEmptyInspector", "seSegStateSel", "seSegStartInp", "seSegEndInp",
  "seSegDurLabel", "seGapRangeLabel", "seGapStateSel", "toast",
]) {
  els.set(id, makeEl(id));
}

globalThis.HTMLElement = class HTMLElement {};
const savedPayloads = [];
globalThis.window = {
  addEventListener() {},
  pywebview: {
    api: {
      async update_session_segments(slug, sid, payload) {
        savedPayloads.push(payload);
        return { ok: true, message: "OK", totals: {} };
      },
    },
  },
};
globalThis.document = {
  activeElement: null,
  body: makeEl("body"),
  getElementById(id) { return els.get(id) || null; },
  querySelectorAll() { return []; },
  addEventListener() {},
};

const { APP_HOOKS } = await import("./js/state.js");
APP_HOOKS.refreshAfterTimelineChange = async () => {};
const { openSessionEditorModal, registerSessionEditorActions } = await import("./js/session_editor.js");

const actions = new Map();
registerSessionEditorActions({
  onClick(name, fn) { actions.set(`click:${name}`, fn); },
  onChange(name, fn) { actions.set(`change:${name}`, fn); },
});

// 1. Undo после расширения границ через _applySegTimes обязан откатить viewStartMs/viewEndMs
//    и не создавать фантомный UNFOCUSED-интервал при сохранении.
openSessionEditorModal({
  slug: "demo",
  session_id: "s1",
  process: "demo.exe",
  game_title: "Demo",
  is_active_live: false,
  custom_states: [
    { name: "BOSS_FIGHT", count_as_play: true },
    { name: "LOBBY_WAIT", count_as_play: false },
  ],
  intervals: [
    { type: "interval", state: "GAMEPLAY", start: "2026-04-01T10:00:00", end: "2026-04-01T10:10:00" },
    { type: "interval", state: "BOSS_FIGHT", start: "2026-04-01T10:10:00", end: "2026-04-01T10:15:00" },
    { type: "interval", state: "LOBBY_WAIT", start: "2026-04-01T10:15:00", end: "2026-04-01T10:20:00" },
  ],
});

// 2. Сводка «Геймплей» включает custom_state с count_as_play=true (10м + 5м = 15м), но не count_as_play=false.
assert.ok(els.get("seSummary").textContent.includes("Геймплей: 15м"), els.get("seSummary").textContent);

// Расширяем первый сегмент на 5 минут раньше -> затем делаем Undo
els.get("seSegStartInp").value = "2026-04-01T09:55:00";
els.get("seSegEndInp").value = "2026-04-01T10:10:00";
actions.get("click:se-seg-apply-time")();
assert.ok(els.get("seSummary").textContent.includes("09:55:00"), els.get("seSummary").textContent);

actions.get("click:se-undo")();
assert.ok(els.get("seSummary").textContent.includes("10:00:00–10:20:00"), els.get("seSummary").textContent);

await actions.get("click:se-save")(makeEl("saveBtn"));
assert.equal(savedPayloads.length, 1);
assert.equal(savedPayloads[0][0].state, "GAMEPLAY");
assert.equal(savedPayloads[0][0].start, "2026-04-01T10:00:00");
assert.ok(!savedPayloads[0].some((x) => x.state === "UNFOCUSED"));

// 3. Разрезание блока + сдвиг границы через _applySegTimes не склеивает две половины до сохранения,
//    а _buildSavePayload при сохранении аккуратно схлопывает смежные одинаковые состояния.
openSessionEditorModal({
  slug: "demo",
  session_id: "s2",
  process: "demo.exe",
  game_title: "Demo",
  is_active_live: false,
  custom_states: [],
  intervals: [
    { type: "interval", state: "GAMEPLAY", start: "2026-04-01T12:00:00", end: "2026-04-01T12:10:00" },
  ],
});
actions.get("click:se-split")();
assert.ok(els.get("seSummary").textContent.includes("Блоков: 2"), els.get("seSummary").textContent);

els.get("seSegStartInp").value = "2026-04-01T12:00:00";
els.get("seSegEndInp").value = "2026-04-01T12:04:00";
actions.get("click:se-seg-apply-time")();
assert.ok(els.get("seSummary").textContent.includes("Блоков: 2"), els.get("seSummary").textContent);
""",
                encoding="utf-8",
            )
            proc = subprocess.run([node_bin, str(runner)], capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, msg=f"Node test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")

    def test_boot_log_isolated_during_test_runs(self):
        import launcher.runtime as l_rt

        repo_boot_log = (Path(__file__).resolve().parent.parent / "logs" / "launcher_boot.log").resolve()
        self.assertNotEqual(l_rt.BOOT_LOG_PATH.resolve(), repo_boot_log)

    def test_timeline_write_lock_unified_across_sessions_and_timeline_mixins(self):
        import threading
        from types import SimpleNamespace
        from launcher.api import LauncherApi

        root = Path(__file__).resolve().parent.parent
        sess_src = (root / "src" / "launcher" / "api_sessions.py").read_text(encoding="utf-8")
        tl_src = (root / "src" / "launcher" / "api_timeline.py").read_text(encoding="utf-8")
        self.assertIn("_timeline_write_lock(", sess_src)
        self.assertIn("_timeline_write_lock(", tl_src)
        self.assertNotIn("close_in_place_interval(", sess_src)
        self.assertNotIn("close_in_place_interval(", tl_src)

        closed_calls = []

        class _FakeLogger:
            def __init__(self, sid: str) -> None:
                self.session_id = sid
                self.io_lock = threading.Lock()

            def close_in_place_interval(self) -> None:
                closed_calls.append(self.session_id)

        fake_tr = SimpleNamespace(jsonl_logger=_FakeLogger("live_s1"))
        with tempfile.TemporaryDirectory() as td:
            api = LauncherApi(Path(td), 0)
            api._tracker_ctrl = SimpleNamespace(get_tracker=lambda slug: fake_tr if slug == "demo" else None)

            # 1. Активная сессия блокируется с code="session_active"
            with api._timeline_write_lock("demo", forbid_session_ids=("live_s1",)) as (tr, err):
                self.assertIsNone(tr)
                self.assertIsNotNone(err)
                self.assertEqual(err.get("code"), "session_active")
            self.assertEqual(closed_calls, [])

            # 2. В режиме обслуживания запись блокируется с code="maintenance_active"
            api._maintenance_active = True
            try:
                with api._timeline_write_lock("demo") as (tr, err):
                    self.assertIsNone(tr)
                    self.assertIsNotNone(err)
                    self.assertEqual(err.get("code"), "maintenance_active")
            finally:
                api._maintenance_active = False

            # 3. Штатный захват закрывает открытый in-place интервал и возвращает трекер
            with api._timeline_write_lock("demo", forbid_session_ids=("other_s2",)) as (tr, err):
                self.assertIsNone(err)
                self.assertIs(tr, fake_tr)
            self.assertEqual(closed_calls, ["live_s1"])


    def test_renamed_process_preserves_custom_states_and_annotation_detail(self):
        """Регрессия: после смены process_name аналитика, детали сессии/метки и активная метка одинаково учитывают game_key и custom_states."""
        from launcher.api import LauncherApi
        from tracker.io_utils import write_jsonl_records_atomic

        with tempfile.TemporaryDirectory() as td:
            api = LauncherApi(Path(td), 0)
            meta, prof = api._lib.add_game(title="Renamed Game", process_name="OldGame.exe")
            slug = meta.slug
            prof.process_name = "NewGame.exe"
            prof.process_names = []
            prof.count_inventory_as_play = False
            prof.custom_states = [{"name": "Босс", "count_as_play": True, "color": "#a855f7"}]
            api._lib.save_game(meta, prof)

            jl = Path(prof.jsonl_log_file)
            write_jsonl_records_atomic(jl, [
                {"type": "event", "event_id": "e1", "session_id": "s_old", "process": "OldGame.exe", "event": "game_launched", "at": "2026-04-01T10:00:00"},
                {"type": "interval", "interval_id": "i1", "session_id": "s_old", "process": "OldGame.exe", "state": "GAMEPLAY", "start": "2026-04-01T10:00:00", "end": "2026-04-01T10:02:00", "duration_sec": 120.0},
                {"type": "interval", "interval_id": "i2", "session_id": "s_old", "process": "OldGame.exe", "state": "INVENTORY", "start": "2026-04-01T10:02:00", "end": "2026-04-01T10:03:00", "duration_sec": 60.0},
                {"type": "interval", "interval_id": "i3", "session_id": "s_old", "process": "OldGame.exe", "state": "Босс", "start": "2026-04-01T10:03:00", "end": "2026-04-01T10:04:30", "duration_sec": 90.0},
                {"type": "event", "event_id": "e2", "session_id": "s_old", "process": "OldGame.exe", "event": "game_exited", "at": "2026-04-01T10:04:30"},
            ])
            api._lib.save_annotations(slug, [
                {
                    "id": "ann_closed",
                    "label": "Глава 1",
                    "process": "OldGame.exe",
                    "start": "2026-04-01T10:00:00",
                    "end": "2026-04-01T10:05:00",
                    "segments": [{"start": "2026-04-01T10:00:00", "end": "2026-04-01T10:05:00"}],
                    "active": False,
                    "is_test": False,
                },
                {
                    "id": "ann_active",
                    "label": "Активный забег",
                    "process": "NewGame.exe",
                    "start": "2026-04-01T10:00:00",
                    "end": "",
                    "segments": [{"start": "2026-04-01T10:00:00", "end": ""}],
                    "active": True,
                    "is_test": False,
                },
            ])
            api._invalidate_game_caches(slug)
            api._reload_history_totals(slug)

            # 1. Одноигровая аналитика учитывает Босс (+90) и исключает INVENTORY (count_inventory_as_play=False) -> 210.0
            an = api.get_analytics(slug=slug)
            self.assertTrue(an.get("ok"), an)
            self.assertAlmostEqual(float(an["totals"]["real_play_sec"]), 210.0, places=1)

            # 2. Детали сессии через фолбэк дают те же 210.0
            sdet = api.get_session_detail("s_old", slug=slug)
            self.assertTrue(sdet.get("ok"), sdet)
            self.assertAlmostEqual(float(sdet["session"]["real_play_sec"]), 210.0, places=1)

            # 3. Детали закрытой метки не отбрасывают интервалы OldGame.exe и дают те же 210.0
            adet = api.get_annotation_detail(slug=slug, ann_id="ann_closed")
            self.assertTrue(adet.get("ok"), adet)
            self.assertAlmostEqual(float(adet["session"]["real_play_sec"]), 210.0, places=1)

            # 4. Активная метка в get_live_state() также считает базовые 210.0
            live = api.get_live_state()
            self.assertTrue(live.get("ok"), live)
            active_labels = [a for a in (live.get("active_labels") or []) if a.get("id") == "ann_active"]
            self.assertEqual(len(active_labels), 1)
            self.assertAlmostEqual(float(active_labels[0]["elapsed_sec"]), 210.0, places=1)

        root = Path(__file__).resolve().parent.parent
        html = (root / "src" / "ui" / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("DXGI + WinRT OCR", html)
        self.assertNotIn("WinRT OCR + классификатор", html)
        settings_js = (root / "src" / "ui" / "js" / "settings.js").read_text(encoding="utf-8")
        self.assertIn('<option value="${esc(s)}"', settings_js)

if __name__ == "__main__":
    unittest.main(verbosity=2)

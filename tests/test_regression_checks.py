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


if __name__ == "__main__":
    unittest.main(verbosity=2)

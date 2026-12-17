"""Тесты ядра трекинга (tracker/): синтаксис, OCR/ScreenAnalyzer, классификатор, CRUD, аналитика."""

from __future__ import annotations

import json
import py_compile
import tempfile
import unittest
import warnings
from pathlib import Path

from tests.helpers import BASE_DIR, SRC_DIR, gtt


class TestSyntaxAndCore(unittest.TestCase):
    def test_no_syntax_warnings(self):
        """Все основные .py/.pyw-модули, пакеты и тесты компилируются без SyntaxWarning."""
        targets = [BASE_DIR / "launcher.pyw"]
        for pkg_dir in (SRC_DIR / "tracker", SRC_DIR / "library", SRC_DIR / "launcher", BASE_DIR / "tests"):
            if pkg_dir.is_dir():
                targets.extend(sorted(f for f in pkg_dir.rglob("*.py") if "__pycache__" not in f.parts))
        for fpath in targets:
            with warnings.catch_warnings():
                warnings.simplefilter("error", SyntaxWarning)
                warnings.filterwarnings("error", r"invalid escape sequence", DeprecationWarning)
                py_compile.compile(str(fpath), doraise=True)

    def test_screen_analyzer_methods_intact(self):
        """ScreenAnalyzer создаётся и содержит все ключевые методы захвата и OCR."""
        sa = gtt.ScreenAnalyzer()
        expected = (
            "capture",
            "_get_camera",
            "_init_winrt_ocr_pool",
            "ocr_available",
            "_select_engines",
            "_recreate_camera",
            "compute_frame_metrics",
            "match_templates",
            "recognize_and_classify",
        )
        for meth in expected:
            self.assertTrue(hasattr(sa, meth), f"У ScreenAnalyzer отсутствует метод {meth}")


class TestTrackerCore(unittest.TestCase):
    def test_screen_analyzer_and_tracker_debug_skip_logging(self):
        """ScreenAnalyzer шлёт логи в log_callback, а GameTimeTracker логирует причины пропуска OCR (UNFOCUSED / frame=None)."""
        import asyncio
        logs = []
        sa = gtt.ScreenAnalyzer(debug=True, log_callback=logs.append)
        sa._log("[DEBUG] test screen log")
        self.assertTrue(any("test screen log" in x for x in logs))

        class _DummyProbe:
            def get_foreground_info(self):
                return ("DarkSoulsII.exe", (0, 0, 1920, 1080))
            def is_process_running(self, name):
                return True
            def get_idle_seconds(self):
                return 0.0
            def is_cursor_visible(self):
                return False
            def get_monitors_with_names(self):
                return []

        class _NullScreen:
            def __init__(self):
                self.debug = True
                self._log_cb = None
                self._camera_error = None
                self._ocr_error = None
            def capture(self, *a, **kw):
                return None

        prof = gtt.GameProfile(
            process_name="DarkSoulsII.exe",
            ocr_enabled=True,
            ocr_only_when_cursor_visible=False,
            output_file="",
            jsonl_log_file="",
        )
        tr = gtt.GameTimeTracker(prof, debug=True, probe=_DummyProbe(), screen=_NullScreen(), log_callback=logs.append)
        # 1. Окно не в фокусе -> логируется причина UNFOCUSED
        asyncio.run(tr.step(fg_proc="explorer.exe", bounds=(0, 0, 100, 100), running_procs={"darksoulsii.exe"}))
        self.assertTrue(any("окно не в фокусе" in x for x in logs), logs)
        # 2. Окно в фокусе, но capture() вернул None -> логируется причина frame=None
        asyncio.run(tr.step(fg_proc="DarkSoulsII.exe", bounds=(0, 0, 1920, 1080), running_procs={"darksoulsii.exe"}))
        self.assertTrue(any("захват кадра вернул None" in x for x in logs), logs)

    def test_fresh_launch_marks_startup_splash_clicks_as_loading_until_menu(self):
        """При fresh_launch=True клики на стартовых заставках помечаются как LOADING, пока не появится первое меню."""
        import asyncio
        class _Probe:
            def get_foreground_info(self):
                return ("DarkSoulsII.exe", (0, 0, 1920, 1080))
            def is_process_running(self, name):
                return True
            def get_idle_seconds(self):
                return 0.1  # Игрок активно кликает, чтобы пропустить заставки
            def is_cursor_visible(self):
                return False
            def get_monitors_with_names(self):
                return []

        class _Screen:
            def __init__(self):
                self.debug = False
                self._log_cb = None
                self._camera_error = None
                self._ocr_error = None
                self._last_letterbox = False
                self.next_visual = None
            def capture(self, *a, **kw):
                return object()
            def compute_frame_metrics(self, frame):
                return (5.0, 40.0, False)
            def match_templates(self, frame, prof):
                return None
            async def recognize_and_classify(self, frame, prof, clf, enhance_dark=False):
                return (self.next_visual, None, "")

        prof = gtt.GameProfile(
            process_name="DarkSoulsII.exe",
            ocr_enabled=True,
            startup_grace_sec=35.0,
            ocr_interval_sec=0.0,
            debounce_ticks=1,
            output_file="",
            jsonl_log_file="",
        )
        scr = _Screen()
        tr = gtt.GameTimeTracker(prof, probe=_Probe(), screen=scr, fresh_launch=True)
        # Тик 1: окно ещё не в фокусе (UNFOCUSED)
        st1 = asyncio.run(tr.step(fg_proc="explorer.exe", bounds=(0, 0, 100, 100), running_procs={"darksoulsii.exe"}))
        self.assertEqual(st1, gtt.GameState.UNFOCUSED)
        # Тик 2: игра в фокусе, игрок активно кликает по заставкам -> должно быть LOADING, а не GAMEPLAY
        st2 = asyncio.run(tr.step(fg_proc="DarkSoulsII.exe", bounds=(0, 0, 1920, 1080), running_procs={"darksoulsii.exe"}))
        self.assertEqual(st2, gtt.GameState.LOADING)
        # Тик 3: OCR увидел главное меню -> MENU, фаза стартовых заставок завершена
        scr.next_visual = gtt.GameState.MENU
        st3 = asyncio.run(tr.step(fg_proc="DarkSoulsII.exe", bounds=(0, 0, 1920, 1080), running_procs={"darksoulsii.exe"}))
        self.assertEqual(st3, gtt.GameState.MENU)
        self.assertFalse(tr._awaiting_first_menu)

    def test_fuzzy_death_ocr_matching_and_guards(self):
        """Нечёткий матч DEATH ловит опечатки OCR (ВЫ ГЮГИБЛИ, Y0U DIED), но не срабатывает на длинных диалогах и коротких словах."""
        clf = gtt.TextStateClassifier(
            {
                "DEATH": {
                    "strong": ["вы погибли", "you died", "dead"],
                    "weak": [],
                }
            },
            death_enabled=True,
        )
        # 1. Опечатки стилизованных шрифтов на коротком баннере смерти -> DEATH
        st1, m1 = clf.classify_with_match("[ru] ВЫ ГЮГИБЛИ")
        self.assertEqual(st1, gtt.GameState.DEATH)
        self.assertIn("вы погибли~", m1)

        st2, m2 = clf.classify_with_match("Y0U DIED")
        self.assertEqual(st2, gtt.GameState.DEATH)
        self.assertIn("you died~", m2)

        # Победная фраза "YOU DID IT" не должна ложно матчиться на "you died" через окно "you did"
        st_win, _ = clf.classify_with_match("YOU DID IT")
        self.assertIsNone(st_win)

        # Длинные фразы (>=10 символов) продолжают работать даже рядом с HUD-текстом
        st_hud, m_hud = clf.classify_with_match("[ru] SixSimen 42ms вы погивли")
        self.assertEqual(st_hud, gtt.GameState.DEATH)
        self.assertIn("вы погибли~", m_hud)

        # 2. Похожее, но другое слово (расстояние 3 > 2) -> None
        st3, _ = clf.classify_with_match("вы погибнете")
        self.assertIsNone(st3)

        # 3. Короткое слово (<8 символов) не матчится нечётко -> None
        st4, _ = clf.classify_with_match("deed")
        self.assertIsNone(st4)

        # 4. Длинный диалог / записка (>80 символов) с «мы погибли» -> None (защита от ложных срабатываний)
        long_dialogue = (
            "Старый стражник сказал нам у ворот крепости, что в прошлой экспедиции почти все мы погибли, "
            "но теперь у нас есть шанс вернуться домой."
        )
        st5, _ = clf.classify_with_match(long_dialogue)
        self.assertIsNone(st5)

    def test_death_events_crud_legacy_and_session_detail(self):
        """Добавление, редактирование и удаление смертей (включая legacy-записи и детали сессии/метки)."""
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "timeline.jsonl"
            # Записываем интервал сессии + legacy-смерть без event_id (как в старых логах)
            legacy_death = {
                "type": "event",
                "session_id": "sess_1",
                "process": "DS2.exe",
                "event": "death",
                "at": "2026-12-10T18:05:00",
                "death_number": 1,
                "matched": "ВЫ ПОГИБЛИ",
            }
            iv_rec = {
                "type": "interval",
                "interval_id": "iv_001",
                "session_id": "sess_1",
                "process": "DS2.exe",
                "state": "GAMEPLAY",
                "start": "2026-12-10T18:00:00",
                "end": "2026-12-10T18:10:00",
                "duration_sec": 600.0,
            }
            p.write_text(
                json.dumps(iv_rec, ensure_ascii=False) + "\n"
                + json.dumps(legacy_death, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )

            # 1. Добавление ручной смерти внутри сессии -> автоматически привязывается к sess_1
            added = gtt.add_death_event(
                p, "DS2.exe", "2026-12-10T18:07:30", matched="Босс: Преследователь", note="2-я фаза"
            )
            self.assertEqual(added["session_id"], "sess_1")
            self.assertTrue(added["manual"])
            self.assertTrue(bool(added["event_id"]))

            # 2. load_session_detail и load_annotation_detail теперь видят lowercase "death" и обе смерти
            sdet = gtt.load_session_detail([p], "sess_1", process_filter="DS2.exe")
            self.assertIsNotNone(sdet)
            self.assertEqual(sdet["deaths"], 2)
            self.assertEqual(len(sdet["death_events"]), 2)

            ann = {
                "id": "ann_boss",
                "label": "Босс",
                "process": "DS2.exe",
                "start": "2026-12-10T18:00:00",
                "end": "2026-12-10T18:10:00",
            }
            adet = gtt.load_annotation_detail([p], ann, process_filter="DS2.exe")
            self.assertIsNotNone(adet)
            self.assertEqual(adet["deaths"], 2)

            # 3. Редактирование legacy-смерти по её детерминированному event_id
            legacy_id = gtt.death_event_id(legacy_death)
            upd = gtt.update_death_event(
                p, legacy_id, at_iso="2026-12-10T18:05:15", matched="ВЫ ПОГИБЛИ (правка)", note="упал в пропасть"
            )
            self.assertIsNotNone(upd)
            self.assertEqual(upd["at"], "2026-12-10T18:05:15")
            self.assertEqual(upd["matched"], "ВЫ ПОГИБЛИ (правка)")
            self.assertEqual(upd["note"], "упал в пропасть")

            # 4. Удаление добавленной смерти -> остаётся 1 смерть, интервал цел
            deleted = gtt.delete_death_event(p, added["event_id"])
            self.assertIsNotNone(deleted)
            analytics = gtt.load_jsonl_analytics([p], game_filter="DS2.exe")
            self.assertEqual(analytics["totals"]["deaths"], 1)
            self.assertEqual(analytics["totals"]["real_play_sec"], 600.0)
            self.assertEqual(len(analytics["deaths_analytics"]["events"]), 1)
            self.assertEqual(analytics["deaths_analytics"]["events"][0]["matched"], "ВЫ ПОГИБЛИ (правка)")

            # 5. Некорректная дата -> ValueError
            with self.assertRaises(ValueError):
                gtt.add_death_event(p, "DS2.exe", "not-a-date")

    def test_io_utils_and_health_reporter_and_custom_state_analytics(self):
        """Этап 1: атомарная запись, потоковый JSONL-ридер, инъекция health_reporter и custom_states в сессиях/привычках."""
        from tracker.io_utils import atomic_write_json, iter_jsonl_records

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            cfg = root / "sample.json"
            atomic_write_json(cfg, {"a": 1, "text": "тест"})
            self.assertEqual(json.loads(cfg.read_text(encoding="utf-8")), {"a": 1, "text": "тест"})
            # После атомарной записи не должно оставаться .tmp-файлов
            self.assertEqual(list(root.glob("*.tmp")), [])

            jl = root / "timeline.jsonl"
            jl.write_text(
                '{"type":"interval","interval_id":"iv1","session_id":"s1","process":"Game.exe","state":"CRAFTING","start":"2026-12-10T20:00:00","end":"2026-12-10T20:05:00","duration_sec":300.0}\n'
                'not-valid-json\n'
                '["not-a-dict"]\n'
                '\n',
                encoding="utf-8",
            )
            recs = list(iter_jsonl_records(jl))
            self.assertEqual(len(recs), 1)
            self.assertEqual(recs[0]["state"], "CRAFTING")

            # Пользовательское состояние с count_as_real=True должно учитываться и в totals, и в sessions/habits
            analytics = gtt.load_jsonl_analytics(
                [jl],
                game_filter="Game.exe",
                custom_states_map={"Game.exe": {"CRAFTING": True}},
            )
            self.assertEqual(analytics["totals"]["real_play_sec"], 300.0)
            self.assertEqual(analytics["sessions"]["count"], 1)
            self.assertEqual(analytics["sessions"]["list"][0]["real_play_sec"], 300.0)
            self.assertEqual(analytics["habits"]["by_hour"][20]["real_play_sec"], 300.0)

        # Проверка инъекции health_reporter без обратного импорта game_library
        captured = []
        orig_reporter = gtt._HEALTH_REPORTER
        try:
            gtt.set_health_reporter(lambda ok, msg, ctx: captured.append((ok, msg, ctx)))
            gtt._report_dxgi_ocr_health(True, "", "test_ctx")
            gtt._report_dxgi_ocr_health(False, "err_msg", "test_ctx")
            self.assertEqual(captured, [(True, "", "test_ctx"), (False, "err_msg", "test_ctx")])
        finally:
            gtt.set_health_reporter(orig_reporter)

    def test_facade_security_storage_and_uniformity(self):
        """Этап 2: фасад tracker/, атомарный save_report, защита in_place от внешней дозаписи, безопасность импорта профиля."""
        import tracker.capture as t_capture

        # 1. Живое проксирование _HEALTH_REPORTER через PEP 562 __getattr__
        orig_rep = gtt.get_health_reporter()
        try:
            sentinel = lambda ok, msg, ctx: None  # noqa: E731
            gtt.set_health_reporter(sentinel)
            self.assertIs(gtt._HEALTH_REPORTER, sentinel)
            self.assertIs(t_capture._HEALTH_REPORTER, sentinel)
        finally:
            gtt.set_health_reporter(orig_rep)

        # 2. parse_imported_profile_json блокирует подмену путей логов и UNC в template_paths
        existing = gtt.GameProfile(
            process_name="Hero.exe",
            jsonl_log_file="games/hero/timeline.jsonl",
            output_file="games/hero/session_last.json",
        )
        malicious_json = json.dumps({
            "process_name": "Hero.exe",
            "jsonl_log_file": "C:\\Windows\\Temp\\evil.jsonl",
            "output_file": "../../escape.json",
            "template_paths": {
                "DEATH": "\\\\attacker\\share\\skull.png",
                "PAUSE": "templates/pause.png",
                "MENU": "templates/script.exe",
            },
        })
        prof, warns = gtt.parse_imported_profile_json(malicious_json, existing_profile=existing)
        self.assertEqual(prof.jsonl_log_file, "games/hero/timeline.jsonl")
        self.assertEqual(prof.output_file, "games/hero/session_last.json")
        self.assertEqual(prof.template_paths, {"PAUSE": "templates/pause.png"})
        self.assertTrue(any("jsonl_log_file" in w for w in warns))
        self.assertTrue(any("output_file" in w for w in warns))
        self.assertTrue(any("DEATH" in w for w in warns))
        self.assertTrue(any("MENU" in w for w in warns))

        # 3. TimeAccumulator.real_play_time сопоставляет custom_states регистронезависимо
        cs_prof = gtt.GameProfile(
            process_name="Hero.exe",
            custom_states=[{"name": "BossFight", "count_as_play": True}],
        )
        acc = gtt.TimeAccumulator(cs_prof)
        acc.add("bossfight", 45.0)
        acc.add(gtt.GameState.GAMEPLAY, 15.0)
        self.assertAlmostEqual(acc.real_play_time, 60.0)

        # 4. JsonlSessionLogger.log_interval(in_place=True) не обрезает внешнюю дозапись
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            jl = root / "timeline.jsonl"
            logger = gtt.JsonlSessionLogger(jl, "Hero.exe", session_id="s1")
            logger.log_interval(gtt.GameState.GAMEPLAY, "2026-12-10T20:00:00", "2026-12-10T20:01:00", 60.0, in_place=True, interval_id="iv1")
            # Внешняя дозапись без close_in_place_interval()
            gtt.append_jsonl_record(jl, {"type": "event", "event": "manual_note", "at": "2026-12-10T20:01:05"})
            # Следующий in_place checkpoint обязан дописать новой строкой, не затирая manual_note
            logger.log_interval(gtt.GameState.GAMEPLAY, "2026-12-10T20:00:00", "2026-12-10T20:02:00", 120.0, in_place=True, interval_id="iv1")
            recs = list(gtt.iter_jsonl_records(jl))
            self.assertEqual(len(recs), 3)
            self.assertEqual(recs[1].get("event"), "manual_note")
            self.assertEqual(recs[2].get("duration_sec"), 120.0)

            # 5. GameTimeTracker.save_report пишет атомарно без .tmp хвостов
            out_json = root / "session_last.json"

            class _DummyProbe:
                def get_idle_seconds(self): return 0.0
                def is_cursor_visible(self): return False
                def get_foreground_info(self): return None, None
                def is_process_running(self, _): return False

            class _DummyScreen:
                ocr_available = False
                available_ocr_tags = []
                camera_available = False
                _camera_error = None
                _ocr_error = None

            tr = gtt.GameTimeTracker(
                gtt.GameProfile(process_name="Hero.exe", output_file=str(out_json)),
                probe=_DummyProbe(),
                screen=_DummyScreen(),
                log_callback=lambda _m: None,
            )
            tr.accumulator.add(gtt.GameState.GAMEPLAY, 30.0)
            saved = tr.save_report()
            self.assertEqual(saved, out_json)
            self.assertEqual(json.loads(out_json.read_text(encoding="utf-8"))["real_play_sec"], 30.0)
            self.assertEqual(list(root.glob("*.tmp")), [])

        # 6. ScreenAnalyzer._resolve_template_state безопасно обрабатывает кастомные и неизвестные ключи
        self.assertEqual(gtt.ScreenAnalyzer._resolve_template_state("DEATH", cs_prof), gtt.GameState.DEATH)
        self.assertEqual(gtt.ScreenAnalyzer._resolve_template_state("bossfight", cs_prof), "BossFight")
        self.assertIsNone(gtt.ScreenAnalyzer._resolve_template_state("NON_EXISTENT", cs_prof))



    def test_bounded_stat_cache_and_log_rotation(self):
        """v3.1: BoundedStatCache (cache hit, инвалидация по size при равном mtime_ns, LRU) и единая ротация логов."""
        import copy
        import os
        import threading
        from tracker.io_utils import (
            BoundedStatCache,
            append_rotating_log_line,
            file_stat_sig,
            rotate_log_file,
        )

        # 1. BoundedStatCache: cache hit, LRU-вытеснение и copy_fn-изоляция
        cache = BoundedStatCache(maxsize=2, copy_fn=copy.deepcopy)
        loads = {"n": 0}

        def _load(val):
            loads["n"] += 1
            return {"v": val}

        v1 = cache.get_or_load("a", (10, 100), lambda: _load(1))
        self.assertEqual(v1, {"v": 1})
        v1["v"] = 999  # внешняя мутация не должна портить кэш
        v1_hit = cache.get_or_load("a", (10, 100), lambda: _load(2))
        self.assertEqual(v1_hit, {"v": 1})
        self.assertEqual(loads["n"], 1)

        # Изменение size при том же mtime_ns -> cache miss и перезапись на месте
        v1_new = cache.get_or_load("a", (12, 100), lambda: _load(3))
        self.assertEqual(v1_new, {"v": 3})
        self.assertEqual(loads["n"], 2)
        self.assertEqual(len(cache), 1)

        # LRU: добавляем b, обращаемся к a (a становится самым свежим), добавляем c -> вытесняется b
        cache.set("b", (1, 1), {"v": 20})
        hit_a, _ = cache.get("a", (12, 100))
        self.assertTrue(hit_a)
        cache.set("c", (1, 1), {"v": 30})
        self.assertEqual(len(cache), 2)
        self.assertIn("a", cache)
        self.assertIn("c", cache)
        self.assertNotIn("b", cache)
        self.assertEqual(cache.invalidate_where(lambda k: k == "c"), 1)
        self.assertNotIn("c", cache)

        # Потокобезопасность под нагрузкой
        errs = []
        def _worker(tid):
            try:
                for i in range(40):
                    cache.set(f"k{tid}_{i % 3}", (i, 1), {"t": tid, "i": i})
                    cache.get(f"k{tid}_{i % 3}", (i, 1))
            except Exception as exc:
                errs.append(exc)
        threads = [threading.Thread(target=_worker, args=(t,)) for t in range(4)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        self.assertEqual(errs, [])

        # 2. file_stat_sig и ротация логов
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "sample.log"
            self.assertEqual(file_stat_sig(f), (-1, -1))
            lock = threading.Lock()
            append_rotating_log_line(f, "A" * 40, max_bytes=50, lock=lock)
            sig1 = file_stat_sig(f)
            self.assertGreater(sig1[0], 40)
            self.assertFalse(rotate_log_file(f, max_bytes=50))
            append_rotating_log_line(f, "B" * 40, max_bytes=50, lock=lock)
            # После второй записи размер > 50, третья запись должна выполнить ротацию в .log.1
            append_rotating_log_line(f, "C" * 10, max_bytes=50, lock=lock)
            bak = f.with_suffix(".log.1")
            self.assertTrue(bak.is_file())
            self.assertIn("AAAA", bak.read_text(encoding="utf-8"))
            self.assertEqual(f.read_text(encoding="utf-8").strip(), "C" * 10)
            # Проверка, что одинаковый mtime_ns при разном размере даёт разную сигнатуру
            st_before = f.stat()
            with f.open("a", encoding="utf-8") as fh:
                fh.write("EXTRA")
            os.utime(f, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
            sig2 = file_stat_sig(f)
            self.assertEqual(sig2[1], st_before.st_mtime_ns)
            self.assertNotEqual(sig2[0], st_before.st_size)

    def test_timeline_cache_hit_invalidation_custom_states_and_compaction(self):
        """v3.2: state-agnostic timeline_cache.json (hit, custom_states, corrupt fallback) и compact_timeline_jsonl."""
        from unittest.mock import patch
        import tracker.timeline_cache as tc
        from tracker.timeline_crud import compact_timeline_jsonl

        with tempfile.TemporaryDirectory() as td:
            jl = Path(td) / "timeline.jsonl"
            records = [
                {"type": "interval", "interval_id": "i1", "session_id": "s1", "process": "elden.exe", "state": "GAMEPLAY", "start": "2026-04-01T10:00:00", "end": "2026-04-01T10:00:30", "duration_sec": 30.0},
                {"type": "interval", "interval_id": "i2", "session_id": "s1", "process": "elden.exe", "state": "GAMEPLAY", "start": "2026-04-01T10:00:30", "end": "2026-04-01T10:01:00", "duration_sec": 30.0},
                {"type": "event", "event_id": "d1", "session_id": "s1", "process": "elden.exe", "event": "death", "at": "2026-04-01T10:01:05", "matched": "YOU DIED"},
                {"type": "interval", "interval_id": "i3", "session_id": "s1", "process": "elden.exe", "state": "GAMEPLAY", "start": "2026-04-01T10:01:10", "end": "2026-04-01T10:01:40", "duration_sec": 30.0},
                {"type": "interval", "interval_id": "i4", "session_id": "s1", "process": "elden.exe", "state": "BOSS", "start": "2026-04-01T10:01:40", "end": "2026-04-01T10:02:10", "duration_sec": 30.0},
                {"type": "interval", "interval_id": "i5", "session_id": "s_live", "process": "elden.exe", "state": "GAMEPLAY", "start": "2026-04-01T11:00:00", "end": "2026-04-01T11:00:20", "duration_sec": 20.0},
                {"type": "interval", "interval_id": "i6", "session_id": "s_live", "process": "elden.exe", "state": "GAMEPLAY", "start": "2026-04-01T11:00:20", "end": "2026-04-01T11:00:40", "duration_sec": 20.0},
            ]
            jl.write_text("\n".join(json.dumps(r) for r in records) + "\n{corrupt_json_line\n", encoding="utf-8")

            # Первый вызов строит timeline_cache.json
            tot1 = tc.load_timeline_totals_cached(
                jl,
                process_name="elden.exe",
                custom_states=[{"name": "BOSS", "count_as_play": True}],
                exclude_session_ids={"s_live"},
            )
            self.assertEqual(tot1, {"launched_sec": 120.0, "real_play_sec": 120.0, "deaths": 1})
            cache_file = tc.timeline_cache_path(jl)
            self.assertTrue(cache_file.is_file())

            # Повторный вызов и смена custom_states / exclude_session_ids НЕ перечитывают timeline.jsonl
            with patch.object(tc, "build_timeline_index", side_effect=AssertionError("Ожидался cache hit")):
                tot2 = tc.load_timeline_totals_cached(
                    jl,
                    process_name="elden.exe",
                    custom_states=[{"name": "BOSS", "count_as_play": False}],
                    exclude_session_ids={"s_live"},
                )
                self.assertEqual(tot2, {"launched_sec": 120.0, "real_play_sec": 90.0, "deaths": 1})
                tot_all = tc.load_timeline_totals_cached(
                    jl,
                    process_name="elden.exe",
                    custom_states=[{"name": "BOSS", "count_as_play": True}],
                )
                self.assertEqual(tot_all, {"launched_sec": 160.0, "real_play_sec": 160.0, "deaths": 1})

            # Повреждённый кэш прозрачно пересобирается
            cache_file.write_text("{broken", encoding="utf-8")
            tot3 = tc.load_timeline_totals_cached(jl, process_name="elden.exe", exclude_session_ids={"s_live"})
            self.assertEqual(tot3["launched_sec"], 120.0)

            # Компактификация: dry_run не меняет файл
            raw_before = jl.read_bytes()
            dry = compact_timeline_jsonl(jl, exclude_session_ids={"s_live"}, dry_run=True)
            self.assertEqual(dry["merged_intervals"], 1)  # i1+i2 склеиваются; i3 отделён смертью; s_live исключён
            self.assertGreater(dry["saved_bytes"], 0)
            self.assertEqual(jl.read_bytes(), raw_before)

            # Реальная компактификация сохраняет смерти, s_live, битую строку и точные итоги
            comp = compact_timeline_jsonl(jl, exclude_session_ids={"s_live"}, dry_run=False)
            self.assertEqual(comp["merged_intervals"], 1)
            self.assertEqual(comp["after_lines"], comp["before_lines"] - 1)
            content_after = jl.read_text(encoding="utf-8")
            self.assertIn("{corrupt_json_line", content_after)
            self.assertIn("YOU DIED", content_after)
            tot_after = tc.load_timeline_totals_cached(
                jl,
                process_name="elden.exe",
                custom_states=[{"name": "BOSS", "count_as_play": True}],
                exclude_session_ids={"s_live"},
            )
            self.assertEqual(tot_after, tot1)


    def test_bounded_io_and_profile_import_limits(self):
        """v3.4: read_bytes_bounded/read_text_bounded, loads_json_bounded и жёсткие лимиты parse_imported_profile_json."""
        import tracker.io_utils as io_u
        import tracker.models as tm

        with tempfile.TemporaryDirectory() as td:
            f_ok = Path(td) / "small.txt"
            f_ok.write_text("привет", encoding="utf-8")
            self.assertEqual(io_u.read_text_bounded(f_ok, 1024), "привет")
            with self.assertRaises(ValueError):
                io_u.read_bytes_bounded(f_ok, 3)
            prefix_file = Path(td) / "prefix.bin"
            prefix_file.write_bytes(b"ABCD" + b"x" * 40)
            self.assertEqual(io_u.read_bytes_bounded(prefix_file, 100, read_len=4), b"ABCD")
            self.assertEqual(io_u.read_bytes_bounded(prefix_file, 100), b"ABCD" + b"x" * 40)
            with self.assertRaises(ValueError):
                io_u.read_bytes_bounded(prefix_file, 10, read_len=4)

        # Глубина JSON: скобки внутри строк не считаются, реальная глубина > max_depth блокируется до json.loads
        ok_obj = io_u.loads_json_bounded('{"s": "{{{{[[[["}', max_depth=4)
        self.assertEqual(ok_obj["s"], "{{{{[[[[")
        deep_json = ("{" * 25) + '"x":1' + ("}" * 25)
        with self.assertRaises(ValueError):
            io_u.loads_json_bounded(deep_json, max_depth=16)

        # Лимиты parse_imported_profile_json
        with self.assertRaises(ValueError):
            tm.parse_imported_profile_json('{"process_name":"g.exe","extra":' + ("[" * 20) + "1" + ("]" * 20) + "}")

        too_many_kw = json.dumps({
            "process_name": "game.exe",
            "keywords": {"PLAY": {"strong": [f"kw_{i}" for i in range(tm.PROFILE_MAX_KEYWORDS_PER_LIST + 1)], "weak": []}},
        })
        with self.assertRaises(ValueError):
            tm.parse_imported_profile_json(too_many_kw)

        too_long_kw = json.dumps({
            "process_name": "game.exe",
            "keywords": {"PLAY": {"strong": ["x" * (tm.PROFILE_MAX_KEYWORD_LEN + 1)], "weak": []}},
        })
        with self.assertRaises(ValueError):
            tm.parse_imported_profile_json(too_long_kw)

        too_many_cs = json.dumps({
            "process_name": "game.exe",
            "custom_states": [{"name": f"CS_{i}", "strong": ["abc"]} for i in range(tm.PROFILE_MAX_CUSTOM_STATES + 1)],
        })
        with self.assertRaises(ValueError):
            tm.parse_imported_profile_json(too_many_cs)

        too_many_tpls = json.dumps({
            "process_name": "game.exe",
            "template_paths": {f"t{i}": f"c:/a/t{i}.png" for i in range(tm.PROFILE_MAX_TEMPLATES + 1)},
        })
        with self.assertRaises(ValueError):
            tm.parse_imported_profile_json(too_many_tpls)

        too_many_langs = json.dumps({
            "process_name": "game.exe",
            "ocr_languages": [f"l{i}" for i in range(tm.PROFILE_MAX_OCR_LANGS + 1)],
        })
        with self.assertRaises(ValueError):
            tm.parse_imported_profile_json(too_many_langs)

    def test_read_json_file_bounded_and_compact_timeline_cache(self):
        """v3.5: read_json_file_bounded ограничивает размер/глубину, а timeline_cache.json пишется компактно."""
        from tracker.io_utils import atomic_write_text, read_json_file_bounded
        from tracker.timeline_cache import load_or_build_timeline_index, timeline_cache_path

        with tempfile.TemporaryDirectory() as td:
            p_ok = Path(td) / "ok.json"
            atomic_write_text(p_ok, '{"a": 1, "b": [1, 2]}')
            self.assertEqual(read_json_file_bounded(p_ok)["a"], 1)

            with self.assertRaises(ValueError):
                read_json_file_bounded(p_ok, max_bytes=8)

            p_deep = Path(td) / "deep.json"
            atomic_write_text(p_deep, "[" * 20 + "1" + "]" * 20)
            with self.assertRaises(ValueError):
                read_json_file_bounded(p_deep, max_depth=8)

            tl = Path(td) / "timeline.jsonl"
            atomic_write_text(
                tl,
                '{"type":"interval","session_id":"s1","process":"Game.exe","state":"PLAYING","start":"2026-01-01T10:00:00","end":"2026-01-01T10:05:00","duration_sec":300}\n',
            )
            idx = load_or_build_timeline_index(tl, persist=True)
            self.assertTrue(idx["sessions"])
            raw_cache = timeline_cache_path(tl).read_text(encoding="utf-8")
            self.assertNotIn("\n", raw_cache.strip(), "timeline_cache.json должен храниться в компактном виде без indent")

    def test_input_patterns_tier_signals_and_phash_ocr_skip(self):
        """v3.6: InputPatternClassifier, pHash-пропуск OCR, спиннер/blur, GameLogTailer и Tier 0–3 fusion."""
        import asyncio
        import numpy as np
        import tracker

        # 1. Валидация и лимиты input_profile при импорте
        prof, warns = tracker.parse_imported_profile_json(
            '{"process_name": "Game.exe", "input_profile": {"enabled": true, "bindings": {"map_toggle": ["KeyG", "m"]}}}'
        )
        self.assertTrue(prof.input_profile["enabled"])
        self.assertEqual(prof.input_profile["bindings"]["map_toggle"], ["G", "M"])
        with self.assertRaises(ValueError):
            tracker.parse_imported_profile_json(
                '{"process_name": "Game.exe", "input_profile": {"bindings": {"move": '
                + str(["W"] * (tracker.PROFILE_MAX_KEYS_PER_ROLE + 1)).replace("'", '"')
                + "}}}"
            )

        # 2. Классификатор паттернов ввода (бой, UI, пауза-триггер, сброс при unfocus)
        clf = tracker.InputPatternClassifier(prof.input_profile)
        c1 = clf.update(
            tracker.InputSample(
                ts=10.0,
                pressed_tokens=("LMB", "SPACE"),
                held_tokens=("W", "LSHIFT"),
                mouse_delta_px=80.0,
                mouse_clicks=2,
                cursor_visible=False,
                cursor_clipped=True,
            ),
            frame_motion_mad=5.0,
        )
        self.assertEqual(c1.activity_mode, "exploring")
        c2 = clf.update(
            tracker.InputSample(
                ts=11.0,
                pressed_tokens=("LMB", "R"),
                held_tokens=("W",),
                mouse_delta_px=95.0,
                mouse_clicks=2,
                cursor_visible=False,
                cursor_clipped=True,
            ),
            frame_motion_mad=6.0,
        )
        self.assertEqual(c2.activity_mode, "combat_active")
        self.assertEqual(c2.state_hint, tracker.GameState.GAMEPLAY)

        clf.reset()
        c_pause = clf.update(
            tracker.InputSample(ts=20.0, pressed_tokens=("ESC",), cursor_visible=True, cursor_clipped=False),
            frame_motion_mad=0.2,
        )
        self.assertTrue(c_pause.trigger_ocr)
        self.assertEqual(c_pause.trigger_reason, "pause_toggle")
        self.assertEqual(c_pause.state_hint, tracker.GameState.PAUSE)

        # 3. Tier 2: dHash, спиннер загрузки и резкость
        g1 = np.tile(np.linspace(0, 255, 64, dtype=np.float32), (36, 1))
        h1 = tracker.compute_frame_phash(g1)
        h2 = tracker.compute_frame_phash(g1.copy())
        self.assertEqual(tracker.hamming_distance_64(h1, h2), 0)

        prev_spin = np.full((36, 64), 20.0, dtype=np.float32)
        curr_spin = prev_spin.copy()
        curr_spin[27:36, 48:64] = 200.0  # активность только в правом нижнем углу
        self.assertTrue(tracker.detect_loading_spinner(curr_spin, prev_spin))
        self.assertGreater(tracker.compute_laplacian_sharpness(curr_spin), 0.0)

        # 4. Tier 1: read-only GameLogTailer + защита от UNC
        self.assertFalse(tracker.is_safe_game_log_path(r"\\server\share\game.log"))
        with tempfile.TemporaryDirectory() as td:
            log_path = Path(td) / "game.log"
            log_path.write_text("old line LoadingMap\n", encoding="utf-8")
            tailer = tracker.GameLogTailer({"enabled": True, "path": str(log_path), "rules": {"LOADING": ["LoadingMap"]}})
            self.assertIsNone(tailer.poll())  # первый poll встаёт в конец файла
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write("Now LoadingMap level_02\n")
            self.assertEqual(tailer.poll(), tracker.GameState.LOADING)

        # 5. Интеграция в GameTimeTracker: pHash пропускает повторный OCR на статичном кадре
        class _StaticProbe:
            def get_foreground_info(self):
                return "Game.exe", (0, 0, 1280, 720)
            def get_idle_seconds(self):
                return 0.2
            def is_cursor_visible(self):
                return False
            def get_foreground_window_meta(self):
                return {"pid": 123, "title": "Game", "is_hung": False, "cursor_clipped": True}
            def poll_input_sample(self, watched, cursor_visible, cursor_clipped):
                return tracker.InputSample(
                    ts=100.0, held_tokens=("W",), mouse_delta_px=60.0,
                    cursor_visible=cursor_visible, cursor_clipped=cursor_clipped,
                )
            def get_process_disk_read_bps(self, pid):
                return 0.0
            def get_process_audio_peak(self, pid):
                return 0.2

        class _CountingScreen:
            def __init__(self):
                self.ocr_calls = 0
                self._last_phash = 0x123456789ABCDEF0
                self._last_phash_changed = False
                self._last_loading_spinner = False
                self._last_blur_drop = False
                self._last_letterbox = False
                self._prev_red_tint = False
            def capture(self, *a, **kw):
                return np.zeros((36, 64, 3), dtype=np.uint8)
            def compute_frame_metrics(self, frame):
                return 0.1, 25.0, False
            def match_templates(self, frame, profile):
                return None
            async def recognize_and_classify(self, frame, profile, classifier, enhance_dark=False):
                self.ocr_calls += 1
                return tracker.GameState.GAMEPLAY, "hud", "hud"

        p2 = tracker.GameProfile(
            process_name="Game.exe",
            ocr_interval_sec=0.5,
            phash_skip_ocr_enabled=True,
            debounce_ticks=1,
            input_profile={"enabled": True},
        )
        scr = _CountingScreen()
        tr = tracker.GameTimeTracker(p2, probe=_StaticProbe(), screen=scr)
        asyncio.run(tr.step())
        self.assertEqual(scr.ocr_calls, 1)
        tr._last_ocr_ts -= 10.0  # имитируем прохождение ocr_interval_sec при неизменном pHash
        asyncio.run(tr.step())
        self.assertEqual(scr.ocr_calls, 1, "Повторный OCR должен быть пропущен при неизменном pHash")
        self.assertEqual(tr.current_activity, "exploring")
        tr.accumulator.add_activity(tr.current_activity, 5.0)
        self.assertIn("activity_breakdown_sec", tr.accumulator.summary())

    def test_dhash_does_not_skip_ocr_while_visual_debouncer_has_pending(self):
        import asyncio
        import numpy as np
        from tracker.engine import GameTimeTracker
        from tracker.models import GameProfile
        from tracker.state import GameState

        class _StaticProbe:
            def get_foreground_info(self):
                return "game.exe", (0, 0, 1920, 1080)

            def get_foreground_window_meta(self):
                return {"title": "Game", "is_hung": False, "pid": 42}

            def get_idle_seconds(self):
                return 0.2

            def is_cursor_visible(self):
                return True

            def is_cursor_clipped(self):
                return False

            def is_process_running(self, _name):
                return True

            def get_process_disk_read_bytes(self, _pid):
                return 0

            def get_audio_peak_level(self, _pid):
                return 0.2

        class _PauseScreen:
            def __init__(self):
                self.ocr_calls = 0
                self._last_letterbox = False
                self._last_phash = 0x123456789ABCDEF0
                self._last_loading_spinner = False
                self._last_blur_drop = False

            def capture(self, *_a, **_kw):
                return np.full((64, 64, 3), 120, dtype=np.uint8)

            def compute_frame_metrics(self, _frame):
                return 0.0, 25.0, False

            def match_templates(self, _frame, _prof):
                return None

            async def recognize_and_classify(self, _frame, _prof, _clf, enhance_dark=False):
                self.ocr_calls += 1
                return GameState.PAUSE, "пауза", "[ru-RU] Пауза"

        prof = GameProfile(
            process_name="game.exe",
            ocr_enabled=True,
            phash_skip_ocr_enabled=True,
            debounce_ticks=2,
            ocr_interval_sec=1.5,
            startup_grace_sec=0.0,
            use_cursor_trigger=False,
        )
        scr = _PauseScreen()
        tr = GameTimeTracker(prof, probe=_StaticProbe(), screen=scr)
        # Имитируем уже работающую игру в фокусе (без триггера focus)
        tr._game_ever_seen = True
        tr._just_focused = False
        tr._prev_cursor_visible = True
        tr._prev_cursor_clipped = False
        tr._last_ocr_ts = -10.0

        # Тик 1: OCR видит PAUSE (1/2) -> visual_debouncer.has_pending == True, stable ещё None
        asyncio.run(tr.step())
        self.assertEqual(scr.ocr_calls, 1)
        self.assertTrue(tr.visual_debouncer.has_pending)
        self.assertIsNone(tr.visual_debouncer.current)

        # Тик 2: кадр абсолютно статичен (тот же dHash), но has_pending == True -> skip:dhash НЕ срабатывает
        tr._last_ocr_ts -= 2.0
        asyncio.run(tr.step())
        self.assertEqual(scr.ocr_calls, 2, "dHash не должен пропускать OCR, пока visual_debouncer ждёт подтверждения")
        self.assertFalse(tr.visual_debouncer.has_pending)
        self.assertEqual(tr.visual_debouncer.current, GameState.PAUSE)

        # Тик 3: состояние стабилизировано (has_pending == False) -> skip:dhash снова экономит CPU
        tr._last_ocr_ts -= 2.0
        asyncio.run(tr.step())
        self.assertEqual(scr.ocr_calls, 2, "После стабилизации состояния dHash должен пропускать повторный OCR")
        self.assertEqual(tr._last_ocr_diag.get("status"), "skip:dhash")

    def test_input_pattern_toggle_after_walk_hidden_cursor_and_latched_toggle_poll(self):
        import asyncio
        from tracker.input_patterns import (
            InputPatternClassifier,
            InputSample,
            sleep_with_toggle_poll,
        )
        from tracker.state import GameState
        from tracker.system_probe import KEY_TOKEN_TO_VK, WindowsSystemProbe

        # 1. Кастомные биндинги toggle-клавиш динамически попадают в toggle_tokens
        clf = InputPatternClassifier(
            {
                "enabled": True,
                "use_as_ocr_trigger": True,
                "bindings": {
                    "move": ["W", "A", "S", "D"],
                    "pause_toggle": ["F1"],
                    "inventory_toggle": ["G"],
                    "map_toggle": ["N"],
                },
            }
        )
        self.assertEqual(clf.toggle_tokens, ("F1", "G", "N"))

        # 2. Ходьба -> сразу нажатие паузы при скрытом курсоре (cur=0) не перебивается старым WASD
        c1 = clf.update(
            InputSample(ts=10.0, held_tokens=("W",), cursor_visible=False, cursor_clipped=True),
            frame_motion_mad=8.0,
        )
        self.assertEqual(c1.activity_mode, "exploring")
        self.assertEqual(c1.state_hint, GameState.GAMEPLAY)

        c2 = clf.update(
            InputSample(ts=11.0, pressed_tokens=("F1",), cursor_visible=False, cursor_clipped=False),
            frame_motion_mad=0.2,
        )
        self.assertTrue(c2.trigger_ocr)
        self.assertEqual(c2.trigger_reason, "pause_toggle")
        self.assertEqual(c2.activity_mode, "ui_navigation")
        self.assertEqual(c2.state_hint, GameState.PAUSE)

        # На следующем тике без ввода подсказка PAUSE сохраняется, а новое нажатие W сразу её снимает
        c3 = clf.update(
            InputSample(ts=12.0, cursor_visible=False, cursor_clipped=False),
            frame_motion_mad=0.1,
        )
        self.assertEqual(c3.state_hint, GameState.PAUSE)

        c4 = clf.update(
            InputSample(ts=13.0, held_tokens=("W",), cursor_visible=False, cursor_clipped=True),
            frame_motion_mad=6.0,
        )
        self.assertEqual(c4.activity_mode, "exploring")
        self.assertEqual(c4.state_hint, GameState.GAMEPLAY)

        # Инвентарь/карта при скрытом курсоре (cur=0) и спокойном кадре выдаёт INVENTORY
        c5 = clf.update(
            InputSample(ts=14.0, pressed_tokens=("G",), cursor_visible=False, cursor_clipped=False),
            frame_motion_mad=0.3,
        )
        self.assertTrue(c5.trigger_ocr)
        self.assertEqual(c5.trigger_reason, "inventory_toggle")
        self.assertEqual(c5.state_hint, GameState.INVENTORY)

        # 3. Быстрый допрос sample_toggle_keys ловит короткий клик, даже если игра сбросила бит 0x0001
        probe = WindowsSystemProbe.__new__(WindowsSystemProbe)
        key_state = {KEY_TOKEN_TO_VK["F1"]: 0x8000}

        class _FakeUser32:
            def GetAsyncKeyState(self, vk):
                return key_state.get(vk, 0)

            def GetCursorPos(self, _ptr):
                return 0

        probe._user32 = _FakeUser32()
        probe._prev_key_down = {}
        probe._latched_tokens = set()
        probe._prev_cursor_pos = None
        probe._last_gamepad_roles = ()

        self.assertTrue(probe.sample_toggle_keys(("F1", "G")))
        # Клавиша отпущена и бит 0x0001 сброшен игрой до основного poll_input_sample
        key_state[KEY_TOKEN_TO_VK["F1"]] = 0x0000
        sample = probe.poll_input_sample(("W", "F1", "G"), cursor_visible=False, cursor_clipped=False)
        self.assertIn("F1", sample.pressed_tokens)

        # clear_latched_tokens очищает буфер при потере фокуса
        key_state[KEY_TOKEN_TO_VK["G"]] = 0x8000
        self.assertTrue(probe.sample_toggle_keys(("F1", "G")))
        probe.clear_latched_tokens()
        key_state[KEY_TOKEN_TO_VK["G"]] = 0x0000
        sample2 = probe.poll_input_sample(("W", "F1", "G"), cursor_visible=False, cursor_clipped=False)
        self.assertNotIn("G", sample2.pressed_tokens)

        # 4. sleep_with_toggle_poll прерывает сон раньше при нажатии и не делает допросов при пустых токенах
        calls = {"n": 0}

        class _MockPollProbe:
            def sample_toggle_keys(self, tokens):
                calls["n"] += 1
                return calls["n"] >= 2

        woke = asyncio.run(
            sleep_with_toggle_poll(
                _MockPollProbe(), 0.4, ("F1",), step_sec=0.02, min_early_wake_sec=0.04
            )
        )
        self.assertTrue(woke)
        self.assertGreaterEqual(calls["n"], 2)

        calls["n"] = 0
        woke_empty = asyncio.run(sleep_with_toggle_poll(_MockPollProbe(), 0.02, (), step_sec=0.01))
        self.assertFalse(woke_empty)
        self.assertEqual(calls["n"], 0)

    def test_uipi_elevation_detection_warning_and_health_bridge(self):
        import asyncio
        import numpy as np
        from library.health import INTEGRATION_HEALTH, _dxgi_ocr_health_bridge
        from tracker.capture import set_health_reporter
        from tracker.engine import GameTimeTracker
        from tracker.input_patterns import InputSample
        from tracker.models import GameProfile
        from tracker.system_probe import WindowsSystemProbe

        # 1. Проверяем is_uipi_blocked_for_pid на WindowsSystemProbe с моком Win32 API
        probe = WindowsSystemProbe.__new__(WindowsSystemProbe)
        probe._self_elevated = False
        probe._pid_elevated_cache = {}
        open_calls = {"n": 0}

        class _FakeKernel32:
            def OpenProcess(self, access, inherit, pid):
                open_calls["n"] += 1
                return 0 if pid == 777 else 1234

            def GetLastError(self):
                return 5  # ERROR_ACCESS_DENIED

            def CloseHandle(self, h):
                return 1

        class _FakeAdvapi32:
            def OpenProcessToken(self, h_proc, access, out_ptr):
                return 0  # ERROR_ACCESS_DENIED -> elevated

        probe._kernel32 = _FakeKernel32()
        probe._advapi32 = _FakeAdvapi32()

        self.assertTrue(probe.is_uipi_blocked_for_pid(777))
        self.assertTrue(probe.is_uipi_blocked_for_pid(777))
        self.assertEqual(open_calls["n"], 1, "Результат UIPI должен кэшироваться по PID")
        self.assertTrue(probe.is_uipi_blocked_for_pid(888))
        probe._self_elevated = True
        self.assertFalse(probe.is_uipi_blocked_for_pid(999))

        # 2. Проверяем однократное предупреждение в GameTimeTracker и маршрутизацию в tier1_input health
        logs = []

        class _UipiProbe:
            def get_foreground_info(self):
                return "sh2pc.exe", (0, 0, 1920, 1080)

            def get_foreground_window_meta(self):
                return {"title": "Silent Hill 2", "is_hung": False, "pid": 777}

            def get_idle_seconds(self):
                return 0.1

            def is_cursor_visible(self):
                return False

            def is_process_running(self, _name):
                return True

            def is_uipi_blocked_for_pid(self, pid):
                return pid == 777

            def poll_input_sample(self, watched, cursor_visible, cursor_clipped):
                return InputSample(ts=1.0, cursor_visible=cursor_visible, cursor_clipped=cursor_clipped)

        class _DummyScreen:
            def capture(self, *_a, **_kw):
                return np.full((64, 64, 3), 80, dtype=np.uint8)

            def compute_frame_metrics(self, _frame):
                return 2.0, 20.0, False

            def match_templates(self, _frame, _prof):
                return None

            async def recognize_and_classify(self, _frame, _prof, _clf, enhance_dark=False):
                return None, None, ""

        set_health_reporter(_dxgi_ocr_health_bridge)
        prof = GameProfile(
            process_name="sh2pc.exe",
            ocr_enabled=False,
            startup_grace_sec=0.0,
            input_profile={"enabled": True, "bindings": {"pause_toggle": ["ESC"]}},
        )
        tr = GameTimeTracker(prof, probe=_UipiProbe(), screen=_DummyScreen(), log_callback=logs.append)
        asyncio.run(tr.step())
        asyncio.run(tr.step())

        uipi_logs = [m for m in logs if "UIPI" in m and "администратора" in m]
        self.assertEqual(len(uipi_logs), 1, f"Предупреждение UIPI должно выводиться 1 раз: {logs}")
        self.assertTrue(tr._uipi_blocked)
        self.assertEqual(tr.active_toggle_tokens(), (), "При UIPI-блокировке не должно быть лишнего опроса toggle-клавиш")

        snap = {item["key"]: item for item in INTEGRATION_HEALTH.get_summary().get("integrations", [])}
        self.assertIn("tier1_input", snap)
        self.assertIn("UIPI", str(snap["tier1_input"].get("last_error") or ""))

    def test_ocr_sandbox_text_diagnostic_and_security(self):
        from tracker.classifier import TextStateClassifier
        from tracker.models import GameProfile
        from tracker.ocr_sandbox import run_ocr_sandbox
        prof = GameProfile(process_name="eldenring.exe")
        clf = TextStateClassifier(prof.keywords, death_enabled=prof.death_tracking_enabled, custom_states=prof.custom_states)
        diag = clf.classify_text_diagnostic("YOU DIED\ntry again")
        self.assertEqual(diag["state"], "DEATH")
        self.assertIn("you died", diag["matched_strong"])
        self.assertIn("try again", diag["matched_weak"])
        self.assertGreaterEqual(diag["score"], 4)

        res = run_ocr_sandbox(prof, mode="text", sample_text="PAUSED Resume Game")
        self.assertTrue(res["ok"])
        self.assertEqual(res["state"], "PAUSE")
        self.assertTrue(len(res["matched_strong"]) >= 1)

        bad_unc = run_ocr_sandbox(prof, mode="image", image_path=r"\\evil-host\share\shot.png")
        self.assertFalse(bad_unc["ok"])
        bad_mode = run_ocr_sandbox(prof, mode="unknown_mode")
        self.assertFalse(bad_mode["ok"])

    def test_screen_analyzer_recognize_text_and_ocr_sandbox_image_mode(self):
        import asyncio
        import tempfile
        from unittest.mock import patch
        import numpy as np
        from tracker.capture import ScreenAnalyzer, cv2
        from tracker.models import GameProfile
        import tracker.ocr_sandbox as ocr_sandbox_mod

        prof = GameProfile(process_name="eldenring.exe", ocr_languages=["en-US", "ru-RU"])
        sa = ScreenAnalyzer(init_camera=False)
        self.assertTrue(hasattr(sa, "recognize_text"))
        self.assertTrue(hasattr(sa, "recognize_and_classify"))

        class _FakeResult:
            def __init__(self, text):
                self.text = text

        class _FakeEngine:
            def __init__(self, text):
                self._text = text

            async def recognize_async(self, bitmap):
                return _FakeResult(self._text)

        frame = np.zeros((100, 200, 3), dtype=np.uint8)

        # 1. Проверяем recognize_text напрямую (дедупликация между языковыми движками)
        sa._ocr_pool = {
            "en-US": _FakeEngine("YOU DIED"),
            "ru-RU": _FakeEngine("YOU DIED"),
        }
        with patch.object(sa, "_prepare_ocr_bitmap", return_value=object()):
            txt = asyncio.run(sa.recognize_text(frame, prof))
        self.assertEqual(txt, "YOU DIED")

        # 2. Проверяем run_ocr_sandbox(mode="image") через реальный ScreenAnalyzer.recognize_text
        with tempfile.TemporaryDirectory() as td:
            img_path = Path(td) / "capture.png"
            if cv2 is not None:
                cv2.imwrite(str(img_path), frame)
                with patch.object(sa, "_prepare_ocr_bitmap", return_value=object()):
                    res = ocr_sandbox_mod.run_ocr_sandbox(
                        prof, mode="image", image_path=str(img_path), screen_analyzer=sa
                    )
            else:
                img_path.write_bytes(b"\x89PNG\r\n\x1a\n")
                with (
                    patch.object(ocr_sandbox_mod, "_decode_image_file", return_value=(frame, "")),
                    patch.object(sa, "_prepare_ocr_bitmap", return_value=object()),
                ):
                    res = ocr_sandbox_mod.run_ocr_sandbox(
                        prof, mode="image", image_path=str(img_path), screen_analyzer=sa
                    )
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["ocr_text"], "YOU DIED")
            self.assertEqual(res["state"], "DEATH")

            # 3. Если WinRT OCR недоступен (пустой пул) — понятная ошибка вместо молчаливого пустого ответа
            sa_empty = ScreenAnalyzer(init_camera=False)
            sa_empty._ocr_pool = {}
            sa_empty._ocr_error = "нет языковых пакетов"
            if cv2 is not None:
                res_err = ocr_sandbox_mod.run_ocr_sandbox(
                    prof, mode="image", image_path=str(img_path), screen_analyzer=sa_empty
                )
            else:
                with patch.object(ocr_sandbox_mod, "_decode_image_file", return_value=(frame, "")):
                    res_err = ocr_sandbox_mod.run_ocr_sandbox(
                        prof, mode="image", image_path=str(img_path), screen_analyzer=sa_empty
                    )
            self.assertFalse(res_err["ok"])
            self.assertIn("WinRT OCR недоступен", str(res_err.get("error") or ""))

    def test_multiprocess_window_title_filter_and_no_ocr_mode(self):
        import asyncio
        from tracker.engine import GameTimeTracker
        from tracker.models import parse_imported_profile_json
        from tracker.state import GameState
        class _FakeProbe:
            def __init__(self, fg_proc="game.exe", title="My Game", idle=0.5, running=None):
                self.fg_proc = fg_proc
                self.title = title
                self.idle = idle
                self.running = set(running or [fg_proc.lower()])

            def get_foreground_info(self):
                return self.fg_proc, (0, 0, 1920, 1080)

            def get_foreground_window_meta(self):
                return {"pid": 1234, "title": self.title, "is_hung": False, "cursor_clipped": True}

            def get_idle_seconds(self):
                return self.idle

            def is_cursor_visible(self):
                return False

            def is_process_running(self, proc):
                return proc.lower() in self.running

        class _FailIfCapturedScreen:
            def capture(self, *args, **kwargs):
                raise AssertionError("screen.capture() не должен вызываться при ocr_enabled=False")

            def compute_frame_metrics(self, frame):
                return 0.0, 99.0, False
        raw = json.dumps({
            "process_name": "launcher.exe",
            "process_names": ["game_dx12.exe", "game_dx11.exe", "launcher.exe", "../bad/path.exe"],
            "window_title_filter": "Elden Ring",
            "ocr_enabled": False,
        })
        prof, warns = parse_imported_profile_json(raw)
        self.assertEqual(prof.all_process_names(), ["launcher.exe", "game_dx12.exe", "game_dx11.exe", "path.exe"])
        self.assertTrue(prof.matches_window("game_dx12.exe", "ELDEN RING - Main"))
        self.assertFalse(prof.matches_window("game_dx12.exe", "Launcher Settings"))
        self.assertFalse(prof.ocr_enabled)

        with tempfile.TemporaryDirectory() as tmp:
            prof.jsonl_log_file = str(Path(tmp) / "timeline.jsonl")
            probe = _FakeProbe(fg_proc="game_dx12.exe", title="Elden Ring", idle=1.0, running={"game_dx12.exe"})
            tr = GameTimeTracker(prof, probe=probe, screen=_FailIfCapturedScreen())
            st = asyncio.run(tr.step(running_procs={"game_dx12.exe"}))
            self.assertEqual(st, GameState.GAMEPLAY)

            # Несовпадающий заголовок окна переводит в UNFOCUSED, т.к. процесс запущен
            probe.title = "Config Dialog"
            st2 = asyncio.run(tr.step(running_procs={"game_dx12.exe"}))
            self.assertEqual(st2, GameState.UNFOCUSED)
            tr.finalize()

    def test_period_summary_nested_comparison_and_safe_exports(self):
        from tracker.analytics_reports import (
            build_nested_annotations_comparison,
            build_period_summary,
            export_game_markdown_card,
            export_sessions_csv,
            sanitize_csv_cell,
        )
        games_analytics = [
            {
                "slug": "er",
                "name": "Elden Ring",
                "play_status": "playing",
                "tags": ["rpg"],
                "sessions": [
                    {"session_id": "s1", "start": "2026-05-10T20:00:00", "end": "2026-05-10T21:00:00", "wall_sec": 3600, "play_sec": 3000, "deaths": 5, "states": {"AFK": 300}},
                    {"session_id": "s2", "start": "2026-06-02T19:00:00", "end": "2026-06-02T20:30:00", "wall_sec": 5400, "play_sec": 4500, "deaths": 2, "states": {}},
                ],
            }
        ]
        may_sum = build_period_summary(games_analytics, period="month", year=2026, month=5)
        self.assertEqual(may_sum["total_sessions"], 1)
        self.assertEqual(may_sum["total_deaths"], 5)
        yr_sum = build_period_summary(games_analytics, period="year", year=2026)
        self.assertEqual(yr_sum["total_sessions"], 2)
        self.assertEqual(yr_sum["total_deaths"], 7)

        an_data = {
            "total_play_sec": 7500,
            "total_wall_sec": 9000,
            "total_deaths": 7,
            "sessions": games_analytics[0]["sessions"],
            "annotations": [
                {"id": "a1", "parent_id": "", "title": "Глава 1", "type": "chapter", "play_sec": 4000, "wall_sec": 4500, "deaths": 5, "session_count": 1},
                {"id": "a2", "parent_id": "a1", "title": "Босс: Маргит", "type": "boss", "play_sec": 1800, "wall_sec": 2000, "deaths": 4, "session_count": 1},
            ],
        }
        comp = build_nested_annotations_comparison(an_data)
        self.assertEqual(comp["nested_count"], 1)
        self.assertEqual(comp["groups"][0]["hardest_child"]["title"], "Босс: Маргит")
        self.assertEqual(comp["groups"][0]["hardest_child"]["attempts"], 5)

        self.assertEqual(sanitize_csv_cell("=CMD()"), "'=CMD()")
        csv_text = export_sessions_csv(an_data, game_name="=EvilGame")
        self.assertIn("'=EvilGame", csv_text)
        md_text = export_game_markdown_card(
            {"name": "Elden Ring", "play_status": "completed", "tags": ["soulslike"]},
            an_data,
            achievements_summary={"unlocked": 10, "total": 42},
        )
        self.assertIn("# Elden Ring", md_text)
        self.assertIn("Пройдено", md_text)
        self.assertIn("10 / 42", md_text)

    def test_multiprocess_timeline_cache_log_watch_alias_and_sqlite_readonly(self):
        """v4.3: timeline_cache суммирует все process_names, log_watch понимает rules/patterns, open_sqlite_readonly блокирует симлинки."""
        import sqlite3
        from tracker.io_utils import open_sqlite_readonly
        from tracker.signals import normalize_log_watch_config
        from tracker.timeline_cache import load_timeline_totals_cached

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1. Мульти-процессный timeline_cache
            jl = root / "timeline.jsonl"
            lines = [
                json.dumps({"type": "interval", "session_id": "s1", "process": "GameDX11.exe", "state": "GAMEPLAY", "start": "2026-12-10T10:00:00", "end": "2026-12-10T10:05:00", "duration_sec": 300.0}),
                json.dumps({"type": "interval", "session_id": "s2", "process": "GameDX12.exe", "state": "GAMEPLAY", "start": "2026-12-10T11:00:00", "end": "2026-12-10T11:10:00", "duration_sec": 600.0}),
                json.dumps({"type": "interval", "session_id": "s3", "process": "OtherUnrelated.exe", "state": "GAMEPLAY", "start": "2026-12-10T12:00:00", "end": "2026-12-10T12:02:00", "duration_sec": 120.0}),
            ]
            jl.write_text("\n".join(lines) + "\n", encoding="utf-8")
            tot = load_timeline_totals_cached(jl, process_name="GameDX11.exe", process_names=["GameDX11.exe", "GameDX12.exe"])
            self.assertAlmostEqual(tot["real_play_sec"], 900.0, places=1)
            self.assertAlmostEqual(tot["launched_sec"], 900.0, places=1)

            # 2. log_watch поддерживает и rules, и алиас patterns
            cfg_rules = normalize_log_watch_config({"path": str(root / "game.log"), "rules": {"LOADING": ["Loading..."]}})
            cfg_pat = normalize_log_watch_config({"path": str(root / "game.log"), "patterns": {"DEATH": ["You Died"]}})
            self.assertTrue(cfg_rules.get("enabled"))
            self.assertEqual(cfg_rules.get("rules"), {"LOADING": ["Loading..."]})
            self.assertTrue(cfg_pat.get("enabled"))
            self.assertEqual(cfg_pat.get("rules"), {"DEATH": ["You Died"]})

            # 3. open_sqlite_readonly: чтение ок, запись запрещена, симлинк заблокирован
            db_path = root / "test #1.db"
            c0 = sqlite3.connect(str(db_path))
            c0.execute("CREATE TABLE t (x INTEGER)")
            c0.execute("INSERT INTO t VALUES (42)")
            c0.commit()
            c0.close()

            conn = open_sqlite_readonly(db_path)
            try:
                self.assertEqual(conn.execute("SELECT x FROM t").fetchone()[0], 42)
                with self.assertRaises(sqlite3.OperationalError):
                    conn.execute("INSERT INTO t VALUES (99)")
            finally:
                conn.close()

            sym_db = root / "link.db"
            try:
                sym_db.symlink_to(db_path)
            except OSError:
                sym_db = None
            if sym_db is not None:
                with self.assertRaises(PermissionError):
                    open_sqlite_readonly(sym_db)


    def test_jsonl_io_lock_concurrent_flush_and_events(self):
        """v4.7: JsonlSessionLogger.io_lock сериализует конкурентные flush_open_interval/log_event/close_in_place_interval."""
        import threading
        from datetime import datetime, timedelta
        from tracker.engine import GameTimeTracker
        from tracker.models import GameProfile
        from tracker.state import GameState

        with tempfile.TemporaryDirectory() as td:
            jl = Path(td) / "timeline.jsonl"
            prof = GameProfile(process_name="Game.exe", jsonl_log_file=str(jl), output_file=str(Path(td) / "last.json"))
            tr = GameTimeTracker(prof, probe=object(), screen=object())
            self.assertTrue(hasattr(tr.jsonl_logger, "io_lock"))
            tr.current_state = GameState.GAMEPLAY
            tr._state_started_dt = datetime.now() - timedelta(seconds=30)
            tr._state_started_mono = 0.0

            errors = []

            def worker_flush():
                try:
                    for _ in range(15):
                        tr.flush_open_interval(reopen_same_state=True)
                except Exception as exc:
                    errors.append(exc)

            def worker_events():
                try:
                    for i in range(15):
                        with tr.jsonl_logger.io_lock:
                            tr.jsonl_logger.close_in_place_interval()
                            tr.jsonl_logger.log_event("death", detail=f"ev-{i}")
                except Exception as exc:
                    errors.append(exc)

            t1 = threading.Thread(target=worker_flush)
            t2 = threading.Thread(target=worker_events)
            t1.start()
            t2.start()
            t1.join(timeout=10)
            t2.join(timeout=10)
            self.assertEqual(errors, [])

            # Каждая строка в timeline.jsonl должна быть валидным JSON-объектом
            raw_lines = [ln for ln in jl.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertGreaterEqual(len(raw_lines), 15)
            for ln in raw_lines:
                obj = json.loads(ln)
                self.assertIsInstance(obj, dict)


    def test_window_title_filter_stays_not_running_until_first_window_match(self):
        """Профиль с window_title_filter не копит ложный UNFOCUSED до первого совпадения заголовка окна."""
        import asyncio
        from tracker.engine import GameTimeTracker
        from tracker.models import GameProfile
        from tracker.state import GameState

        class _EmuProbe:
            def __init__(self, fg_proc="retroarch.exe", title="RetroArch - Super Metroid"):
                self.fg_proc = fg_proc
                self.title = title

            def get_foreground_info(self):
                return self.fg_proc, (0, 0, 1920, 1080)

            def get_foreground_window_meta(self):
                return {"pid": 42, "title": self.title, "is_hung": False, "cursor_clipped": True}

            def get_idle_seconds(self):
                return 0.5

            def is_cursor_visible(self):
                return False

            def is_process_running(self, proc):
                return proc.lower() == "retroarch.exe"

        with tempfile.TemporaryDirectory() as tmp:
            prof = GameProfile(
                process_name="retroarch.exe",
                window_title_filter="Chrono Trigger",
                ocr_enabled=False,
                jsonl_log_file=str(Path(tmp) / "timeline.jsonl"),
            )
            probe = _EmuProbe(fg_proc="retroarch.exe", title="RetroArch - Super Metroid")
            tr = GameTimeTracker(prof, probe=probe)
            try:
                # Чужой ROM в фокусе — игра ещё не запускалась -> NOT_RUNNING
                st1 = asyncio.run(tr.step(running_procs={"retroarch.exe"}))
                self.assertEqual(st1, GameState.NOT_RUNNING)

                # Эмулятор в фоне, игра всё ещё не запускалась -> NOT_RUNNING
                probe.fg_proc = "chrome.exe"
                st2 = asyncio.run(tr.step(running_procs={"retroarch.exe"}))
                self.assertEqual(st2, GameState.NOT_RUNNING)

                # Открыли нужный ROM -> GAMEPLAY
                probe.fg_proc = "retroarch.exe"
                probe.title = "RetroArch - Chrono Trigger"
                st3 = asyncio.run(tr.step(running_procs={"retroarch.exe"}))
                self.assertEqual(st3, GameState.GAMEPLAY)

                # Теперь свернули эмулятор -> честный UNFOCUSED
                probe.fg_proc = "chrome.exe"
                st4 = asyncio.run(tr.step(running_procs={"retroarch.exe"}))
                self.assertEqual(st4, GameState.UNFOCUSED)
            finally:
                tr.finalize()

    def test_launched_time_only_colors_heatmap_without_real_play(self):
        """Интервал UNFOCUSED красит календарь только в режиме launched. Режим real_play его не красит."""
        import asyncio
        import time
        from tracker.analytics import load_jsonl_analytics
        from tracker.engine import GameTimeTracker
        from tracker.models import GameProfile
        from tracker.state import GameState
        from tracker.system_probe import PosixProcessProbe

        probe = PosixProcessProbe()
        self.assertEqual(probe.get_foreground_info(), (None, None))
        self.assertIsInstance(probe.get_running_process_names(), set)

        with tempfile.TemporaryDirectory() as tmp:
            jl = Path(tmp) / "timeline.jsonl"
            prof = GameProfile(
                process_name="horizon-launcher",
                ocr_enabled=False,
                jsonl_log_file=str(jl),
            )
            tr = GameTimeTracker(prof, probe=object(), screen=object())
            try:
                st = asyncio.run(tr.step(fg_proc="Finder", running_procs={"horizon-launcher"}))
                self.assertEqual(st, GameState.UNFOCUSED)
                time.sleep(0.3)
            finally:
                tr.finalize()

            launched = load_jsonl_analytics([jl], heatmap_color="launched")
            self.assertEqual(launched["habits"]["heatmap_color"], "launched")
            self.assertGreater(launched["totals"]["launched_sec"], 0.2)
            self.assertEqual(launched["totals"]["real_play_sec"], 0.0)
            lit = [c for c in launched["habits"]["heatmap"] if c.get("level", 0) > 0]
            self.assertTrue(lit)
            self.assertGreater(lit[0]["launched_sec"], 0.0)
            self.assertEqual(lit[0]["real_play_sec"], 0.0)
            best = launched["habits"]["best_day"]
            self.assertEqual(best["day"], lit[0]["day"])
            self.assertGreater(best["launched_sec"], 0.0)
            self.assertEqual(best["real_play_sec"], 0.0)

            real = load_jsonl_analytics([jl], heatmap_color="real_play")
            self.assertEqual(real["habits"]["heatmap_color"], "real_play")
            self.assertGreater(real["totals"]["launched_sec"], 0.2)
            self.assertTrue(all(c.get("level", 0) == 0 for c in real["habits"]["heatmap"]))
            self.assertTrue(all("launched_sec" not in c for c in real["habits"]["heatmap"]))


    def test_time_accumulator_snapshot_thread_safety_and_consistency(self):
        """TimeAccumulator.snapshot() потокобезопасен при параллельной записи кастомных состояний."""
        import threading
        from tracker.models import GameProfile
        from tracker.state import GameState
        from tracker.storage import TimeAccumulator

        acc = TimeAccumulator(GameProfile(process_name="game.exe"))
        errors = []

        def writer():
            try:
                for i in range(120):
                    acc.add(GameState.GAMEPLAY, 1.0)
                    acc.add(f"CUSTOM_{i % 20}", 0.5)
                    acc.record_interval({"state": GameState.GAMEPLAY, "start": f"2026-12-11T10:00:{i:02d}", "end": f"2026-12-11T10:00:{i:02d}", "duration_sec": 1.0})
            except Exception as exc:
                errors.append(exc)

        def reader():
            try:
                for _ in range(120):
                    snap = acc.snapshot()
                    self.assertGreaterEqual(snap["launched_time"], snap["real_play_time"])
                    snap["seconds"]["MUTATED_COPY"] = 999.0
                    snap["timeline"].append({"state": "FAKE"})
            except Exception as exc:
                errors.append(exc)

        t1 = threading.Thread(target=writer)
        t2 = threading.Thread(target=reader)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
        self.assertEqual(errors, [])

        final = acc.snapshot()
        self.assertNotIn("MUTATED_COPY", final["seconds"])
        self.assertAlmostEqual(final["real_play_time"], 120.0, places=3)
        self.assertAlmostEqual(final["launched_time"], 180.0, places=3)
        self.assertEqual(len(final["timeline"]), 120)

    def test_time_accumulator_death_crud_thread_safety_and_snapshot_isolation(self):
        """TimeAccumulator.update_death/delete_death потокобезопасны, а snapshot() изолирует словари событий."""
        import threading
        from tracker.models import GameProfile
        from tracker.storage import TimeAccumulator

        acc = TimeAccumulator(GameProfile(process_name="Game.exe"))
        ev1 = acc.record_death(at="2026-12-10T10:00:00", matched="YOU DIED", event_id="d1")
        ev2 = acc.record_death(at="2026-12-10T10:05:00", matched="YOU DIED", event_id="d2")
        self.assertEqual(ev1["event_id"], "d1")
        self.assertEqual(ev2["event_id"], "d2")

        snap_before = acc.snapshot()
        snap_before["death_events"][0]["matched"] = "EXTERNAL_MUTATION"
        self.assertEqual(acc.snapshot()["death_events"][0]["matched"], "YOU DIED")

        self.assertTrue(acc.update_death("d1", at="2026-12-10T10:01:00", matched="Boss", note="phase 2"))
        self.assertFalse(acc.update_death("missing", at="2026-12-10T10:01:00", matched="X"))
        s1 = acc.snapshot()
        self.assertEqual(s1["death_events"][0]["at"], "2026-12-10T10:01:00")
        self.assertEqual(s1["death_events"][0]["note"], "phase 2")

        self.assertTrue(acc.update_death("d1", at="2026-12-10T10:01:00", matched="Boss", note=""))
        self.assertNotIn("note", acc.snapshot()["death_events"][0])

        self.assertTrue(acc.delete_death("d1"))
        self.assertEqual(acc.snapshot()["deaths"], 1)
        self.assertEqual([e["event_id"] for e in acc.snapshot()["death_events"]], ["d2"])

        errors = []
        def writer():
            try:
                for i in range(60):
                    eid = f"cw_{i}"
                    acc.record_death(at="2026-12-10T10:10:00", matched="M", event_id=eid)
                    acc.update_death(eid, at="2026-12-10T10:11:00", matched="M2", note="n")
                    if i % 2 == 0:
                        acc.delete_death(eid)
            except Exception as exc:
                errors.append(exc)

        def reader():
            try:
                for _ in range(120):
                    s = acc.snapshot()
                    self.assertIsInstance(s["death_events"], list)
            except Exception as exc:
                errors.append(exc)

        t1 = threading.Thread(target=writer)
        t2 = threading.Thread(target=reader)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
        self.assertEqual(errors, [])
        self.assertEqual(acc.snapshot()["deaths"], 31)

    def test_jsonl_bounded_depth_and_timeline_cache_symlink_guard(self):
        """iter_jsonl_records и timeline_crud ограничивают глубину JSON, а timeline_cache игнорирует симлинки."""
        import os
        from tracker.io_utils import iter_jsonl_records
        from tracker.timeline_cache import load_or_build_timeline_index, timeline_cache_path
        from tracker.timeline_crud import compact_timeline_jsonl, delete_death_event, update_death_event

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            jpath = root / "timeline.jsonl"
            deep_nested = ("[" * 40) + "1" + ("]" * 40)
            valid_iv1 = '{"type":"interval","session_id":"s1","process":"game.exe","state":"GAMEPLAY","start":"2026-12-10T10:00:00","end":"2026-12-10T10:01:00","duration_sec":60.0}'
            valid_iv2 = '{"type":"interval","session_id":"s1","process":"game.exe","state":"GAMEPLAY","start":"2026-12-10T10:01:00","end":"2026-12-10T10:02:00","duration_sec":60.0}'
            valid_death = '{"type":"event","event_id":"ev_ok","session_id":"s1","process":"game.exe","event":"death","at":"2026-12-10T10:01:30","matched":"YOU DIED"}'
            jpath.write_text(
                "\n".join([deep_nested, valid_iv1, valid_iv2, valid_death]) + "\n",
                encoding="utf-8",
            )

            recs = list(iter_jsonl_records(jpath))
            self.assertEqual(len(recs), 3)

            upd = update_death_event(jpath, "ev_ok", note="updated")
            self.assertIsNotNone(upd)
            self.assertEqual(upd["note"], "updated")

            comp = compact_timeline_jsonl(jpath)
            self.assertEqual(comp["merged_intervals"], 1)

            deleted = delete_death_event(jpath, "ev_ok")
            self.assertIsNotNone(deleted)

            # Симлинк timeline_cache.json не должен читаться и перезаписываться
            outside = root / "outside.json"
            outside.write_text('{"poisoned": true}', encoding="utf-8")
            cpath = timeline_cache_path(jpath)
            if cpath.exists():
                cpath.unlink()
            try:
                os.symlink(outside, cpath)
            except (OSError, NotImplementedError):
                return
            doc = load_or_build_timeline_index(jpath, persist=True)
            self.assertIn("sessions", doc)
            self.assertTrue(cpath.is_symlink())
            self.assertEqual(outside.read_text(encoding="utf-8"), '{"poisoned": true}')


    def test_bounded_stat_cache_readonly_mode_and_multiprocess_session_detail(self):
        """BoundedStatCache(copy_result=False) возвращает ссылку без deepcopy, а load_session_detail учитывает process_names."""
        import copy
        from tracker.analytics import load_session_detail
        from tracker.io_utils import BoundedStatCache

        cache = BoundedStatCache(maxsize=4, copy_fn=copy.deepcopy)
        payload = {"items": [{"id": 1}]}
        stored = cache.get_or_load("k1", (1, 1), lambda: payload, copy_result=False)
        self.assertEqual(stored, payload)

        hit_ro, val_ro = cache.get("k1", (1, 1), copy_result=False)
        self.assertTrue(hit_ro)
        self.assertIs(val_ro, stored)

        hit_cp, val_cp = cache.get("k1", (1, 1), copy_result=True)
        self.assertTrue(hit_cp)
        self.assertIsNot(val_cp, stored)
        self.assertEqual(val_cp, payload)

        with tempfile.TemporaryDirectory() as td:
            jl = Path(td) / "timeline.jsonl"
            jl.write_text(
                json.dumps({
                    "type": "interval",
                    "session_id": "s_dx12",
                    "process": "GameDX12.exe",
                    "state": "GAMEPLAY",
                    "start": "2026-12-11T12:00:00",
                    "end": "2026-12-11T12:10:00",
                    "duration_sec": 600.0,
                }) + "\n",
                encoding="utf-8",
            )
            det = load_session_detail(
                [jl],
                session_id="s_dx12",
                process_filter="Launcher.exe",
                process_names=["Launcher.exe", "GameDX12.exe"],
            )
            self.assertIsNotNone(det)
            self.assertAlmostEqual(det["real_play_sec"], 600.0, places=1)


    def test_update_profile_syncs_jsonl_logger_process_and_closes_in_place(self):
        """update_profile() закрывает открытый in-place интервал и синхронизирует process_name/path в JsonlSessionLogger."""
        from tracker.engine import GameTimeTracker
        from tracker.models import GameProfile
        from tracker.state import GameState

        with tempfile.TemporaryDirectory() as td:
            jl1 = Path(td) / "t1.jsonl"
            jl2 = Path(td) / "t2.jsonl"
            prof1 = GameProfile(process_name="OldGame.exe", jsonl_log_file=str(jl1))
            tr = GameTimeTracker(prof1, probe=unittest.mock.MagicMock(), screen=unittest.mock.MagicMock())
            tr.jsonl_logger.log_interval(
                GameState.GAMEPLAY,
                "2026-12-11T10:00:00",
                "2026-12-11T10:01:00",
                60.0,
                in_place=True,
            )
            self.assertIsNotNone(tr.jsonl_logger._open_interval_offset)

            prof2 = GameProfile(process_name="NewGame.exe", jsonl_log_file=str(jl2))
            tr.update_profile(prof2)
            self.assertIsNone(tr.jsonl_logger._open_interval_offset)
            self.assertEqual(tr.jsonl_logger.process_name, "NewGame.exe")
            self.assertEqual(tr.jsonl_logger.path, jl2)

    def test_has_symlink_in_path_rejects_absolute_path_with_stop_at(self):
        """has_symlink_in_path(path, stop_at=root) обязан отклонять абсолютные пути."""
        from pathlib import PureWindowsPath
        from tracker.io_utils import has_symlink_in_path

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sub = root / "assets" / "hero.png"
            sub.parent.mkdir(parents=True, exist_ok=True)
            sub.write_bytes(b"png")
            self.assertFalse(has_symlink_in_path(Path("assets/hero.png"), stop_at=root))
            self.assertTrue(has_symlink_in_path(sub.resolve(), stop_at=root))
            self.assertTrue(has_symlink_in_path(Path("/etc/passwd"), stop_at=root))
            self.assertTrue(has_symlink_in_path(PureWindowsPath(r"\etc\passwd"), stop_at=root))
            self.assertTrue(has_symlink_in_path(PureWindowsPath("C:assets/hero.png"), stop_at=root))

    def test_activity_heatmap_weekly_alignment_ranges_and_cap(self):
        """Календарь активности выравнивается по неделям Пн–Вс, учитывает выбранный период и лимит HEATMAP_MAX_DAYS."""
        from datetime import date, datetime
        from tracker.analytics import load_jsonl_analytics
        from tracker.analytics_segments import HEATMAP_MAX_DAYS, _build_heatmap_meta, _compute_streaks_and_heatmap

        today = date(2026, 12, 12)  # Суббота
        by_day = {
            "2026-12-06": {"real_play_sec": 600.0, "launched_sec": 700.0, "deaths": 1},
            "2026-12-10": {"real_play_sec": 3600.0, "launched_sec": 4000.0, "deaths": 3},
            "2026-12-12": {"real_play_sec": 1800.0, "launched_sec": 2000.0, "deaths": 0},
        }

        # 1. Период 7 дней (2026-12-06 .. 2026-12-12) -> выравнивание Пн..Вс (2026-11-30 .. 2026-12-13)
        _, _, _, hm7 = _compute_streaks_and_heatmap(by_day, today, date_from="2026-12-06", date_to="2026-12-12")
        self.assertEqual(len(hm7) % 7, 0)
        self.assertEqual(datetime.strptime(hm7[0]["day"], "%Y-%m-%d").weekday(), 0)
        self.assertEqual(datetime.strptime(hm7[-1]["day"], "%Y-%m-%d").weekday(), 6)
        in_range_7 = [c for c in hm7 if c["in_range"]]
        out_range_7 = [c for c in hm7 if not c["in_range"]]
        self.assertEqual(len(in_range_7), 7)
        self.assertEqual(in_range_7[0]["day"], "2026-12-06")
        self.assertEqual(in_range_7[-1]["day"], "2026-12-12")
        self.assertTrue(all(c["level"] == 0 and c["real_play_sec"] == 0.0 for c in out_range_7))
        meta7 = _build_heatmap_meta(hm7)
        self.assertEqual(meta7["days_count"], 7)
        self.assertEqual(meta7["weeks_count"], len(hm7) // 7)

        # 2. Режим «Всё время» (без date_from/date_to): от первой даты в by_day до today
        by_day_all = {
            "2026-09-15": {"real_play_sec": 1200.0, "launched_sec": 1500.0, "deaths": 0},
            "2026-12-12": {"real_play_sec": 2400.0, "launched_sec": 2500.0, "deaths": 2},
        }
        _, _, _, hm_all = _compute_streaks_and_heatmap(by_day_all, today)
        self.assertEqual(len(hm_all) % 7, 0)
        meta_all = _build_heatmap_meta(hm_all)
        self.assertEqual(meta_all["start"], "2026-09-15")
        self.assertEqual(meta_all["end"], "2026-12-12")
        self.assertEqual(meta_all["days_count"], (today - date(2026, 9, 15)).days + 1)

        # 3. Защитный лимит HEATMAP_MAX_DAYS для сверхдлинного диапазона
        _, _, _, hm_cap = _compute_streaks_and_heatmap(by_day, today, date_from="2020-01-01", date_to="2026-12-12")
        self.assertEqual(len(hm_cap) % 7, 0)
        self.assertEqual(_build_heatmap_meta(hm_cap)["days_count"], HEATMAP_MAX_DAYS)

        # 4. Интеграция через load_jsonl_analytics(..., date_from, date_to)
        with tempfile.TemporaryDirectory() as td:
            jl = Path(td) / "timeline.jsonl"
            jl.write_text(
                json.dumps({
                    "type": "interval",
                    "session_id": "s1",
                    "process": "demo.exe",
                    "state": "GAMEPLAY",
                    "start": "2026-12-10T12:00:00",
                    "end": "2026-12-10T12:30:00",
                    "duration_sec": 1800.0,
                }) + "\n",
                encoding="utf-8",
            )
            res = load_jsonl_analytics([jl], date_from="2026-12-01", date_to="2026-12-30")
            hm_meta = res["habits"]["heatmap_meta"]
            self.assertEqual(hm_meta["start"], "2026-12-01")
            self.assertEqual(hm_meta["end"], "2026-12-30")
            self.assertEqual(hm_meta["days_count"], 30)
            self.assertEqual(len(res["habits"]["heatmap"]) % 7, 0)

    def test_profile_sanitize_and_full_roundtrip_preserves_all_fields(self):
        """sanitize_profile_dict + parse_imported_profile_json сохраняют все переносимые поля GameProfile без утечки локальных путей."""
        from tracker.models import GameProfile, parse_imported_profile_json, sanitize_profile_dict

        orig = GameProfile(
            process_name="EldenRing.exe",
            process_names=["start_protected_game.exe", "elden_dx12.exe"],
            window_title_filter="ELDEN RING",
            enabled=False,
            output_file=r"C:\Users\user\out.json",
            jsonl_log_file=r"C:\Users\user\timeline.jsonl",
            idle_timeout_sec=45.0,
            poll_interval_sec=1.5,
            ocr_interval_sec=2.0,
            debounce_ticks=3,
            checkpoint_interval_sec=90.0,
            max_cutscene_sec=240.0,
            startup_grace_sec=60.0,
            count_inventory_as_play=False,
            count_cutscenes_as_play=False,
            death_tracking_enabled=False,
            death_cooldown_sec=20.0,
            death_probe_interval_sec=0.25,
            death_visual_trigger=False,
            ocr_enabled=False,
            ocr_only_when_cursor_visible=True,
            use_cursor_trigger=False,
            ocr_languages=["ru", "en"],
            motion_diff_threshold=4.5,
            motion_hold_threshold=2.2,
            black_screen_std_threshold=6.5,
            ocr_resize_width=1600,
            gamepad_stick_deadzone=9000,
            gamepad_trigger_deadzone=40,
            template_paths={
                "DEATH": "templates/skull.png",
                "PAUSE": r"C:\Users\user\abs_pause.png",
                "UNC": r"\\evil-host\share\x.png",
            },
            template_threshold=0.88,
            phash_skip_ocr_enabled=False,
            audio_signal_enabled=False,
            io_loading_signal_enabled=False,
            input_profile={
                "enabled": True,
                "source": "auto_config",
                "use_as_ocr_trigger": False,
                "use_as_state_fallback": False,
                "bindings": {
                    "move": ["W", "A", "S", "D"],
                    "action_combat": ["LMB", "RMB"],
                    "pause_toggle": ["ESC"],
                    "inventory_toggle": ["I"],
                    "map_toggle": [],
                    "interact_dialogue": ["E"],
                    "skip_cutscene": ["SPACE"],
                },
            },
            log_watch={
                "enabled": True,
                "path": r"C:\Users\user\AppData\Local\Game\game.log",
                "rules": {"LOADING": ["Loading level"]},
            },
            custom_states=[{
                "name": "DIALOGUE",
                "label": "Диалог",
                "color": "#38bdf8",
                "count_as_play": True,
                "strong": ["talk"],
                "weak": ["next"],
            }],
        )
        exported, changed = sanitize_profile_dict(
            orig.to_dict(),
            strip_log_watch_path=True,
            strip_absolute_templates=True,
        )
        self.assertTrue(changed)
        self.assertEqual(exported["jsonl_log_file"], "")
        self.assertEqual(exported["output_file"], "")
        self.assertEqual(exported["template_paths"], {"DEATH": "templates/skull.png"})
        self.assertEqual(exported["log_watch"], {"enabled": False, "path": "", "rules": {"LOADING": ["Loading level"]}})

        imported, warns = parse_imported_profile_json(json.dumps(exported, ensure_ascii=False))
        self.assertEqual(warns, [])
        self.assertEqual(imported.to_dict(), exported)

    def test_all_tier_debug_logging_and_session_debug_file_lifecycle(self):
        """Подробный лог покрывает Tier 0–3 и причину решения, а session_debug.log живёт до следующего запуска игры."""
        import asyncio
        from tracker.debug_log import SESSION_DEBUG_LOG_FILENAME, SessionDebugLogger

        with tempfile.TemporaryDirectory() as td:
            log_path = Path(td) / SESSION_DEBUG_LOG_FILENAME
            logs = []

            class _TierProbe:
                def __init__(self):
                    self.disk_bps = 40.0 * 1024 * 1024
                    self.audio_peak = 0.25

                def get_foreground_info(self):
                    return ("Hero.exe", (0, 0, 1920, 1080))

                def get_foreground_window_meta(self):
                    return {"pid": 4242, "title": "Hero", "is_hung": False, "cursor_clipped": True}

                def is_process_running(self, name):
                    return True

                def get_idle_seconds(self):
                    return 0.0

                def is_cursor_visible(self):
                    return False

                def get_monitors_with_names(self):
                    return []

                def poll_input_sample(self, watched_tokens, *, cursor_visible=False, cursor_clipped=False):
                    return gtt.InputSample(
                        ts=gtt.time.monotonic(),
                        pressed_roles=frozenset(),
                        mouse_speed_px_s=0.0,
                        cursor_visible=cursor_visible,
                        cursor_clipped=cursor_clipped,
                    )

                def get_process_disk_read_bps(self, pid):
                    return self.disk_bps

                def get_process_audio_peak(self, pid):
                    return self.audio_peak

            class _MockScreen:
                def __init__(self):
                    self.debug = True
                    self._log_cb = None
                    self._camera_error = None
                    self._ocr_error = None
                    self._last_letterbox = False
                    self._last_phash = 12345
                    self._last_phash_changed = True
                    self._last_loading_spinner = False
                    self._last_blur_drop = False
                    self.ocr_result = (None, None, "")

                def capture(self, *a, **kw):
                    return object()

                def compute_frame_metrics(self, frame):
                    return (2.5, 42.0, False)

                def match_templates(self, frame, profile):
                    return None

                async def recognize_and_classify(self, frame, profile, classifier, enhance_dark=False):
                    return self.ocr_result

            prof = gtt.GameProfile(
                process_name="Hero.exe",
                ocr_enabled=True,
                ocr_only_when_cursor_visible=False,
                io_loading_signal_enabled=True,
                audio_signal_enabled=True,
                debounce_ticks=1,
                output_file="",
                jsonl_log_file="",
            )
            probe = _TierProbe()
            screen = _MockScreen()
            tr = gtt.GameTimeTracker(
                prof,
                debug=True,
                probe=probe,
                screen=screen,
                log_callback=logs.append,
                session_log_path=log_path,
            )

            # Сессия 1: Tier 1 Disk I/O -> LOADING, пишется полный след T0/T1/T2/T3/DEC
            st1 = asyncio.run(tr.step(fg_proc="Hero.exe", bounds=(0, 0, 1920, 1080), running_procs={"hero.exe"}))
            self.assertEqual(st1, gtt.GameState.LOADING)
            self.assertEqual(tr.last_decision_reason, "tier1_disk_io")
            self.assertTrue(
                any(
                    "T0[" in ln and "T1[" in ln and "T2[" in ln and "T3[" in ln and "reason=tier1_disk_io" in ln
                    for ln in logs
                ),
                logs,
            )

            # Игра закрылась -> finalize() НЕ удаляет и НЕ обнуляет session_debug.log
            asyncio.run(tr.step(fg_proc="explorer.exe", bounds=(0, 0, 100, 100), running_procs=set()))
            tr.finalize(end_reason="game_exited")
            self.assertTrue(log_path.is_file())
            first_text = log_path.read_text(encoding="utf-8")
            self.assertIn("Сессия трекинга: Hero.exe", first_text)
            self.assertIn("reason=tier1_disk_io", first_text)
            self.assertIn("Завершение сессии: Hero.exe", first_text)

            # Сессия 2: при новом запуске игры старый лог перезаписывается с нуля
            probe.disk_bps = 0.0
            screen.ocr_result = (gtt.GameState.PAUSE, "пауза", "ПАУЗА")
            tr2 = gtt.GameTimeTracker(
                prof,
                debug=True,
                probe=probe,
                screen=screen,
                log_callback=logs.append,
                session_log_path=log_path,
            )
            # До фактического запуска игры старый файл остаётся на диске нетронутым
            self.assertEqual(log_path.read_text(encoding="utf-8"), first_text)
            st2 = asyncio.run(tr2.step(fg_proc="Hero.exe", bounds=(0, 0, 1920, 1080), running_procs={"hero.exe"}))
            self.assertEqual(st2, gtt.GameState.PAUSE)
            second_text = log_path.read_text(encoding="utf-8")
            self.assertNotIn("Завершение сессии: Hero.exe", second_text)
            self.assertNotIn("reason=tier1_disk_io", second_text)
            self.assertIn("reason=tier3_visual(PAUSE)", second_text)

            # Проверка лимита размера и защиты от UNC/симлинков в SessionDebugLogger
            capped_path = Path(td) / "capped.log"
            capped_logger = SessionDebugLogger(capped_path, max_bytes=4096)
            self.assertTrue(capped_logger.reset_for_new_session(["header"]))
            for idx in range(200):
                capped_logger.write_line(f"line-{idx}-" + ("x" * 60))
            capped_text = capped_path.read_text(encoding="utf-8")
            self.assertIn("Достигнут лимит размера лога сессии", capped_text)
            self.assertFalse(capped_logger.write_line("after-cap"))

            unc_logger = SessionDebugLogger(Path(r"\\server\share\session_debug.log"))
            self.assertFalse(unc_logger.reset_for_new_session(["blocked"]))
            self.assertFalse(unc_logger.write_line("blocked"))


if __name__ == "__main__":
    unittest.main()

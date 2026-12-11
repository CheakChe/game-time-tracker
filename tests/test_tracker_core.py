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

    def test_stage1_io_utils_and_health_reporter_and_custom_state_analytics(self):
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

    def test_stage2_facade_security_storage_and_uniformity(self):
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



if __name__ == "__main__":
    unittest.main()

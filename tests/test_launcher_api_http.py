"""Тесты слоя launcher/: локальный HTTP-сервер, CSP, app_config.json, LauncherApi и модульный UI."""

from __future__ import annotations

import json
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from tests.helpers import BASE_DIR, glib, gtt, load_launcher_module

glaunch = load_launcher_module()


class TestLauncherApiAndHttp(unittest.TestCase):
    def test_local_http_server_caching_and_allowlist(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            games_dir = base / "games"
            ach_dir = games_dir / "demo" / "assets" / "achievements"
            ach_dir.mkdir(parents=True)
            (ach_dir / "icon.png").write_bytes(b"\x89PNG\r\n\x1a\nDEMO")
            (games_dir / "demo" / "meta.json").write_text("{}", encoding="utf-8")

            srv, port = glaunch._start_local_asset_server(base, games_dir)
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get("Cache-Control"), "no-cache")

                with urllib.request.urlopen(f"http://127.0.0.1:{port}/games/demo/assets/achievements/icon.png?v=1", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn("immutable", resp.headers.get("Cache-Control") or "")

                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/games/demo/meta.json", timeout=3)
                self.assertEqual(ctx.exception.code, 403)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_active_annotation_live_play_sec_no_attribute_error(self):
        """Регрессия: _active_annotation_play_sec использует GameState.GAMEPLAY и _interval_start_mono без AttributeError."""
        import time
        from datetime import datetime
        gl_mod = load_launcher_module()
        if gl_mod is None or not hasattr(gl_mod, "LauncherApi"):
            self.skipTest("LauncherApi unavailable without webview")
        with tempfile.TemporaryDirectory() as td:
            api = gl_mod.LauncherApi(Path(td), 0)
            prof = gtt.GameProfile(process_name="DarkSoulsII.exe", output_file="", jsonl_log_file="")
            tr = gtt.GameTimeTracker(prof, debug=False, probe=object(), screen=object())
            tr.current_state = gtt.GameState.GAMEPLAY
            now_m = time.monotonic()
            tr._interval_start_mono = now_m - 12.0
            ann = {"id": "a1", "label": "CO-OP", "active": True, "start": datetime.now().isoformat()}
            sec = api._active_annotation_play_sec("ds2", prof, ann, ann["start"], tr, True, datetime.now(), now_m)
            self.assertGreaterEqual(sec, 0.0)
            tr.current_state = gtt.GameState.UNFOCUSED
            sec_paused = api._active_annotation_play_sec("ds2", prof, ann, ann["start"], tr, True, datetime.now(), now_m)
            self.assertEqual(sec_paused, 0.0)

    def test_stage6_launcher_package_http_config_api_contract_and_security(self):
        """Этап 6: пакет launcher/, HTTP allowlist ui/* с MIME/Host, атомарный app_config.json, единый контракт ok и безопасность API."""
        import launcher
        import launcher.api as l_api
        import launcher.config as l_cfg
        import launcher.http_server as l_http

        # 1. Ре-экспорты в game_launcher.pyw совпадают с пакетом launcher/
        self.assertIs(glaunch.LauncherApi, l_api.LauncherApi)
        self.assertIs(glaunch._start_local_asset_server, l_http.start_local_asset_server)
        self.assertIs(glaunch._write_config_atomic, l_cfg.write_config_atomic)
        self.assertIs(launcher.LauncherApi, l_api.LauncherApi)
        self.assertFalse(hasattr(l_api.LauncherApi, "shutdown"))
        self.assertTrue(hasattr(l_api.LauncherApi, "_shutdown"))

        # 2. HTTP-сервер: allowlist ui/*, явный Content-Type для .js/.css, блокировка Path Traversal, .json и чужого Host
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            games_dir = base / "games"
            games_dir.mkdir()
            ui_js = base / "ui" / "js"
            ui_js.mkdir(parents=True)
            (base / "ui" / "styles.css").write_text("body { color: #fff; }", encoding="utf-8")
            (ui_js / "app.js").write_text("export const x = 1;", encoding="utf-8")
            (base / "ui" / "secret.json").write_text('{"secret": 1}', encoding="utf-8")
            (base / "app_config.json").write_text('{"network": {"ra_api_key": "TOP"}}', encoding="utf-8")

            srv, port = l_http.start_local_asset_server(base, games_dir)
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/ui/js/app.js", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn("text/javascript", resp.headers.get("Content-Type") or "")
                    self.assertEqual(resp.headers.get("Cache-Control"), "no-cache")
                    self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")

                with urllib.request.urlopen(f"http://127.0.0.1:{port}/ui/styles.css", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn("text/css", resp.headers.get("Content-Type") or "")
                    self.assertEqual(resp.headers.get("Cache-Control"), "no-cache")

                with self.assertRaises(urllib.error.HTTPError) as ctx_json:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/ui/secret.json", timeout=3)
                self.assertEqual(ctx_json.exception.code, 403)

                with self.assertRaises(urllib.error.HTTPError) as ctx_trav:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/ui/..%2Fapp_config.json", timeout=3)
                self.assertEqual(ctx_trav.exception.code, 403)

                req_bad_host = urllib.request.Request(
                    f"http://127.0.0.1:{port}/ui/styles.css",
                    headers={"Host": "evil.example:80"},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_host:
                    urllib.request.urlopen(req_bad_host, timeout=3)
                self.assertEqual(ctx_host.exception.code, 403)
            finally:
                srv.shutdown()
                srv.server_close()

        # 3. Атомарная запись app_config.json: секции window/ui/network не затирают друг друга и не оставляют .tmp
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "app_config.json"
            l_cfg.save_window_state({"width": 1440, "height": 900, "x": 10, "y": 20, "maximized": True}, config_path=cfg_path)
            l_cfg.save_ui_prefs({"sidebar_width": 320, "lib_sort": "playtime"}, config_path=cfg_path)
            prev_pol = glib.get_network_policy()
            try:
                l_cfg.save_network_policy({"offline_mode": True}, config_path=cfg_path)
                raw = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertEqual(raw["window"]["width"], 1440)
                self.assertEqual(raw["ui"]["sidebar_width"], 320)
                self.assertTrue(raw["network"]["offline_mode"])
                self.assertEqual(list(Path(td).glob("*.tmp")), [])
            finally:
                glib.set_network_policy(
                    offline_mode=prev_pol["offline_mode"],
                    enabled_sources=prev_pol["enabled_sources"],
                    ra_api_key=prev_pol.get("ra_api_key", ""),
                )

        # 4. Единый контракт {"ok": bool}, валидация launch_uri, защита open_game_folder и лимит read_json_file_dialog
        with tempfile.TemporaryDirectory() as td:
            api = l_api.LauncherApi(Path(td), 0)
            boot = api.get_bootstrap()
            self.assertIs(boot.get("ok"), True)
            live = api.get_live_state()
            self.assertIs(live.get("ok"), True)
            prog = api.get_scan_progress()
            self.assertIs(prog.get("ok"), True)
            net_log = api.get_net_log()
            self.assertIs(net_log.get("ok"), True)
            pick = api.pick_exe_file()
            self.assertIs(pick.get("ok"), False)
            self.assertIs(pick.get("cancelled"), True)
            bad_an = api.get_analytics(slug="nonexistent-game")
            self.assertIs(bad_an.get("ok"), False)
            bad_dir = api.open_game_folder("../escape")
            self.assertIs(bad_dir.get("ok"), False)

            meta, _prof = api._lib.add_game("Demo Game", "demo.exe")
            res_bad_uri = api.save_game_settings({
                "slug": meta.slug,
                "meta": {"launch_uri": "file:///C:/Windows/System32/cmd.exe"},
                "profile": {"process_name": "demo.exe"},
            })
            self.assertIs(res_bad_uri.get("ok"), False)
            res_ok_uri = api.save_game_settings({
                "slug": meta.slug,
                "meta": {"launch_uri": "steam://rungameid/12345"},
                "profile": {"process_name": "demo.exe"},
            })
            self.assertIs(res_ok_uri.get("ok"), True)
            saved_pair = api._lib.get_game(meta.slug)
            self.assertIsNotNone(saved_pair)
            self.assertEqual(saved_pair[0].launch_uri, "steam://rungameid/12345")

            # Точечное обновление _reload_history_totals(slug=...) и кэш ачивок/меток
            api.add_death(meta.slug, matched="YOU DIED")
            self.assertEqual(api._combined_totals(meta.slug)["deaths"], 1)

    def test_stage7_modular_ui_http_and_csp(self):
        """Этап 7: модульный UI (ui/index.html, styles.css, js/app.js), CSP-заголовок и удаление game_launcher_ui.html."""
        import urllib.error
        import urllib.request
        from launcher import http_server as l_http
        from launcher import runtime as l_rt

        base = BASE_DIR
        self.assertEqual(l_rt.UI_HTML_PATH, base / "src" / "ui" / "index.html")
        self.assertTrue(l_rt.UI_HTML_PATH.is_file())
        self.assertFalse((base / "game_launcher_ui.html").exists())

        with tempfile.TemporaryDirectory() as td:
            games_dir = Path(td) / "games"
            games_dir.mkdir()
            srv, port = l_http.start_local_asset_server(base, games_dir)
            try:
                for path in ("/", "/index.html"):
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=3) as resp:
                        self.assertEqual(resp.status, 200)
                        self.assertIn("text/html", resp.headers.get("Content-Type") or "")
                        self.assertEqual(resp.headers.get("Cache-Control"), "no-cache")
                        self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
                        csp = resp.headers.get("Content-Security-Policy") or ""
                        self.assertIn("default-src 'self'", csp)
                        self.assertIn("script-src 'self'", csp)
                        body = resp.read().decode("utf-8")
                        self.assertIn("/ui/styles.css", body)
                        self.assertIn("/ui/js/app.js", body)

                with self.assertRaises(urllib.error.HTTPError) as ctx_legacy:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/game_launcher_ui.html", timeout=3)
                self.assertEqual(ctx_legacy.exception.code, 404)

                with urllib.request.urlopen(f"http://127.0.0.1:{port}/ui/js/app.js", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn("text/javascript", resp.headers.get("Content-Type") or "")
                    self.assertIsNone(resp.headers.get("Content-Security-Policy"))
            finally:
                srv.shutdown()
                srv.server_close()


    def test_stage8_http_security_headers_and_early_slug_validation(self):
        """Этап 8: HTTP-сервер отдаёт Referrer-Policy/X-Frame-Options, а import_achievements_file валидирует slug заранее."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            ui_dir = base / "ui"
            ui_dir.mkdir(parents=True, exist_ok=True)
            (ui_dir / "index.html").write_text("<!doctype html><title>Test</title>", encoding="utf-8")

            srv, port = glaunch._start_local_asset_server(base, base / "games")
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/index.html") as r:
                    self.assertEqual(r.status, 200)
                    self.assertEqual(r.headers.get("Referrer-Policy"), "no-referrer")
                    self.assertEqual(r.headers.get("X-Frame-Options"), "DENY")
                    self.assertEqual(r.headers.get("X-Content-Type-Options"), "nosniff")
            finally:
                srv.shutdown()
                srv.server_close()

            # import_achievements_file должен отклонять невалидный slug ДО проверки окна/открытия диалога
            api = glaunch.LauncherApi(base, 0)
            self.assertEqual(glib.INTEGRATION_HEALTH.log_path, (base / "logs" / "integration_errors.log").resolve())
            try:
                res = api.import_achievements_file("../escape")
                self.assertFalse(res["ok"])
                self.assertNotIn("Окно лаунчера недоступно", res.get("error", ""))
            finally:
                api._shutdown()

    def test_stage8_analytics_cache_hits_and_invalidates(self):
        """Этап 8: get_analytics кэширует per-game агрегаты по (size, mtime_ns) и инвалидируется при изменении."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            api = glaunch.LauncherApi(base, 0)
            try:
                meta, prof = api._lib.add_game(title="Celeste", process_name="celeste.exe")
                tpath = Path(prof.jsonl_log_file)
                rec = {
                    "type": "interval",
                    "interval_id": "iv1",
                    "session_id": "s1",
                    "process": "celeste.exe",
                    "state": "GAMEPLAY",
                    "start": "2026-12-09T10:00:00",
                    "end": "2026-12-09T10:10:00",
                    "duration_sec": 600.0,
                }
                tpath.write_text(json.dumps(rec) + "\n", encoding="utf-8")

                r1 = api.get_analytics(slug=meta.slug)
                self.assertTrue(r1["ok"])
                self.assertEqual(r1["totals"]["real_play_sec"], 600.0)

                # Повторный вызов при неизменном файле должен брать результат из кэша
                with mock.patch("launcher.api_timeline.load_jsonl_analytics", side_effect=AssertionError("Ожидался cache hit")):
                    r2 = api.get_analytics(slug=meta.slug)
                self.assertTrue(r2["ok"])
                self.assertEqual(r2["totals"]["real_play_sec"], 600.0)

                # Дозапись в timeline.jsonl меняет size/mtime_ns -> кэш автоматически промахивается
                rec2 = dict(rec, interval_id="iv2", start="2026-12-09T10:10:00", end="2026-12-09T10:15:00", duration_sec=300.0)
                tpath.write_text(json.dumps(rec) + "\n" + json.dumps(rec2) + "\n", encoding="utf-8")
                r3 = api.get_analytics(slug=meta.slug)
                self.assertTrue(r3["ok"])
                self.assertEqual(r3["totals"]["real_play_sec"], 900.0)
            finally:
                api._shutdown()


    def test_backlog_v2_mixins_analytics_and_strict_csp(self):
        """Backlog v2: LauncherApi собран из 4 доменных миксинов, load_jsonl_analytics декомпозирован, CSP без unsafe-inline."""
        from launcher.api import LauncherApi
        from launcher.api_achievements import AchievementsApiMixin
        from launcher.api_library import LibraryApiMixin
        from launcher.api_system import SystemApiMixin
        from launcher.api_timeline import TimelineApiMixin
        from launcher.http_server import UI_CONTENT_SECURITY_POLICY
        from tracker import analytics as tr_analytics

        for mixin in (LibraryApiMixin, TimelineApiMixin, AchievementsApiMixin, SystemApiMixin):
            self.assertTrue(issubclass(LauncherApi, mixin), f"LauncherApi не наследует {mixin.__name__}")

        for method_name in (
            "get_bootstrap",
            "launch_game",
            "get_analytics",
            "sync_game_achievements",
            "get_network_policy",
        ):
            self.assertTrue(callable(getattr(LauncherApi, method_name, None)), f"Отсутствует метод {method_name}")

        for helper_name in (
            "_prepare_parsed_annotations",
            "_merge_adjacent_recent_records",
            "_compute_tilt_bursts",
            "_compute_streaks_and_heatmap",
            "_build_extended_analytics",
        ):
            self.assertTrue(callable(getattr(tr_analytics, helper_name, None)), f"Отсутствует хелпер {helper_name}")

        self.assertIn("style-src 'self'", UI_CONTENT_SECURITY_POLICY)
        self.assertNotIn("unsafe-inline", UI_CONTENT_SECURITY_POLICY)


    def test_global_analytics_cache_hits_and_invalidates(self):
        """Глобальная аналитика (slug='') кэшируется по файловым сигнатурам и инвалидируется при правках."""
        with tempfile.TemporaryDirectory() as tmp:
            api = glaunch.LauncherApi(Path(tmp), 0)
            try:
                m1, p1 = api._lib.add_game(title="Game One", process_name="one.exe")
                m2, p2 = api._lib.add_game(title="Game Two", process_name="two.exe")
                t1 = Path(p1.jsonl_log_file)
                t2 = Path(p2.jsonl_log_file)
                rec1 = {
                    "type": "interval", "session_id": "s1", "interval_id": "i1",
                    "process": "one.exe", "state": "GAMEPLAY",
                    "start": "2026-12-09T10:00:00", "end": "2026-12-09T10:10:00", "duration_sec": 600.0,
                }
                rec2 = {
                    "type": "interval", "session_id": "s2", "interval_id": "i2",
                    "process": "two.exe", "state": "GAMEPLAY",
                    "start": "2026-12-09T11:00:00", "end": "2026-12-09T11:05:00", "duration_sec": 300.0,
                }
                t1.write_text(json.dumps(rec1) + "\n", encoding="utf-8")
                t2.write_text(json.dumps(rec2) + "\n", encoding="utf-8")

                r1 = api.get_analytics()
                self.assertTrue(r1["ok"])
                self.assertEqual(r1["totals"]["real_play_sec"], 900.0)

                # Повторный запрос без изменений должен попасть в бэкенд-кэш
                with mock.patch("launcher.api_timeline.load_jsonl_analytics", side_effect=AssertionError("Ожидался global cache hit")):
                    r2 = api.get_analytics()
                self.assertTrue(r2["ok"])
                self.assertEqual(r2["totals"]["real_play_sec"], 900.0)

                # Изменение одного из файлов инвалидирует глобальный кэш
                rec3 = dict(rec2, interval_id="i3", start="2026-12-09T11:05:00", end="2026-12-09T11:10:00", duration_sec=300.0)
                t2.write_text(json.dumps(rec2) + "\n" + json.dumps(rec3) + "\n", encoding="utf-8")
                r3 = api.get_analytics()
                self.assertTrue(r3["ok"])
                self.assertEqual(r3["totals"]["real_play_sec"], 1200.0)
            finally:
                api._shutdown()

    def test_concurrent_live_state_and_analytics_thread_safety(self):
        """Многопоточные вызовы get_live_state и get_analytics не вызывают гонок и исключений."""
        from concurrent.futures import ThreadPoolExecutor

        with tempfile.TemporaryDirectory() as tmp:
            api = glaunch.LauncherApi(Path(tmp), 0)
            try:
                m1, p1 = api._lib.add_game(title="Race Test", process_name="race.exe")
                Path(p1.jsonl_log_file).write_text(
                    json.dumps({
                        "type": "interval", "session_id": "s1", "interval_id": "i1",
                        "process": "race.exe", "state": "GAMEPLAY",
                        "start": "2026-12-09T10:00:00", "end": "2026-12-09T10:05:00", "duration_sec": 300.0,
                    }) + "\n",
                    encoding="utf-8",
                )

                def worker(idx: int) -> bool:
                    if idx % 3 == 0:
                        return bool(api.get_live_state().get("ok"))
                    if idx % 3 == 1:
                        return bool(api.get_analytics(slug=m1.slug).get("ok"))
                    return bool(api.get_analytics().get("ok"))

                with ThreadPoolExecutor(max_workers=4) as pool:
                    results = list(pool.map(worker, range(24)))
                self.assertTrue(all(results))
            finally:
                api._shutdown()

    def test_corrupted_disk_files_graceful_recovery(self):
        """Повреждённый JSON в meta.json/annotations.json и обрезанная строка в timeline.jsonl не роняют приложение."""
        with tempfile.TemporaryDirectory() as tmp:
            api = glaunch.LauncherApi(Path(tmp), 0)
            try:
                m_ok, p_ok = api._lib.add_game(title="Valid Game", process_name="valid.exe")

                # Повреждённая папка игры рядом с валидной
                bad_dir = api._lib.games_dir / "broken-game"
                bad_dir.mkdir(parents=True, exist_ok=True)
                (bad_dir / "meta.json").write_text("{broken json", encoding="utf-8")

                # Битый annotations.json и обрезанная последняя строка в timeline.jsonl у валидной игры
                (api._lib.game_dir(m_ok.slug) / "annotations.json").write_text("[{broken", encoding="utf-8")
                good_rec = {
                    "type": "interval", "session_id": "s1", "interval_id": "i1",
                    "process": "valid.exe", "state": "GAMEPLAY",
                    "start": "2026-12-09T10:00:00", "end": "2026-12-09T10:05:00", "duration_sec": 300.0,
                }
                Path(p_ok.jsonl_log_file).write_text(
                    json.dumps(good_rec) + '\n{"type": "interval", "truncated": ',
                    encoding="utf-8",
                )

                boot = api.get_bootstrap()
                self.assertTrue(boot["ok"])
                self.assertEqual(len(boot["games"]), 1)
                self.assertEqual(boot["games"][0]["meta"]["slug"], m_ok.slug)

                an = api.get_analytics(slug=m_ok.slug)
                self.assertTrue(an["ok"])
                self.assertEqual(an["totals"]["real_play_sec"], 300.0)
            finally:
                api._shutdown()


    def test_frozen_runtime_paths_and_http_server_separation(self):
        """Регрессия frozen-режима (PyInstaller --onedir): APP_DIR (данные) и BUNDLE_DIR (UI/иконки) строго разделены."""
        import launcher.http_server as l_http
        import launcher.runtime as l_rt

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            app_dir = root / "portable_app"
            bundle_dir = app_dir / "_internal"
            ui_js_dir = bundle_dir / "src" / "ui" / "js"
            games_dir = app_dir / "games"
            ach_dir = games_dir / "elden-ring" / "assets" / "achievements"
            ui_js_dir.mkdir(parents=True)
            ach_dir.mkdir(parents=True)

            (bundle_dir / "src" / "ui" / "index.html").write_text("<!doctype html><html></html>", encoding="utf-8")
            (ui_js_dir / "app.js").write_text("export const ok = true;", encoding="utf-8")
            (bundle_dir / "app_icon.png").write_bytes(b"\x89PNG\r\n\x1a\nBUNDLE")
            (ach_dir / "boss.png").write_bytes(b"\x89PNG\r\n\x1a\nBOSS")
            (games_dir / "elden-ring" / "meta.json").write_text('{"secret": true}', encoding="utf-8")
            (app_dir / "app_config.json").write_text('{"network": {"ra_api_key": "SECRET"}}', encoding="utf-8")

            fake_exe = app_dir / "GameTimeTracker.exe"
            paths = l_rt.resolve_runtime_paths(frozen=True, executable=fake_exe, meipass=bundle_dir)
            self.assertEqual(paths["app_dir"], app_dir.resolve())
            self.assertEqual(paths["base_dir"], app_dir.resolve())
            self.assertEqual(paths["bundle_dir"], bundle_dir.resolve())
            self.assertEqual(paths["app_config_path"], (app_dir / "app_config.json").resolve())
            self.assertEqual(paths["logs_dir"], (app_dir / "logs").resolve())
            self.assertEqual(paths["ui_html_path"], (bundle_dir / "src" / "ui" / "index.html").resolve())
            self.assertEqual(paths["app_icon_png_path"], (bundle_dir / "app_icon.png").resolve())

            # Пользовательская иконка рядом с .exe имеет приоритет над встроенной в BUNDLE_DIR
            (app_dir / "app_icon.png").write_bytes(b"\x89PNG\r\n\x1a\nUSER")
            paths_override = l_rt.resolve_runtime_paths(frozen=True, executable=fake_exe, meipass=bundle_dir)
            self.assertEqual(paths_override["app_icon_png_path"], (app_dir / "app_icon.png").resolve())

            srv, port = l_http.start_local_asset_server(
                app_dir,
                games_dir,
                ui_dir=paths["ui_dir"],
                bundle_dir=paths["bundle_dir"],
            )
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/index.html", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn("style-src 'self'", resp.headers.get("Content-Security-Policy") or "")

                with urllib.request.urlopen(f"http://127.0.0.1:{port}/ui/js/app.js", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn("text/javascript", resp.headers.get("Content-Type") or "")

                with urllib.request.urlopen(f"http://127.0.0.1:{port}/app_icon.png", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.read(), b"\x89PNG\r\n\x1a\nUSER")

                with urllib.request.urlopen(f"http://127.0.0.1:{port}/games/elden-ring/assets/achievements/boss.png", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.read(), b"\x89PNG\r\n\x1a\nBOSS")

                with self.assertRaises(urllib.error.HTTPError) as ctx_meta:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/games/elden-ring/meta.json", timeout=3)
                self.assertEqual(ctx_meta.exception.code, 403)

                with self.assertRaises(urllib.error.HTTPError) as ctx_trav:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/games/..%2Fapp_config.json", timeout=3)
                self.assertEqual(ctx_trav.exception.code, 403)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_release_self_check_and_packaging_version_consistency(self):
        """Проверка согласованности версий pyproject.toml <-> APP_VERSION, packaging/build_release.py и --self-check."""
        import importlib.util
        import zipfile

        spec = importlib.util.spec_from_file_location(
            "gtt_build_release",
            str(BASE_DIR / "packaging" / "build_release.py"),
        )
        self.assertIsNotNone(spec)
        build_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(build_mod)

        ver, ver_tuple = build_mod.verify_versions()
        self.assertEqual(ver, glaunch.APP_VERSION)
        self.assertEqual(len(ver_tuple), 4)
        self.assertEqual(build_mod.verify_versions(f"v{ver}")[0], ver)
        with self.assertRaises(ValueError):
            build_mod.verify_versions("v999.0.0")

        vinfo = build_mod.render_version_info(ver, ver_tuple)
        self.assertIn(f"StringStruct('FileVersion', '{ver}')", vinfo)
        self.assertIn("OriginalFilename', 'GameTimeTracker.exe'", vinfo)

        with tempfile.TemporaryDirectory() as td:
            app_dir = Path(td) / "GameTimeTracker"
            (app_dir / "_internal").mkdir(parents=True)
            (app_dir / "GameTimeTracker.exe").write_bytes(b"MZ-DEMO")
            (app_dir / "_internal" / "data.txt").write_text("ok", encoding="utf-8")
            zip_path = Path(td) / "out.zip"
            build_mod.build_portable_zip(app_dir, zip_path)
            self.assertTrue(zip_path.is_file())
            self.assertEqual(len(build_mod.compute_sha256(zip_path)), 64)
            with zipfile.ZipFile(zip_path, "r") as zf:
                names = set(zf.namelist())
                self.assertIn("GameTimeTracker/GameTimeTracker.exe", names)
                self.assertIn("GameTimeTracker/_internal/data.txt", names)

        # Защита от регрессии коллизии launcher.pyw <-> src/launcher в PyInstaller
        spec_txt = (BASE_DIR / 'packaging' / 'game_time_tracker.spec').read_text(encoding='utf-8')
        self.assertIn('pyinstaller_entry.py', spec_txt)
        self.assertIn('comtypes.test', spec_txt)
        self.assertTrue((BASE_DIR / 'packaging' / 'pyinstaller_entry.py').is_file())
        # Headless --self-check в source-режиме
        self.assertEqual(glaunch.run_self_check(), 0)

if __name__ == "__main__":
    unittest.main()

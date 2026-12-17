"""Тесты слоя launcher/: локальный HTTP-сервер, CSP, app_config.json, LauncherApi и модульный UI."""

from __future__ import annotations

import json
import os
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

    def test_launcher_package_http_config_api_contract_and_security(self):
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
            ui_css = base / "ui" / "css"
            ui_css.mkdir(parents=True)
            (ui_css / "tokens.css").write_text(":root { --bg: #000; }", encoding="utf-8")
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

                with urllib.request.urlopen(f"http://127.0.0.1:{port}/ui/css/tokens.css", timeout=3) as resp:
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
                    f"http://127.0.0.1:{port}/ui/css/tokens.css",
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
            from launcher.status_controller import tracking_action_label

            self.assertEqual(boot.get("tracking_toggle_label"), tracking_action_label(False))
            self.assertEqual(live.get("tracking_toggle_label"), tracking_action_label(False))
            prog = api.get_scan_progress()
            self.assertIs(prog.get("ok"), True)
            net_log = api.get_net_log()
            self.assertIs(net_log.get("ok"), True)
            pick = api.pick_exe_file()
            self.assertIs(pick.get("ok"), False)
            self.assertIn("окно", str(pick.get("error") or "").lower())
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

    def test_modular_ui_http_and_csp(self):
        """Этап 7: модульный UI (ui/index.html, styles.css, js/app.js), CSP-заголовок и удаление game_launcher_ui.html."""
        import sys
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
                        if sys.platform == "darwin":
                            self.assertIn("'unsafe-eval'", csp)
                        else:
                            self.assertNotIn("unsafe-eval", csp)
                        body = resp.read().decode("utf-8")
                        self.assertIn("/ui/css/tokens.css", body)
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

    def test_csp_unsafe_eval_stays_out_of_windows_policy(self):
        """Windows-сборка не получает script-src 'unsafe-eval'. Послабление только при macos=True."""
        import ast

        from launcher.http_server import UI_CONTENT_SECURITY_POLICY, build_content_security_policy
        from tracker.platform_gate import IS_MACOS

        windows = build_content_security_policy(macos=False)
        macos = build_content_security_policy(macos=True)
        self.assertNotIn("unsafe-eval", windows)
        self.assertIn("script-src 'self'", windows)
        self.assertNotIn("unsafe-inline", windows)
        self.assertNotIn("unsafe-inline", macos)
        self.assertEqual(macos.count("unsafe-eval"), 1)
        self.assertIn("script-src 'self' 'unsafe-eval'", macos)
        for directive in (
            "default-src 'self'",
            "img-src 'self' data:",
            "style-src 'self'",
            "object-src 'none'",
            "base-uri 'none'",
            "frame-ancestors 'none'",
            "form-action 'none'",
        ):
            self.assertIn(directive, windows)
            self.assertIn(directive, macos)
        for part in macos.split(";"):
            if "unsafe-eval" in part:
                self.assertTrue(part.strip().startswith("script-src"))

        self.assertEqual(UI_CONTENT_SECURITY_POLICY, build_content_security_policy(macos=IS_MACOS))
        src = (BASE_DIR / "src" / "launcher" / "http_server.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        wired = False
        for node in tree.body:
            target = node.target if isinstance(node, ast.AnnAssign) else None
            if not isinstance(target, ast.Name) or target.id != "UI_CONTENT_SECURITY_POLICY":
                continue
            call = node.value
            self.assertIsInstance(call, ast.Call)
            self.assertIsInstance(call.func, ast.Name)
            self.assertEqual(call.func.id, "build_content_security_policy")
            self.assertEqual(len(call.keywords), 1)
            keyword = call.keywords[0]
            self.assertEqual(keyword.arg, "macos")
            self.assertIsInstance(keyword.value, ast.Name)
            self.assertEqual(keyword.value.id, "IS_MACOS")
            wired = True
        self.assertTrue(wired)

    def test_http_security_headers_and_early_slug_validation(self):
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

    def test_analytics_cache_hits_and_invalidates(self):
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


    def test_activity_calendar_uses_real_play_when_focus_is_polled(self):
        """Календарь и рекорд дня следуют опросу фокуса, а не захвату экрана.

        UNFOCUSED и AFK входят в launched_sec и не красят клетку, пока ОС
        отличает чистую игру. Без опроса фокуса та же хронология красится по запуску.
        """
        from tracker.platform_gate import SUPPORTS_FOCUS_POLLING, activity_heatmap_color

        self.assertEqual(activity_heatmap_color(), "real_play" if SUPPORTS_FOCUS_POLLING else "launched")

        def _cell(habits: dict, day: str) -> dict:
            return next(cell for cell in habits["heatmap"] if cell["day"] == day)

        def _read(base: Path, slug: str, focus: bool) -> tuple[dict, dict]:
            with mock.patch("tracker.platform_gate.SUPPORTS_FOCUS_POLLING", focus):
                api = glaunch.LauncherApi(base, 0)
                try:
                    per_game = api.get_analytics(slug=slug)
                    overall = api.get_analytics()
                finally:
                    api._shutdown()
            return per_game, overall

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            api = glaunch.LauncherApi(base, 0)
            try:
                meta, prof = api._lib.add_game(title="Hades", process_name="hades")
                rows = (
                    {
                        "type": "interval",
                        "interval_id": "away",
                        "session_id": "s-away",
                        "process": "hades",
                        "state": "UNFOCUSED",
                        "start": "2026-12-01T10:00:00",
                        "end": "2026-12-01T12:00:00",
                        "duration_sec": 7200.0,
                    },
                    {
                        "type": "interval",
                        "interval_id": "afk",
                        "session_id": "s-away",
                        "process": "hades",
                        "state": "AFK",
                        "start": "2026-12-01T12:00:00",
                        "end": "2026-12-01T12:30:00",
                        "duration_sec": 1800.0,
                    },
                    {
                        "type": "interval",
                        "interval_id": "play",
                        "session_id": "s-play",
                        "process": "hades",
                        "state": "GAMEPLAY",
                        "start": "2026-12-02T20:00:00",
                        "end": "2026-12-02T20:10:00",
                        "duration_sec": 600.0,
                    },
                )
                Path(prof.jsonl_log_file).write_text(
                    "".join(json.dumps(row) + "\n" for row in rows),
                    encoding="utf-8",
                )
                slug = meta.slug
            finally:
                api._shutdown()

            focused, focused_all = _read(base, slug, True)
            launched, launched_all = _read(base, slug, False)

        for payload in (focused, focused_all):
            self.assertTrue(payload["ok"], payload)
            habits = payload["habits"]
            self.assertEqual(habits["heatmap_color"], "real_play")
            self.assertEqual(habits["best_day"]["day"], "2026-12-02")
            self.assertEqual(habits["best_day"]["real_play_sec"], 600.0)
            away = _cell(habits, "2026-12-01")
            play = _cell(habits, "2026-12-02")
            self.assertEqual(away["level"], 0)
            self.assertEqual(away["real_play_sec"], 0.0)
            self.assertNotIn("launched_sec", away)
            self.assertGreater(play["level"], 0)
            self.assertEqual(play["real_play_sec"], 600.0)
            self.assertEqual(payload["totals"]["real_play_sec"], 600.0)
            self.assertEqual(payload["by_game"][0]["real_play_sec"], 600.0)

        for payload in (launched, launched_all):
            self.assertTrue(payload["ok"], payload)
            habits = payload["habits"]
            self.assertEqual(habits["heatmap_color"], "launched")
            self.assertEqual(habits["best_day"]["day"], "2026-12-01")
            self.assertEqual(habits["best_day"]["launched_sec"], 9000.0)
            self.assertEqual(habits["best_day"]["real_play_sec"], 0.0)
            away = _cell(habits, "2026-12-01")
            self.assertGreater(away["level"], 0)
            self.assertEqual(away["launched_sec"], 9000.0)
            self.assertEqual(away["real_play_sec"], 0.0)
            self.assertEqual(payload["by_game"][0]["real_play_sec"], 600.0)

    def test_mixins_analytics_and_strict_csp(self):
        """Backlog v2: LauncherApi собран из 4 доменных миксинов, load_jsonl_analytics декомпозирован, CSP без unsafe-inline."""
        from launcher.api import LauncherApi
        from launcher.api_achievements import AchievementsApiMixin
        from launcher.api_library import LibraryApiMixin
        from launcher.api_library_scan import LibraryScanApiMixin
        from launcher.api_system import SystemApiMixin
        from launcher.api_timeline import TimelineApiMixin
        from launcher.http_server import UI_CONTENT_SECURITY_POLICY
        from tracker import analytics as tr_analytics

        for mixin in (LibraryApiMixin, LibraryScanApiMixin, TimelineApiMixin, AchievementsApiMixin, SystemApiMixin):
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

    def test_macos_app_bundle_stores_user_data_outside_bundle(self):
        """macOS .app не пишет games/ и логи в Contents/MacOS. Портативный .exe по-прежнему рядом с бинарником."""
        import sys

        import launcher.runtime as l_rt

        win_exe = Path("/tmp/GameTimeTracker/GameTimeTracker.exe")
        win_paths = l_rt.resolve_runtime_paths(frozen=True, executable=win_exe, meipass=win_exe.parent / "_internal")
        self.assertEqual(win_paths["app_dir"], win_exe.resolve().parent)

        mac_exe = Path("/Applications/GameTimeTracker.app/Contents/MacOS/GameTimeTracker")
        mac_bundle = Path("/Applications/GameTimeTracker.app/Contents/Frameworks")
        mac_paths = l_rt.resolve_runtime_paths(frozen=True, executable=mac_exe, meipass=mac_bundle)
        self.assertEqual(mac_paths["bundle_dir"], mac_bundle.resolve())
        if sys.platform == "darwin":
            expected = Path.home() / "Library" / "Application Support" / "GameTimeTracker"
            self.assertEqual(mac_paths["app_dir"], expected)
            self.assertNotIn(".app", str(mac_paths["app_dir"]))
        else:
            # На Windows Path('/Applications/...').resolve() получает букву текущего диска.
            self.assertEqual(mac_paths["app_dir"], mac_exe.resolve().parent)

    def test_gtt_app_dir_rejects_unc(self):
        """GTT_APP_DIR с UNC не становится папкой данных .app. Обычный путь остаётся."""
        import launcher.runtime as l_rt

        mac_exe = Path("/Applications/GameTimeTracker.app/Contents/MacOS/GameTimeTracker")
        fallback = Path.home() / "Library" / "Application Support" / "GameTimeTracker"
        with mock.patch.object(l_rt, "IS_MACOS", True), mock.patch.dict(
            os.environ, {"GTT_APP_DIR": r"\\evil\share"}, clear=False
        ):
            self.assertEqual(l_rt._frozen_user_data_dir(mac_exe), fallback)
        with mock.patch.object(l_rt, "IS_MACOS", True), mock.patch.dict(
            os.environ, {"GTT_APP_DIR": "/tmp/gtt-data"}, clear=False
        ):
            self.assertEqual(l_rt._frozen_user_data_dir(mac_exe), Path("/tmp/gtt-data"))

    def test_bundle_icon_symlink_inside_app_is_served(self):
        """PyInstaller: симлинк Frameworks/app_icon.png → Resources отдаётся, ссылка наружу — нет."""
        import urllib.error
        import urllib.request

        import launcher.http_server as icon_http
        from launcher.http_server import start_local_asset_server

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            app = root / "GameTimeTracker.app"
            frameworks = app / "Contents" / "Frameworks"
            resources = app / "Contents" / "Resources"
            data_dir = root / "data"
            games = root / "games"
            frameworks.mkdir(parents=True)
            resources.mkdir()
            data_dir.mkdir()
            games.mkdir()
            payload = b"\x89PNG\r\n\x1a\nBUNDLEICON"
            (resources / "app_icon.png").write_bytes(payload)
            outside = root / "secret.png"
            outside.write_bytes(b"\x89PNG\r\n\x1a\nSECRET")
            try:
                (frameworks / "app_icon.png").symlink_to("../Resources/app_icon.png")
                (data_dir / "app_icon.png").symlink_to(outside)
            except (OSError, NotImplementedError):
                self.skipTest("Симлинки недоступны в текущем окружении")

            srv, port = start_local_asset_server(data_dir, games, bundle_dir=frameworks)
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/app_icon.png", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.read(), payload)
            finally:
                srv.shutdown()
                srv.server_close()

            (frameworks / "app_icon.png").unlink()
            (frameworks / "app_icon.png").symlink_to(outside)
            (data_dir / "app_icon.png").unlink()
            with mock.patch.object(icon_http, "APP_ICON_PNG_PATH", data_dir / "missing.png"):
                srv, port = start_local_asset_server(data_dir, games, bundle_dir=frameworks)
                try:
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(f"http://127.0.0.1:{port}/app_icon.png", timeout=3)
                    self.assertEqual(ctx.exception.code, 403)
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

    def test_error_contract_slug_validation_caches_and_boot_log_rotation(self):
        """v3.1: единый контракт api_err/normalize_api_result, валидация slug на границе LauncherApi, кэши и ротация boot-лога."""
        from unittest.mock import patch
        import launcher.api_helpers as api_h
        import launcher.runtime as l_rt
        from tracker.io_utils import atomic_write_text

        # 1. Контракт api_err / api_from_result / normalize_api_result
        e1 = api_h.api_err("Сбой операции", code="bad_state")
        self.assertEqual(e1, {"ok": False, "error": "Сбой операции", "message": "Сбой операции", "code": "bad_state"})
        e_cancel = api_h.api_err(cancelled=True)
        self.assertEqual(e_cancel, {"ok": False, "cancelled": True})
        self.assertNotIn("error", e_cancel)
        self.assertEqual(api_h.api_from_result(True, "Ок"), {"ok": True, "message": "Ок"})
        self.assertEqual(
            api_h.api_from_result(False, "Нет доступа", code="denied"),
            {"ok": False, "error": "Нет доступа", "message": "Нет доступа", "code": "denied"},
        )
        norm = api_h.normalize_api_result({"ok": False, "message": "Из library"})
        self.assertEqual(norm["error"], "Из library")
        self.assertEqual(norm["message"], "Из library")

        # 2. Единая валидация slug во всех публичных методах LauncherApi (без неперехваченных ValueError)
        with tempfile.TemporaryDirectory() as td:
            api = glaunch.LauncherApi(Path(td), asset_port=0)
            dialog_calls = {"n": 0}

            class _FakeWin:
                def create_file_dialog(self, *args, **kwargs):
                    dialog_calls["n"] += 1
                    return None

            api._window = _FakeWin()
            api._webview = object()

            bad = "../evil"
            slug_invocations = [
                lambda: api.delete_annotation(bad, "a1"),
                lambda: api.add_annotation(bad, "lbl", "2026-01-01T10:00:00", "2026-01-01T11:00:00"),
                lambda: api.start_annotation(bad, "lbl"),
                lambda: api.stop_annotation(bad, "a1"),
                lambda: api.resume_annotation(bad, "a1"),
                lambda: api.update_annotation(bad, "a1", "lbl"),
                lambda: api.add_death(bad),
                lambda: api.update_death(bad, "d1"),
                lambda: api.delete_death(bad, "d1"),
                lambda: api.toggle_live_mark(bad, "lbl", False),
                lambda: api.get_analytics(slug=bad),
                lambda: api.get_analytics(slugs=[bad]),
                lambda: api.get_session_detail("s1", slug=bad),
                lambda: api.get_annotation_detail(slug=bad, ann_id="a1"),
                lambda: api.get_game_achievements(bad),
                lambda: api.sync_game_achievements(bad),
                lambda: api.search_achievement_sources(bad),
                lambda: api.toggle_achievement(bad, "ach1"),
                lambda: api.update_achievement_meta(bad, "ach1"),
                lambda: api.add_custom_achievement(bad, "Custom"),
                lambda: api.delete_custom_achievement(bad, "ach1"),
                lambda: api.import_achievements_text(bad, "Ach1"),
                lambda: api.import_achievements_file(bad),
                lambda: api.pick_cover_image(bad),
                lambda: api.reset_custom_cover(bad),
                lambda: api.export_profile_json(bad),
                lambda: api.fetch_game_metadata(bad),
                lambda: api.open_game_folder(bad),
                lambda: api.open_install_folder(bad),
                lambda: api.toggle_favorite(bad),
                lambda: api.toggle_completed(bad),
                lambda: api.set_game_review(bad, 8.0, "ok", True),
                lambda: api.set_store_playtime(bad, 100.0),
                lambda: api.delete_game(bad),
                lambda: api.launch_game(bad),
                lambda: api.close_game(bad),
                lambda: api.save_game_settings({"slug": bad}),
                lambda: api.import_profile_json("{}", target_slug=bad),
            ]
            for fn in slug_invocations:
                res = fn()
                self.assertIsInstance(res, dict)
                self.assertFalse(res.get("ok"))
                self.assertEqual(res.get("code"), "invalid_slug")
                self.assertTrue(res.get("error"))
                self.assertEqual(res.get("error"), res.get("message"))
            # Диалог выбора файла не должен открываться при невалидном slug
            self.assertEqual(dialog_calls["n"], 0)

            # 3. Инвалидация _analytics_cache при переключении custom_states.count_as_play (фикс бага cs_play_map)
            meta, prof = api._lib.add_game(title="CacheGame", process_name="CacheGame.exe")
            prof.custom_states = [{"name": "BOSS", "count_as_play": True, "strong": ["BOSS"], "weak": []}]
            api._lib.save_game(meta, prof)
            jl = Path(prof.jsonl_log_file)
            atomic_write_text(
                jl,
                '{"type":"interval","session_id":"s1","process":"CacheGame.exe","state":"BOSS","start":"2026-01-01T10:00:00","end":"2026-01-01T10:01:00","duration_sec":60.0}\n',
            )
            a1 = api.get_analytics(slug=meta.slug)
            self.assertTrue(a1.get("ok"))
            self.assertAlmostEqual(a1["totals"]["real_play_sec"], 60.0, places=1)
            # Переключаем count_as_play -> False: кэш обязан промахнуться и пересчитать real_play_sec в 0.0
            prof.custom_states = [{"name": "BOSS", "count_as_play": False, "strong": ["BOSS"], "weak": []}]
            api._lib.save_game(meta, prof)
            a2 = api.get_analytics(slug=meta.slug)
            self.assertTrue(a2.get("ok"))
            self.assertAlmostEqual(a2["totals"]["real_play_sec"], 0.0, places=1)

            # Инвалидация кэша меток при CRUD
            r_add = api.add_annotation(meta.slug, "Run 1", "2026-01-01T10:00:00", "2026-01-01T10:05:00")
            self.assertTrue(r_add.get("ok"))
            self.assertEqual(len(api._load_annotations_cached(meta.slug)), 1)
            r_del = api.delete_annotation(meta.slug, r_add["id"])
            self.assertTrue(r_del.get("ok"))
            self.assertEqual(len(api._load_annotations_cached(meta.slug)), 0)

        # 4. Ротация launcher_boot.log
        with tempfile.TemporaryDirectory() as td:
            test_log = Path(td) / "logs" / "launcher_boot.log"
            with patch.object(l_rt, "BOOT_LOG_PATH", test_log), patch.object(l_rt, "LOG_MAX_BYTES", 100):
                l_rt.boot_log("FIRST-" + "X" * 60)
                l_rt.boot_log("SECOND-" + "Y" * 60)
                l_rt.boot_log("THIRD")
                bak = test_log.with_suffix(".log.1")
                self.assertTrue(bak.is_file(), "launcher_boot.log не ротировался в .log.1")
                self.assertIn("FIRST-", bak.read_text(encoding="utf-8"))
                self.assertIn("THIRD", test_log.read_text(encoding="utf-8"))

    def test_analytics_cache_no_deepcopy_history_custom_states_and_storage_api(self):
        """v3.2: custom_states в _history_totals, _analytics_cache без deepcopy, инвалидация update_death, API хранилища и HTTP-блок кэша."""
        import copy
        from unittest.mock import patch
        import urllib.error
        import urllib.request
        from launcher.api import LauncherApi
        from launcher.http_server import start_local_asset_server

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            api = LauncherApi(root, asset_port=0)
            meta, prof = api._lib.add_game("Boss Runner", "boss.exe")
            prof.custom_states = [{"name": "BOSS_FIGHT", "count_as_play": True, "color": "#ff00aa"}]
            api._lib.save_game(meta, prof)

            jl = Path(prof.jsonl_log_file)
            jl.write_text(
                "\n".join([
                    json.dumps({"type": "interval", "interval_id": "b1", "session_id": "s1", "process": "boss.exe", "state": "GAMEPLAY", "start": "2026-04-02T12:00:00", "end": "2026-04-02T12:00:30", "duration_sec": 30.0}),
                    json.dumps({"type": "interval", "interval_id": "b2", "session_id": "s1", "process": "boss.exe", "state": "GAMEPLAY", "start": "2026-04-02T12:00:30", "end": "2026-04-02T12:01:00", "duration_sec": 30.0}),
                    json.dumps({"type": "interval", "interval_id": "b3", "session_id": "s1", "process": "boss.exe", "state": "BOSS_FIGHT", "start": "2026-04-02T12:01:00", "end": "2026-04-02T12:02:00", "duration_sec": 60.0}),
                    json.dumps({"type": "event", "event_id": "ev1", "session_id": "s1", "process": "boss.exe", "event": "death", "at": "2026-04-02T12:01:30", "matched": "YOU DIED"}),
                ]) + "\n",
                encoding="utf-8",
            )

            # 1. _reload_history_totals учитывает custom_states и создаёт timeline_cache.json
            api._reload_history_totals(meta.slug)
            comb = api._combined_totals(meta.slug)
            self.assertEqual(comb["real_play_sec"], 120.0)
            self.assertEqual(comb["deaths"], 1)
            self.assertTrue((api._lib.game_dir(meta.slug) / "timeline_cache.json").is_file())

            # 2. _analytics_cache использует поверхностную копию dict (без copy.deepcopy на hit)
            self.assertIs(api._analytics_cache._copy_fn, dict)
            an1 = api.get_analytics(slug=meta.slug)
            self.assertTrue(an1.get("ok"))
            with patch.object(copy, "deepcopy", side_effect=AssertionError("deepcopy не должен вызываться в _analytics_cache")):
                hit_key = next(iter(api._analytics_cache._entries.keys()))
                hit_sig = api._analytics_cache._entries[hit_key][0]
                hit, an2 = api._analytics_cache.get(hit_key, hit_sig)
                self.assertTrue(hit)
                self.assertIsNotNone(an2)
                self.assertEqual(an2["totals"]["real_play_sec"], 120.0)
                an2["mutated_top_key"] = True
                _, an2_again = api._analytics_cache.get(hit_key, hit_sig)
                self.assertNotIn("mutated_top_key", an2_again)

            # 3. update_death с той же длиной строки инвалидирует _analytics_cache
            upd = api.update_death(meta.slug, "ev1", at_iso="2026-04-02T12:01:31", matched="YOU DIED", note="")
            self.assertTrue(upd.get("ok"))
            an3 = api.get_analytics(slug=meta.slug)
            death_rows = [r for r in an3.get("recent_records", []) if not r.get("is_interval")]
            self.assertEqual(death_rows[0]["sort_key"], "2026-04-02T12:01:31")

            # 4. get_storage_stats / optimize_storage + блокировка compact_timelines при активном трекинге
            st = api.get_storage_stats()
            self.assertTrue(st.get("ok"))
            self.assertEqual(st.get("compactable_intervals"), 1)

            api._tracker_ctrl.running = True
            try:
                blocked = api.optimize_storage(compact_timelines=True)
                self.assertFalse(blocked.get("ok"))
                self.assertEqual(blocked.get("code"), "tracking_active")
            finally:
                api._tracker_ctrl.running = False

            opt = api.optimize_storage(compact_timelines=True)
            self.assertTrue(opt.get("ok"))
            self.assertEqual(opt.get("merged_intervals"), 1)
            self.assertEqual(api._combined_totals(meta.slug)["real_play_sec"], 120.0)

            # 5. Локальный HTTP-сервер блокирует выдачу timeline_cache.json
            srv, port = start_local_asset_server(root, api._lib.games_dir)
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/games/{meta.slug}/timeline_cache.json",
                    headers={"Host": f"127.0.0.1:{port}"},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=2)
                self.assertIn(ctx.exception.code, (403, 404))
            finally:
                srv.shutdown()
                srv.server_close()



    def test_providers_network_helpers_and_http_server_hardening(self):
        """v3.3: единые Protocol-провайдеры, build_http_headers/_http_get_text и усиление http_server (HEAD/405/413)."""
        import http.client
        from library.scanners import STORE_SCANNERS, StoreScannerProtocol
        from library.metadata import METADATA_PROVIDERS, MetadataProviderProtocol
        from library.achievements import ACHIEVEMENT_SOURCES, AchievementSourceProtocol
        from library.network import build_http_headers
        from launcher.http_server import MAX_STATIC_FILE_BYTES, start_local_asset_server

        # 1. Все зарегистрированные провайдеры соответствуют единым Protocol-контрактам
        self.assertGreaterEqual(len(STORE_SCANNERS), 3)
        for sc in STORE_SCANNERS:
            self.assertIsInstance(sc, StoreScannerProtocol)
        self.assertGreaterEqual(len(METADATA_PROVIDERS), 6)
        for mp in METADATA_PROVIDERS:
            self.assertIsInstance(mp, MetadataProviderProtocol)
        self.assertGreaterEqual(len(ACHIEVEMENT_SOURCES), 4)
        for ac in ACHIEVEMENT_SOURCES:
            self.assertIsInstance(ac, AchievementSourceProtocol)

        # 2. Единая фабрика заголовков build_http_headers
        h_browser = build_http_headers("browser", referer="https://example.com/")
        self.assertIn("User-Agent", h_browser)
        self.assertEqual(h_browser["Referer"], "https://example.com/")
        h_json = build_http_headers("json")
        self.assertEqual(h_json["Content-Type"], "application/json")

        # 3. Усиление http_server: HEAD -> 200 без тела, POST -> 405 Allow: GET, HEAD, 413 для >MAX_STATIC_FILE_BYTES
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            games_dir = root / "games"
            (games_dir / "demo" / "assets").mkdir(parents=True, exist_ok=True)
            img_path = games_dir / "demo" / "assets" / "hero.png"
            img_path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)

            srv, port = start_local_asset_server(BASE_DIR, games_dir, ui_dir=BASE_DIR / "src" / "ui")
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request("HEAD", "/ui/css/tokens.css", headers={"Host": f"127.0.0.1:{port}"})
                r_head = conn.getresponse()
                body_head = r_head.read()
                self.assertEqual(r_head.status, 200)
                self.assertEqual(body_head, b"")
                self.assertGreater(int(r_head.getheader("Content-Length") or "0"), 0)

                conn.request("POST", "/index.html", headers={"Host": f"127.0.0.1:{port}"})
                r_post = conn.getresponse()
                r_post.read()
                self.assertEqual(r_post.status, 405)
                self.assertEqual(r_post.getheader("Allow"), "GET, HEAD")

                # Проверка лимита размера (подменяем MAX_STATIC_FILE_BYTES на 16 байт)
                import launcher.http_server as hs_mod
                with mock.patch.object(hs_mod, "MAX_STATIC_FILE_BYTES", 16):
                    conn.request("GET", "/games/demo/assets/hero.png", headers={"Host": f"127.0.0.1:{port}"})
                    r_big = conn.getresponse()
                    r_big.read()
                    self.assertEqual(r_big.status, 413)
                conn.close()
            finally:
                srv.shutdown()
                srv.server_close()
        self.assertEqual(MAX_STATIC_FILE_BYTES, 32 * 1024 * 1024)

    def test_dpapi_config_migration_write_only_policy_and_import_limits(self):
        """v3.4: прозрачная миграция app_config.json в DPAPI, write-only сетевая политика в UI и лимиты импорта."""
        import launcher.config as l_cfg
        import library.secrets as sec
        from launcher.api import LauncherApi

        def _fake_protect(raw: bytes) -> bytes:
            return b"DP:" + raw[::-1]

        def _fake_unprotect(blob: bytes) -> bytes:
            if not blob.startswith(b"DP:"):
                raise OSError("wrong user")
            return blob[3:][::-1]

        prev_pol = glib.get_network_policy()
        sec.set_secret_backend(_fake_protect, _fake_unprotect)
        try:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                cfg_path = root / "app_config.json"
                # 1. Прозрачная миграция открытого ключа -> dpapi:...
                cfg_path.write_text(
                    json.dumps({"network": {"offline_mode": False, "ra_api_key": "PLAIN_RA_KEY"}}),
                    encoding="utf-8",
                )
                loaded = l_cfg.load_network_policy(config_path=cfg_path)
                self.assertEqual(loaded["ra_api_key"], "PLAIN_RA_KEY")
                on_disk = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertTrue(str(on_disk["network"]["ra_api_key"]).startswith(sec.DPAPI_PREFIX))
                self.assertNotIn("PLAIN_RA_KEY", cfg_path.read_text(encoding="utf-8"))

                # 2. Write-only контракт в LauncherApi: сырой ключ не уходит в JS
                with mock.patch.object(l_cfg, "APP_CONFIG_PATH", cfg_path), mock.patch(
                    "launcher.api.load_network_policy", side_effect=lambda *_a, **_kw: l_cfg.load_network_policy(cfg_path)
                ), mock.patch(
                    "launcher.api_system.save_network_policy", side_effect=lambda pol, *_a, **_kw: l_cfg.save_network_policy(pol, cfg_path)
                ):
                    api = LauncherApi(root, asset_port=0)
                    try:
                        pol_res = api.get_network_policy()
                        self.assertTrue(pol_res["ok"])
                        self.assertNotIn("ra_api_key", pol_res["policy"])
                        self.assertTrue(pol_res["policy"]["has_ra_api_key"])
                        self.assertTrue(pol_res["policy"]["ra_api_key_protected"])
                        self.assertFalse(pol_res["policy"]["ra_api_key_unreadable"])

                        boot_res = api.get_bootstrap()
                        self.assertNotIn("ra_api_key", boot_res["network_policy"])
                        self.assertTrue(boot_res["network_policy"]["has_ra_api_key"])

                        # Сохранение без ra_api_key сохраняет текущий ключ
                        upd1 = api.set_network_policy({"offline_mode": True})
                        self.assertTrue(upd1["ok"])
                        self.assertNotIn("ra_api_key", upd1["policy"])
                        self.assertTrue(upd1["policy"]["has_ra_api_key"])
                        self.assertEqual(glib.get_ra_api_key(), "PLAIN_RA_KEY")

                        # Явная очистка clear_ra_api_key=True удаляет ключ
                        upd2 = api.set_network_policy({"offline_mode": False, "clear_ra_api_key": True})
                        self.assertTrue(upd2["ok"])
                        self.assertFalse(upd2["policy"]["has_ra_api_key"])
                        self.assertEqual(glib.get_ra_api_key(), "")

                        # Глубокий JSON в import_profile_json возвращает code="import_limit_exceeded"
                        bad_prof = api.import_profile_json('{"process_name":"a.exe","x":' + ("[" * 25) + "1" + ("]" * 25) + "}")
                        self.assertFalse(bad_prof["ok"])
                        self.assertEqual(bad_prof.get("code"), "import_limit_exceeded")
                    finally:
                        api._shutdown()

                # 3. Нечитаемый DPAPI-блоб (перенос на другой ПК) -> память пустая, файл не перезаписан
                foreign_blob = "dpapi:Zm9yZWlnbl9ibG9i"
                cfg_path.write_text(
                    json.dumps({"network": {"offline_mode": False, "ra_api_key": foreign_blob}}),
                    encoding="utf-8",
                )
                l_cfg.load_network_policy(config_path=cfg_path)
                self.assertEqual(glib.get_ra_api_key(), "")
                pub = l_cfg.get_public_network_policy()
                self.assertFalse(pub["has_ra_api_key"])
                self.assertTrue(pub["ra_api_key_unreadable"])
                disk_after = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertEqual(disk_after["network"]["ra_api_key"], foreign_blob)
        finally:
            sec.reset_secret_backend()
            glib.set_network_policy(
                offline_mode=prev_pol.get("offline_mode"),
                enabled_sources=prev_pol.get("enabled_sources"),
                ra_api_key=prev_pol.get("ra_api_key", ""),
            )

    def test_http_symlink_blocked_api_cache_invalidation_and_storage_extras(self):
        """v3.5: запрет симлинков в http_server, валидация executable_path и сброс кэшей в api_library, учёт backup_before_restore*.zip в storage_maintenance."""
        import os
        import time
        import urllib.error
        import urllib.request

        from launcher.http_server import start_local_asset_server
        from library.storage_maintenance import inspect_storage, optimize_storage

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            games_dir = base / "games"
            assets_dir = games_dir / "hades" / "assets"
            assets_dir.mkdir(parents=True)
            secret = base / "secret.png"
            secret.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
            link_path = assets_dir / "hero.png"
            try:
                os.symlink(secret, link_path)
                symlink_ok = True
            except OSError:
                symlink_ok = False

            if symlink_ok:
                srv, port = start_local_asset_server(base, games_dir)
                try:
                    req = urllib.request.Request(f"http://127.0.0.1:{port}/games/hades/assets/hero.png")
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(req, timeout=3)
                    self.assertEqual(ctx.exception.code, 403)
                finally:
                    srv.shutdown()
                    srv.server_close()

            # Проверка backup_before_restore*.zip + logs_bytes в storage_maintenance
            logs_dir = base / "logs"
            logs_dir.mkdir()
            (logs_dir / "launcher_boot.log").write_text("boot ok\n", encoding="utf-8")
            old_bak = base / "backup_before_restore_old.zip"
            old_bak.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
            old_ts = time.time() - 7200
            os.utime(old_bak, (old_ts, old_ts))

            st = inspect_storage(games_dir)
            self.assertGreater(st["logs_bytes"], 0)
            self.assertGreaterEqual(st["stale_temp_count"], 1)

            opt = optimize_storage(games_dir, clean_temp_files=True)
            self.assertTrue(opt["ok"])
            self.assertFalse(old_bak.exists())

    def test_detect_game_controls_api_and_live_activity(self):
        """v3.6: detect_game_controls валидирует slug, возвращает api_ok и сохраняет input_profile."""
        from launcher.api import LauncherApi

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            api = LauncherApi(base, asset_port=0)
            bad = api.detect_game_controls("../escape")
            self.assertFalse(bad["ok"])
            self.assertEqual(bad.get("code"), "invalid_slug")

            meta, _prof = api._lib.add_game(
                title="Test RPG",
                process_name="TestRPG.exe",
                store="manual",
            )
            meta.genres = ["Action RPG"]
            api._lib.save_game(meta, _prof)

            res = api.detect_game_controls(meta.slug)
            self.assertTrue(res["ok"])
            self.assertEqual(res["source"], "genre_preset")
            self.assertIn("input_profile", res)
            self.assertTrue(res["input_profile"]["enabled"])

            save_res = api.save_game_settings({
                "slug": meta.slug,
                "meta": {"title": "Test RPG"},
                "profile": {
                    "process_name": "TestRPG.exe",
                    "phash_skip_ocr_enabled": True,
                    "input_profile": res["input_profile"],
                },
            })
            self.assertTrue(save_res["ok"])
            _, saved_prof = api._lib.get_game(meta.slug)
            self.assertTrue(saved_prof.input_profile["enabled"])
            self.assertEqual(saved_prof.input_profile["source"], "genre_preset")

    def test_launcher_api_extended_endpoints(self):
        from launcher.api import LauncherApi
        from library.models import GameMeta
        from tracker.models import GameProfile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = LauncherApi(root / "games", asset_port=0)
            meta = GameMeta(slug="hades", title="Hades", process_name="Hades.exe")
            api._lib.save_game(meta, GameProfile(process_name="Hades.exe"))

            r_st = api.set_game_status("hades", "playing")
            self.assertTrue(r_st["ok"])
            self.assertEqual(r_st["play_status"], "playing")

            r_tg = api.set_game_tags("hades", ["roguelike", "indie"])
            self.assertTrue(r_tg["ok"])
            self.assertEqual(r_tg["tags"], ["roguelike", "indie"])

            r_ocr = api.test_ocr_profile("hades", mode="text", sample_text="YOU DIED")
            self.assertTrue(r_ocr["ok"])
            self.assertEqual(r_ocr["state"], "DEATH")

            r_ps = api.get_period_summary("year", 2026, 0)
            self.assertTrue(r_ps["ok"])
            self.assertEqual(r_ps["period"], "year")

            r_nc = api.get_nested_annotations_comparison("hades")
            self.assertTrue(r_nc["ok"])

            r_csv = api.export_game_report("hades", fmt="csv", save_to_disk=False)
            self.assertTrue(r_csv["ok"])
            self.assertIn("session_id,game,start", r_csv["content"])

            r_md = api.export_game_report("hades", fmt="markdown", save_to_disk=False)
            self.assertTrue(r_md["ok"])
            self.assertIn("# Hades", r_md["content"])

    def test_export_dialog_cycles_ra_policy_symlink_and_scanners(self):
        """v4.1: регрессии аудита (save_file_dialog, циклы parent_id, RA source policy, symlink HTTP, scanners orchestrator)."""
        import urllib.error
        import urllib.request
        from launcher.api import LauncherApi
        from launcher.http_server import start_local_asset_server
        from library.achievements.retroachievements import (
            fetch_retroachievements_web,
            search_retroachievements_games,
        )
        from library.network import get_network_policy, set_network_policy
        from library.scanners.orchestrator import get_store_scanner, list_store_scanners
        from tracker.analytics_reports import build_nested_annotations_comparison
        from tracker.io_utils import atomic_write_text

        # 1. Циклы parent_id не вызывают RecursionError
        cyclic = {
            "annotations": [
                {"id": "a", "parent_id": "b", "title": "A", "play_sec": 120.0, "deaths": 2},
                {"id": "b", "parent_id": "a", "title": "B", "play_sec": 60.0, "deaths": 1},
                {"id": "c", "parent_id": "c", "title": "Self", "play_sec": 30.0, "deaths": 0},
            ]
        }
        comp = build_nested_annotations_comparison(cyclic)
        self.assertEqual(comp["total_annotations"], 3)

        # 2. Реестр сканеров scanners/orchestrator.py
        self.assertIsNotNone(get_store_scanner("steam"))
        self.assertIsNotNone(get_store_scanner("xbox"))
        self.assertGreaterEqual(len(list_store_scanners()), 8)

        # 3. RetroAchievements уважает is_source_enabled("retroachievements") == False
        prev_pol = get_network_policy()
        try:
            set_network_policy(offline_mode=False, enabled_sources={"retroachievements": False})
            self.assertEqual(search_retroachievements_games("Super Mario"), [])
            items, msg = fetch_retroachievements_web("1234")
            self.assertEqual(items, [])
            self.assertIn("отключён", msg.lower())
        finally:
            set_network_policy(
                offline_mode=prev_pol.get("offline_mode"),
                enabled_sources=prev_pol.get("enabled_sources"),
            )

        # 4. export_game_report(save_to_disk=True) с реальным timeline.jsonl и верным порядком аргументов save_file_dialog
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            api = LauncherApi(root, asset_port=0)
            meta, prof = api._lib.add_game("Audit Game", "audit.exe")
            jl = Path(prof.jsonl_log_file)
            atomic_write_text(
                jl,
                '{"type":"interval","session_id":"s1","process":"audit.exe","state":"GAMEPLAY","start":"2026-12-01T10:00:00","end":"2026-12-01T10:10:00","duration_sec":600.0}\n',
            )
            captured = {}

            class _FakeWebview:
                SAVE_DIALOG = 30

            class _FakeWindow:
                def create_file_dialog(self, mode, **kwargs):
                    captured.update(kwargs)
                    return str(root / "out_card.md")

            api._window = _FakeWindow()
            api._webview = _FakeWebview()
            try:
                res = api.export_game_report(meta.slug, "markdown", save_to_disk=True)
                self.assertTrue(res["ok"], res)
                self.assertIsInstance(captured.get("save_filename"), str)
                self.assertTrue(captured["save_filename"].endswith(".md"))
                self.assertIsInstance(captured.get("file_types"), tuple)
                self.assertTrue((root / "out_card.md").is_file())

                # get_period_summary с реальным timeline.jsonl не падает с TypeError
                ps = api.get_period_summary("month", 2026, 12)
                self.assertTrue(ps["ok"], ps)
                self.assertEqual(ps["total_sessions"], 1)
            finally:
                api._shutdown()

            # 5. HTTP-сервер блокирует симлинк внутри games/<slug>/assets -> другой файл внутри games/
            assets_dir = root / "games" / meta.slug / "assets"
            assets_dir.mkdir(parents=True, exist_ok=True)
            real_img = assets_dir / "real.png"
            real_img.write_bytes(b"\x89PNG\r\n\x1a\n")
            sym_img = assets_dir / "link.png"
            try:
                sym_img.symlink_to(real_img)
            except OSError:
                sym_img = None
            if sym_img is not None:
                srv, port = start_local_asset_server(root, root / "games")
                try:
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/games/{meta.slug}/assets/link.png",
                        headers={"Host": f"127.0.0.1:{port}"},
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(req, timeout=3)
                    self.assertEqual(ctx.exception.code, 403)
                finally:
                    srv.shutdown()
                    srv.server_close()

    def test_symlink_helper_scanners_auto_backup_and_cache_invalidation(self):
        """v4.2: регрессии по результатам масштабного аудита (record_error, scan_all_stores, symlinks, auto_backup, кэш)."""
        from unittest.mock import patch
        from library.auto_backup import run_auto_backup
        from library.controls.orchestrator import detect_game_controls
        from library.manager import GameLibraryManager
        from library.models import GameMeta, ScannedGame
        from library.scanners.orchestrator import scan_all_stores
        from tracker.io_utils import has_symlink_in_path

        # 1. has_symlink_in_path немедленно отклоняет ".." при проверке под stop_at
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertTrue(has_symlink_in_path(Path("a/../b.png"), stop_at=root))
            self.assertFalse(has_symlink_in_path(Path("assets/hero.png"), stop_at=root))

            # 2. controls/orchestrator не падает с TypeError при сбое парсера
            class _BoomParser:
                parser_id = "boom"
                source_label = "Boom"

                def detect(self, meta, search_dirs=None):
                    raise OSError("disk read failed")

            meta = GameMeta(slug="demo", title="Demo Game", process_name="demo.exe")
            with patch("library.controls.orchestrator._CONFIG_PARSERS", (_BoomParser(),)):
                detected = detect_game_controls(meta, search_dirs=[root])
            self.assertEqual(detected.source, "genre_preset")
            self.assertTrue(any("boom" in w for w in detected.warnings))

            # 3. scan_all_stores не падает с AttributeError и корректно дедуплицирует по app_id
            sample = ScannedGame(
                title="Hades",
                store="steam",
                app_id="1145360",
                install_dir=str(root),
                executable_path=str(root / "Hades.exe"),
                process_name="Hades.exe",
                launch_uri="steam://rungameid/1145360",
            )

            class _FakeScanner:
                store_id = "steam"

                def scan(self):
                    return [sample, sample]

            with patch("library.scanners.orchestrator.STORE_SCANNERS", (_FakeScanner(),)):
                found = scan_all_stores()
            self.assertEqual(len(found), 1)
            self.assertEqual(found[0].app_id, "1145360")

            # 4. auto_backup запрещает target_dir внутри base_dir / games_dir
            mgr = GameLibraryManager(root)
            bad_res = run_auto_backup(mgr, {"enabled": True, "target_dir": str(mgr.games_dir / "nested")})
            self.assertFalse(bad_res["ok"])
            self.assertIn("games/", str(bad_res.get("error") or ""))

            # 5. toggle_completed и set_game_review сбрасывают кэш и синхронизируют play_status
            from launcher.api import LauncherApi
            from tracker.models import GameProfile

            mgr.save_game(meta, GameProfile(process_name="demo.exe"))
            api = LauncherApi(root, asset_port=0, webview_mod=None)
            try:
                api._analytics_cache.set(("demo",), ("sig",), {"stale": True})
                r1 = api.toggle_completed("demo")
                self.assertTrue(r1["ok"])
                self.assertEqual(r1["play_status"], "completed")
                self.assertEqual(api._analytics_cache.get(("demo",), ("sig",)), (False, None))

                api._analytics_cache.set(("demo",), ("sig",), {"stale": True})
                r2 = api.set_game_review("demo", 9.0, "Отлично", False)
                self.assertTrue(r2["ok"])
                self.assertEqual(r2["play_status"], "")
                self.assertEqual(api._analytics_cache.get(("demo",), ("sig",)), (False, None))
            finally:
                api._shutdown()


    def test_achievements_csp_local_only_and_auto_backup_maintenance_lock(self):
        """v4.4: _hydrate_achievement_urls отдаёт только локальный icon_url (CSP/offline); авто-бэкап уважает _maintenance_active."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gl_mod = load_launcher_module()
            api = gl_mod.LauncherApi(root, 0)
            try:
                api._lib.add_game("Demo", "demo.exe")
                doc = {
                    "items": [
                        {"id": "a1", "name": "A1", "icon": "https://cdn.example.com/a1.png", "icon_local": ""},
                    ]
                }
                hydrated = api._hydrate_achievement_urls("demo", doc)
                self.assertEqual(hydrated["items"][0]["icon_url"], "")

                # Блокировка run_auto_backup_now при _maintenance_active=True
                with api._lock:
                    api._maintenance_active = True
                try:
                    r_ab = api.run_auto_backup_now()
                    self.assertFalse(r_ab["ok"])
                    self.assertEqual(r_ab.get("code"), "maintenance_active")
                finally:
                    with api._lock:
                        api._maintenance_active = False
            finally:
                api._shutdown()



    def test_emulator_dedup_multiprocess_analytics_and_manual_path_validation(self):
        """v4.5: ROM-ы эмулятора не схлопываются, мультипроцессная аналитика/метки работают, add_manual_game и export_backup_zip защищены."""
        from datetime import datetime, timedelta
        from unittest.mock import patch
        from launcher.api import LauncherApi
        import launcher.api_system as api_sys_mod

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            api = LauncherApi(root, asset_port=0)
            try:
                # 1. Две ROM-игры одного эмулятора в одной папке не схлопываются в find_matching_game
                m1, _ = api._lib.add_game(
                    title="Super Metroid",
                    process_name="retroarch.exe",
                    store="emulator",
                    app_id="retroarch:1111",
                    install_dir=str(root / "roms"),
                    executable_path=str(root / "roms" / "metroid.sfc"),
                )
                matched_other = api._lib.find_matching_game(
                    "emulator",
                    "retroarch:2222",
                    "retroarch.exe",
                    "Chrono Trigger",
                    str(root / "roms"),
                )
                self.assertIsNone(matched_other)
                matched_same = api._lib.find_matching_game(
                    "emulator",
                    "retroarch:1111",
                    "retroarch.exe",
                    "Super Metroid",
                    str(root / "roms"),
                )
                self.assertIsNotNone(matched_same)
                self.assertEqual(matched_same[0].slug, m1.slug)

                # 2. Мультипроцессная игра: сессия под вторичным процессом видна в глобальной аналитике и деталях метки
                mp_meta, mp_prof = api._lib.add_game(
                    title="MultiProc RPG",
                    process_name="GameDX11.exe",
                    store="steam",
                    app_id="999001",
                )
                mp_prof.process_names = ["GameDX11.exe", "GameDX12.exe"]
                api._lib.save_game(mp_meta, mp_prof)

                t0 = datetime(2026, 6, 1, 12, 0, 0)
                t1 = t0 + timedelta(minutes=10)
                rec = {
                    "type": "interval",
                    "session_id": "s_dx12",
                    "interval_id": "iv_1",
                    "process": "GameDX12.exe",
                    "state": "GAMEPLAY",
                    "start": t0.isoformat(timespec="seconds"),
                    "end": t1.isoformat(timespec="seconds"),
                    "duration_sec": 600.0,
                }
                jl = Path(mp_prof.jsonl_log_file)
                jl.write_text(json.dumps(rec) + "\n", encoding="utf-8")

                # Глобальная аналитика сопоставляет GameDX12.exe с mp_meta
                g_an = api.get_analytics(slug="", days=0)
                self.assertTrue(g_an["ok"])
                by_game = {r["slug"]: r for r in g_an.get("by_game", []) if r.get("slug")}
                self.assertIn(mp_meta.slug, by_game)
                self.assertEqual(by_game[mp_meta.slug]["title"], "MultiProc RPG")

                # Деталь метки учитывает интервалы вторичного процесса GameDX12.exe
                ann_res = api.add_annotation(
                    mp_meta.slug,
                    "Boss Fight",
                    t0.isoformat(timespec="seconds"),
                    t1.isoformat(timespec="seconds"),
                )
                self.assertTrue(ann_res["ok"])
                ann_id = api._lib.load_annotations(mp_meta.slug)[0]["id"]
                det_res = api.get_annotation_detail(slug=mp_meta.slug, ann_id=ann_id)
                self.assertTrue(det_res["ok"])
                self.assertGreaterEqual(det_res["session"]["real_play_sec"], 599.0)

                # 3. add_manual_game блокирует небезопасные скрипты/UNC
                bad_bat = api.add_manual_game("Bad Script", r"C:\Games\run.bat", "run.bat", fetch_cover=False)
                self.assertFalse(bad_bat["ok"])
                bad_unc = api.add_manual_game("Bad UNC", r"\\server\share\game.exe", "game.exe", fetch_cover=False)
                self.assertFalse(bad_unc["ok"])

                # 4. export_backup_zip уважает _maintenance_active
                api._window = object()
                api._webview = object()
                with api._lock:
                    api._maintenance_active = True
                try:
                    with patch.object(api_sys_mod, "save_file_dialog", return_value=root / "out.zip"):
                        exp_res = api.export_backup_zip()
                    self.assertFalse(exp_res["ok"])
                    self.assertEqual(exp_res.get("code"), "maintenance_active")
                finally:
                    with api._lock:
                        api._maintenance_active = False
            finally:
                api._shutdown()

    def test_folder_dialog_emulator_analytics_and_scan_hardening(self):
        """v4.6: open_folder_dialog FOLDER mode, изоляция эмуляторов в live-статусе и глобальной аналитике, add_manual_game и TOCTOU сканера."""
        from unittest.mock import patch
        from launcher.api import LauncherApi
        from launcher.api_helpers import compute_live_game_status, open_folder_dialog
        from library.models import ScannedGame
        from tracker.io_utils import atomic_write_text

        # 1. open_folder_dialog передаёт именно режим FOLDER (20), а не OPEN (10)
        captured_modes = []

        class _FakeFileDialog:
            OPEN = 10
            FOLDER = 20
            SAVE = 30

        class _FakeWebview:
            FileDialog = _FakeFileDialog

        class _FakeWindow:
            def create_file_dialog(self, mode, **kwargs):
                captured_modes.append(mode)
                return [r"C:\Backups\GTT"]

        picked = open_folder_dialog(_FakeWindow(), _FakeWebview())
        self.assertEqual(captured_modes, [20])
        self.assertIsNotNone(picked)

        # Fallback без FileDialog (старый pywebview API)
        captured_modes.clear()

        class _LegacyWebview:
            OPEN_DIALOG = 10
            FOLDER_DIALOG = 20
            SAVE_DIALOG = 30

        open_folder_dialog(_FakeWindow(), _LegacyWebview())
        self.assertEqual(captured_modes, [20])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = LauncherApi(root, asset_port=0)
            try:
                # 2. Две ROM-игры с общим процессом retroarch.exe и разными window_title_filter
                m1, p1 = api._lib.add_game("Chrono Trigger", "retroarch.exe", store="emulator", app_id="ra_1")
                p1.window_title_filter = "Chrono Trigger"
                p1.count_inventory_as_play = False
                m1.genres = ["JRPG"]
                api._lib.save_game(m1, p1)

                m2, p2 = api._lib.add_game("Super Metroid", "retroarch.exe", store="emulator", app_id="ra_2")
                p2.window_title_filter = "Super Metroid"
                p2.count_inventory_as_play = True
                m2.genres = ["Metroidvania"]
                api._lib.save_game(m2, p2)

                # compute_live_game_status не помечает игру с window_title_filter как running только по имени процесса
                _st1, run1 = compute_live_game_status(p1, None, True, {"retroarch.exe"})
                self.assertFalse(run1)

                # Пишем timeline.jsonl в обе игры с одним и тем же process="retroarch.exe"
                atomic_write_text(
                    Path(p1.jsonl_log_file),
                    '{"type":"interval","session_id":"s1","interval_id":"i1","process":"retroarch.exe","state":"GAMEPLAY","start":"2026-12-01T10:00:00","end":"2026-12-01T10:10:00","duration_sec":600.0}\n'
                    '{"type":"interval","session_id":"s1","interval_id":"i2","process":"retroarch.exe","state":"INVENTORY","start":"2026-12-01T10:10:00","end":"2026-12-01T10:15:00","duration_sec":300.0}\n',
                )
                atomic_write_text(
                    Path(p2.jsonl_log_file),
                    '{"type":"interval","session_id":"s1","interval_id":"i1","process":"retroarch.exe","state":"GAMEPLAY","start":"2026-12-01T12:00:00","end":"2026-12-01T12:05:00","duration_sec":300.0}\n'
                    '{"type":"interval","session_id":"s1","interval_id":"i2","process":"retroarch.exe","state":"INVENTORY","start":"2026-12-01T12:05:00","end":"2026-12-01T12:10:00","duration_sec":300.0}\n',
                )

                # Глобальная аналитика разделяет две ROM-игры в by_game и применяет их индивидуальный count_inventory_as_play
                ga = api.get_analytics(slug="", days=0)
                self.assertTrue(ga["ok"], ga)
                by_slug = {row["slug"]: row for row in ga.get("by_game", [])}
                self.assertIn(m1.slug, by_slug)
                self.assertIn(m2.slug, by_slug)
                self.assertEqual(by_slug[m1.slug]["title"], "Chrono Trigger")
                self.assertEqual(by_slug[m2.slug]["title"], "Super Metroid")
                self.assertAlmostEqual(by_slug[m1.slug]["real_play_sec"], 600.0, places=1)
                self.assertAlmostEqual(by_slug[m2.slug]["real_play_sec"], 600.0, places=1)
                genres_map = {g["genre"]: g["real_play_sec"] for g in ga.get("by_genre", [])}
                self.assertIn("JRPG", genres_map)
                self.assertIn("Metroidvania", genres_map)

                # 3. add_manual_game очищает небезопасный путь, подставленный из автоподбора
                fake_sg = ScannedGame(
                    title="Auto Unsafe",
                    store="manual",
                    app_id="",
                    process_name="cmd.exe",
                    executable_path=r"C:\Windows\System32\cmd.exe",
                    install_dir=r"\\evil-host\share",
                    launch_uri="",
                )
                with patch("launcher.api_library.scan_all_stores", return_value=[fake_sg]):
                    add_res = api.add_manual_game("Auto Unsafe", "", "cmd.exe", fetch_cover=False)
                self.assertTrue(add_res["ok"], add_res)
                added_pair = api._lib.get_game(add_res["slug"])
                self.assertIsNotNone(added_pair)
                self.assertEqual(added_pair[0].executable_path, "")
                self.assertEqual(added_pair[0].install_dir, "")

                # 4. _try_acquire_scan_job атомарно блокирует повторный запуск
                self.assertTrue(api._try_acquire_scan_job(phase="scanning", total=2, percent=5, message="run"))
                self.assertFalse(api._try_acquire_scan_job(phase="scanning", total=2, percent=5, message="dup"))
                api._set_scan_progress(active=False, phase="idle")
                self.assertTrue(api._try_acquire_scan_job(phase="importing", total=1, percent=2, message="ok"))
                api._set_scan_progress(active=False, phase="idle")
            finally:
                api._shutdown()


    def test_scan_debug_log_settings_valueerror_playtime_anchor_flush_and_asset_url(self):
        """v4.7: scan_installed_games(debug_log), save_game_settings ValueError, store_playtime_anchor_sec, single flush и _asset_url."""
        from unittest.mock import patch
        from launcher.api import LauncherApi
        from launcher.api_helpers import apply_scanned_games, effective_store_playtime_sec

        with tempfile.TemporaryDirectory() as td:
            api = LauncherApi(Path(td), 8765)
            try:
                # 1. scan_installed_games работает с scan_all_stores(debug_log=...) без TypeError
                with patch("library.scanners.orchestrator.list_store_scanners", return_value=[]),                      patch("launcher.api_library_scan.scan_all_stores", wraps=__import__("library.scanners.orchestrator", fromlist=["scan_all_stores"]).scan_all_stores) as m_scan:
                    scan_res = api.scan_installed_games()
                self.assertTrue(scan_res["ok"], scan_res)
                self.assertIn("games", scan_res)
                self.assertIn("debug_log", m_scan.call_args.kwargs)
                self.assertEqual(m_scan.call_count, 1)

                # 2. apply_scanned_games и update_game_from_scan отсекают небезопасные пути/URI и корректно якорят store_playtime_sec
                added, updated, _ = apply_scanned_games(
                    api._lib,
                    [
                        {
                            "title": "Anchor Test",
                            "store": "steam",
                            "app_id": "99999",
                            "process_name": "Anchor.exe",
                            "install_dir": r"\\evil-unc\share",
                            "executable_path": r"C:\Windows\System32\cmd.exe",
                            "launch_uri": "file:///C:/Windows/System32/calc.exe",
                            "store_playtime_sec": 1000.0,
                        }
                    ],
                    fetch_covers=False,
                )
                self.assertEqual((added, updated), (1, 0))
                slug = api._lib.list_games()[0][0].slug
                m0, _ = api._lib.get_game(slug)
                self.assertEqual(m0.install_dir, "")
                self.assertEqual(m0.executable_path, "")
                self.assertEqual(m0.launch_uri, "")
                self.assertAlmostEqual(m0.store_playtime_sec, 1000.0, places=1)

                # Если с учётом дельты (launched=500 -> effective=1500) магазин отдал 2000 сек,
                # якорь должен сдвинуться в 500.0, чтобы effective_store_playtime_sec остался 2000.0 (без двойного счёта).
                upd_pair = api._lib.update_game_from_scan(
                    slug,
                    {
                        "store": "steam",
                        "app_id": "99999",
                        "install_dir": r"\\evil-unc\share2",
                        "launch_uri": "javascript:alert(1)",
                        "store_playtime_sec": 2000.0,
                    },
                    current_launched_sec=500.0,
                )
                self.assertIsNotNone(upd_pair)
                m1 = upd_pair[0]
                self.assertEqual(m1.install_dir, "")
                self.assertEqual(m1.launch_uri, "")
                self.assertAlmostEqual(m1.store_playtime_sec, 2000.0, places=1)
                self.assertAlmostEqual(m1.store_playtime_anchor_sec, 500.0, places=1)
                self.assertAlmostEqual(effective_store_playtime_sec(m1, 500.0), 2000.0, places=1)

                # 3. save_game_settings возвращает api_err(code="import_limit_exceeded") при ValueError от parse_imported_profile_json
                deep = {}
                cur = deep
                for _ in range(25):
                    nxt = {}
                    cur["x"] = nxt
                    cur = nxt
                res_err = api.save_game_settings({
                    "slug": slug,
                    "meta": {"title": "Anchor Test"},
                    "profile": {"process_name": "Anchor.exe", "extra": deep},
                })
                self.assertFalse(res_err["ok"], res_err)
                self.assertEqual(res_err.get("code"), "import_limit_exceeded")

                # 4. get_period_summary сбрасывает живые трекеры ровно 1 раз (не N+1), а глобальный get_analytics использует _load_annotations_cached
                api._lib.add_game(title="Second Game", process_name="Second.exe")
                with patch.object(api._tracker_ctrl, "flush_live_trackers_for_analytics") as m_flush:
                    ps = api.get_period_summary(period="year", year=2026)
                self.assertTrue(ps["ok"], ps)
                self.assertEqual(m_flush.call_count, 1)

                with patch.object(api, "_load_annotations_cached", wraps=api._load_annotations_cached) as m_ann_cache,                      patch.object(api._lib, "load_all_annotations", side_effect=AssertionError("should not call uncached load_all_annotations")):
                    ga = api.get_analytics(slug="", days=0)
                self.assertTrue(ga["ok"], ga)
                self.assertGreaterEqual(m_ann_cache.call_count, 2)

                # 5. _asset_url корректно URL-кодирует пробелы и '#'
                icon_file = api._lib.game_dir(slug) / "assets" / "achievements" / "icon #1.png"
                icon_file.parent.mkdir(parents=True, exist_ok=True)
                icon_file.write_bytes(b"\x89PNG\r\n\x1a\n")
                url = api._asset_url(slug, "assets/achievements/icon #1.png")
                self.assertIn("/games/", url)
                self.assertIn("icon%20%231.png", url)
            finally:
                api._shutdown()

    def test_live_games_cache_idle_custom_states_case_and_segment_tail(self):
        """v4.8: _live_games_cache в простое, регистронезависимый custom_states и расчёт pct хвоста >100 сегментов."""
        from types import SimpleNamespace
        from launcher.api import LauncherApi
        from launcher.tracking_loop import build_live_session_payload
        from library.models import GameMeta
        from tracker.models import GameProfile
        from tracker.state import GameState

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            api = LauncherApi(base, asset_port=18998)
            try:
                api._lib.add_game(title="Hollow Knight", process_name="hollow_knight.exe")
                calls = []
                orig_list = api._lib.list_games

                def _counting_list():
                    calls.append(1)
                    return orig_list()

                api._lib.list_games = _counting_list
                # Трекинг остановлен (_games_dirty == True), но кэш должен срабатывать на повторном тике
                self.assertTrue(api._games_dirty)
                _ = api._list_games_for_live_state(100.0)
                _ = api._list_games_for_live_state(101.0)
                self.assertEqual(len(calls), 1, "_live_games_cache должен переиспользоваться при остановленном трекинге")

                # Инвалидация сбрасывает кэш
                api._invalidate_game_caches()
                _ = api._list_games_for_live_state(102.0)
                self.assertEqual(len(calls), 2)

                # add_manual_game должен сбрасывать __global__ в _analytics_cache
                api._analytics_cache.set(("__global__", "all"), ("sig",), {"ok": True})
                with mock.patch("launcher.api_library.enrich_local_game_info", return_value=(False, {})):
                    r_add = api.add_manual_game("Celeste", "", "Celeste.exe", fetch_cover=False)
                self.assertTrue(r_add["ok"])
                hit, _ = api._analytics_cache.get(("__global__", "all"), ("sig",))
                self.assertFalse(hit)

                # export_backup_zip при ok=False не перезатирает сообщение текстом успеха
                api._window = object()
                api._webview = object()
                with mock.patch("launcher.api_system.save_file_dialog", return_value=base / "out.zip"),                      mock.patch.object(api._lib, "export_backup_zip", return_value={"ok": False, "message": "UNC запрещён"}):
                    r_exp = api.export_backup_zip()
                self.assertFalse(r_exp["ok"])
                self.assertIn("UNC", r_exp["message"])
            finally:
                api._shutdown()

        # Регистронезависимый custom_states и корректный расчёт pct для >100 сегментов
        meta = GameMeta(slug="elden", title="Elden Ring", process_name="eldenring.exe")
        prof = GameProfile(
            process_name="eldenring.exe",
            custom_states=[{"name": "Босс", "label": "Босс", "count_as_play": True}],
        )
        timeline = [
            {"state": "GAMEPLAY" if i % 2 == 0 else "PAUSE", "duration_sec": 10.0}
            for i in range(120)
        ]
        fake_acc = SimpleNamespace(
            seconds={"GAMEPLAY": 100.0, "босс": 50.0, "PAUSE": 20.0},
            timeline=timeline,
            started_at="2026-01-01T10:00:00",
            deaths=0,
            death_events=[],
        )
        fake_tr = SimpleNamespace(
            accumulator=fake_acc,
            _interval_state=GameState.NOT_RUNNING,
            _interval_start_mono=None,
            jsonl_logger=SimpleNamespace(session_id="s1"),
            current_activity="combat",
            current_activity_label="Бой",
            last_signal_source="ocr",
        )
        payload = build_live_session_payload(meta, prof, fake_tr, True, "GAMEPLAY", 500.0)
        self.assertAlmostEqual(payload["real_play_sec"], 150.0, places=1)
        self.assertEqual(len(payload["segments"]), 100)
        # Каждый из 100 равных сегментов по 10с должен занимать ровно ~1%, последний не должен быть раздут до >17%
        self.assertLessEqual(payload["segments"][-1]["pct"], 2.0)


    def test_annotations_launch_uri_maintenance_autobackup_and_report_guards(self):
        """Регрессии: start_annotation/toggle_live_mark, launch_uri в add_manual_game, delete_game lock, auto_backup merge, dirty flags, export_game_report."""
        from launcher.api import LauncherApi
        from library.models import ScannedGame

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = LauncherApi(root, asset_port=0)
            try:
                # 1. start_annotation / toggle_live_mark не падают с TypeError
                miss = api.start_annotation("missing_game", "Босс")
                self.assertFalse(miss["ok"])
                self.assertEqual(miss["message"], "Сначала выберите игру.")

                meta, _prof = api._lib.add_game("Hollow Knight", "hollow_knight.exe")
                res_start = api.start_annotation(meta.slug, "Босс 1")
                self.assertTrue(res_start["ok"], res_start)
                self.assertTrue(res_start.get("id"))
                res_mark = api.toggle_live_mark(meta.slug, "Этап 2", False)
                self.assertTrue(res_mark["ok"], res_mark)

                # 2. add_manual_game валидирует launch_uri от matched_store_game
                bad_store_game = ScannedGame(
                    title="Unsafe Game",
                    store="steam",
                    app_id="999",
                    install_dir=str(root),
                    executable_path="",
                    process_name="unsafe.exe",
                    launch_uri="file:///C:/Windows/System32/cmd.exe",
                )
                with mock.patch("launcher.api_library.scan_all_stores", return_value=[bad_store_game]):
                    add_res = api.add_manual_game("Unsafe Game", "", "unsafe.exe", fetch_cover=False)
                self.assertTrue(add_res["ok"], add_res)
                added_meta, _ = api._lib.get_game(add_res["slug"])
                self.assertEqual(added_meta.launch_uri, "")

                # 3. delete_game блокируется при активном _maintenance_active
                api._maintenance_active = True
                try:
                    del_blocked = api.delete_game(meta.slug)
                    self.assertFalse(del_blocked["ok"])
                    self.assertEqual(del_blocked.get("code"), "maintenance_active")
                    self.assertIsNotNone(api._lib.get_game(meta.slug))
                finally:
                    api._maintenance_active = False

                # 4. set_game_status и set_game_tags выставляют _games_dirty = True
                api._games_dirty = False
                st_res = api.set_game_status(meta.slug, "playing")
                self.assertTrue(st_res["ok"], st_res)
                self.assertTrue(api._games_dirty)

                api._games_dirty = False
                tag_res = api.set_game_tags(meta.slug, ["metroidvania"])
                self.assertTrue(tag_res["ok"], tag_res)
                self.assertTrue(api._games_dirty)

                # 5. export_game_report при отсутствии окна возвращает ошибку, а не cancelled=True
                rep_err = api.export_game_report(meta.slug, fmt="markdown", save_to_disk=True)
                self.assertFalse(rep_err["ok"])
                self.assertFalse(rep_err.get("cancelled", False))
                self.assertIn("Окно лаунчера недоступно", rep_err["message"])

                # 6. run_auto_backup_now не перезаписывает изменения конфига, сделанные во время бэкапа
                state_cfg = {
                    "enabled": True,
                    "target_dir": str(root / "backups"),
                    "interval_hours": 24,
                    "keep_count": 5,
                    "include_all_covers": False,
                    "last_run_ts": 0.0,
                    "last_run_at": "",
                    "last_archive_path": "",
                }

                def fake_load_cfg(*_a, **_kw):
                    return dict(state_cfg)

                def fake_save_cfg(new_cfg, *_a, **_kw):
                    state_cfg.clear()
                    state_cfg.update(new_cfg)
                    return dict(state_cfg)

                def fake_run_ab(_lib, _cfg):
                    # Имитируем параллельное изменение настроек пользователем во время экспорта
                    state_cfg["keep_count"] = 12
                    state_cfg["enabled"] = False
                    return {
                        "ok": True,
                        "path": str(root / "backups" / "gtt_auto_backup_20261212_010000.zip"),
                        "filename": "gtt_auto_backup_20261212_010000.zip",
                        "created_ts": 1765500000.0,
                        "created_at": "2026-12-12T01:00:00",
                        "rotated_count": 0,
                    }

                with mock.patch("launcher.api_system.load_auto_backup_config", side_effect=fake_load_cfg),                      mock.patch("launcher.api_system.save_auto_backup_config", side_effect=fake_save_cfg),                      mock.patch("launcher.api_system.run_auto_backup", side_effect=fake_run_ab):
                    ab_res = api.run_auto_backup_now()
                self.assertTrue(ab_res["ok"], ab_res)
                self.assertEqual(state_cfg["keep_count"], 12)
                self.assertFalse(state_cfg["enabled"])
                self.assertEqual(state_cfg["last_run_at"], "2026-12-12T01:00:00")
            finally:
                api.stop_tracking()


    def test_live_session_no_double_count_and_cover_dirty_and_lazy_details(self):
        """Проверка: нет двойного счёта open_dt в live-сессии, _games_dirty в reset_custom_cover и ленивые детали."""
        from datetime import datetime, timedelta
        from types import SimpleNamespace
        from launcher.tracking_loop import build_live_session_payload
        from library.models import GameMeta
        from library.network import set_network_policy
        from tracker.models import GameProfile
        from tracker.state import GameState
        from tracker.storage import TimeAccumulator

        # 1. build_live_session_payload не плюсует open_dt поверх acc.seconds и не дублирует чекпоинт в segments
        demo_meta = GameMeta(slug="demo", title="Demo", store="manual", process_name="demo.exe")
        demo_prof = GameProfile(process_name="demo.exe")
        acc = TimeAccumulator(demo_prof)
        acc.add(GameState.GAMEPLAY, 100.0)
        start_dt = datetime.now() - timedelta(seconds=100)
        start_iso = start_dt.isoformat(timespec="seconds")
        acc.record_interval({"state": GameState.GAMEPLAY.value, "start": start_iso, "end": datetime.now().isoformat(timespec="seconds"), "duration_sec": 90.0})

        fake_tr = SimpleNamespace(
            accumulator=acc,
            current_state=GameState.GAMEPLAY,
            _interval_state=GameState.GAMEPLAY,
            _interval_start_iso=start_iso,
            _interval_start_mono=100.0,
            live_activity={},
            jsonl_logger=SimpleNamespace(session_id="sess1"),
        )
        payload = build_live_session_payload(demo_meta, demo_prof, fake_tr, True, "GAMEPLAY", 200.0)
        self.assertIsNotNone(payload)
        self.assertAlmostEqual(payload["real_play_sec"], 100.0, places=1)
        self.assertAlmostEqual(payload["launched_sec"], 100.0, places=1)
        self.assertAlmostEqual(payload["breakdown_sec"]["GAMEPLAY"], 100.0, places=1)
        self.assertEqual(len(payload["segments"]), 1)
        self.assertAlmostEqual(payload["segments"][0]["duration_sec"], 100.0, places=1)

        # 2. reset_custom_cover выставляет _games_dirty даже в офлайн-режиме
        # 3. get_session_detail / get_annotation_detail с явным slug не вызывают list_games()
        from launcher.api import LauncherApi
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            api = LauncherApi(root, asset_port=0)
            try:
                add_res = api.add_manual_game("Hollow Knight", "", "hollow.exe", fetch_cover=False)
                self.assertTrue(add_res["ok"], add_res)
                meta, prof = api._lib.get_game(add_res["slug"])
                meta.custom_cover = True
                api._lib.save_game(meta, prof)

                set_network_policy(offline_mode=True)
                try:
                    api._games_dirty = False
                    res_reset = api.reset_custom_cover(meta.slug)
                    self.assertFalse(res_reset["ok"], res_reset)
                    self.assertTrue(api._games_dirty)
                    self.assertFalse(api._lib.get_game(meta.slug)[0].custom_cover)
                finally:
                    set_network_policy(offline_mode=False)

                jl = api._lib.game_dir(meta.slug) / "timeline.jsonl"
                jl.write_text(
                    json.dumps({
                        "type": "interval",
                        "session_id": "s1",
                        "process": "hollow.exe",
                        "state": "GAMEPLAY",
                        "start": "2026-12-11T10:00:00",
                        "end": "2026-12-11T10:05:00",
                        "duration_sec": 300.0,
                    }) + "\n",
                    encoding="utf-8",
                )
                api._lib.save_annotations(meta.slug, [{
                    "id": "ann1",
                    "type": "boss",
                    "title": "Hornet",
                    "start": "2026-12-11T10:00:00",
                    "end": "2026-12-11T10:05:00",
                }])

                with mock.patch.object(api._lib, "list_games", side_effect=AssertionError("list_games не должен вызываться")):
                    s_det = api.get_session_detail("s1", slug=meta.slug)
                    self.assertTrue(s_det["ok"], s_det)
                    with mock.patch.object(api, "_load_annotations_cached", wraps=api._load_annotations_cached) as spy_cache:
                        a_det = api.get_annotation_detail(meta.slug, "ann1")
                        self.assertTrue(a_det["ok"], a_det)
                        self.assertGreaterEqual(spy_cache.call_count, 1)
            finally:
                api.stop_tracking()

    def test_launcher_config_isolation_dialog_window_guard_and_async_finalize_lock(self):
        """LauncherApi изолирует app_config.json по base_dir, проверяет окно в диалогах и вызывает finalize() вне lock."""
        import asyncio
        import threading
        from launcher.api import LauncherApi
        from launcher import config as l_cfg
        from launcher.tracking_loop import TrackingController
        from tracker.platform_gate import SUPPORTS_LIVE_TRACKING

        with tempfile.TemporaryDirectory() as td1, tempfile.TemporaryDirectory() as td2:
            root = Path(td1)
            other_cfg = Path(td2) / "global_app_config.json"
            other_cfg.write_text('{"ui":{"sidebar_width":250}}', encoding="utf-8")

            with mock.patch.object(l_cfg, "APP_CONFIG_PATH", other_cfg):
                api = LauncherApi(root, asset_port=0)
                try:
                    meta, _ = api._lib.add_game("Guard Game", "guard.exe")

                    # 1. Все настройки пишутся в root/app_config.json, а не в глобальный APP_CONFIG_PATH
                    res_ui = api.set_ui_pref("sidebar_width", 360)
                    self.assertTrue(res_ui["ok"])
                    local_cfg = json.loads((root / "app_config.json").read_text(encoding="utf-8"))
                    self.assertEqual(local_cfg["ui"]["sidebar_width"], 360)
                    global_cfg = json.loads(other_cfg.read_text(encoding="utf-8"))
                    self.assertEqual(global_cfg["ui"]["sidebar_width"], 250)

                    res_ab = api.set_auto_backup_config({"enabled": False, "keep_count": 7})
                    self.assertTrue(res_ab["ok"])
                    self.assertEqual(api.get_auto_backup_config()["config"]["keep_count"], 7)

                    # 2. Единая проверка доступности окна во всех диалоговых методах api_library
                    for call in (
                        lambda: api.pick_exe_file(),
                        lambda: api.read_json_file_dialog(),
                        lambda: api.pick_cover_image(meta.slug),
                        lambda: api.pick_ocr_sample_image(),
                    ):
                        r = call()
                        self.assertIs(r.get("ok"), False)
                        self.assertIn("окно", str(r.get("error") or "").lower())
                finally:
                    api.stop_tracking()

            # 3. В TrackingController._async_loop finalize() удалённого трекера вызывается ВНЕ self._lock и в try/except.
            # На macOS этот цикл сразу выходит: учёт запуска идёт через run_launched_time_loop.
            if SUPPORTS_LIVE_TRACKING:
                lock = threading.Lock()
                ctrl = TrackingController(
                    lib=mock.MagicMock(list_games=mock.MagicMock(return_value=[])),
                    lock=lock,
                    push_log=lambda _m: None,
                    on_history_changed=lambda: None,
                )
                lock_state_in_finalize = []
                stop_evt = threading.Event()

                class _FakeTracker:
                    profile = mock.MagicMock(process_name="removed.exe")
                    is_fast_probe_active = False

                    def finalize(self):
                        lock_state_in_finalize.append(lock.locked())
                        stop_evt.set()
                        raise OSError("simulated disk error")

                ctrl.trackers["removed_slug"] = _FakeTracker()
                fake_probe = mock.MagicMock()
                fake_probe.get_foreground_info.return_value = ("", None)
                fake_probe.get_running_process_names.return_value = set()

                with mock.patch("launcher.tracking_loop.WindowsSystemProbe", return_value=fake_probe):
                    asyncio.run(ctrl._async_loop(stop_evt))

                self.assertEqual(lock_state_in_finalize, [False])
                self.assertNotIn("removed_slug", ctrl.trackers)


    def test_tracking_stop_worker_guard_death_maintenance_and_dialog_prevalidation(self):
        """stop() не сбрасывает running при живом потоке, death CRUD уважает _maintenance_active, диалоги проверяют игру до открытия."""
        import threading
        from launcher.api import LauncherApi
        from launcher.tracking_loop import TrackingController

        # 1. TrackingController.stop() отказывается сбрасывать running, если worker-поток не завершился
        ctrl = TrackingController(
            lib=mock.MagicMock(list_games=mock.MagicMock(return_value=[])),
            lock=threading.Lock(),
            push_log=lambda _m: None,
            on_history_changed=lambda: None,
        )
        fake_thread = mock.MagicMock()
        fake_thread.is_alive.return_value = True
        ctrl.running = True
        ctrl._worker_thread = fake_thread
        ok_stop, msg_stop = ctrl.stop()
        self.assertFalse(ok_stop)
        self.assertTrue(ctrl.running)
        self.assertIn("поток", msg_stop.lower())

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            api = LauncherApi(root, asset_port=0)
            try:
                meta, prof = api._lib.add_game("MultiProc", "Launcher.exe")
                prof.process_names = ["GameDX12.exe"]
                api._lib.save_game(meta, prof)

                # 2. _maintenance_guard(reject_if_tracking=True) блокирует при живом worker-потоке даже при running=False
                api._tracker_ctrl.running = False
                api._tracker_ctrl._worker_thread = fake_thread
                try:
                    with api._maintenance_guard(reject_if_tracking=True) as (acquired, guard_err, _data):
                        self.assertFalse(acquired)
                        self.assertIsNotNone(guard_err)
                        self.assertEqual(guard_err.get("code"), "tracking_active")
                finally:
                    api._tracker_ctrl._worker_thread = None

                # 3. add_death / update_death / delete_death блокируются при _maintenance_active=True
                with api._lock:
                    api._maintenance_active = True
                try:
                    for fn in (
                        lambda: api.add_death(meta.slug),
                        lambda: api.update_death(meta.slug, "ev1", at_iso="2026-12-11T10:00:00"),
                        lambda: api.delete_death(meta.slug, "ev1"),
                    ):
                        r = fn()
                        self.assertFalse(r["ok"])
                        self.assertEqual(r.get("code"), "maintenance_active")
                finally:
                    with api._lock:
                        api._maintenance_active = False

                # 4. pick_cover_image и import_achievements_file проверяют существование игры ДО открытия диалога
                dlg_calls = {"n": 0}

                class _CountingWin:
                    def create_file_dialog(self, *args, **kwargs):
                        dlg_calls["n"] += 1
                        return None

                api._window = _CountingWin()
                api._webview = mock.MagicMock(OPEN_DIALOG=10)
                r_cov = api.pick_cover_image("nonexistent_game_slug")
                r_ach = api.import_achievements_file("nonexistent_game_slug")
                self.assertFalse(r_cov["ok"])
                self.assertFalse(r_ach["ok"])
                self.assertEqual(dlg_calls["n"], 0)

                # 5. get_session_detail находит сессию мульти-процессной игры по вторичному процессу
                jl = Path(prof.jsonl_log_file)
                jl.write_text(
                    json.dumps({
                        "type": "interval",
                        "session_id": "s_sec",
                        "process": "GameDX12.exe",
                        "state": "GAMEPLAY",
                        "start": "2026-12-11T14:00:00",
                        "end": "2026-12-11T14:05:00",
                        "duration_sec": 300.0,
                    }) + "\n",
                    encoding="utf-8",
                )
                det = api.get_session_detail("s_sec", slug=meta.slug)
                self.assertTrue(det["ok"], det)
                self.assertAlmostEqual(det["session"]["real_play_sec"], 300.0, places=1)
            finally:
                api._shutdown()


    def test_delete_game_blocked_during_tracking_and_maintenance_guards_mutations_and_asset_url(self):
        """delete_game блокируется при активном трекинге, _maintenance_active защищает мутации, а _asset_url отсекает traversal/симлинки."""
        from launcher.api import LauncherApi

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            api = LauncherApi(root, asset_port=59999)
            try:
                meta, _prof = api._lib.add_game(title="Guard Game", process_name="guard.exe")
                gdir = api._lib.game_dir(meta.slug)
                assets = gdir / "assets"
                assets.mkdir(parents=True, exist_ok=True)
                hero = assets / "hero.png"
                hero.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)

                # 1. delete_game блокируется при активном трекинге и не удаляет игру
                api._tracker_ctrl.running = True
                try:
                    del_res = api.delete_game(meta.slug)
                    self.assertFalse(del_res["ok"])
                    self.assertEqual(del_res.get("code"), "tracking_active")
                    self.assertIsNotNone(api._lib.get_game(meta.slug))
                finally:
                    api._tracker_ctrl.running = False

                # 2. _maintenance_active блокирует мутации библиотеки, меток и ачивок
                with api._lock:
                    api._maintenance_active = True
                try:
                    for res in (
                        api.toggle_favorite(meta.slug),
                        api.set_game_status(meta.slug, "playing"),
                        api.save_game_settings({"slug": meta.slug, "meta": {"title": "X"}, "profile": {}}),
                        api.add_annotation(meta.slug, "M1", "2026-12-11T10:00:00", "2026-12-11T11:00:00"),
                        api.toggle_achievement(meta.slug, "a1"),
                    ):
                        self.assertFalse(res["ok"])
                        self.assertEqual(res.get("code"), "maintenance_active")
                    imp_res = api.import_achievements_text(meta.slug, "Ach 1")
                    self.assertFalse(imp_res["ok"])
                    self.assertEqual(imp_res.get("code"), "maintenance_active")
                    self.assertEqual(imp_res.get("warnings"), [])
                finally:
                    with api._lock:
                        api._maintenance_active = False

                # 3. _asset_url пропускает валидный файл и блокирует traversal / UNC / симлинки
                self.assertIn(f"/games/{meta.slug}/assets/hero.png?v=", api._asset_url(meta.slug, "assets/hero.png"))
                self.assertEqual(api._asset_url(meta.slug, "../meta.json"), "")
                self.assertEqual(api._asset_url(meta.slug, "\\\\evil\\share\\hero.png"), "")
                sym = assets / "sym_hero.png"
                try:
                    sym.symlink_to(hero)
                    self.assertEqual(api._asset_url(meta.slug, "assets/sym_hero.png"), "")
                except (OSError, NotImplementedError):
                    pass
            finally:
                api._shutdown()

    def test_maintenance_guard_scan_import_and_config_launch_cover_guards(self):
        """Активный scan-import блокирует maintenance, а pick_cover_image/launch_game/config-методы проверяют maintenance."""
        from launcher.api import LauncherApi

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            api = LauncherApi(base, asset_port=18080)
            try:
                meta, _ = api._lib.add_game(title="GuardTest", process_name="guard.exe")

                # 1. Активный импорт из сканера блокирует maintenance_guard и _reject_if_maintenance
                with api._lock:
                    api._scan_job["active"] = True
                    api._scan_job["phase"] = "importing"
                try:
                    self.assertEqual(api.optimize_storage().get("code"), "maintenance_active")
                    self.assertEqual(api.delete_game(meta.slug).get("code"), "maintenance_active")
                    self.assertEqual(api.launch_game(meta.slug).get("code"), "maintenance_active")
                    self.assertEqual(api.set_network_policy({"offline_mode": True}).get("code"), "maintenance_active")
                    self.assertEqual(api.set_auto_backup_config({"enabled": False}).get("code"), "maintenance_active")
                    self.assertEqual(api.set_ui_pref("sidebar_width", 300).get("code"), "maintenance_active")
                finally:
                    with api._lock:
                        api._scan_job["active"] = False
                        api._scan_job["phase"] = "idle"

                # 2. pick_cover_image перепроверяет _maintenance_active после возврата из open_file_dialog
                cover_file = base / "cover.png"
                cover_file.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
                api._window = object()
                api._webview = object()

                def _fake_dialog(*_args, **_kwargs):
                    with api._lock:
                        api._maintenance_active = True
                    return cover_file

                try:
                    with unittest.mock.patch("launcher.api_library.open_file_dialog", side_effect=_fake_dialog):
                        res = api.pick_cover_image(meta.slug)
                    self.assertFalse(res.get("ok"))
                    self.assertEqual(res.get("code"), "maintenance_active")
                finally:
                    with api._lock:
                        api._maintenance_active = False

                # 3. launch_game при успехе помечает _games_dirty = True
                api._games_dirty = False
                with unittest.mock.patch.object(api._lib, "launch_game", return_value=(True, "Запускаю...")),                      unittest.mock.patch.object(api, "_start_tracking_internal", return_value={"ok": False}):
                    lres = api.launch_game(meta.slug)
                self.assertTrue(lres.get("ok"))
                self.assertTrue(api._games_dirty)
            finally:
                api._shutdown()


    def test_importing_blocks_tracking_and_deaths_and_decomposed_reexports(self):
        """Фаза importing блокирует start_tracking и CRUD смертей, а вынесенные модули сохраняют ре-экспорты."""
        from launcher.api import LauncherApi
        from library import backup, backup_merge, health, network
        from tracker import capture, system_probe

        # Ре-экспорты идентичны вынесенным модулям
        self.assertIs(network.INTEGRATION_HEALTH, health.INTEGRATION_HEALTH)
        self.assertIs(network.NET_MONITOR, health.NET_MONITOR)
        self.assertIs(network.INTEGRATION_SPECS, health.INTEGRATION_SPECS)
        self.assertIs(backup.merge_achievements_bytes, backup_merge.merge_achievements_bytes)
        self.assertIs(backup.sanitize_app_config_bytes_for_backup, backup_merge.sanitize_app_config_bytes_for_backup)
        self.assertIs(capture.WindowsSystemProbe, system_probe.WindowsSystemProbe)
        self.assertIs(capture.clamp_region, system_probe.clamp_region)

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            api = LauncherApi(base, asset_port=18080)
            try:
                meta, _ = api._lib.add_game(title="ImportGuard", process_name="imp.exe")
                with api._lock:
                    api._scan_job["active"] = True
                    api._scan_job["phase"] = "importing"
                try:
                    self.assertEqual(api.start_tracking().get("code"), "maintenance_active")
                    self.assertEqual(api.add_death(meta.slug).get("code"), "maintenance_active")
                    self.assertEqual(api.update_death(meta.slug, "ev1").get("code"), "maintenance_active")
                    self.assertEqual(api.delete_death(meta.slug, "ev1").get("code"), "maintenance_active")
                finally:
                    with api._lock:
                        api._scan_job["active"] = False
                        api._scan_job["phase"] = "idle"
            finally:
                api._shutdown()

    def test_packaging_spec_and_build_release_expose_src_for_collect_submodules(self):
        """game_time_tracker.spec добавляет SRC_DIR в sys.path до collect_submodules, а build_release.py прокидывает PYTHONPATH."""
        spec_txt = (BASE_DIR / "packaging" / "game_time_tracker.spec").read_text(encoding="utf-8")
        sys_path_idx = spec_txt.find("sys.path.insert(0, str(SRC_DIR))")
        collect_idx = spec_txt.find("_safe_collect_submodules(local_pkg)")
        self.assertGreater(sys_path_idx, 0, "SRC_DIR must be added to sys.path in game_time_tracker.spec")
        self.assertGreater(collect_idx, sys_path_idx, "SRC_DIR must be added to sys.path before _safe_collect_submodules")

        br_txt = (BASE_DIR / "packaging" / "build_release.py").read_text(encoding="utf-8")
        self.assertIn('env["PYTHONPATH"]', br_txt)
        self.assertIn('ROOT_DIR / "src"', br_txt)

    def test_game_meta_hidden_and_set_game_hidden_api(self):
        """GameMeta.hidden корректно сериализуется, а LauncherApi.set_game_hidden проверяет slug, maintenance и кэш."""
        from launcher.api import LauncherApi
        from library.models import GameMeta

        # 1. Сериализация и нормализация GameMeta.hidden
        m_def = GameMeta.from_dict({"slug": "demo", "title": "Demo", "process_name": "demo.exe"})
        self.assertFalse(m_def.hidden)
        self.assertIn("hidden", m_def.to_dict())
        self.assertFalse(m_def.to_dict()["hidden"])

        m_hid = GameMeta.from_dict({"slug": "demo", "title": "Demo", "process_name": "demo.exe", "hidden": 1})
        self.assertIs(m_hid.hidden, True)
        self.assertIs(GameMeta.from_dict(m_hid.to_dict()).hidden, True)

        # 2. LauncherApi.set_game_hidden
        with tempfile.TemporaryDirectory() as td:
            api = LauncherApi(Path(td), asset_port=0)
            try:
                meta, _ = api._lib.add_game(title="Hidden Test", process_name="hidden.exe")
                # Невалидный slug
                bad = api.set_game_hidden("../evil", True)
                self.assertFalse(bad.get("ok"))
                self.assertEqual(bad.get("code"), "invalid_slug")

                # Несуществующая игра
                missing = api.set_game_hidden("no_such_game", True)
                self.assertFalse(missing.get("ok"))

                # Блокировка во время maintenance
                with api._lock:
                    api._maintenance_active = True
                try:
                    blocked = api.set_game_hidden(meta.slug, True)
                    self.assertFalse(blocked.get("ok"))
                    self.assertEqual(blocked.get("code"), "maintenance_active")
                finally:
                    with api._lock:
                        api._maintenance_active = False

                # Прогреваем кэш, затем скрываем игру и проверяем инвалидацию + bootstrap
                _ = api._lib.get_game(meta.slug)
                api._games_dirty = False
                res_hide = api.set_game_hidden(meta.slug, True)
                self.assertTrue(res_hide.get("ok"))
                self.assertIs(res_hide.get("hidden"), True)
                self.assertTrue(api._games_dirty)
                loaded_meta, _ = api._lib.get_game(meta.slug)
                self.assertTrue(loaded_meta.hidden)
                boot = api.get_bootstrap()
                self.assertTrue(boot.get("ok"))
                boot_game = next(g for g in boot["games"] if g["meta"]["slug"] == meta.slug)
                self.assertTrue(boot_game["meta"]["hidden"])

                # Возвращаем игру в основной список
                res_show = api.set_game_hidden(meta.slug, False)
                self.assertTrue(res_show.get("ok"))
                self.assertIs(res_show.get("hidden"), False)
                loaded_meta2, _ = api._lib.get_game(meta.slug)
                self.assertFalse(loaded_meta2.hidden)
            finally:
                api._shutdown()

    def test_ui_prefs_achievements_sort_and_inclusive_analytics_days(self):
        """sanitize_ui_pref/set_ui_prefs сохраняют ach_sort и ach_sort_dir, а get_analytics(days=7) даёт ровно 7 дней."""
        from launcher.api import LauncherApi
        from launcher.config import sanitize_ui_pref

        for valid_sort in ("default", "name", "rarity", "unlocked_at", "status", "progress"):
            ok, val = sanitize_ui_pref("ach_sort", valid_sort)
            self.assertTrue(ok)
            self.assertEqual(val, valid_sort)
        self.assertEqual(sanitize_ui_pref("ach_sort", "invalid_field"), (False, None))
        self.assertEqual(sanitize_ui_pref("ach_sort_dir", "DESC"), (True, "desc"))
        self.assertEqual(sanitize_ui_pref("ach_sort_dir", "up"), (False, None))

        with tempfile.TemporaryDirectory() as td:
            api = LauncherApi(Path(td), asset_port=0)
            try:
                res = api.set_ui_prefs({"ach_sort": "rarity", "ach_sort_dir": "desc", "unknown_key": 123})
                self.assertTrue(res.get("ok"))
                self.assertEqual(set(res.get("saved") or []), {"ach_sort", "ach_sort_dir"})

                boot = api.get_bootstrap()
                self.assertTrue(boot.get("ok"))
                self.assertEqual(boot["ui_prefs"].get("ach_sort"), "rarity")
                self.assertEqual(boot["ui_prefs"].get("ach_sort_dir"), "desc")

                an7 = api.get_analytics(days=7)
                self.assertTrue(an7.get("ok"))
                hm_meta = (an7.get("habits") or {}).get("heatmap_meta") or {}
                self.assertEqual(hm_meta.get("days_count"), 7)
                self.assertEqual(len((an7.get("habits") or {}).get("heatmap") or []) % 7, 0)
            finally:
                api._shutdown()

    def test_media_management_api_pick_search_apply_and_reset(self):
        """API управления обложкой и иконкой: pick_icon_image, search, apply (SSRF/offline) и раздельный reset."""
        from launcher import api_library
        from launcher.api import LauncherApi
        from library import network as lib_net

        png_bytes = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x02\x00\x00\x00\x02"
            b"\x08\x02\x00\x00\x00\xfd\xd4\x9as\x00\x00\x00\x0cIDATx\x9cc``\x00\x00"
            b"\x00\x04\x00\x01\xf6\x178U\x00\x00\x00\x00IEND\xaeB`\x82"
        )
        prev = lib_net.get_network_policy()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            icon_file = root / "picked_icon.png"
            icon_file.write_bytes(png_bytes)
            api = LauncherApi(root, asset_port=0)
            try:
                lib_net.set_network_policy(offline_mode=False)
                api._lib.add_game(title="Celeste", process_name="Celeste.exe")
                api._window = object()
                api._webview = object()

                # pick_icon_image устанавливает custom_icon=True без изменения custom_cover
                with mock.patch.object(api_library, "open_file_dialog", return_value=icon_file):
                    r_pick = api.pick_icon_image("celeste")
                self.assertTrue(r_pick.get("ok"))
                meta_after_pick, _ = api._lib.get_game("celeste")
                self.assertTrue(meta_after_pick.custom_icon)
                self.assertFalse(meta_after_pick.custom_cover)
                self.assertEqual(meta_after_pick.icon_image, "assets/icon.png")

                # Валидация slug и kind
                self.assertEqual(api.apply_game_media_candidate("../bad", "cover", "https://cdn.example.com/a.png").get("code"), "invalid_slug")
                self.assertFalse(api.apply_game_media_candidate("celeste", "banner", "https://cdn.example.com/a.png").get("ok"))

                # SSRF в apply_game_media_candidate отклоняется
                self.assertFalse(api.apply_game_media_candidate("celeste", "cover", "http://127.0.0.1/secret.png").get("ok"))

                # Успешное применение кандидата обложки по URL
                with (
                    mock.patch("library.custom_media.is_safe_remote_image_url", return_value=True),
                    mock.patch("library.custom_media._http_download_bytes", return_value=png_bytes),
                ):
                    r_apply = api.apply_game_media_candidate("celeste", "cover", "https://cdn.example.com/hero.png")
                self.assertTrue(r_apply.get("ok"))
                meta_both, _ = api._lib.get_game("celeste")
                self.assertTrue(meta_both.custom_cover)
                self.assertTrue(meta_both.custom_icon)

                # search_game_media_candidates проксирует вызов и возвращает кандидатов
                with mock.patch.object(
                    api_library,
                    "search_media_candidates",
                    return_value=[{"source": "steam", "title": "Celeste", "url": "https://cdn.example.com/h.png", "preview_data_uri": "data:image/png;base64,AA", "width": 600, "height": 300}],
                ):
                    r_srch = api.search_game_media_candidates("celeste", "Celeste", "cover")
                self.assertTrue(r_srch.get("ok"))
                self.assertEqual(len(r_srch.get("candidates") or []), 1)

                # Раздельный сброс: reset_custom_media("celeste", "icon") сбрасывает только custom_icon
                with mock.patch.object(api, "fetch_game_metadata", return_value={"ok": True, "message": "ok"}) as fm:
                    r_rst = api.reset_custom_media("celeste", "icon")
                self.assertTrue(r_rst.get("ok"))
                fm.assert_called_once_with("celeste", force_cover=False, force_icon=True)
                meta_rst, _ = api._lib.get_game("celeste")
                self.assertTrue(meta_rst.custom_cover)
                self.assertFalse(meta_rst.custom_icon)
            finally:
                api._shutdown()
                lib_net.set_network_policy(
                    offline_mode=prev["offline_mode"],
                    enabled_sources=prev["enabled_sources"],
                    ra_api_key=prev.get("ra_api_key"),
                )

    def test_portable_app_settings_export_import_roundtrip_and_profile_export_sanitization(self):
        """export/import_app_settings_json и export_profile_json переносят настройки без утечки секретов и локальных путей."""
        import launcher.api_library as api_lib_mod
        import launcher.api_system as api_sys_mod
        import library.network as lib_net
        import library.secrets as lib_sec
        from launcher.api import LauncherApi
        from launcher.config import load_auto_backup_config, load_ui_prefs

        prev = lib_net.get_network_policy()
        with tempfile.TemporaryDirectory() as src_td, tempfile.TemporaryDirectory() as dst_td:
            src_root = Path(src_td)
            dst_root = Path(dst_td)
            lib_sec.set_secret_backend(lambda b: b"ENC:" + b, lambda b: b[4:] if b.startswith(b"ENC:") else (_ for _ in ()).throw(ValueError("bad")))
            api_src_inst = LauncherApi(src_root, asset_port=0, webview_mod=object())
            api_src_inst._window = object()
            api_dst_inst = LauncherApi(dst_root, asset_port=0, webview_mod=object())
            api_dst_inst._window = object()
            try:
                # 1) Настраиваем исходный ПК (включая секрет, target_dir и autostart)
                api_src_inst.set_ui_prefs({
                    "sidebar_width": 340,
                    "lib_filters": {"stores": ["gog"], "states": ["favorite"], "genres": ["RPG"], "statuses": ["playing"], "tags": ["soulslike"]},
                    "lib_sort": "rating",
                    "lib_sort_dir": "desc",
                    "ach_sort": "rarity",
                    "ach_sort_dir": "desc",
                })
                api_src_inst.set_network_policy({
                    "offline_mode": True,
                    "enabled_sources": {"steam": True, "hltb": False},
                    "ra_api_key": "SUPER_SECRET_KEY",
                })
                api_src_inst.set_auto_backup_config({
                    "enabled": True,
                    "target_dir": str(src_root / "local_backups"),
                    "interval_hours": 12,
                    "keep_count": 9,
                    "include_all_covers": True,
                })
                raw_src_cfg = json.loads((src_root / "app_config.json").read_text(encoding="utf-8"))
                raw_src_cfg["app"] = {"close_to_tray": True, "start_minimized_to_tray": True, "autostart": True}
                (src_root / "app_config.json").write_text(json.dumps(raw_src_cfg), encoding="utf-8")

                # Экспорт настроек приложения
                settings_file = src_root / "portable_settings.json"
                with mock.patch.object(api_sys_mod, "save_file_dialog", return_value=settings_file):
                    r_exp = api_src_inst.export_app_settings_json()
                self.assertTrue(r_exp.get("ok"), r_exp)
                exported = json.loads(settings_file.read_text(encoding="utf-8"))
                self.assertEqual(exported["format"], "gtt-app-settings")
                self.assertNotIn("ra_api_key", exported["network"])
                self.assertNotIn("target_dir", exported["auto_backup"])
                self.assertNotIn("autostart", exported["app"])
                self.assertNotIn("SUPER_SECRET_KEY", settings_file.read_text(encoding="utf-8"))

                # Настраиваем ПК-получатель со своим секретом и папкой авто-бэкапа
                api_dst_inst.set_network_policy({"offline_mode": False, "ra_api_key": "RECEIVER_KEY"})
                api_dst_inst.set_auto_backup_config({"enabled": False, "target_dir": str(dst_root / "dst_backups")})

                with mock.patch.object(api_sys_mod, "open_file_dialog", return_value=settings_file):
                    r_imp = api_dst_inst.import_app_settings_json()
                self.assertTrue(r_imp.get("ok"), r_imp)

                dst_ui = load_ui_prefs(config_path=dst_root / "app_config.json")
                self.assertEqual(dst_ui["sidebar_width"], 340)
                self.assertEqual(dst_ui["lib_filters"]["statuses"], ["playing"])
                self.assertEqual(dst_ui["lib_filters"]["tags"], ["soulslike"])
                self.assertEqual(dst_ui["ach_sort"], "rarity")
                self.assertTrue(lib_net.get_network_policy()["offline_mode"])
                self.assertEqual(lib_net.get_network_policy()["ra_api_key"], "RECEIVER_KEY")
                dst_ab = load_auto_backup_config(config_path=dst_root / "app_config.json")
                self.assertEqual(dst_ab["target_dir"], str(dst_root / "dst_backups"))
                self.assertEqual(dst_ab["interval_hours"], 12)
                self.assertEqual(dst_ab["keep_count"], 9)
                dst_raw = json.loads((dst_root / "app_config.json").read_text(encoding="utf-8"))
                self.assertTrue(dst_raw["app"]["close_to_tray"])
                self.assertFalse(dst_raw["app"].get("autostart", False))

                # 2) export_profile_json очищает log_watch.path, сохраняя rules, и очищает абсолютные template_paths
                meta, prof = api_src_inst._lib.add_game(title="Hollow Knight", process_name="hollow_knight.exe")
                prof.log_watch = {"enabled": True, "path": r"C:\Users\dev\Player.log", "rules": {"LOADING": ["Loading"]}}
                prof.template_paths = {"DEATH": "templates/death.png", "ABS": r"C:\abs\p.png"}
                api_src_inst._lib.save_game(meta, prof)
                prof_file = src_root / "exported_profile.json"
                with mock.patch.object(api_lib_mod, "save_file_dialog", return_value=prof_file):
                    r_pexp = api_src_inst.export_profile_json(meta.slug)
                self.assertTrue(r_pexp.get("ok"), r_pexp)
                p_doc = json.loads(prof_file.read_text(encoding="utf-8"))
                self.assertEqual(p_doc["jsonl_log_file"], "")
                self.assertEqual(p_doc["output_file"], "")
                self.assertEqual(p_doc["log_watch"], {"enabled": False, "path": "", "rules": {"LOADING": ["Loading"]}})
                self.assertEqual(p_doc["template_paths"], {"DEATH": "templates/death.png"})
            finally:
                lib_sec.reset_secret_backend()
                api_src_inst._shutdown()
                api_dst_inst._shutdown()
                lib_net.set_network_policy(
                    offline_mode=prev["offline_mode"],
                    enabled_sources=prev["enabled_sources"],
                    ra_api_key=prev.get("ra_api_key"),
                )


    def test_app_settings_config_and_launcher_api(self):
        """load_app_settings/save_app_settings и LauncherApi.get_app_settings/set_app_settings работают атомарно и согласованно с реестром."""
        import launcher.api_system as api_sys_mod
        from launcher.api import LauncherApi
        from launcher.config import load_app_settings, normalize_app_settings, save_app_settings

        self.assertEqual(
            normalize_app_settings(None),
            {
                "close_to_tray": False,
                "start_minimized_to_tray": False,
                "autostart": False,
                "manual_tracking_enabled": False,
            },
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_path = root / "app_config.json"

            # Частичное обновление сохраняет уже записанные флаги
            saved1 = save_app_settings({"close_to_tray": True}, config_path=cfg_path)
            self.assertEqual(
                saved1,
                {
                    "close_to_tray": True,
                    "start_minimized_to_tray": False,
                    "autostart": False,
                    "manual_tracking_enabled": False,
                },
            )
            saved2 = save_app_settings({"start_minimized_to_tray": True}, config_path=cfg_path)
            self.assertEqual(
                saved2,
                {
                    "close_to_tray": True,
                    "start_minimized_to_tray": True,
                    "autostart": False,
                    "manual_tracking_enabled": False,
                },
            )
            self.assertEqual(load_app_settings(config_path=cfg_path), saved2)

            api_inst = LauncherApi(root, asset_port=0)
            try:
                fake_reg_state = {"enabled": False, "path_matches": False}

                def _fake_status():
                    return {
                        "supported": True,
                        "enabled": fake_reg_state["enabled"],
                        "command": '"C:\\app\\GameTimeTracker.exe" --autostart' if fake_reg_state["enabled"] else "",
                        "expected_command": '"C:\\app\\GameTimeTracker.exe" --autostart',
                        "path_matches": fake_reg_state["path_matches"],
                    }

                def _fake_set(en: bool):
                    fake_reg_state["enabled"] = bool(en)
                    fake_reg_state["path_matches"] = bool(en)
                    return {"ok": True, "supported": True, "enabled": bool(en), "command": ""}

                with mock.patch.object(api_sys_mod, "get_autostart_status", side_effect=_fake_status), mock.patch.object(
                    api_sys_mod, "set_autostart_enabled", side_effect=_fake_set
                ):
                    g0 = api_inst.get_app_settings()
                    self.assertTrue(g0["ok"])
                    self.assertTrue(g0["autostart_supported"])
                    self.assertFalse(g0["autostart_registered"])
                    self.assertTrue(g0["settings"]["close_to_tray"])

                    s1 = api_inst.set_app_settings({"close_to_tray": False, "autostart": True})
                    self.assertTrue(s1["ok"], s1)
                    self.assertFalse(s1["settings"]["close_to_tray"])
                    self.assertTrue(s1["settings"]["autostart"])
                    self.assertTrue(s1["autostart_registered"])
                    self.assertTrue(s1["autostart_path_matches"])

                # Сбой записи в реестр возвращает ok=False и не перезаписывает конфиг
                with mock.patch.object(
                    api_sys_mod,
                    "set_autostart_enabled",
                    return_value={"ok": False, "supported": True, "enabled": True, "error": "Access denied"},
                ):
                    s_fail = api_inst.set_app_settings({"close_to_tray": True, "autostart": False})
                    self.assertFalse(s_fail["ok"])
                    self.assertIn("Access denied", s_fail["error"])
                    self.assertFalse(load_app_settings(config_path=cfg_path)["close_to_tray"])

                # Во время обслуживания set_app_settings отклоняется
                api_inst._maintenance_active = True
                try:
                    s_maint = api_inst.set_app_settings({"close_to_tray": True})
                    self.assertFalse(s_maint["ok"])
                    self.assertEqual(s_maint.get("code"), "maintenance_active")
                finally:
                    api_inst._maintenance_active = False
            finally:
                api_inst._shutdown()

    def test_windows_autostart_registry_and_command_builder(self):
        """autostart.py корректно формирует команды для frozen/dev режимов и работает с HKCU Run через winreg."""
        from launcher.autostart import (
            AUTOSTART_CLI_FLAG,
            AUTOSTART_REG_PATH,
            AUTOSTART_VALUE_NAME,
            build_autostart_command,
            get_autostart_status,
            set_autostart_enabled,
        )

        class _FakeKey:
            def __init__(self, store: dict, path: str):
                self._store = store
                self._path = path

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        class _FakeWinreg:
            HKEY_CURRENT_USER = 0x80000001
            KEY_READ = 0x20019
            KEY_SET_VALUE = 0x0002
            REG_SZ = 1

            def __init__(self):
                self.values: dict[str, tuple[str, int]] = {}

            def OpenKey(self, _root, path, _res, _access):
                if path != AUTOSTART_REG_PATH:
                    raise FileNotFoundError(path)
                return _FakeKey(self.values, path)

            def CreateKeyEx(self, _root, path, _res, _access):
                return _FakeKey(self.values, path)

            def QueryValueEx(self, _key, name):
                if name not in self.values:
                    raise FileNotFoundError(name)
                return self.values[name]

            def SetValueEx(self, _key, name, _res, reg_type, value):
                self.values[name] = (value, reg_type)

            def DeleteValue(self, _key, name):
                if name not in self.values:
                    raise FileNotFoundError(name)
                del self.values[name]

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            py_dir = root / "venv"
            py_dir.mkdir()
            py_exe = py_dir / "python.exe"
            pyw_exe = py_dir / "pythonw.exe"
            py_exe.write_bytes(b"")
            pyw_exe.write_bytes(b"")
            (root / "launcher.pyw").write_text("", encoding="utf-8")
            frozen_exe = root / "GameTimeTracker.exe"
            frozen_exe.write_bytes(b"")

            # Frozen команда
            cmd_frozen = build_autostart_command(frozen=True, executable=frozen_exe, app_dir=root)
            self.assertEqual(cmd_frozen, f'"{frozen_exe.resolve()}" {AUTOSTART_CLI_FLAG}')

            # Dev команда предпочитает pythonw.exe рядом с python.exe
            cmd_dev = build_autostart_command(frozen=False, executable=py_exe, app_dir=root)
            self.assertEqual(cmd_dev, f'"{pyw_exe.resolve()}" "{(root / "launcher.pyw").resolve()}" {AUTOSTART_CLI_FLAG}')

            # Защита от UNC/управляющих символов
            with self.assertRaises(ValueError):
                build_autostart_command(frozen=True, executable=r"\\evil-host\share\gtt.exe", app_dir=root)

            # Полный цикл в фейковом реестре
            fake_reg = _FakeWinreg()
            st0 = get_autostart_status(winreg_mod=fake_reg, frozen=True, executable=frozen_exe, app_dir=root)
            self.assertTrue(st0["supported"])
            self.assertFalse(st0["enabled"])

            r_on = set_autostart_enabled(True, winreg_mod=fake_reg, frozen=True, executable=frozen_exe, app_dir=root)
            self.assertTrue(r_on["ok"])
            self.assertEqual(fake_reg.values[AUTOSTART_VALUE_NAME][0], cmd_frozen)

            st1 = get_autostart_status(winreg_mod=fake_reg, frozen=True, executable=frozen_exe, app_dir=root)
            self.assertTrue(st1["enabled"])
            self.assertTrue(st1["path_matches"])

            # Если путь в реестре устарел (папку перенесли), path_matches == False
            fake_reg.values[AUTOSTART_VALUE_NAME] = ('"D:\\Old\\GameTimeTracker.exe" --autostart', _FakeWinreg.REG_SZ)
            st_stale = get_autostart_status(winreg_mod=fake_reg, frozen=True, executable=frozen_exe, app_dir=root)
            self.assertTrue(st_stale["enabled"])
            self.assertFalse(st_stale["path_matches"])

            # Отключение и повторное идемпотентное отключение
            r_off = set_autostart_enabled(False, winreg_mod=fake_reg, frozen=True, executable=frozen_exe, app_dir=root)
            self.assertTrue(r_off["ok"])
            self.assertNotIn(AUTOSTART_VALUE_NAME, fake_reg.values)
            r_off2 = set_autostart_enabled(False, winreg_mod=fake_reg, frozen=True, executable=frozen_exe, app_dir=root)
            self.assertTrue(r_off2["ok"])

    def test_tray_controller_menu_dispatch_and_minimize_policy(self):
        """tray.py корректно строит меню, диспетчеризует команды, а main/runtime безопасно обрабатывают сворачивание и показ окна."""
        import launcher.runtime as rt_mod
        import launcher.tray as tray_mod
        from launcher.main import should_minimize_to_tray
        from launcher.tray import CMD_OPEN, CMD_QUIT, CMD_TOGGLE_TRACKING, TrayController, build_tray_menu_items

        items_stopped = build_tray_menu_items(False)
        items_running = build_tray_menu_items(True)
        self.assertEqual(items_stopped[0], (CMD_OPEN, "Открыть Game Time Tracker"))
        self.assertEqual(items_stopped[1], (CMD_TOGGLE_TRACKING, "Запустить трекинг"))
        self.assertEqual(items_running[1], (CMD_TOGGLE_TRACKING, "Остановить трекинг"))
        self.assertEqual(items_running[2], (CMD_QUIT, "Выход"))

        calls: list[str] = []

        def _boom():
            calls.append("boom")
            raise RuntimeError("callback failure")

        ctrl = TrayController(
            on_show=lambda: calls.append("show"),
            on_toggle_tracking=_boom,
            on_quit=lambda: calls.append("quit"),
            is_tracking_running=lambda: False,
        )
        self.assertTrue(ctrl.dispatch_command(CMD_OPEN))
        self.assertTrue(ctrl.dispatch_command(CMD_TOGGLE_TRACKING))
        self.assertTrue(ctrl.dispatch_command(CMD_QUIT))
        self.assertFalse(ctrl.dispatch_command(9999))
        self.assertEqual(calls, ["show", "boom", "quit"])

        # Вне Windows start() безопасно возвращает False
        with mock.patch.object(tray_mod, "IS_WINDOWS", False):
            self.assertFalse(ctrl.start())
            self.assertFalse(ctrl.is_active)
            ctrl.stop()

        # Политика сворачивания в трей при закрытии окна
        self.assertTrue(should_minimize_to_tray({"close_to_tray": True}, force_quit=False, tray_active=True))
        self.assertFalse(should_minimize_to_tray({"close_to_tray": False}, force_quit=False, tray_active=True))
        self.assertFalse(should_minimize_to_tray({"close_to_tray": True}, force_quit=True, tray_active=True))
        self.assertFalse(should_minimize_to_tray({"close_to_tray": True}, force_quit=False, tray_active=False))

        # focus_existing_launcher_window будит скрытое окно через tray-сообщение или ShowWindow(SW_SHOW)
        fake_user32 = mock.MagicMock()
        fake_user32.FindWindowW.side_effect = [12345]
        fake_user32.RegisterWindowMessageW.return_value = 49152
        with mock.patch.object(rt_mod, "IS_WINDOWS", True), mock.patch.object(rt_mod, "_load_win32_user32", return_value=fake_user32):
            self.assertTrue(rt_mod.focus_existing_launcher_window("Game Time Tracker"))
            fake_user32.PostMessageW.assert_called_once_with(12345, 49152, 0, 0)

        # Fallback: трей не найден, главное окно скрыто (IsWindowVisible == False)
        fake_user32_fb = mock.MagicMock()
        fake_user32_fb.FindWindowW.side_effect = [0, 54321]
        fake_user32_fb.IsWindowVisible.return_value = False
        fake_user32_fb.IsIconic.return_value = False
        with mock.patch.object(rt_mod, "IS_WINDOWS", True), mock.patch.object(rt_mod, "_load_win32_user32", return_value=fake_user32_fb):
            self.assertTrue(rt_mod.focus_existing_launcher_window("Game Time Tracker"))
            fake_user32_fb.ShowWindow.assert_called_once_with(54321, 5)
            fake_user32_fb.SetForegroundWindow.assert_called_once_with(54321)

    def test_tray_window_top_level_and_focus_without_recursion(self):
        """Окно трея создаётся без HWND_MESSAGE, _show_window не зацикливается через трей, а self-check проверяет views.css."""
        import threading
        import types
        from unittest import mock

        import importlib
        main_mod = importlib.import_module("launcher.main")
        from launcher import runtime as rt_mod
        from launcher import tray as tray_mod

        tray_src = Path("src/launcher/tray.py").read_text(encoding="utf-8")
        self.assertNotIn("HWND(-3)", tray_src)
        self.assertNotIn("HWND_MESSAGE", tray_src)

        # via_tray=False не обращается к окну трея и фокусирует главное окно напрямую
        fake_user32 = mock.MagicMock()
        fake_user32.FindWindowW.return_value = 77777
        fake_user32.IsWindowVisible.return_value = True
        fake_user32.IsIconic.return_value = False
        with mock.patch.object(rt_mod, "IS_WINDOWS", True), mock.patch.object(rt_mod, "_load_win32_user32", return_value=fake_user32):
            self.assertTrue(rt_mod.focus_existing_launcher_window("Game Time Tracker", via_tray=False))
            fake_user32.FindWindowW.assert_called_once_with(None, "Game Time Tracker")
            fake_user32.PostMessageW.assert_not_called()
            fake_user32.SetForegroundWindow.assert_called_once_with(77777)

        # _build_tray_controller -> CMD_OPEN вызывает focus_existing_launcher_window(..., via_tray=False)
        fake_win = mock.MagicMock()
        fake_api = types.SimpleNamespace(_tracking_running=False, start_tracking=mock.MagicMock(), stop_tracking=mock.MagicMock())
        with mock.patch.object(main_mod, "focus_existing_launcher_window") as focus_mock:
            ctrl = main_mod._build_tray_controller(
                win_title="Game Time Tracker",
                api=fake_api,
                get_window=lambda: fake_win,
                force_quit_event=threading.Event(),
                cleanup_once=lambda: None,
            )
            self.assertTrue(ctrl.dispatch_command(tray_mod.CMD_OPEN))
            fake_win.show.assert_called_once()
            fake_win.restore.assert_not_called()
            focus_mock.assert_called_once_with("Game Time Tracker", via_tray=False)

        # run_self_check проверяет все 5 слоёв CSS, включая views.css
        main_src = Path("src/launcher/main.py").read_text(encoding="utf-8")
        self.assertIn('"/ui/css/views.css"', main_src)


    def test_runtime_win32_uses_windll_with_explicit_64bit_signatures(self):
        """runtime.py использует WinDLL(..., use_last_error=True) с явными argtypes/restype и ctypes.get_last_error()."""
        import ctypes
        from unittest import mock

        from launcher import runtime as rt_mod

        rt_src = Path("src/launcher/runtime.py").read_text(encoding="utf-8")
        self.assertNotIn("ctypes.windll", rt_src)
        self.assertNotIn("kernel32.GetLastError()", rt_src)
        self.assertIn('ctypes.WinDLL("user32", use_last_error=True)', rt_src)
        self.assertIn('ctypes.WinDLL("kernel32", use_last_error=True)', rt_src)
        self.assertIn('ctypes.WinDLL("shell32", use_last_error=True)', rt_src)
        self.assertIn("ctypes.get_last_error()", rt_src)

        # Проверка acquire_single_instance при ERROR_ALREADY_EXISTS (183)
        fake_kernel32 = mock.MagicMock()
        fake_kernel32.CreateMutexW.return_value = 0x123456789ABCDEF0
        with (
            mock.patch.object(rt_mod, "IS_WINDOWS", True),
            mock.patch.object(rt_mod, "_load_win32_kernel32", return_value=fake_kernel32),
            mock.patch.object(ctypes, "get_last_error", return_value=183, create=True),
            mock.patch.object(rt_mod, "focus_existing_launcher_window", return_value=True) as focus_mock,
        ):
            self.assertFalse(rt_mod.acquire_single_instance("Game Time Tracker"))
            fake_kernel32.CloseHandle.assert_called_once_with(0x123456789ABCDEF0)
            focus_mock.assert_called_once_with("Game Time Tracker")

    def test_dialog_path_validation_uniform_across_api_mixins(self):
        """Все файловые диалоги чтения/экспорта в LauncherApi единообразно отклоняют UNC-пути и симлинки."""
        from unittest import mock

        from launcher import api_achievements, api_library, api_system, api_timeline
        from launcher.api import LauncherApi
        from launcher.api_helpers import validate_dialog_path

        unc_path = Path(r"\\evil-server\share\payload.json")
        err = validate_dialog_path(unc_path)
        self.assertIsNotNone(err)
        self.assertFalse(err["ok"])
        self.assertEqual(err.get("code"), "unsafe_path")

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            api = LauncherApi(base, asset_port=0, webview_mod=mock.MagicMock())
            try:
                api._window = mock.MagicMock()
                meta, _ = api._lib.add_game("Dialog Guard Game", "dialog.exe")

                with mock.patch.object(api_library, "open_file_dialog", return_value=unc_path):
                    res = api.read_json_file_dialog()
                    self.assertFalse(res["ok"])
                    self.assertEqual(res.get("code"), "unsafe_path")

                with mock.patch.object(api_library, "save_file_dialog", return_value=unc_path):
                    res = api.export_profile_json(meta.slug)
                    self.assertFalse(res["ok"])
                    self.assertEqual(res.get("code"), "unsafe_path")

                with mock.patch.object(api_timeline, "save_file_dialog", return_value=unc_path):
                    res = api.export_game_report(meta.slug, fmt="markdown", save_to_disk=True)
                    self.assertFalse(res["ok"])
                    self.assertEqual(res.get("code"), "unsafe_path")

                with mock.patch.object(api_achievements, "open_file_dialog", return_value=unc_path):
                    res = api.import_achievements_file(meta.slug)
                    self.assertFalse(res["ok"])
                    self.assertEqual(res.get("code"), "unsafe_path")
                    self.assertEqual(res.get("warnings"), [])

                with mock.patch.object(api_system, "save_file_dialog", return_value=unc_path):
                    res = api.export_app_settings_json()
                    self.assertFalse(res["ok"])
                    self.assertEqual(res.get("code"), "unsafe_path")

                with mock.patch.object(api_system, "open_file_dialog", return_value=unc_path):
                    res = api.import_app_settings_json()
                    self.assertFalse(res["ok"])
                    self.assertEqual(res.get("code"), "unsafe_path")
            finally:
                api._shutdown()

    def test_storage_modal_autostart_hint_is_platform_neutral(self):
        """Подсказка автозапуска не называет реестр и одинакова на всех ОС."""
        js_src = Path("src/ui/js/storage_modal.js").read_text(encoding="utf-8")
        self.assertIn("Автозапуск при входе в систему активен.", js_src)
        self.assertNotIn("HKCU", js_src)
        self.assertNotIn("реестр", js_src.lower())

    def test_json_file_import_handles_utf8_bom_and_autostart_platform_guard(self):
        """read_json_file_dialog и import_app_settings_json корректно читают UTF-8 BOM, а autostart без Windows не открывает реестр."""
        from launcher import LauncherApi, api_library, api_system, autostart

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = LauncherApi(root, 18080, webview_mod=mock.MagicMock())
            try:
                api._window = mock.MagicMock()

                # 1) Профиль в UTF-8 с BOM
                prof_bom_path = root / "profile_bom.json"
                prof_bom_path.write_bytes(b"\xef\xbb\xbf" + json.dumps({"process_name": "bom_game.exe"}).encode("utf-8"))
                with mock.patch.object(api_library, "open_file_dialog", return_value=prof_bom_path):
                    res_prof = api.read_json_file_dialog()
                self.assertTrue(res_prof["ok"], res_prof)
                self.assertFalse(res_prof["content"].startswith("\ufeff"))
                self.assertEqual(json.loads(res_prof["content"])["process_name"], "bom_game.exe")

                # 2) Переносимые настройки приложения в UTF-8 с BOM
                settings_bom_path = root / "settings_bom.json"
                payload = {
                    "format": "gtt-app-settings",
                    "version": 1,
                    "app": {"close_to_tray": True, "start_minimized_to_tray": False},
                }
                settings_bom_path.write_bytes(b"\xef\xbb\xbf" + json.dumps(payload).encode("utf-8"))
                with mock.patch.object(api_system, "open_file_dialog", return_value=settings_bom_path):
                    res_imp = api.import_app_settings_json()
                self.assertTrue(res_imp["ok"], res_imp)
                self.assertIn("app", res_imp["applied_sections"])
                self.assertTrue(res_imp["app_settings"]["close_to_tray"])
            finally:
                api._shutdown()

        # 3) autostart._resolve_winreg возвращает None при IS_WINDOWS=False
        with mock.patch.object(autostart, "IS_WINDOWS", False):
            self.assertIsNone(autostart._resolve_winreg())

    def test_tray_show_preserves_maximized_window_and_focus_avoids_sw_restore(self):
        """Открытие из трея не вызывает window.restore() и не сбрасывает развёрнутое окно в маленькое; focus_existing_launcher_window использует SW_SHOW вместо SW_RESTORE для скрытого окна."""
        import importlib
        import sys
        from unittest import mock

        main_mod = importlib.import_module("launcher.main")
        from launcher import runtime as rt_mod

        calls: list[str] = []

        class _FakeWin:
            def show(self):
                calls.append("show")

            def maximize(self):
                calls.append("maximize")

            def restore(self):
                calls.append("restore")

        class _FakeApi:
            _tracking_running = False

            def start_tracking(self):
                pass

            def stop_tracking(self):
                pass

        win = _FakeWin()
        tray = main_mod._build_tray_controller(
            win_title="Game Time Tracker",
            api=_FakeApi(),
            get_window=lambda: win,
            force_quit_event=mock.MagicMock(),
            cleanup_once=lambda: None,
            win_state={"maximized": True, "fullscreen": False},
        )
        with mock.patch.object(main_mod, "focus_existing_launcher_window", return_value=True) as focus_mock:
            tray._on_show()
        if sys.platform == "win32":
            self.assertEqual(calls, ["show", "maximize"])
        else:
            self.assertEqual(calls, ["show"])
        self.assertNotIn("restore", calls)
        focus_mock.assert_called_once_with("Game Time Tracker", via_tray=False)

        # Проверяем, что для скрытого НЕ свёрнутого окна Win32 вызывается SW_SHOW (5), а не SW_RESTORE (9)
        sw_calls: list[int] = []

        class _FakeUser32:
            def FindWindowW(self, cls, title):
                return 12345 if cls is None else 0

            def IsWindowVisible(self, _hwnd):
                return False

            def IsIconic(self, _hwnd):
                return False

            def ShowWindow(self, _hwnd, cmd):
                sw_calls.append(cmd)
                return True

            def SetForegroundWindow(self, _hwnd):
                return True

        with mock.patch.object(rt_mod, "IS_WINDOWS", True),              mock.patch.object(rt_mod, "_load_win32_user32", return_value=_FakeUser32()):
            ok = rt_mod.focus_existing_launcher_window("Game Time Tracker", via_tray=False)
        self.assertTrue(ok)
        self.assertEqual(sw_calls, [5])

    def test_save_game_settings_persists_play_status_tags_and_process_filters(self):
        """save_game_settings сохраняет play_status (с синхронизацией completed), tags, process_names и window_title_filter."""
        from launcher.api import LauncherApi
        from library.models import GameMeta
        from tracker.models import GameProfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = LauncherApi(root, 0)
            api._lib.save_game(
                GameMeta(slug="test_game", title="Test Game", process_name="game.exe"),
                GameProfile(process_name="game.exe"),
            )
            res = api.save_game_settings({
                "slug": "test_game",
                "meta": {
                    "title": "Test Game",
                    "play_status": "completed",
                    "tags": "rpg, 2026",
                },
                "profile": {
                    "process_name": "game.exe",
                    "process_names": ["game_dx12.exe", "launcher.exe"],
                    "window_title_filter": "Test Game Window",
                },
            })
            self.assertTrue(res.get("ok"), res)
            pair = api._lib.get_game("test_game")
            self.assertIsNotNone(pair)
            meta, prof = pair
            self.assertEqual(meta.play_status, "completed")
            self.assertTrue(meta.completed)
            self.assertEqual(meta.tags, ["rpg", "2026"])
            self.assertEqual(prof.process_names, ["game_dx12.exe", "launcher.exe"])
            self.assertEqual(prof.window_title_filter, "Test Game Window")

    def test_set_game_review_persists_play_status_and_keeps_legacy_compat(self):
        """set_game_review сохраняет play_status с синхронизацией completed и сохраняет совместимость с 4-аргументным вызовом."""
        from launcher.api import LauncherApi
        from library.models import GameMeta
        from tracker.models import GameProfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = LauncherApi(root, 0)
            api._lib.save_game(
                GameMeta(slug="rev_game", title="Review Game", process_name="rev.exe"),
                GameProfile(process_name="rev.exe"),
            )

            r1 = api.set_game_review("rev_game", 9.5, "Отлично", False, "playing")
            self.assertTrue(r1.get("ok"), r1)
            self.assertEqual(r1.get("play_status"), "playing")
            self.assertFalse(r1.get("completed"))

            r2 = api.set_game_review("rev_game", 10.0, "Платина", False, "perfect")
            self.assertTrue(r2.get("ok"), r2)
            self.assertEqual(r2.get("play_status"), "perfect")
            self.assertTrue(r2.get("completed"))

            r3 = api.set_game_review("rev_game", None, "", True, "")
            self.assertTrue(r3.get("ok"), r3)
            self.assertEqual(r3.get("play_status"), "")
            self.assertFalse(r3.get("completed"))

            # Обратная совместимость: старый 4-аргументный вызов без play_status
            r4 = api.set_game_review("rev_game", 8.0, "Пройдено", True)
            self.assertTrue(r4.get("ok"), r4)
            self.assertEqual(r4.get("play_status"), "completed")
            self.assertTrue(r4.get("completed"))


    def test_open_session_debug_log_api_validation_and_set_debug_reset(self):
        """open_session_debug_log валидирует slug/симлинки/наличие файла, а set_debug сбрасывает троттлинг трассы."""
        from tracker.debug_log import SESSION_DEBUG_LOG_FILENAME

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            gl = load_launcher_module()
            api = gl.LauncherApi(base, 0)
            api._lib.add_game("Debug Game", "DebugGame.exe")
            gdir = api._lib.game_dir("debug_game")

            # Невалидный slug
            bad = api.open_session_debug_log("../evil")
            self.assertFalse(bad.get("ok"))
            self.assertEqual(bad.get("code"), "invalid_slug")

            # Файл ещё не создан
            missing = api.open_session_debug_log("debug_game")
            self.assertFalse(missing.get("ok"))
            self.assertIn("ещё не создан", missing.get("error", ""))

            # Создаём валидный лог сессии и проверяем открытие
            log_file = gdir / SESSION_DEBUG_LOG_FILENAME
            log_file.write_text("=== session ===\n", encoding="utf-8")
            opened = []
            with mock.patch("launcher.api_library.open_path_in_os", side_effect=lambda p: opened.append(Path(p))):
                res = api.open_session_debug_log("debug_game")
            self.assertTrue(res.get("ok"), res)
            self.assertEqual(opened, [log_file])

            # set_debug(True) сбрасывает сигнатуру и таймер трассы на активных трекерах
            fake_tr = mock.Mock()
            fake_tr.profile.process_name = "DebugGame.exe"
            fake_tr.current_state = gtt.GameState.GAMEPLAY
            fake_tr._last_debug_trace_sig = ("old",)
            fake_tr._last_debug_trace_ts = 999.0
            api._tracker_ctrl.trackers["debug_game"] = fake_tr
            r_dbg = api.set_debug(True)
            self.assertTrue(r_dbg.get("ok"))
            self.assertTrue(fake_tr.debug)
            self.assertIsNone(fake_tr._last_debug_trace_sig)
            self.assertLess(fake_tr._last_debug_trace_ts, 0.0)

    def test_restore_rollback_incomplete_refreshes_launcher_caches(self):
        """Незавершённый откат replace уже подменил games/: кэши лаунчера сбрасываются до ошибки.

        Успешный откат каталога диск не меняет, и прежние суммы часов остаются.
        """
        from launcher.api import LauncherApi
        from launcher.config import load_network_policy
        from launcher.process_match import _RESOLVE_CACHE, clear_resolve_cache
        from library import backup as backup_mod
        from library.backup import export_backup_zip
        from library.network import get_network_policy, set_network_policy

        def _seed_stale(api: LauncherApi) -> None:
            api._games_dirty = False
            api._history_totals = {
                "new_game": {"launched_sec": 7.0, "real_play_sec": 7.0, "deaths": 9},
                "existing_game": {"launched_sec": 3.0, "real_play_sec": 3.0, "deaths": 1},
            }
            api._live_games_cache = [("stale",)]
            api._live_games_cache_ts = 50.0
            api._annotations_cache.set("new_game", (1, 1), [{"id": "stale"}])
            api._analytics_cache.set(("new_game", "day"), (1, 1), {"hours": 1})
            api._active_ann_base_cache.set("new_game:ann", (1, 1), 12.0)
            _RESOLVE_CACHE.set(("stale-resolve",), (0, 0), (0.0, None), copy_result=False)

        prev_pol = get_network_policy()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                src_root = root / "src"
                dst_root = root / "dst"
                src_mgr = glib.GameLibraryManager(src_root)
                _meta, prof = src_mgr.add_game("New Game", "new.exe")
                Path(prof.jsonl_log_file).write_text(
                    json.dumps({
                        "type": "interval",
                        "interval_id": "i1",
                        "session_id": "s1",
                        "process": "new.exe",
                        "state": "GAMEPLAY",
                        "start": "2026-04-02T12:00:00",
                        "end": "2026-04-02T12:10:00",
                        "duration_sec": 600.0,
                    })
                    + "\n"
                    + json.dumps({
                        "type": "event",
                        "event_id": "ev1",
                        "session_id": "s1",
                        "process": "new.exe",
                        "event": "death",
                        "at": "2026-04-02T12:05:00",
                        "matched": "YOU DIED",
                    })
                    + "\n",
                    encoding="utf-8",
                )
                (src_root / "app_config.json").write_text(
                    json.dumps({"network": {"offline_mode": False, "ra_api_key": "from_archive"}}),
                    encoding="utf-8",
                )
                archive = root / "incoming.zip"
                exp = export_backup_zip(src_mgr.games_dir, src_root / "app_config.json", archive)
                self.assertTrue(exp["ok"], exp)

                api = LauncherApi(dst_root, asset_port=0)
                try:
                    api._lib.add_game("Existing Game", "existing.exe")
                    config_path = api._config_path
                    config_path.write_text(
                        json.dumps({"network": {"offline_mode": True}}),
                        encoding="utf-8",
                    )
                    _seed_stale(api)
                    real_write = backup_mod.atomic_write_bytes

                    def _fail_config(path, data):
                        if Path(path).resolve() == config_path.resolve():
                            raise OSError("нет места")
                        real_write(path, data)

                    def _fail_restore(*_args, **_kwargs):
                        raise OSError("откат не записался")

                    with mock.patch.object(backup_mod, "atomic_write_bytes", side_effect=_fail_config), mock.patch.object(
                        backup_mod, "_restore_previous_games_dir", side_effect=_fail_restore
                    ), mock.patch(
                        "launcher.api_system.load_network_policy", wraps=load_network_policy
                    ) as reload_policy:
                        stuck = api.restore_backup_zip(str(archive), "replace")

                    self.assertFalse(stuck["ok"])
                    self.assertEqual(stuck.get("code"), "restore_rollback_incomplete")
                    self.assertIn("Каталог игр уже заменён архивом", stuck["message"])
                    self.assertNotIn("Восстановление завершено", stuck["message"])
                    self.assertNotIn("полностью восстановлена", stuck["message"])
                    reload_policy.assert_called_once_with(config_path=config_path)
                    self.assertTrue(api._games_dirty)
                    self.assertIsNone(api._live_games_cache)
                    self.assertEqual(api._live_games_cache_ts, 0.0)
                    self.assertNotIn("new_game", api._annotations_cache)
                    self.assertNotIn(("new_game", "day"), api._analytics_cache)
                    self.assertNotIn("new_game:ann", api._active_ann_base_cache)
                    resolve_hit, _ = _RESOLVE_CACHE.get(("stale-resolve",), (0, 0), copy_result=False)
                    self.assertFalse(resolve_hit)
                    self.assertIsNotNone(api._lib.get_game("new_game"))
                    self.assertIsNone(api._lib.get_game("existing_game"))
                    totals = api._combined_totals("new_game")
                    self.assertEqual(totals["real_play_sec"], 600.0)
                    self.assertEqual(totals["deaths"], 1)
                    self.assertNotIn("existing_game", api._history_totals)
                    boot = api.get_bootstrap()
                    self.assertTrue(boot["ok"])
                    card = next(g for g in boot["games"] if g["meta"]["slug"] == "new_game")
                    self.assertEqual(card["totals"]["real_play_sec"], 600.0)
                    self.assertEqual(card["totals"]["deaths"], 1)
                    self.assertFalse(any(g["meta"]["slug"] == "existing_game" for g in boot["games"]))
                finally:
                    api._shutdown()

            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                src_root = root / "src"
                dst_root = root / "dst"
                src_mgr = glib.GameLibraryManager(src_root)
                src_mgr.add_game("New Game", "new.exe")
                (src_root / "app_config.json").write_text(
                    json.dumps({"network": {"offline_mode": False}}),
                    encoding="utf-8",
                )
                archive = root / "incoming.zip"
                exp = export_backup_zip(src_mgr.games_dir, src_root / "app_config.json", archive)
                self.assertTrue(exp["ok"], exp)

                api = LauncherApi(dst_root, asset_port=0)
                try:
                    api._lib.add_game("Existing Game", "existing.exe")
                    config_path = api._config_path
                    config_path.write_text(
                        json.dumps({"network": {"offline_mode": True}}),
                        encoding="utf-8",
                    )
                    config_before = config_path.read_bytes()
                    _seed_stale(api)
                    real_write = backup_mod.atomic_write_bytes

                    def _fail_config(path, data):
                        if Path(path).resolve() == config_path.resolve():
                            raise OSError("нет места")
                        real_write(path, data)

                    with mock.patch.object(backup_mod, "atomic_write_bytes", side_effect=_fail_config), mock.patch(
                        "launcher.api_system.load_network_policy", wraps=load_network_policy
                    ) as reload_policy:
                        kept = api.restore_backup_zip(str(archive), "replace")

                    self.assertFalse(kept["ok"])
                    self.assertNotEqual(kept.get("code"), "restore_rollback_incomplete")
                    self.assertIn("Текущие данные сохранены", kept["message"])
                    reload_policy.assert_not_called()
                    self.assertFalse(api._games_dirty)
                    self.assertEqual(api._live_games_cache, [("stale",)])
                    self.assertEqual(api._history_totals["new_game"]["deaths"], 9)
                    self.assertIn("new_game", api._annotations_cache)
                    resolve_hit, _ = _RESOLVE_CACHE.get(("stale-resolve",), (0, 0), copy_result=False)
                    self.assertTrue(resolve_hit)
                    self.assertEqual(config_path.read_bytes(), config_before)
                    self.assertIsNotNone(api._lib.get_game("existing_game"))
                    self.assertIsNone(api._lib.get_game("new_game"))
                finally:
                    api._shutdown()
        finally:
            clear_resolve_cache()
            set_network_policy(
                offline_mode=prev_pol.get("offline_mode"),
                enabled_sources=prev_pol.get("enabled_sources"),
                ra_api_key=prev_pol.get("ra_api_key") if isinstance(prev_pol.get("ra_api_key"), str) else "",
            )


    def test_launcher_api_merge_games_validation_tracking_guard_and_success(self):
        """LauncherApi.merge_games валидирует slug, блокируется при трекинге и корректно переносит историю."""
        from launcher.api import LauncherApi

        with tempfile.TemporaryDirectory() as td:
            api = LauncherApi(Path(td), asset_port=0)
            try:
                src_meta, _ = api._lib.add_game(title="Demo Game", process_name="demo.exe", store="steam", app_id="10")
                dst_meta, _ = api._lib.add_game(title="Full Game", process_name="full.exe", store="steam", app_id="11")

                # Невалидный slug
                bad_src = api.merge_games("../evil", dst_meta.slug)
                self.assertFalse(bad_src["ok"])
                self.assertEqual(bad_src.get("code"), "invalid_slug")
                bad_dst = api.merge_games(src_meta.slug, "../evil")
                self.assertFalse(bad_dst["ok"])
                self.assertEqual(bad_dst.get("code"), "invalid_slug")

                # Слияние самой с собой
                same = api.merge_games(src_meta.slug, src_meta.slug)
                self.assertFalse(same["ok"])
                self.assertEqual(same.get("code"), "same_slug")

                # Блокировка при активном трекинге
                api._tracker_ctrl.running = True
                try:
                    busy = api.merge_games(src_meta.slug, dst_meta.slug)
                    self.assertFalse(busy["ok"])
                finally:
                    api._tracker_ctrl.running = False

                # Записываем сессии с разными именами процессов в source и target и объединяем
                src_tl = api._lib.game_dir(src_meta.slug) / "timeline.jsonl"
                src_tl.write_text(
                    json.dumps({"type": "interval", "session_id": "s_demo", "start": "2026-06-01T10:00:00", "end": "2026-06-01T10:10:00", "duration_sec": 600.0, "state": "GAMEPLAY", "process": "demo.exe"}) + "\n",
                    encoding="utf-8",
                )
                dst_tl = api._lib.game_dir(dst_meta.slug) / "timeline.jsonl"
                dst_tl.write_text(
                    json.dumps({"type": "interval", "session_id": "s_full", "start": "2026-06-02T10:00:00", "end": "2026-06-02T10:05:00", "duration_sec": 300.0, "state": "GAMEPLAY", "process": "full.exe"}) + "\n",
                    encoding="utf-8",
                )
                api._reload_history_totals()
                res = api.merge_games(src_meta.slug, dst_meta.slug, {"create_demo_annotation": True})
                self.assertTrue(res["ok"], res)
                self.assertEqual(res["timeline_records_added"], 1)
                self.assertTrue(res["demo_annotation_created"])
                self.assertIsNone(api._lib.get_game(src_meta.slug))
                self.assertEqual(api._combined_totals(dst_meta.slug)["real_play_sec"], 900.0)
            finally:
                api._shutdown()


    def test_scan_busy_error_codes_and_single_list_games_in_annotate(self):
        """Регрессия зависания сканирования: машинные коды занятости scan_in_progress/import_in_progress и однократный list_games в annotate_scanned_games."""
        from launcher.api_helpers import annotate_scanned_games
        from library.models import ScannedGame

        with tempfile.TemporaryDirectory() as td:
            api = glaunch.LauncherApi(Path(td), 0)
            try:
                api._lib.add_game("First Game", "first.exe", store="steam", app_id="101")
                api._lib.add_game("Second Game", "second.exe", store="steam", app_id="102")

                # 1. Активное сканирование -> code="scan_in_progress", phase="scanning"
                api._set_scan_progress(active=True, phase="scanning", current=1, total=5, percent=20, message="Scanning...")
                dup_scan = api.start_scan_installed_games()
                self.assertFalse(dup_scan["ok"])
                self.assertEqual(dup_scan.get("code"), "scan_in_progress")
                self.assertEqual(dup_scan.get("phase"), "scanning")

                imp_while_scan = api.start_add_scanned_games([{"title": "X"}])
                self.assertFalse(imp_while_scan["ok"])
                self.assertEqual(imp_while_scan.get("code"), "scan_in_progress")

                # 2. Активный импорт -> code="import_in_progress", phase="importing"
                api._set_scan_progress(active=True, phase="importing", current=1, total=3, percent=33, message="Importing...")
                scan_while_imp = api.start_scan_installed_games()
                self.assertFalse(scan_while_imp["ok"])
                self.assertEqual(scan_while_imp.get("code"), "import_in_progress")
                self.assertEqual(scan_while_imp.get("phase"), "importing")

                dup_imp = api.start_add_scanned_games([{"title": "X"}])
                self.assertFalse(dup_imp["ok"])
                self.assertEqual(dup_imp.get("code"), "maintenance_active")

                # 3. annotate_scanned_games вызывает lib.list_games() ровно один раз для N игр
                scanned = [
                    ScannedGame(title="First Game", store="steam", app_id="101", install_dir="", executable_path="", process_name="first.exe", launch_uri="steam://rungameid/101"),
                    ScannedGame(title="Second Game", store="steam", app_id="102", install_dir="", executable_path="", process_name="second.exe", launch_uri="steam://rungameid/102"),
                    ScannedGame(title="New Game", store="steam", app_id="103", install_dir="", executable_path="", process_name="new.exe", launch_uri="steam://rungameid/103"),
                ]
                with mock.patch.object(api._lib, "list_games", wraps=api._lib.list_games) as spy_list:
                    annotated = annotate_scanned_games(api._lib, scanned)
                self.assertEqual(spy_list.call_count, 1)
                self.assertEqual(len(annotated), 3)
                self.assertTrue(annotated[0]["already_added"])
                self.assertTrue(annotated[1]["already_added"])
                self.assertFalse(annotated[2]["already_added"])
            finally:
                api._shutdown()

    def test_hidden_games_excluded_from_live_sessions_and_active_labels(self):
        """Регрессия: скрытые позиции не попадают в live_sessions/active_labels и фильтруются в session.js."""
        from unittest import mock
        from launcher.api import LauncherApi

        with tempfile.TemporaryDirectory() as td:
            api = LauncherApi(Path(td), asset_port=0)
            try:
                vis_meta, _ = api._lib.add_game(title="Visible Game", process_name="visible.exe")
                hid_meta, _ = api._lib.add_game(title="Hidden Utility", process_name="obs64.exe")
                self.assertTrue(api.set_game_hidden(hid_meta.slug, True)["ok"])

                # Обе игры имеют активную метку и обе запущены
                api._lib.save_annotations(vis_meta.slug, [{"id": "ann_vis", "label": "Boss run", "active": True, "start": "2026-12-17T10:00:00"}])
                api._lib.save_annotations(hid_meta.slug, [{"id": "ann_hid", "label": "Recording", "active": True, "start": "2026-12-17T10:00:00"}])

                with mock.patch.object(api._tracker_ctrl, "get_running_procs_fast", return_value={"visible.exe", "obs64.exe"}):
                    live = api.get_live_state()

                self.assertTrue(live["ok"])
                session_slugs = {s["slug"] for s in live["live_sessions"]}
                label_slugs = {a["slug"] for a in live["active_labels"]}
                self.assertIn(vis_meta.slug, session_slugs)
                self.assertNotIn(hid_meta.slug, session_slugs)
                self.assertIn(vis_meta.slug, label_slugs)
                self.assertNotIn(hid_meta.slug, label_slugs)
                # При этом карточка скрытой игры при явном открытии всё ещё знает running/states
                self.assertTrue(live["running"].get(hid_meta.slug))
                self.assertIn(hid_meta.slug, live["states"])
            finally:
                api._shutdown()

        # Defense-in-depth на фронтенде: renderCurrentSessionView фильтрует скрытые игры
        sess_js = (BASE_DIR / "src" / "ui" / "js" / "session.js").read_text(encoding="utf-8")
        self.assertIn("hiddenSlugs", sess_js)
        self.assertIn("visibleGames", sess_js)

    def test_manual_tracking_persistence_across_restart_and_auto_isolation(self):
        """Ручной старт/стоп трекинга сохраняет manual_tracking_enabled и переживает перезапуск, а автотрекинг и перенос настроек его не трогают."""
        from unittest import mock
        from launcher.api import LauncherApi
        from launcher.config import (
            apply_portable_app_settings,
            build_portable_app_settings,
            load_app_settings,
        )

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            api = LauncherApi(root, asset_port=0)
            try:
                # 1. Неудачный ручной старт (нет включённых игр) не включает флаг
                r_empty = api.start_tracking()
                self.assertFalse(r_empty["ok"])
                self.assertFalse(load_app_settings(config_path=api._config_path)["manual_tracking_enabled"])

                api._lib.add_game(title="Hollow Knight", process_name="hollow_knight.exe")

                def _fake_start(auto_started=False):
                    ctrl = api._tracker_ctrl
                    if ctrl.running:
                        if not auto_started and ctrl.auto_started:
                            ctrl.auto_started = False
                            return True, "Трекинг переведён в ручной режим."
                        return True, "Трекинг уже запущен."
                    ctrl.running = True
                    ctrl.auto_started = bool(auto_started)
                    return True, "Трекинг запущен."

                def _fake_stop():
                    ctrl = api._tracker_ctrl
                    ctrl.running = False
                    ctrl.auto_started = False
                    return True, "Трекинг остановлен, данные сохранены."

                with mock.patch.object(api._tracker_ctrl, "start", side_effect=_fake_start), mock.patch.object(
                    api._tracker_ctrl, "stop", side_effect=_fake_stop
                ):
                    # 2. Автотрекинг (как при launch_game) не выставляет manual_tracking_enabled
                    r_auto = api._start_tracking_internal(auto_started=True)
                    self.assertTrue(r_auto["ok"])
                    self.assertTrue(api._tracking_auto_started)
                    self.assertFalse(load_app_settings(config_path=api._config_path)["manual_tracking_enabled"])

                    # 3. Ручное включение (перевод из авто в ручной) сохраняет manual_tracking_enabled=True
                    r_man = api.start_tracking()
                    self.assertTrue(r_man["ok"])
                    self.assertFalse(api._tracking_auto_started)
                    self.assertTrue(load_app_settings(config_path=api._config_path)["manual_tracking_enabled"])

                    # 4. Сохранение прочих настроек приложения и переносимый экспорт/импорт не трогают флаг
                    with mock.patch("launcher.api_system.get_autostart_status", return_value={"supported": False, "enabled": False, "path_matches": False}):
                        self.assertTrue(api.set_app_settings({"close_to_tray": True})["ok"])
                    self.assertTrue(load_app_settings(config_path=api._config_path)["manual_tracking_enabled"])

                    portable = build_portable_app_settings(config_path=api._config_path)
                    self.assertNotIn("manual_tracking_enabled", portable["app"])
                    apply_portable_app_settings(
                        {"app": {"close_to_tray": False, "manual_tracking_enabled": False}},
                        config_path=api._config_path,
                    )
                    self.assertTrue(load_app_settings(config_path=api._config_path)["manual_tracking_enabled"])
            finally:
                # 5. Штатное закрытие (_shutdown) НЕ сбрасывает manual_tracking_enabled
                api._shutdown()

            self.assertTrue(load_app_settings(config_path=root / "app_config.json")["manual_tracking_enabled"])

            # 6. После перезапуска _restore_manual_tracking() восстанавливает ручной режим, а stop_tracking() сбрасывает флаг
            api2 = LauncherApi(root, asset_port=0)
            try:
                def _fake_start2(auto_started=False):
                    api2._tracker_ctrl.running = True
                    api2._tracker_ctrl.auto_started = bool(auto_started)
                    return True, "Трекинг запущен."

                def _fake_stop2():
                    api2._tracker_ctrl.running = False
                    api2._tracker_ctrl.auto_started = False
                    return True, "Трекинг остановлен, данные сохранены."

                with mock.patch.object(api2._tracker_ctrl, "start", side_effect=_fake_start2), mock.patch.object(
                    api2._tracker_ctrl, "stop", side_effect=_fake_stop2
                ):
                    r_restored = api2._restore_manual_tracking()
                    self.assertTrue(r_restored["ok"])
                    self.assertTrue(api2._tracking_running)
                    self.assertFalse(api2._tracking_auto_started)

                    r_stop = api2.stop_tracking()
                    self.assertTrue(r_stop["ok"])
                    self.assertFalse(load_app_settings(config_path=api2._config_path)["manual_tracking_enabled"])
            finally:
                api2._shutdown()

    def test_dialog_path_validation_across_file_pickers(self):
        """Все файловые диалоги LauncherApi единообразно отклоняют UNC-пути с code='unsafe_path'."""
        from unittest import mock
        from launcher.api import LauncherApi

        unc_file = Path(r"\\evil-host\share\payload.zip")
        unc_dir = Path(r"\\evil-host\share\backups")

        with tempfile.TemporaryDirectory() as td:
            api = LauncherApi(Path(td), asset_port=0)
            api._window = object()
            api._webview = object()
            try:
                meta, _ = api._lib.add_game(title="Test Game", process_name="test.exe")

                with mock.patch("launcher.api_library.open_file_dialog", return_value=unc_file):
                    self.assertEqual(api.pick_exe_file().get("code"), "unsafe_path")
                    self.assertEqual(api.pick_cover_image(meta.slug).get("code"), "unsafe_path")
                    self.assertEqual(api.pick_ocr_sample_image().get("code"), "unsafe_path")

                with mock.patch("launcher.api_system.save_file_dialog", return_value=unc_file):
                    self.assertEqual(api.export_backup_zip().get("code"), "unsafe_path")

                with mock.patch("launcher.api_system.open_file_dialog", return_value=unc_file):
                    self.assertEqual(api.pick_backup_zip().get("code"), "unsafe_path")

                with mock.patch("launcher.api_system.open_folder_dialog", return_value=unc_dir):
                    self.assertEqual(api.pick_auto_backup_dir().get("code"), "unsafe_path")
            finally:
                api._shutdown()
    def test_ci_and_release_workflows_are_symmetric_across_os(self):
        """CI и релизный пайплайн используют симметричные OS-имена джоб, параллельный verify, пины зависимостей и единый SHA256SUMS.txt."""
        release_yml = (BASE_DIR / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
        ci_yml = (BASE_DIR / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        req_macos = (BASE_DIR / "requirements-build-macos.txt").read_text(encoding="utf-8")

        for token in (
            "verify-windows:",
            "name: Verify (Windows)",
            "verify-macos:",
            "name: Verify (macOS)",
            "build-windows:",
            "name: Build (Windows)",
            "build-macos:",
            "name: Build (macOS)",
            "needs: [verify-windows, verify-macos]",
            "needs: [build-windows, build-macos]",
            "requirements-build.txt",
            "requirements-build-macos.txt",
            "cat release-assets-windows/SHA256SUMS.txt release-assets-macos/SHA256SUMS-macos.txt > release-assets/SHA256SUMS.txt",
        ):
            self.assertIn(token, release_yml)

        # verify-macos не должен ждать verify-windows: проверки ОС идут параллельно
        verify_macos_block = release_yml.split("  verify-macos:", 1)[1].split("  build-windows:", 1)[0]
        self.assertNotIn("needs:", verify_macos_block)

        for token in (
            "build-check-windows:",
            "name: Build check (Windows)",
            "build-check-macos:",
            "name: Build check (macOS)",
            "requirements-build-macos.txt",
            r"requirements-build(-macos)?\.txt$",
        ):
            self.assertIn(token, ci_yml)

        for pkg in (
            "pywebview==",
            "psutil==",
            "numpy==",
            "pillow==",
            "pyinstaller==",
            "pyobjc-core==",
            "pyobjc-framework-Cocoa==",
            "pyobjc-framework-WebKit==",
            "pyobjc-framework-Security==",
            "pyobjc-framework-Quartz==",
        ):
            self.assertIn(pkg, req_macos)


if __name__ == "__main__":
    unittest.main()

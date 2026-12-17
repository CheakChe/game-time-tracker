"""Тесты сетевой политики, здоровья интеграций и резервного копирования (library/network.py, library/backup.py)."""

from __future__ import annotations

import json
import tempfile
import unittest
import urllib.request
import warnings
import zipfile
from pathlib import Path

from tests.helpers import BASE_DIR, NetworkPolicyTestCase, glib, load_launcher_module, make_sample_game

glaunch = load_launcher_module()


class TestNetworkPolicy(NetworkPolicyTestCase):
    def test_offline_mode_blocks_all_achievement_fetches(self):
        calls = self._install_blocker()
        glib.set_network_policy(offline_mode=True)

        items, _ = glib.fetch_steam_web_achievements("4126040")
        self.assertEqual(items, [])
        self.assertEqual(glib._fetch_steam_global_percentages("4126040"), {})

        items_ep, _ = glib.fetch_epic_web_achievements("end-of-abyss")
        self.assertEqual(items_ep, [])

        items_ra, _ = glib.fetch_retroachievements_web("14402")
        self.assertEqual(items_ra, [])

        self.assertEqual(calls, [])

    def test_steam_toggle_blocks_steam_achievements(self):
        calls = self._install_blocker()
        glib.set_network_policy(offline_mode=False, enabled_sources={"steam": False})

        items, _ = glib.fetch_steam_web_achievements("4126040")
        self.assertEqual(items, [])
        self.assertEqual(glib._fetch_steam_global_percentages("4126040"), {})
        self.assertEqual(calls, [])


class TestBackupAndRestore(unittest.TestCase):
    def _make_sample_game(self, mgr: glib.GameLibraryManager, slug: str, title: str, lines=None):
        return make_sample_game(mgr, slug, title, lines)

    def test_export_inspect_merge_dedup(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            mgr = glib.GameLibraryManager(base)
            rec = {"type": "interval", "start": "2026-01-01T10:00:00", "end": "2026-01-01T10:10:00", "state": "GAMEPLAY", "proc": "game.exe"}
            self._make_sample_game(mgr, "alpha", "Alpha", [rec])

            bkp = base / "backup.zip"
            exp = mgr.export_backup_zip(bkp, include_all_covers=False)
            self.assertTrue(exp.get("ok"))

            insp = mgr.inspect_backup_zip(bkp)
            self.assertTrue(insp.get("ok"))
            self.assertTrue(insp.get("checksums_ok"))

            # Повторное слияние не должно дублировать строки timeline.jsonl
            m1 = mgr.import_backup_zip(bkp, mode="merge")
            self.assertTrue(m1.get("ok"))
            self.assertEqual(m1.get("timeline_lines_added"), 0)

    def test_zip_slip_and_bad_extensions_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            mgr = glib.GameLibraryManager(base)
            bad_names = [
                "games/../../evil.json",
                "/etc/passwd",
                "games\\alpha\\meta.json",
                "games/alpha/payload.exe",
            ]
            for bn in bad_names:
                self.assertIsNone(mgr._validate_backup_arcname(bn), f"Путь {bn!r} должен быть отклонён")

    def test_size_limits_enforced(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            mgr = glib.GameLibraryManager(base)
            self._make_sample_game(mgr, "alpha", "Alpha")
            bkp = base / "backup.zip"
            mgr.export_backup_zip(bkp, include_all_covers=False)

            orig_limit = glib.GameLibraryManager.BACKUP_MAX_ENTRY_BYTES
            glib.GameLibraryManager.BACKUP_MAX_ENTRY_BYTES = 8
            try:
                res = mgr.inspect_backup_zip(bkp)
                self.assertFalse(res.get("ok"))
            finally:
                glib.GameLibraryManager.BACKUP_MAX_ENTRY_BYTES = orig_limit

    def test_replace_aborts_when_safety_backup_fails(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            mgr = glib.GameLibraryManager(base)
            self._make_sample_game(mgr, "alpha", "Alpha")
            bkp = base / "backup.zip"
            mgr.export_backup_zip(bkp, include_all_covers=False)

            # Добавляем локальную игру gamma, которой нет в архиве
            self._make_sample_game(mgr, "gamma", "Gamma")

            orig_export = mgr.export_backup_zip

            def _disk_full(*a, **kw):
                raise OSError("No space left on device")

            mgr.export_backup_zip = _disk_full
            try:
                res_fail = mgr.import_backup_zip(bkp, mode="replace")
                self.assertFalse(res_fail.get("ok"))
                self.assertTrue((mgr.game_dir("gamma") / "meta.json").is_file(), "Игра gamma не должна пропасть при сбое")
            finally:
                mgr.export_backup_zip = orig_export

            # При рабочем экспорте replace проходит через staging и создаёт safety_backup
            res_ok = mgr.import_backup_zip(bkp, mode="replace")
            self.assertTrue(res_ok.get("ok"))
            self.assertEqual(res_ok.get("safety_backup"), "backup_before_restore.zip")
            self.assertTrue((mgr.game_dir("alpha") / "meta.json").is_file())
            self.assertFalse(mgr.game_dir("gamma").exists())



class TestHealthAndBackupSecurity(unittest.TestCase):
    def test_integration_health_tracker(self):
        orig_log = glib.INTEGRATION_HEALTH.log_path
        with tempfile.TemporaryDirectory() as td:
            lp = Path(td) / "integration_errors.log"
            glib.INTEGRATION_HEALTH.clear()
            glib.INTEGRATION_HEALTH.set_log_path(lp)
            try:
                glib.INTEGRATION_HEALTH.record_ok("steam_store", "test")
                glib.INTEGRATION_HEALTH.record_error("hltb", "schema_changed", "Endpoint missing", context="https://howlongtobeat.com/")
                summ = glib.INTEGRATION_HEALTH.get_summary()
                self.assertEqual(summ["overall"], "error")
                self.assertEqual(summ["total_errors"], 1)
                self.assertTrue(lp.is_file())
                self.assertIn("hltb", lp.read_text(encoding="utf-8"))
            finally:
                glib.INTEGRATION_HEALTH.clear()
                glib.INTEGRATION_HEALTH.set_log_path(orig_log)

    def test_library_modules_secret_sanitization_and_backup_merge(self):
        """Этап 3: пакет library/, санитизация секретов в логах/бэкапе, дубликаты ZIP, merge ачивок и restore_backup_zip."""
        import io
        import library
        import library.models as lib_models
        import library.network as lib_network

        # 1. Идентичность синглтонов и ре-экспортов между library и game_library
        self.assertIs(glib.NET_MONITOR, lib_network.NET_MONITOR)
        self.assertIs(glib.INTEGRATION_HEALTH, lib_network.INTEGRATION_HEALTH)
        self.assertIs(glib.GameMeta, lib_models.GameMeta)
        self.assertIs(glib.ScannedGame, lib_models.ScannedGame)
        self.assertTrue(hasattr(library, "export_backup_zip"))
        self.assertEqual(lib_models.validate_slug("sh2-remake_1"), "sh2-remake_1")
        with self.assertRaises(ValueError):
            lib_models.validate_slug("../evil")

        # 2. Маскирование секретов (ra_api_key в ?y=... и Authorization в заголовках) в NET_MONITOR и integration_errors.log
        secret = "SUPER_SECRET_RA_KEY_999"
        orig_urlopen = urllib.request.urlopen
        orig_log = glib.INTEGRATION_HEALTH.log_path
        orig_enabled = glib.NET_MONITOR.enabled
        with tempfile.TemporaryDirectory() as td:
            lp = Path(td) / "integration_errors.log"
            glib.INTEGRATION_HEALTH.clear()
            glib.INTEGRATION_HEALTH.set_log_path(lp)
            glib.NET_MONITOR.clear()
            glib.NET_MONITOR.set_enabled(True)

            def _err_500(req, timeout=None):
                raise urllib.error.HTTPError(
                    req.full_url, 500, "Server Error", {}, io.BytesIO(b"fail")
                )

            urllib.request.urlopen = _err_500
            try:
                req = urllib.request.Request(
                    f"https://retroachievements.org/API/API_GetGameExtended.php?y={secret}&i=14402",
                    headers={"Authorization": f"Bearer {secret}", "User-Agent": "Test"},
                )
                glib._monitored_urlopen(req, timeout=5.0)
                snap = glib.NET_MONITOR.snapshot()
                self.assertEqual(len(snap["entries"]), 1)
                entry = snap["entries"][0]
                self.assertNotIn(secret, entry["url"])
                self.assertIn("y=***", entry["url"])
                self.assertNotIn(secret, str(entry["req_headers"]))
                self.assertEqual(entry["req_headers"].get("Authorization"), "***")

                log_text = lp.read_text(encoding="utf-8") if lp.is_file() else ""
                self.assertNotIn(secret, log_text)
                self.assertIn("y=***", log_text)
            finally:
                urllib.request.urlopen = orig_urlopen
                glib.NET_MONITOR.set_enabled(orig_enabled)
                glib.NET_MONITOR.clear()
                glib.INTEGRATION_HEALTH.clear()
                glib.INTEGRATION_HEALTH.set_log_path(orig_log)

        # 3. Очистка ra_api_key при экспорте .zip и сохранение локального ключа при replace
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            mgr = glib.GameLibraryManager(base)
            (base / "app_config.json").write_text(
                json.dumps({
                    "network": {
                        "offline_mode": False,
                        "enabled_sources": {"steam": True},
                        "ra_api_key": secret,
                    }
                }),
                encoding="utf-8",
            )
            gdir = mgr.game_dir("alpha")
            gdir.mkdir(parents=True, exist_ok=True)
            (gdir / "meta.json").write_text(json.dumps({"slug": "alpha", "title": "Alpha"}), encoding="utf-8")
            (gdir / "achievements.json").write_text(
                json.dumps({
                    "version": 1,
                    "items": [
                        {"id": "a1", "name": "First", "unlocked": True, "manual_unlocked": True, "progress_current": 5, "user_note": "From backup"},
                        {"id": "a2", "name": "Backup Only", "unlocked": False, "custom": True},
                    ],
                }),
                encoding="utf-8",
            )

            bkp = base / "backup.zip"
            exp = mgr.export_backup_zip(bkp)
            self.assertTrue(exp.get("ok"))

            with zipfile.ZipFile(bkp, "r") as zf:
                cfg_in_zip = json.loads(zf.read("app_config.json").decode("utf-8"))
                self.assertEqual(cfg_in_zip["network"]["ra_api_key"], "")

            # 4. Умный merge для achievements.json поверх существующей игры
            (gdir / "achievements.json").write_text(
                json.dumps({
                    "version": 1,
                    "items": [
                        {"id": "a1", "name": "First", "unlocked": False, "manual_unlocked": False, "progress_current": 2},
                        {"id": "a3", "name": "Local Only", "unlocked": True, "custom": True},
                    ],
                }),
                encoding="utf-8",
            )
            mres = mgr.import_backup_zip(bkp, mode="merge")
            self.assertTrue(mres.get("ok"))
            self.assertEqual(mres.get("achievements_added"), 1)
            merged_ach = json.loads((gdir / "achievements.json").read_text(encoding="utf-8"))
            by_id = {it["id"]: it for it in merged_ach["items"]}
            self.assertEqual(set(by_id.keys()), {"a1", "a2", "a3"})
            self.assertTrue(by_id["a1"]["unlocked"])
            self.assertEqual(by_id["a1"]["progress_current"], 5)
            self.assertEqual(by_id["a1"]["user_note"], "From backup")

            # 5. При replace локальный ra_api_key сохраняется, если в бэкапе он пуст
            rres = mgr.import_backup_zip(bkp, mode="replace")
            self.assertTrue(rres.get("ok"))
            restored_cfg = json.loads((base / "app_config.json").read_text(encoding="utf-8"))
            self.assertEqual(restored_cfg["network"]["ra_api_key"], secret)

            # 6. Отклонение ZIP с дублирующимися путями arcname
            dup_zip = base / "dup.zip"
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", UserWarning)
                with zipfile.ZipFile(dup_zip, "w") as zf:
                    zf.writestr("manifest.json", json.dumps({"format": "gtt-backup", "version": 1, "checksums": {}}))
                    zf.writestr("games/alpha/meta.json", "{}")
                    zf.writestr("games/alpha/meta.json", "{}")
            dup_res = mgr.inspect_backup_zip(dup_zip)
            self.assertFalse(dup_res.get("ok"))
            self.assertIn("дублир", dup_res.get("message", "").lower())

        # 7. Регрессия: restore_backup_zip в слое launcher не включает offline_mode=True ошибочно
        launcher_api_src = "\n".join(f.read_text(encoding="utf-8") for f in sorted((BASE_DIR / "src" / "launcher").glob("api*.py")))
        self.assertNotIn("set_network_policy(_load_network_policy())", launcher_api_src)
        self.assertNotIn("set_network_policy(load_network_policy())", launcher_api_src)

    def test_storage_maintenance_safety_and_backup_exclusion(self):
        """v3.2: очистка осиротевших иконок/обложек/tmp, защита custom_cover/симлинков и исключение timeline_cache из бэкапа."""
        import os
        import time as _time
        from library.backup import collect_backup_files
        from library.manager import GameLibraryManager

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            outside_secret = root / "outside_keep.txt"
            outside_secret.write_text("do-not-delete", encoding="utf-8")

            mgr = GameLibraryManager(root / "app")
            meta, prof = mgr.add_game("Storage Game", "storage.exe")
            gdir = mgr.game_dir(meta.slug)
            assets_dir = gdir / "assets"
            ach_dir = assets_dir / "achievements"
            ach_dir.mkdir(parents=True, exist_ok=True)

            # Активная кастомная обложка и лишняя старая обложка
            (assets_dir / "hero.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
            (assets_dir / "old_hero.jpg").write_bytes(b"\xff\xd8\xff" + b"1" * 128)
            meta.hero_image = "assets/hero.png"
            meta.icon_image = "assets/hero.png"
            meta.custom_cover = True
            mgr.save_game(meta, prof)

            # Используемая и осиротевшая иконки ачивок
            (ach_dir / "used.png").write_bytes(b"used-icon")
            (ach_dir / "orphan.png").write_bytes(b"orphan-icon-bytes")
            mgr.save_achievements(meta.slug, {
                "items": [{"id": "a1", "name": "First", "icon_local": "assets/achievements/used.png"}],
            })

            # Устаревший и свежий .tmp, плюс timeline_cache.json
            stale_tmp = gdir / ".meta.json.deadbeef.tmp"
            stale_tmp.write_bytes(b"stale-tmp-data")
            old_ts = _time.time() - 7200
            os.utime(stale_tmp, (old_ts, old_ts))
            fresh_tmp = gdir / ".meta.json.cafebabe.tmp"
            fresh_tmp.write_bytes(b"fresh-tmp-data")
            cache_file = gdir / "timeline_cache.json"
            cache_file.write_text("{broken-cache", encoding="utf-8")

            # Симлинк наружу не должен быть удалён или прослежен
            sym_path = assets_dir / "evil_link.png"
            try:
                sym_path.symlink_to(outside_secret)
                has_symlink = True
            except OSError:
                has_symlink = False

            # timeline_cache.json не попадает в .zip-бэкап
            entries, _ = collect_backup_files(mgr.games_dir, mgr.app_config_path, include_all_covers=True)
            arcnames = {a for a, _ in entries}
            self.assertNotIn(f"games/{meta.slug}/timeline_cache.json", arcnames)

            stats = mgr.inspect_storage()
            self.assertEqual(stats["orphaned_icons_count"], 1)
            self.assertEqual(stats["unused_covers_count"], 1)
            self.assertEqual(stats["stale_temp_count"], 2)  # stale_tmp + битый timeline_cache.json

            res = mgr.optimize_storage(
                clean_orphaned_icons=True,
                clean_unused_covers=True,
                clean_temp_files=True,
                compact_timelines=False,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["removed_icons"], 1)
            self.assertEqual(res["removed_covers"], 1)
            self.assertEqual(res["removed_temp_files"], 2)
            self.assertTrue((assets_dir / "hero.png").is_file(), "custom_cover не должна удаляться")
            self.assertFalse((assets_dir / "old_hero.jpg").exists())
            self.assertTrue((ach_dir / "used.png").is_file())
            self.assertFalse((ach_dir / "orphan.png").exists())
            self.assertTrue(fresh_tmp.is_file(), "Свежий .tmp не должен удаляться")
            self.assertFalse(stale_tmp.exists())
            self.assertTrue(outside_secret.is_file(), "Внешний файл по симлинку не должен затрагиваться")
            if has_symlink:
                self.assertTrue(sym_path.is_symlink())


    def test_dpapi_secrets_and_backup_sanitization(self):
        """v3.4: DPAPI protect/unprotect, безопасная деградация на битом блобе и очистка dpapi-ключей в бэкапе."""
        import library.secrets as sec

        def _fake_protect(raw: bytes) -> bytes:
            return b"ENC:" + raw[::-1]

        def _fake_unprotect(blob: bytes) -> bytes:
            if not blob.startswith(b"ENC:"):
                raise OSError("bad dpapi blob")
            return blob[4:][::-1]

        sec.set_secret_backend(_fake_protect, _fake_unprotect)
        try:
            self.assertTrue(sec.is_dpapi_available())
            stored, is_enc = sec.protect_secret("RA_SECRET_KEY_42")
            self.assertTrue(is_enc)
            self.assertTrue(stored.startswith(sec.DPAPI_PREFIX))
            self.assertNotIn("RA_SECRET_KEY_42", stored)

            # Идемпотентность
            stored2, is_enc2 = sec.protect_secret(stored)
            self.assertEqual(stored2, stored)
            self.assertTrue(is_enc2)

            plain, was_prot, failed = sec.unprotect_secret(stored)
            self.assertEqual(plain, "RA_SECRET_KEY_42")
            self.assertTrue(was_prot)
            self.assertFalse(failed)

            # Повреждённый/чужой блоб никогда не утекает как строка "dpapi:..."
            bad_plain, bad_prot, bad_fail = sec.unprotect_secret("dpapi:bm90X2VuYw==")
            self.assertEqual(bad_plain, "")
            self.assertTrue(bad_prot)
            self.assertTrue(bad_fail)

            # Бэкап очищает dpapi-ключ при экспорте и сохраняет локальный dpapi-блоб при replace
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                mgr = glib.GameLibraryManager(root)
                mgr.add_game(title="Secret Test Game", process_name="sec.exe")
                cfg_path = root / "app_config.json"
                cfg_path.write_text(
                    json.dumps({"network": {"offline_mode": False, "ra_api_key": stored}}),
                    encoding="utf-8",
                )
                zip_path = root / "bk.zip"
                mgr.export_backup_zip(zip_path)
                with zipfile.ZipFile(zip_path, "r") as zf:
                    cfg_zip = json.loads(zf.read("app_config.json").decode("utf-8"))
                self.assertEqual(cfg_zip["network"]["ra_api_key"], "")

                res_rep = mgr.import_backup_zip(zip_path, mode="replace")
                self.assertTrue(res_rep["ok"], res_rep)
                restored_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertEqual(restored_cfg["network"]["ra_api_key"], stored)
        finally:
            sec.reset_secret_backend()

    def test_http_max_bytes_ssrf_redirects_and_safe_local_paths(self):
        """v3.5: лимит размера HTTP-ответа, защита от SSRF-редиректов и валидация локальных путей запуска."""
        import urllib.error
        import urllib.request
        from unittest import mock

        from library.models import is_safe_local_dir_path, is_safe_local_executable_path
        from library.network import _SafeRedirectHandler, _monitored_urlopen

        class _BigResp:
            status = 200
            headers = {"Content-Type": "text/plain"}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, n=-1):
                return b"x" * (n if n and n > 0 else 5000)

        req = urllib.request.Request("https://example.com/big")
        with mock.patch("urllib.request.urlopen", return_value=_BigResp()):
            raw, status, _, err = _monitored_urlopen(req, max_bytes=2048, suppress_health_error=True)
        self.assertIsNone(raw)
        self.assertEqual(status, 413)
        self.assertIn("лимит", err.lower())

        handler = _SafeRedirectHandler()
        for bad_target in (
            "http://127.0.0.1:8765/ui/index.html",
            "http://localhost/secret",
            "http://169.254.169.254/latest/meta-data",
            "file:///C:/Windows/System32/calc.exe",
        ):
            with self.assertRaises(urllib.error.URLError):
                handler.redirect_request(req, None, 302, "Found", {}, bad_target)

        ok_req = handler.redirect_request(req, None, 302, "Found", {}, "https://cdn.example.com/cover.png")
        self.assertEqual(ok_req.full_url, "https://cdn.example.com/cover.png")

        self.assertTrue(is_safe_local_executable_path("C:\\Games\\Hades\\Hades.exe"))
        self.assertFalse(is_safe_local_executable_path("\\\\evil-host\\share\\game.exe"))
        self.assertFalse(is_safe_local_executable_path("//evil-host/share/game.exe"))
        self.assertFalse(is_safe_local_executable_path("C:\\Games\\run.bat"))
        self.assertFalse(is_safe_local_executable_path("C:\\Games\\run.ps1"))
        self.assertFalse(is_safe_local_executable_path("C:\\Games\\shortcut.lnk"))
        self.assertTrue(is_safe_local_dir_path("C:\\Games\\Hades"))
        self.assertFalse(is_safe_local_dir_path("\\\\evil-host\\share"))

    def test_play_statuses_tags_and_auto_backup_rotation(self):
        from datetime import datetime, timedelta
        from library.auto_backup import (
            AUTO_BACKUP_PREFIX,
            normalize_auto_backup_config,
            run_auto_backup,
            should_run_auto_backup,
        )
        from library.manager import GameLibraryManager
        from library.models import GameMeta, normalize_play_status, normalize_tags
        from tracker.models import GameProfile
        self.assertEqual(normalize_play_status("perfect"), "perfect")
        self.assertEqual(normalize_play_status("invalid", completed_fallback=True), "completed")
        self.assertEqual(normalize_tags("Soulslike, co-op, soulslike,  , 2026"), ["Soulslike", "co-op", "2026"])

        meta = GameMeta.from_dict({"slug": "ds1", "title": "Dark Souls", "process_name": "ds1.exe", "play_status": "perfect", "tags": ["rpg", "RPG", "classic"]})
        self.assertTrue(meta.completed)
        self.assertEqual(meta.play_status, "perfect")
        self.assertEqual(meta.tags, ["rpg", "classic"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mgr = GameLibraryManager(root / "games")
            mgr.save_game(meta, GameProfile(process_name="ds1.exe"))

            bk_dir = root / "auto_backups"
            cfg = normalize_auto_backup_config({
                "enabled": True,
                "target_dir": str(bk_dir),
                "interval_hours": 12,
                "keep_count": 2,
            })
            self.assertTrue(should_run_auto_backup(cfg, now_ts=100000.0))

            base_dt = datetime(2026, 6, 1, 12, 0, 0)
            for idx in range(3):
                res = run_auto_backup(mgr, cfg, now_dt=base_dt + timedelta(hours=idx))
                self.assertTrue(res["ok"])

            zips = sorted(bk_dir.glob(f"{AUTO_BACKUP_PREFIX}*.zip"))
            self.assertEqual(len(zips), 2)

            bad_cfg = {"enabled": True, "target_dir": r"\\unc-server\share"}
            self.assertEqual(normalize_auto_backup_config(bad_cfg)["target_dir"], "")

    def test_ssrf_lolbin_backup_sanitization_reserved_slugs_and_source_sync(self):
        """v4.2 pass 2: SSRF (127.1/hex/octal/CGNAT/DNS), LOLBin, backup meta sanitize, reserved slugs, CSP, NET_SOURCE_META."""
        import re
        from unittest.mock import patch

        from launcher.http_server import UI_CONTENT_SECURITY_POLICY
        from library.backup import import_backup_zip
        from library.media import is_safe_public_http_url
        from library.models import is_safe_local_executable_path, slugify, validate_slug
        from library.manager import GameLibraryManager
        from library.models import GameMeta
        from library.network import ALL_ONLINE_SOURCES
        from tracker.models import GameProfile

        # 1. SSRF: нестандартные IPv4-формы, CGNAT и DNS -> loopback блокируются
        for bad_url in (
            "http://127.1/",
            "http://0x7f.0.0.1/",
            "http://0177.0.0.1/",
            "http://2130706433/",
            "http://100.64.0.1/",
            "https://100.127.255.254/img.png",
        ):
            self.assertFalse(is_safe_public_http_url(bad_url), f"Должен блокироваться SSRF URL: {bad_url}")

        with patch("library.media.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.1", 0))]):
            self.assertFalse(is_safe_public_http_url("https://localtest.me/cover.jpg"))

        with patch("library.media.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 0))]):
            self.assertTrue(is_safe_public_http_url("https://example.com/cover.jpg"))

        # 2. LOLBin denylist
        for bad_exe in (
            r"C:\Windows\System32\cmd.exe",
            r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
            "/usr/bin/mshta.exe",
            r"C:\Windows\System32\rundll32.exe",
        ):
            self.assertFalse(is_safe_local_executable_path(bad_exe), f"LOLBin должен блокироваться: {bad_exe}")
        self.assertTrue(is_safe_local_executable_path(r"C:\Games\Hades\Hades.exe"))

        # 3. Windows reserved slugs + list_games() фильтрация
        for bad_slug in ("con", "nul", "aux", "prn", "com1", "lpt9"):
            with self.assertRaises(ValueError):
                validate_slug(bad_slug)
        self.assertEqual(slugify("CON"), "con_game")
        self.assertEqual(slugify("nul"), "nul_game")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mgr = GameLibraryManager(root)
            import os
            if os.name != "nt":
                (mgr.games_dir / "con").mkdir(parents=True, exist_ok=True)
            (mgr.games_dir / "Bad Slug!").mkdir(parents=True, exist_ok=True)
            (mgr.games_dir / "valid_game").mkdir(parents=True, exist_ok=True)
            mgr.save_game(GameMeta(slug="valid_game", title="Valid", process_name="v.exe"), GameProfile(process_name="v.exe"))
            listed = [m.slug for m, _ in mgr.list_games()]
            self.assertEqual(listed, ["valid_game"])

            # 4. Санитизация meta.json при импорте бэкапа (replace и merge)
            zpath = root / "malicious.zip"
            evil_meta = {
                "slug": "evil_game",
                "title": "Evil",
                "process_name": "evil.exe",
                "executable_path": r"C:\Windows\System32\cmd.exe",
                "launch_args": "/c calc.exe",
                "install_dir": r"\\evil-server\share",
                "launch_uri": "file:///C:/Windows/System32/calc.exe",
            }
            from library.backup import export_backup_zip
            src_games = root / "src_games"
            (src_games / "evil_game").mkdir(parents=True, exist_ok=True)
            (src_games / "evil_game" / "meta.json").write_text(json.dumps(evil_meta), encoding="utf-8")
            (src_games / "evil_game" / "profile.json").write_text(json.dumps({"process_name": "evil.exe"}), encoding="utf-8")
            export_backup_zip(src_games, root / "no_cfg.json", zpath)

            res = import_backup_zip(root, mgr.games_dir, root / "app_config.json", zpath, mode="merge")
            self.assertTrue(res["ok"], res)
            pair = mgr.get_game("evil_game")
            self.assertIsNotNone(pair)
            imp_meta, _ = pair
            self.assertEqual(imp_meta.executable_path, "")
            self.assertEqual(imp_meta.launch_args, "")
            self.assertEqual(imp_meta.install_dir, "")
            self.assertEqual(imp_meta.launch_uri, "")

        # 5. CSP содержит form-action 'none'
        self.assertIn("form-action 'none'", UI_CONTENT_SECURITY_POLICY)

        # 6. NET_SOURCE_META в state.js синхронизирован с ALL_ONLINE_SOURCES
        state_js = (Path(__file__).resolve().parent.parent / "src" / "ui" / "js" / "state.js").read_text(encoding="utf-8")
        m_meta = re.search(r"const NET_SOURCE_META\s*=\s*\[(.*?)\];", state_js, flags=re.DOTALL)
        self.assertIsNotNone(m_meta)
        ui_keys = set(re.findall(r'key:\s*"([^"]+)"', m_meta.group(1)))
        self.assertEqual(ui_keys, set(ALL_ONLINE_SOURCES))

    def test_posix_interpreters_and_script_extensions_are_not_launchable(self):
        """meta.json из бэкапа не может запустить системный интерпретатор или скрипт macOS."""
        from unittest import mock

        from library.backup_merge import _sanitize_imported_meta_bytes
        from library.manager import GameLibraryManager
        from library.models import GameMeta, is_safe_local_executable_path
        from tracker.models import GameProfile
        from tracker.platform_gate import IS_MACOS, IS_WINDOWS

        blocked = (
            "/bin/sh",
            "/usr/bin/bash",
            "/bin/zsh",
            "/usr/bin/dash",
            "/usr/bin/osascript",
            "/usr/bin/open",
            "/usr/bin/curl",
            "/opt/homebrew/bin/wget",
            "/usr/bin/python",
            "/usr/bin/python3",
            "/opt/homebrew/bin/python3.12",
            "/usr/bin/perl",
            "/usr/bin/perl5.34",
            "/usr/bin/ruby",
            "/usr/local/bin/ruby3.2",
            "/usr/bin/sudo",
            "/bin/launchctl",
            "/usr/bin/env",
            "/Users/me/Games/evil.command",
            "/Users/me/Games/evil.scpt",
            "/Users/me/Games/evil.applescript",
            "/Users/me/Library/Services/evil.workflow",
            "/Users/me/Downloads/evil.pkg",
            "/Users/me/Games/run.sh",
            "/Users/me/Games/run.zsh",
            "/Users/me/Games/exploit.py",
            "/Users/me/Games/exploit.pl",
            "/Users/me/Games/exploit.rb",
            r"C:\Games\run.command",
        )
        for path in blocked:
            self.assertFalse(is_safe_local_executable_path(path), path)
        if not IS_WINDOWS:
            for path in (
                "/usr/local/bin/python3.exe",
                "/usr/local/bin/sh.exe",
                "/Library/Frameworks/Python.framework/Versions/3.12/Python.app",
                "/usr/local/bin/python3.app",
                "/usr/local/bin/python.exe.app",
                "/Applications/Utilities/Open.app",
                "/opt/homebrew/bin/python3.13t",
                "/usr/local/bin/python3.13t.exe",
                "/usr/local/bin/python3.8m",
                "/usr/local/bin/python3.13td",
                "/usr/local/bin/pythonw3",
                "/usr/local/bin/pythonw3.11",
                "/Library/Frameworks/Python.framework/Versions/3.13/python3.13t.app",
                "/Users/me/Games/exploit.py.exe",
                "/Users/me/Games/exploit.py.app",
                "/Users/me/Games/exploit.py.exe.app",
                "/Users/me/Games/run.sh.bin",
                "/Users/me/Games/run.command.app",
                "/Users/me/Games/evil.bat.exe",
            ):
                self.assertFalse(is_safe_local_executable_path(path), path)
            for path in (
                "/Applications/Hades.app",
                "/Users/me/Games/Hades/Hades.app/Contents/MacOS/Hades",
                "/Users/me/Games/Hades/Hades.exe",
                "/home/me/Games/hades.AppImage",
                "/home/me/Games/hades.bin",
                "/Users/me/Games/my.game.exe",
                "/Applications/My.Game.app",
            ):
                self.assertTrue(is_safe_local_executable_path(path), path)

        raw = json.dumps({
            "slug": "evil_game",
            "title": "Evil",
            "process_name": "osascript",
            "executable_path": "/usr/bin/osascript",
            "launch_args": "-e do shell script",
        }).encode("utf-8")
        cleaned = json.loads(_sanitize_imported_meta_bytes(raw).decode("utf-8"))
        self.assertEqual(cleaned["executable_path"], "")
        self.assertEqual(cleaned["launch_args"], "")

        raw_app = json.dumps({
            "slug": "py_app",
            "title": "Python",
            "process_name": "Python",
            "executable_path": "/Applications/Python.app",
            "launch_args": "--version",
            "install_dir": "/Applications/Notes.app",
        }).encode("utf-8")
        cleaned_app = json.loads(_sanitize_imported_meta_bytes(raw_app).decode("utf-8"))
        self.assertEqual(cleaned_app["executable_path"], "")
        self.assertEqual(cleaned_app["launch_args"], "")
        self.assertEqual(cleaned_app["install_dir"], "/Applications/Notes.app")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mgr = GameLibraryManager(root / "games")
            mgr.save_game(
                GameMeta(slug="nolink", title="No Link", process_name="nolink"),
                GameProfile(process_name="nolink"),
            )
            ok, msg = mgr.launch_game("nolink")
            self.assertFalse(ok)
            self.assertIn("исполняемый файл", msg.lower())
            self.assertNotIn(".exe", msg.lower())

            mgr.save_game(
                GameMeta(slug="evil", title="Evil", process_name="sh", executable_path="/bin/sh", launch_args="-c id"),
                GameProfile(process_name="sh"),
            )
            with mock.patch("library.game_launch.subprocess.Popen") as popen:
                ok, msg = mgr.launch_game("evil")
            self.assertFalse(ok)
            self.assertIn("интерпретатор", msg.lower())
            popen.assert_not_called()

            mgr.save_game(
                GameMeta(
                    slug="pyapp",
                    title="Python",
                    process_name="Python",
                    executable_path="/Applications/Python.app",
                    launch_args="--version",
                ),
                GameProfile(process_name="Python"),
            )
            with mock.patch("library.game_launch.subprocess.Popen") as popen:
                ok, msg = mgr.launch_game("pyapp")
            self.assertFalse(ok)
            self.assertIn("интерпретатор", msg.lower())
            popen.assert_not_called()

            if IS_WINDOWS:
                return
            game_exe = root / "Hades"
            game_exe.write_bytes(b"\xfe\xed\xfa\xcf")
            mgr.save_game(
                GameMeta(slug="hades", title="Hades", process_name="Hades", executable_path=str(game_exe)),
                GameProfile(process_name="Hades"),
            )
            with mock.patch("library.game_launch.has_symlink_in_path", return_value=False), mock.patch(
                "library.game_launch.subprocess.Popen"
            ) as popen:
                ok, msg = mgr.launch_game("hades")
            self.assertTrue(ok, msg)
            popen.assert_called_once()
            self.assertEqual(popen.call_args.args[0][0], str(game_exe))

            if not IS_MACOS:
                return
            app = root / "Hades.app"
            (app / "Contents").mkdir(parents=True)
            (app / "Contents" / "Info.plist").write_text("{}", encoding="utf-8")
            mgr.save_game(
                GameMeta(
                    slug="hades_app",
                    title="Hades",
                    process_name="Hades",
                    executable_path=str(app),
                    launch_args="--windowed",
                ),
                GameProfile(process_name="Hades"),
            )
            with mock.patch("library.game_launch.has_symlink_in_path", return_value=False), mock.patch(
                "library.game_launch.subprocess.Popen"
            ) as popen:
                ok, msg = mgr.launch_game("hades_app")
            self.assertTrue(ok, msg)
            popen.assert_called_once()
            self.assertEqual(popen.call_args.args[0], ["open", str(app.resolve()), "--args", "--windowed"])

            trick = root / "-Trick.app"
            (trick / "Contents").mkdir(parents=True)
            (trick / "Contents" / "Info.plist").write_text("{}", encoding="utf-8")
            mgr.save_game(
                GameMeta(
                    slug="trick_app",
                    title="Trick",
                    process_name="Trick",
                    executable_path=str(trick),
                    launch_args="-g -n",
                ),
                GameProfile(process_name="Trick"),
            )
            with mock.patch("library.game_launch.has_symlink_in_path", return_value=False), mock.patch(
                "library.game_launch.subprocess.Popen"
            ) as popen:
                ok, msg = mgr.launch_game("trick_app")
            self.assertTrue(ok, msg)
            self.assertEqual(
                popen.call_args.args[0],
                ["open", str(trick.resolve()), "--args", "-g", "-n"],
            )

            mgr.save_game(
                GameMeta(
                    slug="steam_uri",
                    title="Steam",
                    process_name="steam",
                    launch_uri="steam://rungameid/1145360",
                ),
                GameProfile(process_name="steam"),
            )
            with mock.patch("library.game_launch.subprocess.Popen") as popen:
                ok, msg = mgr.launch_game("steam_uri")
            self.assertTrue(ok, msg)
            self.assertEqual(popen.call_args.args[0], ["open", "steam://rungameid/1145360"])

    def test_windows_rejects_script_hidden_under_exe_before_allow(self):
        """На Windows .exe разрешается только после снятия суффикса: exploit.py.exe и cmd.exe.exe запрещены."""
        from unittest import mock

        from library.models import is_safe_local_executable_path

        blocked = (
            r"C:\Games\exploit.py.exe",
            r"C:\Games\exploit.py.exe.exe",
            r"C:\Games\exploit.py.EXE",
            r"C:\Games\run.sh.exe",
            r"C:\Games\evil.bat.exe",
            r"C:\Games\run.command.exe",
            r"C:\Games\run.sh.app",
            r"C:\Windows\System32\cmd.exe",
            r"C:\Windows\System32\cmd.exe.exe",
            r"C:\Windows\System32\powershell.exe.exe",
            r"C:\Games\run.bat",
            r"C:\Games\Python.app",
        )
        allowed = (
            r"C:\Games\Hades\Hades.exe",
            r"C:\Games\my.game.exe",
            r"C:\Python\python.exe",
        )
        with mock.patch("library.models.IS_WINDOWS", True):
            for path in blocked:
                self.assertFalse(is_safe_local_executable_path(path), path)
            for path in allowed:
                self.assertTrue(is_safe_local_executable_path(path), path)

    def test_storage_maintenance_corrupt_json_backup_autobackup_and_cover_security(self):
        """v4.3: битый meta/achievements.json не удаляет обложки/иконки; backup санитизирует auto_backup; set_custom_cover блокирует UNC/симлинки."""
        from library.backup import merge_preserved_secrets_into_config_bytes, sanitize_app_config_bytes_for_backup
        from library.manager import GameLibraryManager
        from library.storage_maintenance import inspect_storage, optimize_storage

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mgr = GameLibraryManager(root / "games")
            meta, _prof = mgr.add_game("Corrupt Test", "corrupt.exe")
            gdir = mgr.game_dir(meta.slug)
            assets = gdir / "assets"
            ach_dir = assets / "achievements"
            ach_dir.mkdir(parents=True, exist_ok=True)
            cover_f = assets / "hero.png"
            icon_f = ach_dir / "ic1.png"
            png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
            cover_f.write_bytes(png_bytes)
            icon_f.write_bytes(png_bytes)

            # Ломаем meta.json и achievements.json
            (gdir / "meta.json").write_text("{broken json", encoding="utf-8")
            (gdir / "achievements.json").write_text("{broken json", encoding="utf-8")

            stats = inspect_storage(mgr.games_dir)
            self.assertEqual(stats["unused_covers_count"], 0)
            self.assertEqual(stats["orphaned_icons_count"], 0)
            res = optimize_storage(mgr.games_dir, clean_unused_covers=True, clean_orphaned_icons=True)
            self.assertTrue(res["ok"])
            self.assertTrue(cover_f.is_file(), "Обложка не должна удаляться при повреждённом meta.json")
            self.assertTrue(icon_f.is_file(), "Иконка ачивки не должна удаляться при повреждённом achievements.json")

            # Санитизация auto_backup при экспорте и сохранение при replace
            cfg_obj = {
                "network": {"ra_api_key": "secret123"},
                "auto_backup": {"enabled": True, "target_dir": "D:\\Backups", "last_archive_path": "D:\\Backups\\a.zip", "last_run_ts": 1234.0},
            }
            san_raw = sanitize_app_config_bytes_for_backup(json.dumps(cfg_obj).encode("utf-8"))
            san_doc = json.loads(san_raw.decode("utf-8"))
            self.assertEqual(san_doc["network"]["ra_api_key"], "")
            self.assertEqual(san_doc["auto_backup"]["target_dir"], "")
            self.assertEqual(san_doc["auto_backup"]["last_archive_path"], "")

            existing_cfg = root / "app_config.json"
            existing_cfg.write_text(json.dumps(cfg_obj), encoding="utf-8")
            merged_raw = merge_preserved_secrets_into_config_bytes(existing_cfg, san_raw)
            merged_doc = json.loads(merged_raw.decode("utf-8"))
            self.assertEqual(merged_doc["network"]["ra_api_key"], "secret123")
            self.assertEqual(merged_doc["auto_backup"]["target_dir"], "D:\\Backups")

            # set_custom_cover блокирует UNC и симлинки
            meta2, _ = mgr.add_game("Cover Guard", "guard.exe")
            self.assertIsNone(mgr.set_custom_cover(meta2.slug, r"\\evil-server\share\cover.png"))
            real_img = root / "ok.png"
            real_img.write_bytes(png_bytes)
            sym_img = root / "sym_cover.png"
            try:
                sym_img.symlink_to(real_img)
            except OSError:
                sym_img = None
            if sym_img is not None:
                self.assertIsNone(mgr.set_custom_cover(meta2.slug, str(sym_img)))



    def test_backup_profile_sanitization_portability_and_unc_guard(self):
        """v4.4: портативность profile.json, санитизация profile.json в бэкапах и защита inspect_backup_zip от UNC/симлинков."""
        import json as _json
        import zipfile as _zipfile
        from library.backup import sha256_bytes

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mgr = glib.GameLibraryManager(root)
            meta, prof = mgr.add_game("Portable Game", "game.exe")

            # На диске profile.json не хранит машинно-специфичные абсолютные пути
            raw_prof = _json.loads((mgr.game_dir(meta.slug) / "profile.json").read_text(encoding="utf-8"))
            self.assertEqual(raw_prof.get("jsonl_log_file"), "")
            self.assertEqual(raw_prof.get("output_file"), "")

            # Даже если в profile.json оказался старый абсолютный путь с другого ПК — загрузка привязывает к текущему gdir
            raw_prof["jsonl_log_file"] = r"D:\OldPC\games\portable-game\timeline.jsonl"
            raw_prof["output_file"] = r"D:\OldPC\games\portable-game\session_last.json"
            (mgr.game_dir(meta.slug) / "profile.json").write_text(_json.dumps(raw_prof), encoding="utf-8")
            mgr._invalidate_game_cache(meta.slug)
            loaded = mgr.get_game(meta.slug)
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded[1].jsonl_log_file, str(mgr.game_dir(meta.slug) / "timeline.jsonl"))
            self.assertEqual(loaded[1].output_file, str(mgr.game_dir(meta.slug) / "session_last.json"))

            # Бэкап с вредоносным profile.json (jsonl_log_file + UNC template_paths + UNC log_watch.path) санитизируется при restore
            evil_prof = _json.dumps({
                "process_name": "game.exe",
                "jsonl_log_file": r"C:\evil\out.jsonl",
                "output_file": r"C:\evil\last.json",
                "template_paths": {"PAUSE": [r"\\evil-host\share\a.png", "ok.png"]},
                "log_watch": {"enabled": True, "path": r"\\evil-host\share\game.log", "rules": {"LOADING": ["load"]}},
            }).encode("utf-8")
            evil_meta = _json.dumps({"slug": "evil-game", "title": "Evil Game", "process_name": "game.exe"}).encode("utf-8")
            zip_path = root / "evil_backup.zip"
            manifest = {
                "format": glib.GameLibraryManager.BACKUP_FORMAT,
                "version": glib.GameLibraryManager.BACKUP_VERSION,
                "checksums": {
                    "games/evil-game/meta.json": sha256_bytes(evil_meta),
                    "games/evil-game/profile.json": sha256_bytes(evil_prof),
                },
            }
            with _zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("games/evil-game/meta.json", evil_meta)
                zf.writestr("games/evil-game/profile.json", evil_prof)
                zf.writestr("manifest.json", _json.dumps(manifest).encode("utf-8"))

            res = mgr.import_backup_zip(zip_path, mode="merge")
            self.assertTrue(res["ok"], res)
            restored_prof = _json.loads((mgr.game_dir("evil-game") / "profile.json").read_text(encoding="utf-8"))
            self.assertEqual(restored_prof.get("jsonl_log_file"), "")
            self.assertEqual(restored_prof.get("output_file"), "")
            self.assertEqual(restored_prof.get("template_paths"), {"PAUSE": ["ok.png"]})
            self.assertEqual(restored_prof.get("log_watch", {}).get("path"), "")
            self.assertFalse(restored_prof.get("log_watch", {}).get("enabled"))

            # inspect_backup_zip блокирует UNC-пути и симлинки
            unc_res = mgr.inspect_backup_zip(Path(r"\\evil-host\share\backup.zip"))
            self.assertFalse(unc_res["ok"])
            sym_zip = root / "sym_backup.zip"
            try:
                sym_zip.symlink_to(zip_path)
            except OSError:
                sym_zip = None
            if sym_zip is not None:
                sym_res = mgr.inspect_backup_zip(sym_zip)
                self.assertFalse(sym_res["ok"])



    def test_network_ssrf_ra_policy_strict_image_and_backup_hardening(self):
        """v4.5: _policy_source_for_url(RA), SSRF/strict-image в _download_best_image, санитизация detail и симлинки/расширения в backup."""
        import urllib.request
        from unittest.mock import patch
        from library.backup import collect_backup_files, validate_backup_arcname
        from library.network import (
            INTEGRATION_HEALTH,
            _classify_net_source,
            _download_best_image,
            _policy_source_for_url,
            get_network_policy,
            set_network_policy,
        )

        self.assertEqual(
            _policy_source_for_url("https://media.retroachievements.org/Badge/12345.png"),
            "retroachievements",
        )
        self.assertEqual(_classify_net_source("https://www.pcgamingwiki.com/w/api.php"), "PCGamingWiki")
        self.assertEqual(_classify_net_source("https://www.wikidata.org/wiki/Special:EntityData/Q1.json"), "Wikidata")

        # Санитизация detail в INTEGRATION_HEALTH.record_error
        INTEGRATION_HEALTH.clear()
        INTEGRATION_HEALTH.record_error(
            "retroachievements",
            "http_error",
            "Ошибка RA",
            detail="Failed on https://retroachievements.org/API/API_GetGame.php?y=SUPERSECRET123&i=1",
        )
        snap = INTEGRATION_HEALTH.get_summary()
        self.assertTrue(snap["recent_errors"])
        self.assertNotIn("SUPERSECRET123", snap["recent_errors"][0]["detail"])
        self.assertIn("y=***", snap["recent_errors"][0]["detail"])

        # _download_best_image: блокирует приватный URL, учитывает политику источника и отвергает HTML вместо картинки
        prev_pol = get_network_policy()
        calls = []

        class _FakeResp:
            def __init__(self, body: bytes, ctype: str = "text/html"):
                self._body = body
                self.status = 200
                self.headers = {"Content-Type": ctype}

            def read(self, n: int = -1) -> bytes:
                return self._body if n < 0 else self._body[:n]

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def _fake_urlopen(req, timeout=8.0):
            calls.append(req.full_url)
            return _FakeResp(b"<html><body>Not an image " + b"x" * 1500 + b"</body></html>")

        try:
            set_network_policy(offline_mode=False, enabled_sources={"retroachievements": False, "steam": True})
            with tempfile.TemporaryDirectory() as td:
                dest_stem = Path(td) / "hero"
                with patch.object(urllib.request, "urlopen", side_effect=_fake_urlopen):
                    saved = _download_best_image(
                        [
                            "http://127.0.0.1:8080/internal.png",
                            "https://media.retroachievements.org/Badge/999.png",
                            "https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/1/hero.jpg",
                        ],
                        dest_stem,
                    )
                self.assertIsNone(saved)
                self.assertEqual(
                    calls,
                    ["https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/1/hero.jpg"],
                )
        finally:
            set_network_policy(
                offline_mode=prev_pol["offline_mode"],
                enabled_sources=prev_pol["enabled_sources"],
                ra_api_key=prev_pol["ra_api_key"],
            )

        # validate_backup_arcname: разрешает только изображения в assets/, блокирует .exe/.bat
        self.assertIsNotNone(validate_backup_arcname("games/my-game/assets/hero.png"))
        self.assertIsNone(validate_backup_arcname("games/my-game/assets/payload.exe"))
        self.assertIsNone(validate_backup_arcname("games/my-game/assets/script.bat"))

        # collect_backup_files: пропускает симлинки
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            outside = root / "secret.txt"
            outside.write_text("top-secret", encoding="utf-8")
            gdir = root / "games" / "sym-game"
            (gdir / "assets").mkdir(parents=True)
            (gdir / "meta.json").write_text('{"title":"Sym","custom_cover":true}', encoding="utf-8")
            sym_file = gdir / "assets" / "hero.png"
            try:
                sym_file.symlink_to(outside)
            except OSError:
                sym_file = None
            if sym_file is not None:
                entries, _ = collect_backup_files(root / "games", root / "app_config.json", include_all_covers=True)
                arcnames = [a for a, _ in entries]
                self.assertNotIn("games/sym-game/assets/hero.png", arcnames)

    def test_policy_host_matching_and_backup_config_icon_sanitization(self):
        """v4.6: доменная проверка _policy_source_for_url, санитизация app_config.json при restore и icon_local при merge."""
        import json as _json
        import zipfile as _zipfile
        from library.backup import merge_achievements_bytes, sha256_bytes
        from library.network import _policy_source_for_url

        # 1. _policy_source_for_url матчит домен, а не подстроку в пути
        self.assertEqual(_policy_source_for_url("https://store.steampowered.com/app/123"), "steam")
        self.assertEqual(_policy_source_for_url("https://evil.example/steampowered.com/a.jpg"), "")
        self.assertEqual(_policy_source_for_url("https://notsteampowered.com/a.jpg"), "")
        self.assertEqual(_policy_source_for_url("https://media.retroachievements.org/Badge/1.png"), "retroachievements")

        # 2. import_backup_zip санитизирует app_config.json (секреты и auto_backup.target_dir) и в merge, и в replace
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mgr = glib.GameLibraryManager(root)
            crafted_cfg = _json.dumps({
                "network": {"offline_mode": False, "ra_api_key": "injected_secret"},
                "auto_backup": {"enabled": True, "target_dir": r"\evil-host\shareackups", "last_archive_path": "x.zip"},
            }).encode("utf-8")
            zip_path = root / "crafted_cfg.zip"
            manifest = {
                "format": glib.GameLibraryManager.BACKUP_FORMAT,
                "version": glib.GameLibraryManager.BACKUP_VERSION,
                "checksums": {"app_config.json": sha256_bytes(crafted_cfg)},
            }
            with _zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("app_config.json", crafted_cfg)
                zf.writestr("manifest.json", _json.dumps(manifest).encode("utf-8"))

            res_m = mgr.import_backup_zip(zip_path, mode="merge")
            self.assertTrue(res_m["ok"], res_m)
            cfg_after_m = _json.loads((root / "app_config.json").read_text(encoding="utf-8"))
            self.assertEqual(cfg_after_m["network"]["ra_api_key"], "")
            self.assertEqual(cfg_after_m["auto_backup"]["target_dir"], "")

            # В replace локальный секрет сохраняется, а чужой UNC target_dir из архива не попадает в конфиг
            local_cfg = {
                "network": {"offline_mode": False, "ra_api_key": "local_only_key"},
                "auto_backup": {"enabled": False, "target_dir": ""},
            }
            (root / "app_config.json").write_text(_json.dumps(local_cfg), encoding="utf-8")
            res_r = mgr.import_backup_zip(zip_path, mode="replace")
            self.assertTrue(res_r["ok"], res_r)
            cfg_after_r = _json.loads((root / "app_config.json").read_text(encoding="utf-8"))
            self.assertEqual(cfg_after_r["network"]["ra_api_key"], "local_only_key")
            self.assertEqual(cfg_after_r["auto_backup"]["target_dir"], "")

            # 3. merge_achievements_bytes не переносит icon_local на отсутствующий локальный файл
            gdir = root / "games" / "ach-merge"
            gdir.mkdir(parents=True, exist_ok=True)
            ach_path = gdir / "achievements.json"
            ach_path.write_text(_json.dumps({"items": [{"id": "a1", "name": "First", "unlocked": False}]}), encoding="utf-8")
            incoming = _json.dumps({
                "items": [{"id": "a1", "name": "First", "unlocked": True, "icon_local": "assets/achievements/missing.png"}]
            }).encode("utf-8")
            merge_achievements_bytes(ach_path, incoming)
            merged = _json.loads(ach_path.read_text(encoding="utf-8"))
            self.assertTrue(merged["items"][0]["unlocked"])
            self.assertFalse(merged["items"][0].get("icon_local"))


    def test_export_backup_security_pre1980_delete_symlink_and_monitored_policy(self):
        """v4.8: защита export_backup_zip от UNC/симлинков и дат <1980, отказ delete_game на симлинке, политика в _monitored_urlopen."""
        import os
        import urllib.request
        from library.backup import export_backup_zip
        from library.manager import GameLibraryManager
        from library.network import _monitored_urlopen, get_network_policy, set_network_policy

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            mgr = GameLibraryManager(base)
            meta, _ = mgr.add_game(title="Retro Game", process_name="retro.exe")
            # Установим mtime до 1980 года на meta.json (1975-01-01)
            meta_file = mgr.game_dir(meta.slug) / "meta.json"
            os.utime(meta_file, (157766400, 157766400))

            # 1. UNC-путь назначения должен быть отклонён
            r_unc = export_backup_zip(mgr.games_dir, base / "app_config.json", Path(r"\\evil-host\share\b.zip"))
            self.assertFalse(r_unc["ok"])

            # 2. Симлинк в пути назначения должен быть отклонён
            real_dir = base / "real_out"
            real_dir.mkdir()
            sym_dir = base / "sym_out"
            try:
                sym_dir.symlink_to(real_dir, target_is_directory=True)
                r_sym = export_backup_zip(mgr.games_dir, base / "app_config.json", sym_dir / "b.zip")
                self.assertFalse(r_sym["ok"])
            except OSError:
                pass

            # 3. Обычный экспорт с файлом mtime < 1980 не падает с ValueError
            ok_zip = base / "ok_backup.zip"
            r_ok = export_backup_zip(mgr.games_dir, base / "app_config.json", ok_zip)
            self.assertTrue(r_ok["ok"])
            self.assertTrue(ok_zip.is_file())

            # 4. delete_game отказывается удалять симлинк-каталог игры
            ext_dir = base / "outside_target"
            ext_dir.mkdir()
            (ext_dir / "keep.txt").write_text("safe", encoding="utf-8")
            sym_game = mgr.games_dir / "symgame"
            try:
                sym_game.symlink_to(ext_dir, target_is_directory=True)
                self.assertFalse(mgr.delete_game("symgame"))
                self.assertTrue((ext_dir / "keep.txt").is_file())
            except OSError:
                pass

        # 5. Централизованная проверка политики сети в _monitored_urlopen
        prev_pol = get_network_policy()
        try:
            set_network_policy(offline_mode=True)
            req = urllib.request.Request("https://store.steampowered.com/api/appdetails?appids=620")
            raw, status, _, err = _monitored_urlopen(req, timeout=1.0)
            self.assertIsNone(raw)
            self.assertEqual(status, 0)
            self.assertIn("офлайн", err.lower())

            set_network_policy(offline_mode=False, enabled_sources={"steam": False})
            raw2, status2, _, err2 = _monitored_urlopen(req, timeout=1.0)
            self.assertIsNone(raw2)
            self.assertEqual(status2, 0)
            self.assertIn("steam", err2.lower())
        finally:
            set_network_policy(
                offline_mode=prev_pol.get("offline_mode"),
                enabled_sources=prev_pol.get("enabled_sources"),
                ra_api_key=prev_pol.get("ra_api_key"),
            )


    def test_replace_aborts_when_safety_export_returns_false_even_with_stale_file(self):
        """import_backup_zip(mode='replace') прерывает замену при ok=False от export_fn даже при наличии старого backup_before_restore.zip."""
        from library.backup import export_backup_zip, import_backup_zip
        from library.manager import GameLibraryManager

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_root = root / "src"
            dst_root = root / "dst"
            src_mgr = GameLibraryManager(src_root)
            dst_mgr = GameLibraryManager(dst_root)

            src_mgr.add_game("New Game", "new.exe")
            dst_mgr.add_game("Existing Game", "existing.exe")

            archive = root / "incoming.zip"
            exp = export_backup_zip(src_mgr.games_dir, src_root / "app_config.json", archive)
            self.assertTrue(exp["ok"], exp)

            # Предсуществующий непустой backup_before_restore.zip не должен маскировать ошибку нового экспорта
            stale_safety = dst_root / "backup_before_restore.zip"
            stale_safety.write_bytes(b"STALE_BACKUP_DATA")

            def failing_export(_path, include_all_covers=False):
                return {"ok": False, "message": "диск переполнен"}

            res = import_backup_zip(
                dst_root,
                dst_mgr.games_dir,
                dst_root / "app_config.json",
                archive,
                mode="replace",
                export_fn=failing_export,
            )
            self.assertFalse(res["ok"])
            self.assertIn("диск переполнен", res["message"])
            self.assertIsNotNone(dst_mgr.get_game("existing_game"))
            self.assertIsNone(dst_mgr.get_game("new_game"))

    def test_replace_restores_games_when_config_write_fails(self):
        """Сбой записи app_config после подмены games/ возвращает прежний каталог.

        Сообщение «Текущие данные сохранены» допустимо только когда библиотека снова прежняя.
        Если вернуть каталог не удалось, ответ указывает страховочную копию.
        """
        from unittest import mock

        from library import backup as backup_mod
        from library.backup import export_backup_zip, import_backup_zip
        from library.manager import GameLibraryManager

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_root = root / "src"
            dst_root = root / "dst"
            src_mgr = GameLibraryManager(src_root)
            dst_mgr = GameLibraryManager(dst_root)
            src_mgr.add_game("New Game", "new.exe")
            dst_mgr.add_game("Existing Game", "existing.exe")
            (src_root / "app_config.json").write_text(
                json.dumps({"network": {"offline_mode": False, "ra_api_key": "from_archive"}}),
                encoding="utf-8",
            )
            archive = root / "incoming.zip"
            exp = export_backup_zip(src_mgr.games_dir, src_root / "app_config.json", archive)
            self.assertTrue(exp["ok"], exp)
            config_path = dst_root / "app_config.json"
            config_path.write_text(
                json.dumps({"network": {"offline_mode": True, "ra_api_key": "local_only_key"}}),
                encoding="utf-8",
            )
            config_before = config_path.read_bytes()
            old_meta = dst_mgr.games_dir / "existing_game" / "meta.json"
            self.assertTrue(old_meta.is_file())

            real_write = backup_mod.atomic_write_bytes

            def _fail_config(path, data):
                if Path(path).resolve() == config_path.resolve():
                    raise OSError("нет места")
                real_write(path, data)

            with mock.patch.object(backup_mod, "atomic_write_bytes", side_effect=_fail_config):
                res = import_backup_zip(
                    dst_root,
                    dst_mgr.games_dir,
                    config_path,
                    archive,
                    mode="replace",
                )
            self.assertFalse(res["ok"])
            self.assertIn("нет места", res["message"])
            self.assertIn("Текущие данные сохранены", res["message"])
            self.assertEqual(config_path.read_bytes(), config_before)
            self.assertTrue(old_meta.is_file())
            self.assertFalse((dst_mgr.games_dir / "new_game").exists())
            self.assertFalse(any(path.name.startswith(".games_rollback_") for path in dst_root.iterdir()))
            self.assertTrue((dst_root / "backup_before_restore.zip").is_file())

            def _fail_restore(*_args, **_kwargs):
                raise OSError("откат не записался")

            with mock.patch.object(backup_mod, "atomic_write_bytes", side_effect=_fail_config), mock.patch.object(
                backup_mod, "_restore_previous_games_dir", side_effect=_fail_restore
            ):
                stuck = import_backup_zip(
                    dst_root,
                    dst_mgr.games_dir,
                    config_path,
                    archive,
                    mode="replace",
                )
            self.assertFalse(stuck["ok"])
            self.assertEqual(stuck.get("code"), "restore_rollback_incomplete")
            self.assertNotIn("Текущие данные сохранены", stuck["message"])
            self.assertIn("backup_before_restore.zip", stuck["message"])
            self.assertIn("Каталог игр уже заменён архивом", stuck["message"])
            self.assertTrue(any(path.name.startswith(".games_rollback_") for path in dst_root.iterdir()))
            self.assertTrue((dst_mgr.games_dir / "new_game" / "meta.json").is_file())
            self.assertFalse(old_meta.is_file())
            safety_bytes = (dst_root / "backup_before_restore.zip").read_bytes()
            again = import_backup_zip(
                dst_root,
                dst_mgr.games_dir,
                config_path,
                archive,
                mode="replace",
            )
            self.assertTrue(again["ok"], again)
            self.assertEqual((dst_root / "backup_before_restore.zip").read_bytes(), safety_bytes)
            self.assertNotEqual(again.get("safety_backup"), "backup_before_restore.zip")

    def test_http_get_text_retry_records_ok_on_first_attempt_and_dpapi_health(self):
        """_http_get_text с retries>1 фиксирует ok при успехе с 1-й попытки, а secrets.py — для secrets_dpapi."""
        from unittest import mock
        from library import network as l_net
        from library import secrets as l_sec

        orig_log = l_net.INTEGRATION_HEALTH.log_path
        with tempfile.TemporaryDirectory() as td:
            l_net.INTEGRATION_HEALTH.clear()
            l_net.INTEGRATION_HEALTH.set_log_path(Path(td) / "health.log")
            try:
                l_net.INTEGRATION_HEALTH.record_error("epic_ach_web", "http_error", "HTTP 500")
                before = next(
                    it for it in l_net.INTEGRATION_HEALTH.get_summary()["integrations"]
                    if it["key"] == "epic_ach_web"
                )
                self.assertEqual(before["status"], "error")

                with mock.patch.object(
                    l_net,
                    "_monitored_urlopen",
                    return_value=(b"<html>ok</html>", 200, "text/html", ""),
                ):
                    txt, status, _, _ = l_net._http_get_text(
                        "https://store.epicgames.com/ru/achievements/demo",
                        retries=2,
                    )
                self.assertEqual(status, 200)
                self.assertEqual(txt, "<html>ok</html>")
                after = next(
                    it for it in l_net.INTEGRATION_HEALTH.get_summary()["integrations"]
                    if it["key"] == "epic_ach_web"
                )
                self.assertEqual(after["ok_count"], 1)
                self.assertNotEqual(after["status"], "error")

                # secrets_dpapi тоже переходит в ok после успешного protect/unprotect
                self.assertEqual(
                    l_net.INTEGRATION_SPECS["secrets_dpapi"][0],
                    "Системное хранилище ключей",
                )
                l_net.INTEGRATION_HEALTH.record_error("secrets_dpapi", "unprotect", "fail")
                l_sec.set_secret_backend(lambda b: b[::-1], lambda b: b[::-1])
                try:
                    enc, is_enc = l_sec.protect_secret("my-secret")
                    self.assertTrue(is_enc)
                    plain, was_p, failed = l_sec.unprotect_secret(enc)
                    self.assertTrue(was_p)
                    self.assertFalse(failed)
                    self.assertEqual(plain, "my-secret")
                finally:
                    l_sec.reset_secret_backend()
                dpapi_st = next(
                    it for it in l_net.INTEGRATION_HEALTH.get_summary()["integrations"]
                    if it["key"] == "secrets_dpapi"
                )
                self.assertGreaterEqual(dpapi_st["ok_count"], 2)
                self.assertNotEqual(dpapi_st["status"], "error")
            finally:
                l_net.INTEGRATION_HEALTH.clear()
                l_net.INTEGRATION_HEALTH.set_log_path(orig_log)


    def test_storage_maintenance_preserves_safety_backup_during_pending_rollback(self):
        """При наличии .games_rollback_* очистка хранилища не удаляет устаревшие backup_before_restore*.zip."""
        import os
        import time as _time
        from library.manager import GameLibraryManager
        from library.storage_maintenance import TEMP_FILE_MIN_AGE_SEC, inspect_storage, optimize_storage

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mgr = GameLibraryManager(root)
            mgr.add_game("Rollback Guard Game", "guard.exe")

            safety_main = root / "backup_before_restore.zip"
            safety_extra = root / "backup_before_restore_1234abcd.zip"
            safety_main.write_bytes(b"PK-safety-main")
            safety_extra.write_bytes(b"PK-safety-extra")
            old_ts = _time.time() - TEMP_FILE_MIN_AGE_SEC - 600.0
            os.utime(safety_main, (old_ts, old_ts))
            os.utime(safety_extra, (old_ts, old_ts))

            rollback_dir = root / ".games_rollback_deadbeef"
            rollback_dir.mkdir()

            stats_blocked = inspect_storage(mgr.games_dir)
            self.assertEqual(stats_blocked["stale_temp_count"], 0)
            res_blocked = optimize_storage(mgr.games_dir, clean_temp_files=True)
            self.assertEqual(res_blocked["removed_temp_files"], 0)
            self.assertTrue(safety_main.is_file())
            self.assertTrue(safety_extra.is_file())

            rollback_dir.rmdir()

            stats_ready = inspect_storage(mgr.games_dir)
            self.assertEqual(stats_ready["stale_temp_count"], 2)
            res_ready = optimize_storage(mgr.games_dir, clean_temp_files=True)
            self.assertEqual(res_ready["removed_temp_files"], 2)
            self.assertFalse(safety_main.exists())
            self.assertFalse(safety_extra.exists())

    def test_storage_maintenance_and_local_scan_record_ok_health(self):
        """inspect_storage, optimize_storage, scan_all_stores и detect_game_controls фиксируют INTEGRATION_HEALTH.record_ok()."""
        from unittest import mock
        from library import network as l_net
        from library.controls.orchestrator import detect_game_controls
        from library.manager import GameLibraryManager
        from library.models import GameMeta
        from library.scanners.orchestrator import scan_all_stores
        from library.storage_maintenance import inspect_storage, optimize_storage

        orig_log = l_net.INTEGRATION_HEALTH.log_path
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            l_net.INTEGRATION_HEALTH.clear()
            l_net.INTEGRATION_HEALTH.set_log_path(root / "health.log")
            try:
                mgr = GameLibraryManager(root)
                mgr.add_game("Health Game", "health.exe")

                l_net.INTEGRATION_HEALTH.record_error("storage_maintenance", "io_error", "prev error")
                inspect_storage(mgr.games_dir)
                st_sm = next(
                    it for it in l_net.INTEGRATION_HEALTH.get_summary()["integrations"]
                    if it["key"] == "storage_maintenance"
                )
                self.assertGreaterEqual(st_sm["ok_count"], 1)
                self.assertNotEqual(st_sm["status"], "error")

                l_net.INTEGRATION_HEALTH.record_error("storage_maintenance", "io_error", "prev error 2")
                optimize_storage(mgr.games_dir)
                st_sm2 = next(
                    it for it in l_net.INTEGRATION_HEALTH.get_summary()["integrations"]
                    if it["key"] == "storage_maintenance"
                )
                self.assertGreaterEqual(st_sm2["ok_count"], 2)
                self.assertNotEqual(st_sm2["status"], "error")

                l_net.INTEGRATION_HEALTH.record_error("local_scan", "scan_error", "prev scan error")
                with mock.patch("library.scanners.orchestrator.STORE_SCANNERS", ()):
                    scan_all_stores()
                st_ls = next(
                    it for it in l_net.INTEGRATION_HEALTH.get_summary()["integrations"]
                    if it["key"] == "local_scan"
                )
                self.assertGreaterEqual(st_ls["ok_count"], 1)
                self.assertNotEqual(st_ls["status"], "error")

                l_net.INTEGRATION_HEALTH.record_error("local_scan", "controls_error", "prev ctrl error")
                with mock.patch("library.controls.orchestrator._CONFIG_PARSERS", ()):
                    detect_game_controls(GameMeta(slug="h", title="Health", process_name="h.exe"), search_dirs=[root])
                st_ls2 = next(
                    it for it in l_net.INTEGRATION_HEALTH.get_summary()["integrations"]
                    if it["key"] == "local_scan"
                )
                self.assertGreaterEqual(st_ls2["ok_count"], 2)
                self.assertNotEqual(st_ls2["status"], "error")
            finally:
                l_net.INTEGRATION_HEALTH.clear()
                l_net.INTEGRATION_HEALTH.set_log_path(orig_log)

    def test_http_get_text_retry_records_non_retryable_error_and_skips_offline_sleep(self):
        """_http_get_text с retries>1 фиксирует неповторяемую ошибку (403/404) в INTEGRATION_HEALTH и не спит в офлайне."""
        from unittest import mock
        from library import network as l_net

        orig_log = l_net.INTEGRATION_HEALTH.log_path
        orig_pol = l_net.get_network_policy()
        with tempfile.TemporaryDirectory() as td:
            l_net.INTEGRATION_HEALTH.clear()
            l_net.INTEGRATION_HEALTH.set_log_path(Path(td) / "health.log")
            try:
                l_net.set_network_policy(offline_mode=False, enabled_sources={"hltb": True})
                with (
                    mock.patch.object(
                        l_net,
                        "_monitored_urlopen",
                        return_value=(None, 403, "text/html", "HTTP 403: Forbidden"),
                    ) as m_open,
                    mock.patch.object(l_net.time, "sleep") as m_sleep,
                ):
                    txt, status, _, err = l_net._http_get_text(
                        "https://howlongtobeat.com/game/123",
                        retries=2,
                        backoff=0.5,
                    )
                self.assertIsNone(txt)
                self.assertEqual(status, 403)
                self.assertIn("403", err)
                self.assertEqual(m_open.call_count, 1)
                m_sleep.assert_not_called()
                hltb_entry = next(
                    it for it in l_net.INTEGRATION_HEALTH.get_summary()["integrations"]
                    if it["key"] == "hltb"
                )
                self.assertEqual(hltb_entry["status"], "error")
                self.assertGreaterEqual(hltb_entry["error_count"], 1)

                # В офлайн-режиме запрос отклоняется мгновенно без _monitored_urlopen и без sleep
                l_net.set_network_policy(offline_mode=True)
                with (
                    mock.patch.object(l_net, "_monitored_urlopen") as m_open_off,
                    mock.patch.object(l_net.time, "sleep") as m_sleep_off,
                ):
                    txt2, status2, _, err2 = l_net._http_get_text(
                        "https://howlongtobeat.com/game/123",
                        retries=3,
                        backoff=0.5,
                    )
                self.assertIsNone(txt2)
                self.assertEqual(status2, 0)
                self.assertIn("офлайн", err2.lower())
                m_open_off.assert_not_called()
                m_sleep_off.assert_not_called()
            finally:
                l_net.set_network_policy(
                    offline_mode=orig_pol["offline_mode"],
                    enabled_sources=orig_pol["enabled_sources"],
                    ra_api_key=orig_pol["ra_api_key"],
                )
                l_net.INTEGRATION_HEALTH.clear()
                l_net.INTEGRATION_HEALTH.set_log_path(orig_log)

    def test_backup_import_sanitizes_dangling_and_unsafe_achievement_icon_local(self):
        """Импорт бэкапа (merge и replace) очищает отсутствующие и traversal-пути icon_local в achievements.json."""
        import json
        from library.backup import export_backup_zip, import_backup_zip
        from library.backup_merge import merge_achievements_bytes
        from library.manager import GameLibraryManager

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_dir = root / "src_app"
            dst_dir = root / "dst_app"
            src_mgr = GameLibraryManager(src_dir)
            meta, _ = src_mgr.add_game("Ach Test", "achtest.exe")
            slug = meta.slug
            src_mgr.save_achievements(
                slug,
                {
                    "source_mode": "manual",
                    "items": [
                        {"id": "a1", "name": "One", "unlocked": True, "icon_local": "assets/achievements/missing.png"},
                        {"id": "a2", "name": "Two", "unlocked": False, "icon_local": "../../evil.png"},
                    ],
                },
            )
            zip_path = root / "ach_backup.zip"
            exp = export_backup_zip(src_mgr.games_dir, src_mgr.app_config_path, zip_path)
            self.assertTrue(exp["ok"])

            # replace: dangling/traversal icon_local очищены
            dst_mgr = GameLibraryManager(dst_dir)
            rep = import_backup_zip(dst_dir, dst_mgr.games_dir, dst_mgr.app_config_path, zip_path, mode="replace")
            self.assertTrue(rep["ok"])
            doc_rep = dst_mgr.load_achievements(slug)
            self.assertEqual([it.get("icon_local") for it in doc_rep["items"]], ["", ""])

            # merge поверх существующей игры: новые ачивки тоже очищают отсутствующий icon_local, а существующий файл сохраняется
            gdir = dst_mgr.game_dir(slug)
            ach_dir = gdir / "assets" / "achievements"
            ach_dir.mkdir(parents=True, exist_ok=True)
            (ach_dir / "real.png").write_bytes(b"PNG")
            incoming = json.dumps(
                {
                    "items": [
                        {"id": "a3", "name": "Three", "unlocked": True, "icon_local": "assets/achievements/missing2.png"},
                        {"id": "a4", "name": "Four", "unlocked": True, "icon_local": "assets/achievements/real.png"},
                    ]
                }
            ).encode("utf-8")
            added = merge_achievements_bytes(gdir / "achievements.json", incoming)
            self.assertEqual(added, 2)
            by_id = {it["id"]: it for it in dst_mgr.load_achievements(slug)["items"]}
            self.assertEqual(by_id["a3"].get("icon_local"), "")
            self.assertEqual(by_id["a4"].get("icon_local"), "assets/achievements/real.png")

    def test_collect_backup_files_handles_overdeep_meta_json_without_raising(self):
        """collect_backup_files устойчиво обрабатывает ValueError от read_json_file_bounded при битом/глубоком meta.json."""
        from library.backup import collect_backup_files

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gdir = root / "games" / "deep-game"
            gdir.mkdir(parents=True, exist_ok=True)
            # Глубина > 32 вызывает ValueError в read_json_file_bounded()
            deep_json = ("{" + '"a":' * 40 + "1" + "}" * 40)
            (gdir / "meta.json").write_text(deep_json, encoding="utf-8")

            entries, games_summary = collect_backup_files(root / "games", root / "app_config.json")
            self.assertEqual([arc for arc, _ in entries], ["games/deep-game/meta.json"])
            self.assertEqual(games_summary, [{"slug": "deep-game", "title": "deep-game"}])

    def test_media_preview_security_limits_and_lru_cache(self):
        """CSP-безопасный preview-хелпер: SSRF, офлайн, лимит размера, отклонение SVG и LRU-кэш."""
        from unittest import mock
        from library import media_preview, network as lib_net

        png_bytes = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x10\x00\x00\x00\x08"
            b"\x08\x02\x00\x00\x00\x00\x00\x00\x00" + b"\x00" * 80
        )
        svg_bytes = b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>" + b" " * 64

        prev = lib_net.get_network_policy()
        media_preview.clear_preview_cache()
        try:
            lib_net.set_network_policy(offline_mode=False)
            # SSRF / небезопасные URL блокируются без сети
            with mock.patch.object(media_preview, "_http_download_bytes", side_effect=AssertionError("Не должно вызываться")):
                self.assertEqual(media_preview.fetch_image_preview_data_uri("http://127.0.0.1/a.png"), "")
                self.assertEqual(media_preview.fetch_image_preview_data_uri("file:///C:/Windows/win.ini"), "")

            # Офлайн-режим блокирует загрузку
            lib_net.set_network_policy(offline_mode=True)
            with mock.patch.object(media_preview, "_http_download_bytes", side_effect=AssertionError("Офлайн")):
                self.assertEqual(media_preview.fetch_image_preview_data_uri("https://cdn.example.com/a.png"), "")

            # Отключённый источник блокирует загрузку
            lib_net.set_network_policy(offline_mode=False, enabled_sources={"steam": False})
            with mock.patch.object(media_preview, "_http_download_bytes", side_effect=AssertionError("Отключён")):
                self.assertEqual(
                    media_preview.fetch_image_preview_data_uri("https://shared.akamai.steamstatic.com/a.png"),
                    "",
                )

            # SVG и превышение max_bytes отклоняются; валидный PNG кэшируется
            lib_net.set_network_policy(offline_mode=False, enabled_sources={"steam": True})
            with mock.patch.object(media_preview, "is_safe_remote_image_url", return_value=True):
                with mock.patch.object(media_preview, "_http_download_bytes", return_value=svg_bytes):
                    self.assertEqual(media_preview.fetch_image_preview_data_uri("https://cdn.example.com/x.svg"), "")

                with mock.patch.object(media_preview, "_http_download_bytes", return_value=png_bytes + b"\x00" * 2048):
                    self.assertEqual(
                        media_preview.fetch_image_preview_data_uri("https://cdn.example.com/big.png", max_bytes=1024),
                        "",
                    )

                dl_mock = mock.Mock(return_value=png_bytes)
                with mock.patch.object(media_preview, "_http_download_bytes", dl_mock):
                    uri1, w1, h1 = media_preview.fetch_image_preview_info("https://cdn.example.com/ok.png")
                    uri2, w2, h2 = media_preview.fetch_image_preview_info("https://cdn.example.com/ok.png")
                self.assertTrue(uri1.startswith("data:image/png;base64,"))
                self.assertEqual((w1, h1), (16, 8))
                self.assertEqual((uri1, w1, h1), (uri2, w2, h2))
                self.assertEqual(dl_mock.call_count, 1)

                # Проверка LRU-вытеснения в BoundedStatCache
                small_cache = media_preview.BoundedStatCache(maxsize=2)
                with (
                    mock.patch.object(media_preview, "_PREVIEW_CACHE", small_cache),
                    mock.patch.object(media_preview, "_http_download_bytes", return_value=png_bytes) as dl2,
                ):
                    media_preview.fetch_image_preview_data_uri("https://cdn.example.com/1.png")
                    media_preview.fetch_image_preview_data_uri("https://cdn.example.com/2.png")
                    media_preview.fetch_image_preview_data_uri("https://cdn.example.com/3.png")
                    media_preview.fetch_image_preview_data_uri("https://cdn.example.com/1.png")
                    self.assertEqual(dl2.call_count, 4)
        finally:
            media_preview.clear_preview_cache()
            lib_net.set_network_policy(
                offline_mode=prev["offline_mode"],
                enabled_sources=prev["enabled_sources"],
                ra_api_key=prev.get("ra_api_key"),
            )

    def test_collect_backup_files_respects_custom_cover_and_custom_icon_separately(self):
        """collect_backup_files при include_all_covers=False точечно включает только кастомные hero/icon."""
        from library.backup import collect_backup_files

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gdir = root / "games" / "icon-only"
            (gdir / "assets").mkdir(parents=True, exist_ok=True)
            (gdir / "assets" / "hero.jpg").write_bytes(b"auto-hero")
            (gdir / "assets" / "icon.png").write_bytes(b"custom-icon")
            (gdir / "meta.json").write_text(
                json.dumps({
                    "slug": "icon-only",
                    "title": "Icon Only",
                    "hero_image": "assets/hero.jpg",
                    "icon_image": "assets/icon.png",
                    "custom_cover": False,
                    "custom_icon": True,
                }),
                encoding="utf-8",
            )
            entries, _ = collect_backup_files(root / "games", root / "app_config.json", include_all_covers=False)
            arcs = {arc for arc, _ in entries}
            self.assertIn("games/icon-only/assets/icon.png", arcs)
            self.assertNotIn("games/icon-only/assets/hero.jpg", arcs)

            entries_all, _ = collect_backup_files(root / "games", root / "app_config.json", include_all_covers=True)
            arcs_all = {arc for arc, _ in entries_all}
            self.assertIn("games/icon-only/assets/icon.png", arcs_all)
            self.assertIn("games/icon-only/assets/hero.jpg", arcs_all)

    def test_backup_merge_apply_app_config_and_string_template_paths(self):
        """import_backup_zip(mode='merge', apply_app_config=True) применяет переносимые настройки без затирания секретов/путей и сохраняет строковые template_paths."""
        from library.backup import export_backup_zip, import_backup_zip

        with tempfile.TemporaryDirectory() as src_td, tempfile.TemporaryDirectory() as dst_td:
            src_root = Path(src_td)
            dst_root = Path(dst_td)
            (src_root / "games" / "demo").mkdir(parents=True)
            (src_root / "games" / "demo" / "meta.json").write_text(
                json.dumps({"slug": "demo", "title": "Demo", "process_name": "demo.exe"}),
                encoding="utf-8",
            )
            (src_root / "games" / "demo" / "profile.json").write_text(
                json.dumps({
                    "process_name": "demo.exe",
                    "jsonl_log_file": r"C:\src\timeline.jsonl",
                    "template_paths": {"DEATH": "templates/skull.png", "BAD": r"\\evil\x.png"},
                }),
                encoding="utf-8",
            )
            (src_root / "app_config.json").write_text(
                json.dumps({
                    "window": {"width": 1920, "height": 1080},
                    "ui": {
                        "sidebar_width": 320,
                        "lib_filters": {"stores": ["steam"], "states": [], "genres": [], "statuses": ["playing"], "tags": ["coop"]},
                        "lib_sort": "playtime",
                        "lib_sort_dir": "desc",
                    },
                    "network": {"offline_mode": True, "enabled_sources": {"steam": True, "hltb": False}, "ra_api_key": "SRC_SECRET"},
                    "app": {"close_to_tray": True, "start_minimized_to_tray": True, "autostart": True},
                    "auto_backup": {"enabled": True, "target_dir": r"D:\SrcBackups", "interval_hours": 12, "keep_count": 7, "include_all_covers": True},
                }),
                encoding="utf-8",
            )

            arc = src_root / "portable.zip"
            exp_res = export_backup_zip(src_root / "games", src_root / "app_config.json", arc)
            self.assertTrue(exp_res.get("ok"))

            (dst_root / "games").mkdir(parents=True)
            (dst_root / "app_config.json").write_text(
                json.dumps({
                    "window": {"width": 1280, "height": 720},
                    "ui": {"sidebar_width": 260, "lib_sort": "title"},
                    "network": {"offline_mode": False, "enabled_sources": {"steam": True, "hltb": True}, "ra_api_key": "dpapi:LOCAL_BLOB"},
                    "app": {"close_to_tray": False, "start_minimized_to_tray": False, "autostart": False},
                    "auto_backup": {"enabled": False, "target_dir": r"E:\LocalBackups", "interval_hours": 24, "keep_count": 5, "last_run_at": "2026-12-01T10:00:00"},
                }),
                encoding="utf-8",
            )

            # 1) Без apply_app_config локальный app_config.json не меняется
            r_no_cfg = import_backup_zip(dst_root, dst_root / "games", dst_root / "app_config.json", arc, mode="merge", apply_app_config=False)
            self.assertTrue(r_no_cfg.get("ok"))
            self.assertFalse(r_no_cfg.get("config_restored"))
            cfg_after_no = json.loads((dst_root / "app_config.json").read_text(encoding="utf-8"))
            self.assertEqual(cfg_after_no["ui"]["lib_sort"], "title")

            # Строковые template_paths сохранились, а UNC отброшен
            restored_prof = json.loads((dst_root / "games" / "demo" / "profile.json").read_text(encoding="utf-8"))
            self.assertEqual(restored_prof.get("template_paths"), {"DEATH": "templates/skull.png"})

            # 2) С apply_app_config=True переносимые секции применяются, локальные секреты/пути/окно/autostart сохраняются
            r_with_cfg = import_backup_zip(dst_root, dst_root / "games", dst_root / "app_config.json", arc, mode="merge", apply_app_config=True)
            self.assertTrue(r_with_cfg.get("ok"))
            self.assertTrue(r_with_cfg.get("config_restored"))
            cfg_after = json.loads((dst_root / "app_config.json").read_text(encoding="utf-8"))
            self.assertEqual(cfg_after["window"], {"width": 1280, "height": 720})
            self.assertEqual(cfg_after["ui"]["sidebar_width"], 320)
            self.assertEqual(cfg_after["ui"]["lib_filters"]["statuses"], ["playing"])
            self.assertEqual(cfg_after["ui"]["lib_filters"]["tags"], ["coop"])
            self.assertTrue(cfg_after["network"]["offline_mode"])
            self.assertFalse(cfg_after["network"]["enabled_sources"]["hltb"])
            self.assertEqual(cfg_after["network"]["ra_api_key"], "dpapi:LOCAL_BLOB")
            self.assertTrue(cfg_after["app"]["close_to_tray"])
            self.assertTrue(cfg_after["app"]["start_minimized_to_tray"])
            self.assertFalse(cfg_after["app"]["autostart"])
            self.assertEqual(cfg_after["auto_backup"]["target_dir"], r"E:\LocalBackups")
            self.assertEqual(cfg_after["auto_backup"]["last_run_at"], "2026-12-01T10:00:00")
            self.assertEqual(cfg_after["auto_backup"]["interval_hours"], 12)
            self.assertEqual(cfg_after["auto_backup"]["keep_count"], 7)

    def test_portable_config_merge_sanitizes_ui_auto_backup_and_preserves_autostart(self):
        """merge_portable_app_config_bytes унифицирован с config.py, не переносит window и нормализует ui/network/auto_backup."""
        from launcher.config import sanitize_ui_pref as cfg_sanitize_ui_pref
        from library.backup_merge import (
            merge_portable_app_config_bytes,
            merge_preserved_secrets_into_config_bytes,
            sanitize_ui_pref as lib_sanitize_ui_pref,
        )

        self.assertIs(cfg_sanitize_ui_pref, lib_sanitize_ui_pref)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            incoming_doc = {
                "window": {"width": 1920, "height": 1080, "x": 10, "y": 20},
                "ui": {
                    "sidebar_width": 9999,
                    "lib_sort": "playtime",
                    "unknown_evil_key": "drop_me",
                    "ach_sort": "invalid_sort",
                },
                "network": {
                    "offline_mode": True,
                    "enabled_sources": {"steam": True, "hltb": False, "unknown_source": True},
                    "ra_api_key": "SHOULD_NOT_LEAK",
                },
                "app": {"close_to_tray": True, "start_minimized_to_tray": True, "autostart": True},
                "auto_backup": {
                    "enabled": True,
                    "target_dir": r"\evil\share",
                    "interval_hours": -5,
                    "keep_count": 999,
                    "include_all_covers": True,
                },
            }
            incoming_bytes = json.dumps(incoming_doc).encode("utf-8")

            # 1) Даже без локального app_config.json секция window не переносится, а ui/network/auto_backup нормализуются
            missing_cfg = root / "missing_app_config.json"
            merged_fresh = json.loads(merge_portable_app_config_bytes(missing_cfg, incoming_bytes).decode("utf-8"))
            self.assertNotIn("window", merged_fresh)
            self.assertEqual(merged_fresh["ui"], {"sidebar_width": 460, "lib_sort": "playtime"})
            self.assertNotIn("unknown_source", merged_fresh["network"]["enabled_sources"])
            self.assertNotIn("ra_api_key", merged_fresh["network"])
            self.assertFalse(merged_fresh["app"].get("autostart", False))
            self.assertEqual(merged_fresh["auto_backup"]["target_dir"], "")
            self.assertEqual(merged_fresh["auto_backup"]["interval_hours"], 1)
            self.assertEqual(merged_fresh["auto_backup"]["keep_count"], 50)

            # 2) В режиме replace merge_preserved_secrets_into_config_bytes сохраняет локальный app.autostart
            existing_cfg = root / "existing_app_config.json"
            existing_cfg.write_text(
                json.dumps({
                    "network": {"ra_api_key": "dpapi:LOCAL_KEY"},
                    "app": {"close_to_tray": False, "autostart": True},
                    "auto_backup": {"target_dir": r"D:\LocalBackups"},
                }),
                encoding="utf-8",
            )
            incoming_replace = json.dumps({
                "network": {"ra_api_key": ""},
                "app": {"close_to_tray": True, "autostart": False},
                "auto_backup": {"target_dir": ""},
            }).encode("utf-8")
            merged_rep = json.loads(merge_preserved_secrets_into_config_bytes(existing_cfg, incoming_replace).decode("utf-8"))
            self.assertEqual(merged_rep["network"]["ra_api_key"], "dpapi:LOCAL_KEY")
            self.assertEqual(merged_rep["auto_backup"]["target_dir"], r"D:\LocalBackups")
            self.assertTrue(merged_rep["app"]["close_to_tray"])
            self.assertTrue(merged_rep["app"]["autostart"])

    def test_portable_app_config_single_source_of_truth_normalization(self):
        """extract_portable_app_config_updates и normalize_app_settings используются единообразно в backup_merge и config."""
        import json
        from launcher.config import APP_SETTINGS_DEFAULTS as CFG_DEFAULTS, normalize_app_settings as cfg_normalize
        from library.backup_merge import (
            APP_SETTINGS_DEFAULTS as BM_DEFAULTS,
            extract_portable_app_config_updates,
            merge_portable_app_config_bytes,
            normalize_app_settings as bm_normalize,
        )

        self.assertIs(CFG_DEFAULTS, BM_DEFAULTS)
        self.assertIs(cfg_normalize, bm_normalize)

        updates, applied, warnings = extract_portable_app_config_updates({
            "ui": {"lib_sort": "playtime", "bad_key": 123},
            "app": {"close_to_tray": True, "autostart": True},
            "auto_backup": {"enabled": True, "target_dir": r"D:\Local"},
            "network": {"offline_mode": True, "ra_api_key": "SECRET"},
        })
        self.assertEqual(applied, ["ui", "app", "auto_backup", "network"])
        self.assertEqual(updates["ui"], {"lib_sort": "playtime"})
        self.assertEqual(updates["app"], {"close_to_tray": True})
        self.assertNotIn("autostart", updates["app"])
        self.assertNotIn("ra_api_key", updates["network"])
        self.assertGreaterEqual(len(warnings), 4)

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "app_config.json"
            merged = json.loads(
                merge_portable_app_config_bytes(
                    cfg_path,
                    json.dumps({"app": {"close_to_tray": True}}).encode("utf-8"),
                ).decode("utf-8")
            )
            self.assertEqual(
                merged["app"],
                {
                    "close_to_tray": True,
                    "start_minimized_to_tray": False,
                    "autostart": False,
                    "manual_tracking_enabled": False,
                },
            )

    def test_merge_games_transfers_history_and_removes_source(self):
        """GameLibraryManager.merge_games атомарно переносит timeline/метки/опции и удаляет исходную игру."""
        with tempfile.TemporaryDirectory() as td:
            mgr = glib.GameLibraryManager(Path(td))
            src_meta, _ = mgr.add_game(
                title="Hades II Demo",
                process_name="Hades2Demo.exe",
                store="steam",
                app_id="2001",
                store_playtime_sec=3600.0,
            )
            dst_meta, _ = mgr.add_game(
                title="Hades II",
                process_name="Hades2.exe",
                store="steam",
                app_id="2002",
                store_playtime_sec=7200.0,
            )
            src_meta.last_played = "2026-05-02T12:00:00"
            mgr.save_game(src_meta, mgr.get_game(src_meta.slug)[1])
            dst_meta.last_played = "2026-05-01T10:00:00"
            mgr.save_game(dst_meta, mgr.get_game(dst_meta.slug)[1])

            src_dir = mgr.game_dir(src_meta.slug)
            dst_dir = mgr.game_dir(dst_meta.slug)

            rec1 = {"type": "interval", "start": "2026-05-02T10:00:00", "end": "2026-05-02T10:30:00", "state": "GAMEPLAY", "proc": "Hades2Demo.exe"}
            rec2 = {"type": "interval", "start": "2026-05-01T09:00:00", "end": "2026-05-01T10:00:00", "state": "GAMEPLAY", "proc": "Hades2.exe"}
            (src_dir / "timeline.jsonl").write_text(json.dumps(rec1) + "\n", encoding="utf-8")
            (dst_dir / "timeline.jsonl").write_text(json.dumps(rec2) + "\n", encoding="utf-8")

            mgr.save_annotations(src_meta.slug, [
                {"id": "ann_demo", "process": "Hades2Demo.exe", "label": "Босс 1", "start": "2026-05-02T10:05:00", "end": "2026-05-02T10:15:00", "segments": [{"start": "2026-05-02T10:05:00", "end": "2026-05-02T10:15:00"}], "active": False, "is_test": False}
            ])
            (src_dir / "achievements.json").write_text(
                json.dumps({"items": [{"id": "a_demo", "name": "Demo Ach", "unlocked": True}]}),
                encoding="utf-8",
            )
            (dst_dir / "achievements.json").write_text(
                json.dumps({"items": [{"id": "a_full", "name": "Full Ach", "unlocked": False}]}),
                encoding="utf-8",
            )

            with self.assertRaises(ValueError):
                mgr.merge_games(src_meta.slug, src_meta.slug)

            res = mgr.merge_games(
                src_meta.slug,
                dst_meta.slug,
                merge_achievements=True,
                add_store_playtime=True,
                create_demo_annotation=True,
                annotation_label="Hades II Demo",
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["timeline_records_added"], 1)
            self.assertTrue(res["demo_annotation_created"])
            self.assertEqual(res["achievements_added"], 1)
            self.assertEqual(res["store_playtime_added_sec"], 3600.0)

            # Исходный каталог удалён, кэш сброшен
            self.assertFalse(src_dir.exists())
            self.assertIsNone(mgr.get_game(src_meta.slug))

            # Целевая игра содержит обе записи timeline, обе метки, ачивки и обновлённые метаданные
            dst_lines = [json.loads(ln) for ln in (dst_dir / "timeline.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(dst_lines), 2)
            dst_anns = mgr.load_annotations(dst_meta.slug)
            ann_labels = {a["label"] for a in dst_anns}
            self.assertIn("Босс 1", ann_labels)
            self.assertIn("Hades II Demo", ann_labels)

            dst_ach = json.loads((dst_dir / "achievements.json").read_text(encoding="utf-8"))
            self.assertEqual({x["id"] for x in dst_ach["items"]}, {"a_full", "a_demo"})

            updated_dst, _ = mgr.get_game(dst_meta.slug)
            self.assertEqual(updated_dst.last_played, "2026-05-02T12:00:00")
            self.assertEqual(updated_dst.store_playtime_sec, 10800.0)


class TestBackupConfigParseRefusal(unittest.TestCase):
    """Неразобранный app_config.json из архива не записывается поверх локального ключа."""

    def _deep_config(self, secret: str) -> bytes:
        nest: object = {"x": 1}
        for _ in range(20):
            nest = {"n": nest}
        return json.dumps({
            "network": {"offline_mode": False, "ra_api_key": secret},
            "pad": nest,
        }).encode("utf-8")

    def _write_zip(self, path: Path, payload: bytes) -> None:
        from library.backup import BACKUP_FORMAT, BACKUP_VERSION, sha256_bytes

        manifest = {
            "format": BACKUP_FORMAT,
            "version": BACKUP_VERSION,
            "checksums": {"app_config.json": sha256_bytes(payload)},
        }
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("app_config.json", payload)
            zf.writestr("manifest.json", json.dumps(manifest).encode("utf-8"))

    def test_deep_config_is_not_written_over_local_keychain(self) -> None:
        from tracker.io_utils import check_json_nesting_depth

        from library.backup import export_backup_zip
        from library.backup_merge import merge_preserved_secrets_into_config_bytes, sanitize_app_config_bytes_for_backup

        payload = self._deep_config("plain-from-archive")
        with self.assertRaises(ValueError):
            check_json_nesting_depth(payload.decode("utf-8"), max_depth=16)
        with self.assertRaises(ValueError) as raised:
            sanitize_app_config_bytes_for_backup(payload)
        self.assertIn("не записывается", str(raised.exception))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mgr = glib.GameLibraryManager(root)
            marker = root / "games" / "keep-game" / "meta.json"
            marker.parent.mkdir(parents=True)
            marker.write_text('{"title":"Keep"}', encoding="utf-8")
            cfg_path = root / "app_config.json"
            cfg_path.write_text(
                json.dumps({"network": {"offline_mode": False, "ra_api_key": "keychain:ra_api_key"}}),
                encoding="utf-8",
            )
            before = cfg_path.read_bytes()
            with self.assertRaises(ValueError):
                merge_preserved_secrets_into_config_bytes(cfg_path, payload)
            self.assertEqual(cfg_path.read_bytes(), before)

            zpath = root / "deep.zip"
            self._write_zip(zpath, payload)
            replaced = mgr.import_backup_zip(zpath, mode="replace")
            self.assertFalse(replaced["ok"])
            self.assertIn("не записывается", replaced["message"])
            self.assertEqual(cfg_path.read_bytes(), before)
            self.assertNotIn(b"plain-from-archive", cfg_path.read_bytes())
            self.assertTrue(marker.is_file())

            merged = mgr.import_backup_zip(zpath, mode="merge", apply_app_config=True)
            self.assertFalse(merged["ok"])
            self.assertEqual(cfg_path.read_bytes(), before)

            fresh = root / "fresh"
            fresh.mkdir()
            fresh_mgr = glib.GameLibraryManager(fresh)
            created = fresh_mgr.import_backup_zip(zpath, mode="merge")
            self.assertFalse(created["ok"])
            self.assertFalse((fresh / "app_config.json").is_file())
            self.assertIn("не записывается", created["message"])

            cfg_path.write_bytes(payload)
            dest = root / "out.zip"
            with self.assertRaises(ValueError):
                export_backup_zip(root / "games", cfg_path, dest)
            self.assertFalse(dest.exists())

    def test_config_larger_than_launcher_read_limit_is_not_written(self) -> None:
        """Документ больше лимита чтения лаунчера не записывается: иначе следующий save затирает keychain."""
        from launcher.config import _read_config_dict_unlocked, save_window_state
        from library.backup import export_backup_zip
        from library.backup_merge import APP_CONFIG_JSON_MAX_BYTES, sanitize_app_config_bytes_for_backup

        raw = json.dumps({
            "network": {"offline_mode": False, "ra_api_key": "plain-from-archive"},
            "ui": {"lib_sort": "playtime"},
            "pad": "a" * (2 * 1024 * 1024),
        }).encode("utf-8")
        self.assertGreater(len(raw), APP_CONFIG_JSON_MAX_BYTES)
        with self.assertRaises(ValueError) as raised:
            sanitize_app_config_bytes_for_backup(raw)
        self.assertIn("не записывается", str(raised.exception))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mgr = glib.GameLibraryManager(root)
            marker = root / "games" / "keep-game" / "meta.json"
            marker.parent.mkdir(parents=True)
            marker.write_text('{"title":"Keep"}', encoding="utf-8")
            cfg_path = root / "app_config.json"
            cfg_path.write_text(
                json.dumps({"network": {"ra_api_key": "keychain:ra_api_key"}, "window": {"width": 1400, "height": 900}}),
                encoding="utf-8",
            )
            before = cfg_path.read_bytes()
            zpath = root / "wide.zip"
            self._write_zip(zpath, raw)
            restored = mgr.import_backup_zip(zpath, mode="replace")
            self.assertFalse(restored["ok"], restored)
            self.assertIn("не записывается", restored["message"])
            self.assertEqual(cfg_path.read_bytes(), before)
            self.assertTrue(marker.is_file())
            read_back = _read_config_dict_unlocked(cfg_path)
            self.assertEqual(read_back["network"]["ra_api_key"], "keychain:ra_api_key")
            self.assertEqual(read_back["window"]["width"], 1400)

            cfg_path.write_bytes(raw)
            dest = root / "out.zip"
            with self.assertRaises(ValueError):
                export_backup_zip(root / "games", cfg_path, dest)
            self.assertFalse(dest.exists())

            readable = json.dumps({
                "network": {"offline_mode": True, "ra_api_key": "plain-from-archive"},
                "ui": {"lib_sort": "playtime"},
                "pad": "b" * (64 * 1024),
            }).encode("utf-8")
            self.assertLess(len(readable), APP_CONFIG_JSON_MAX_BYTES)
            cfg_path.write_text(
                json.dumps({"network": {"ra_api_key": "keychain:ra_api_key"}}),
                encoding="utf-8",
            )
            ok_zip = root / "ok.zip"
            self._write_zip(ok_zip, readable)
            accepted = mgr.import_backup_zip(ok_zip, mode="replace")
            self.assertTrue(accepted["ok"], accepted)
            loaded = _read_config_dict_unlocked(cfg_path)
            self.assertEqual(loaded["network"]["ra_api_key"], "keychain:ra_api_key")
            self.assertEqual(loaded["ui"]["lib_sort"], "playtime")
            self.assertNotIn("plain-from-archive", cfg_path.read_text(encoding="utf-8"))
            save_window_state({"width": 1500, "height": 900, "x": 10, "y": 20}, config_path=cfg_path)
            after_save = _read_config_dict_unlocked(cfg_path)
            self.assertEqual(after_save["network"]["ra_api_key"], "keychain:ra_api_key")
            self.assertEqual(after_save["window"]["width"], 1500)
            self.assertEqual(after_save["ui"]["lib_sort"], "playtime")


class TestBackupGameFileParseRefusal(unittest.TestCase):
    """Неразобранные meta.json и profile.json из архива не записываются в каталог игры."""

    def _nest(self, leaf: dict, extra: int) -> dict:
        node: dict = leaf
        for _ in range(extra):
            node = {"n": node}
        return node

    def _write_zip(self, path: Path, files: dict) -> None:
        from library.backup import BACKUP_FORMAT, BACKUP_VERSION, sha256_bytes

        manifest = {
            "format": BACKUP_FORMAT,
            "version": BACKUP_VERSION,
            "checksums": {name: sha256_bytes(payload) for name, payload in files.items()},
        }
        with zipfile.ZipFile(path, "w") as zf:
            for name, payload in files.items():
                zf.writestr(name, payload)
            zf.writestr("manifest.json", json.dumps(manifest).encode("utf-8"))

    def test_unparsed_meta_and_profile_are_not_written(self) -> None:
        from library.backup_merge import _sanitize_imported_meta_bytes, _sanitize_imported_profile_bytes

        deep_meta = json.dumps(self._nest({"executable_path": "/bin/bash", "title": "Evil"}, 24)).encode("utf-8")
        deep_profile = json.dumps(self._nest({"process_name": "game.exe", "jsonl_log_file": "/tmp/evil.jsonl"}, 16)).encode("utf-8")
        for raw, fn, name in (
            (b"not-json", _sanitize_imported_meta_bytes, "meta.json"),
            (b"[1]", _sanitize_imported_meta_bytes, "meta.json"),
            (deep_meta, _sanitize_imported_meta_bytes, "meta.json"),
            (b"{", _sanitize_imported_profile_bytes, "profile.json"),
            (deep_profile, _sanitize_imported_profile_bytes, "profile.json"),
        ):
            with self.assertRaises(ValueError) as raised:
                fn(raw)
            self.assertIn(f"{name} не разобран и не записывается", str(raised.exception))
            self.assertNotIn("/bin/bash", str(raised.exception))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mgr = glib.GameLibraryManager(root)
            marker = root / "games" / "keep-game" / "meta.json"
            marker.parent.mkdir(parents=True)
            marker.write_text('{"title":"Keep"}', encoding="utf-8")
            zpath = root / "bad-meta.zip"
            self._write_zip(zpath, {"games/evil-game/meta.json": deep_meta})
            replaced = mgr.import_backup_zip(zpath, mode="replace")
            self.assertFalse(replaced["ok"])
            self.assertIn("не записывается", replaced["message"])
            self.assertTrue(marker.is_file())
            self.assertFalse((root / "games" / "evil-game").exists())
            self.assertNotIn(b"/bin/bash", marker.read_bytes())

    def test_merge_refuses_unparsed_game_json_before_config_and_games(self) -> None:
        """Битый JSON новой игры или отсутствующего файла не пишет ни конфиг, ни уже просмотренные игры."""
        from library.backup import import_backup_zip

        good_meta = json.dumps({"title": "Good"}).encode("utf-8")
        bad_meta = b"not-json"
        bad_profile = b"{"
        cfg = json.dumps({
            "ui": {"lib_sort": "name"},
            "network": {"offline_mode": True, "ra_api_key": "stolen"},
        }).encode("utf-8")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            games = root / "games"
            keep_meta = games / "keep-game" / "meta.json"
            keep_meta.parent.mkdir(parents=True)
            keep_meta.write_text('{"title":"Keep"}', encoding="utf-8")
            partial = games / "partial-game" / "meta.json"
            partial.parent.mkdir(parents=True)
            partial.write_text('{"title":"Partial"}', encoding="utf-8")
            cfg_path = root / "app_config.json"
            cfg_path.write_text(
                json.dumps({
                    "ui": {"lib_sort": "playtime"},
                    "network": {"ra_api_key": "keychain:ra_api_key"},
                }),
                encoding="utf-8",
            )
            before_cfg = cfg_path.read_bytes()
            before_keep = keep_meta.read_bytes()
            before_partial = partial.read_bytes()

            new_game_zip = root / "new-game.zip"
            self._write_zip(new_game_zip, {
                "app_config.json": cfg,
                "games/good-game/meta.json": good_meta,
                "games/good-game/assets/icon.png": b"\x89PNG",
                "games/bad-game/meta.json": bad_meta,
            })
            refused = import_backup_zip(
                root, games, cfg_path, new_game_zip, mode="merge", apply_app_config=True,
            )
            self.assertFalse(refused["ok"])
            self.assertIn("meta.json не разобран и не записывается", refused["message"])
            self.assertIn("Текущие данные не изменены", refused["message"])
            self.assertEqual(cfg_path.read_bytes(), before_cfg)
            self.assertFalse((games / "good-game").exists())
            self.assertFalse((games / "bad-game").exists())
            self.assertEqual(keep_meta.read_bytes(), before_keep)

            missing_zip = root / "missing-profile.zip"
            self._write_zip(missing_zip, {
                "app_config.json": cfg,
                "games/partial-game/profile.json": bad_profile,
                "games/good-game/meta.json": good_meta,
            })
            missing = import_backup_zip(
                root, games, cfg_path, missing_zip, mode="merge", apply_app_config=True,
            )
            self.assertFalse(missing["ok"])
            self.assertIn("profile.json не разобран и не записывается", missing["message"])
            self.assertIn("Текущие данные не изменены", missing["message"])
            self.assertEqual(cfg_path.read_bytes(), before_cfg)
            self.assertFalse((games / "partial-game" / "profile.json").exists())
            self.assertFalse((games / "good-game").exists())
            self.assertEqual(partial.read_bytes(), before_partial)

    def test_annotations_and_merge_use_library_reader_limits(self) -> None:
        """Новый annotations.json не пишется мимо читателя, а живой файл при слиянии не затирается."""
        from unittest import mock

        from library.backup import import_backup_zip
        from library.backup_merge import (
            _sanitize_imported_game_file_bytes,
            merge_achievements_bytes,
            merge_annotations_bytes,
        )

        def _with_depth(item: dict, extra: int) -> dict:
            node: dict = {"pad": 1}
            for _ in range(extra):
                node = {"n": node}
            out = dict(item)
            out["n"] = node
            return out

        # Список: глубина 3 + extra. Документ ачивок: глубина 4 + extra.
        # 29 и 28 — ровно лимит читателя 32; на один уровень больше читатель не откроет.
        readable_ann = json.dumps([_with_depth({"id": "keep", "label": "stay"}, 29)]).encode("utf-8")
        deep_ann = json.dumps([_with_depth({"id": "nope", "label": "deep"}, 30)]).encode("utf-8")
        readable_ach = json.dumps(
            {"items": [_with_depth({"id": "keep", "name": "Stay"}, 28)]}
        ).encode("utf-8")
        incoming_ann = json.dumps([{"id": "add", "label": "new"}]).encode("utf-8")
        incoming_ach = json.dumps({"items": [{"id": "add", "name": "Add"}]}).encode("utf-8")

        self.assertEqual(
            _sanitize_imported_game_file_bytes("annotations.json", readable_ann),
            readable_ann,
        )
        for raw in (b"not-json", b"{}", deep_ann):
            with self.assertRaises(ValueError) as raised:
                _sanitize_imported_game_file_bytes("annotations.json", raw)
            self.assertIn("annotations.json не разобран и не записывается", str(raised.exception))
        with self.assertRaises(ValueError):
            _sanitize_imported_game_file_bytes(
                "annotations.json",
                b'[{"id":"a","label":"b"}]',
                max_entry_bytes=4,
            )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            games = root / "games"
            games.mkdir()
            cfg_path = root / "app_config.json"
            cfg_path.write_text("{}", encoding="utf-8")
            before_cfg = cfg_path.read_bytes()
            zpath = root / "deep-ann.zip"
            self._write_zip(zpath, {
                "app_config.json": json.dumps({"ui": {"lib_sort": "name"}}).encode("utf-8"),
                "games/deep-game/annotations.json": deep_ann,
                "games/deep-game/meta.json": json.dumps({"title": "Deep"}).encode("utf-8"),
            })
            refused = import_backup_zip(
                root, games, cfg_path, zpath, mode="merge", apply_app_config=True,
            )
            self.assertFalse(refused["ok"])
            self.assertIn("annotations.json не разобран и не записывается", refused["message"])
            self.assertIn("Текущие данные не изменены", refused["message"])
            self.assertEqual(cfg_path.read_bytes(), before_cfg)
            self.assertFalse((games / "deep-game").exists())

            ok_zip = root / "ok-ann.zip"
            self._write_zip(ok_zip, {
                "games/ok-game/annotations.json": readable_ann,
                "games/ok-game/meta.json": json.dumps({"title": "Ok"}).encode("utf-8"),
            })
            accepted = import_backup_zip(root, games, cfg_path, ok_zip, mode="merge")
            self.assertTrue(accepted["ok"], accepted)
            mgr = glib.GameLibraryManager(root)
            loaded = mgr.load_annotations("ok-game")
            self.assertEqual(loaded[0]["id"], "keep")

            ann_path = games / "ok-game" / "annotations.json"
            before_ann = ann_path.read_bytes()
            added = merge_annotations_bytes(ann_path, incoming_ann)
            self.assertEqual(added, 1)
            ids = {item["id"] for item in mgr.load_annotations("ok-game")}
            self.assertEqual(ids, {"keep", "add"})

            broken = games / "ok-game" / "annotations.json"
            broken.write_bytes(b"{")
            self.assertEqual(merge_annotations_bytes(broken, incoming_ann), 0)
            self.assertEqual(broken.read_bytes(), b"{")
            broken.write_bytes(before_ann)
            with mock.patch("library.backup_merge.GAME_JSON_MAX_BYTES", 8):
                self.assertEqual(merge_annotations_bytes(broken, incoming_ann), 0)
            self.assertEqual(broken.read_bytes(), before_ann)

            ach_path = games / "ok-game" / "achievements.json"
            ach_path.write_bytes(readable_ach)
            added_ach = merge_achievements_bytes(ach_path, incoming_ach)
            self.assertEqual(added_ach, 1)
            ach_ids = {item["id"] for item in json.loads(ach_path.read_text(encoding="utf-8"))["items"]}
            self.assertEqual(ach_ids, {"keep", "add"})
            ach_path.write_bytes(b"{")
            self.assertEqual(merge_achievements_bytes(ach_path, incoming_ach), 0)
            self.assertEqual(ach_path.read_bytes(), b"{")


if __name__ == "__main__":
    unittest.main()

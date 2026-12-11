"""Тесты сетевой политики, здоровья интеграций и резервного копирования (library/network.py, library/backup.py)."""

from __future__ import annotations

import json
import tempfile
import unittest
import urllib.request
import warnings
import zipfile
from pathlib import Path

from tests.helpers import BASE_DIR, NetworkPolicyTestCase, glib, gtt, load_launcher_module, make_sample_game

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
            rec = {"type": "interval", "start": "2026-01-01T10:00:00", "end": "2026-01-01T10:10:00", "state": "PLAYING", "proc": "game.exe"}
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

    def test_stage3_library_modules_secret_sanitization_and_backup_merge(self):
        """Этап 3: пакет library/, санитизация секретов в логах/бэкапе, дубликаты ZIP, merge ачивок и restore_backup_zip."""
        import io
        import zipfile
        import library
        import library.backup as lib_backup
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


if __name__ == "__main__":
    unittest.main()

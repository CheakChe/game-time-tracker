"""Тесты сканеров магазинов и онлайн-метаданных (library/scanners.py, library/metadata.py)."""

from __future__ import annotations

import json
import sqlite3
import struct
import tempfile
import unittest
import urllib.request
from pathlib import Path

from tests.helpers import BASE_DIR, glib, load_launcher_module

glaunch = load_launcher_module()


class TestScannersAndMetadata(unittest.TestCase):
    def test_hltb_page_details_parses_next_data(self):
        """Резервный парсер _fetch_hltb_page_details корректно читает __NEXT_DATA__ со страницы HLTB."""
        sample_nd = {
            "props": {
                "pageProps": {
                    "game": {
                        "data": {
                            "game": [
                                {
                                    "comp_main": 36000,
                                    "comp_plus": 54000,
                                    "comp_100": 90000,
                                    "profile_dev": "FromSoftware",
                                    "profile_pub": "Bandai Namco",
                                    "profile_genre": "Action, RPG",
                                }
                            ]
                        }
                    }
                }
            }
        }
        html_bytes = f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(sample_nd)}</script></html>'.encode("utf-8")

        class _FakeResp:
            status = 200
            headers = {"Content-Type": "text/html; charset=utf-8"}

            def read(self):
                return html_bytes

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        orig_urlopen = urllib.request.urlopen
        orig_policy = glib.get_network_policy()
        urllib.request.urlopen = lambda req, timeout=None: _FakeResp()
        glib.set_network_policy(offline_mode=False, enabled_sources={"hltb": True})
        try:
            res = glib._fetch_hltb_page_details("68151")
            self.assertIsNotNone(res)
            self.assertEqual(res["developer"], "FromSoftware")
            self.assertEqual(res["publisher"], "Bandai Namco")
            self.assertEqual(res["genres"], ["Action", "RPG"])
            self.assertEqual(res["hltb_main_hours"], 10.0)
            self.assertEqual(res["hltb_extra_hours"], 15.0)
            self.assertEqual(res["hltb_complete_hours"], 25.0)
        finally:
            urllib.request.urlopen = orig_urlopen
            glib.set_network_policy(
                offline_mode=orig_policy["offline_mode"],
                enabled_sources=orig_policy["enabled_sources"],
            )

    def test_binary_vdf_parser(self):
        # Простой бинарный VDF: root { "name" = "ACH_1", "val" = 42 }
        raw = (
            b"\x00root\x00"
            b"\x01name\x00ACH_1\x00"
            b"\x02val\x00" + struct.pack("<i", 42) +
            b"\x08"
            b"\x08"
        )
        parsed = glib._parse_binary_vdf(raw)
        self.assertEqual(parsed["root"]["name"], "ACH_1")
        self.assertEqual(parsed["root"]["val"], 42)

    def test_gog_sqlite_playtimes(self):
        with tempfile.TemporaryDirectory() as td:
            dbp = Path(td) / "galaxy-2.0.db"
            conn = sqlite3.connect(dbp)
            conn.execute("CREATE TABLE GameTimes (releaseKey TEXT, minutesInGame INTEGER)")
            conn.execute("INSERT INTO GameTimes VALUES ('gog_12345', 90)")
            conn.commit()
            conn.close()

            pt = glib._load_gog_galaxy_playtimes(db_path_override=dbp)
            self.assertEqual(pt.get("gog_12345"), 5400)
            self.assertEqual(pt.get("12345"), 5400)

    def test_semver_comparison(self):
        self.assertEqual(glib._pick_newer_version("1.5.0", "1.6.0"), "1.6.0")
        self.assertEqual(glib._pick_newer_version("2.0.1", "1.9.9"), "2.0.1")

    def test_stage4_scanners_metadata_security_dedup_and_launcher_fix(self):
        """Этап 4: library/scanners.py и library/metadata.py, сетевая политика, безопасность HLTB, custom_cover и фикс _norm_title."""
        from unittest import mock
        import library
        import library.metadata as lib_metadata
        import library.scanners as lib_scanners

        # 1. Ре-экспорты из library и game_library совпадают
        self.assertIs(glib.scan_all_stores, lib_scanners.scan_all_stores)
        self.assertIs(glib.find_steam_roots, lib_scanners.find_steam_roots)
        self.assertIs(glib._find_steam_roots, lib_scanners.find_steam_roots)
        self.assertIs(glib.find_gog_galaxy_db, lib_scanners.find_gog_galaxy_db)
        self.assertIs(glib.normalize_title_key, lib_scanners.normalize_title_key)
        self.assertIs(glib._normalize_title_key, lib_scanners.normalize_title_key)
        self.assertIs(glib.fetch_and_cache_metadata, lib_metadata.fetch_and_cache_metadata)
        self.assertIs(glib.apply_selected_candidate, lib_metadata.apply_selected_candidate)
        self.assertIs(glib.search_hltb_candidates, lib_metadata.search_hltb_candidates)
        self.assertIs(glib.apply_hltb_only_candidate, lib_metadata.apply_hltb_only_candidate)
        self.assertIs(library.scan_steam_games, lib_scanners.scan_steam_games)
        self.assertIs(library.fetch_and_cache_metadata, lib_metadata.fetch_and_cache_metadata)
        self.assertTrue(hasattr(lib_metadata, "_HLTB_ENDPOINT_LOCK"))

        # 2. Единые хелперы нормализации и HLTB
        self.assertEqual(lib_scanners.normalize_title_key("Hollow Knight: Silksong!"), "hollowknightsilksong")
        self.assertEqual(lib_metadata._hltb_seconds_to_hours(3600 * 12.5), 12.5)
        self.assertEqual(lib_metadata._hltb_seconds_to_hours("bad"), 0.0)
        self.assertEqual(lib_metadata._dedup_urls(["https://a/1.jpg", "https://a/1.jpg", "https://b/2.jpg", ""]), ["https://a/1.jpg", "https://b/2.jpg"])

        # 3. Безопасность URL JS-чанков и имён картинок HLTB
        self.assertTrue(lib_metadata._is_safe_hltb_chunk_url("https://howlongtobeat.com/_next/static/chunks/app.js"))
        self.assertTrue(lib_metadata._is_safe_hltb_chunk_url("https://www.howlongtobeat.com/_next/static/chunks/app.js"))
        self.assertFalse(lib_metadata._is_safe_hltb_chunk_url("http://howlongtobeat.com/_next/static/chunks/app.js"))
        self.assertFalse(lib_metadata._is_safe_hltb_chunk_url("https://evil.example/_next/static/chunks/app.js"))
        self.assertTrue(lib_metadata._is_safe_hltb_image_name("12345_Game_Cover.jpg"))
        self.assertFalse(lib_metadata._is_safe_hltb_image_name("../secret.jpg"))
        self.assertFalse(lib_metadata._is_safe_hltb_image_name("https://evil.example/a.jpg"))
        self.assertFalse(lib_metadata._is_safe_hltb_image_name("cover.jpg?x=1"))

        # 4. Политика сети блокирует _find_steam_appid_by_title, _discover_hltb_endpoints, search/apply HLTB
        prev_policy = glib.get_network_policy()
        try:
            glib.set_network_policy(offline_mode=False, enabled_sources={"steam": False, "hltb": False})
            with mock.patch("urllib.request.urlopen", side_effect=AssertionError("Сеть не должна вызываться")):
                self.assertIsNone(lib_metadata._find_steam_appid_by_title("Hades"))
                self.assertEqual(lib_metadata._discover_hltb_endpoints("UA"), [])
                self.assertEqual(lib_metadata.search_hltb_candidates("Hades"), [])
                meta = glib.GameMeta(slug="hades", title="Hades", process_name="Hades.exe")
                _, ok_auto, msg_auto = lib_metadata.apply_hltb_only_candidate(meta, None)
                self.assertTrue(ok_auto)
                self.assertIn("отключён", msg_auto.lower())
                _, ok_sel, msg_sel = lib_metadata.apply_hltb_only_candidate(meta, {"source": "hltb", "id": "62941", "title": "Hades"})
                self.assertFalse(ok_sel)
                self.assertIn("отключён", msg_sel.lower())
        finally:
            glib.set_network_policy(
                offline_mode=prev_policy["offline_mode"],
                enabled_sources=prev_policy["enabled_sources"],
                ra_api_key=prev_policy.get("ra_api_key"),
            )

        # 5. Инвариант custom_cover: ручная обложка не затирается без force_cover=True
        with tempfile.TemporaryDirectory() as tmp:
            gdir = Path(tmp) / "custom_game"
            (gdir / "assets").mkdir(parents=True, exist_ok=True)
            hero_file = gdir / "assets" / "hero.jpg"
            hero_file.write_bytes(b"custom-art")
            meta = glib.GameMeta(slug="custom_game", title="Custom", process_name="Custom.exe", custom_cover=True, hero_image="assets/hero.jpg")
            with mock.patch.object(lib_metadata, "_download_best_image", side_effect=AssertionError("Не должно скачиваться")):
                res = lib_metadata._apply_cover_images(meta, gdir, ["https://example.com/h.jpg"], ["https://example.com/i.jpg"], force_cover=False)
                self.assertIsNone(res)
            self.assertEqual(hero_file.read_bytes(), b"custom-art")

        # 6. Регрессия: баг _norm_title в слое launcher исправлен на normalize_title_key
        launcher_api_src = "\n".join(f.read_text(encoding="utf-8") for f in sorted((BASE_DIR / "src" / "launcher").glob("api*.py")))
        self.assertNotIn("_norm_title(", launcher_api_src)
        self.assertIn("normalize_title_key(", launcher_api_src)



if __name__ == "__main__":
    unittest.main()

"""Тесты источников ачивок, импорта и GameLibraryManager (library/achievements_*, library/manager.py)."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from tests.helpers import glib, gtt


class TestAchievementsAndManager(unittest.TestCase):
    def test_retroachievements_search_uses_api_when_key_present(self):
        """При наличии RA API Key поиск по названию использует API_GetConsoleIDs/API_GetGameList без /search."""
        orig_urlopen = urllib.request.urlopen
        orig_pol = glib.get_network_policy()
        requested_urls = []

        def _fake_urlopen(req, timeout=None):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            requested_urls.append(url)
            if "API_GetConsoleIDs.php" in url:
                payload = json.dumps([{"ID": 21, "Name": "PlayStation 2", "IsGameSystem": True}]).encode("utf-8")
            elif "API_GetGameList.php" in url:
                payload = json.dumps([
                    {"ID": 2742, "Title": "Silent Hill 2", "ConsoleName": "PlayStation 2", "ImageIcon": "/Images/012345.png", "NumAchievements": 50}
                ]).encode("utf-8")
            else:
                raise AssertionError(f"Неожиданный HTML-запрос вместо Web API: {url}")

            class _Resp:
                status = 200
                headers = {"Content-Type": "application/json"}
                def read(self): return payload
                def __enter__(self): return self
                def __exit__(self, *a): return False
            return _Resp()

        try:
            glib.clear_ra_api_catalog_cache()
            glib.set_network_policy(offline_mode=False, ra_api_key="test_key_search")
            urllib.request.urlopen = _fake_urlopen
            res = glib.search_retroachievements_games("Silent Hill 2: Enhanced Edition")
            self.assertEqual(len(res), 1)
            self.assertEqual(res[0]["app_id"], "2742")
            self.assertIn("PlayStation 2", res[0]["title"])
            self.assertTrue(all("/API/" in u for u in requested_urls))
        finally:
            urllib.request.urlopen = orig_urlopen
            glib.set_network_policy(
                offline_mode=orig_pol["offline_mode"],
                enabled_sources=orig_pol["enabled_sources"],
                ra_api_key=orig_pol.get("ra_api_key", ""),
            )

    def test_retroachievements_api_and_cloudflare_detection(self):
        """RetroAchievements Web API Key работает в обход HTML-парсинга, а Cloudflare 403 даёт понятное сообщение."""
        import io
        orig_urlopen = urllib.request.urlopen
        orig_pol = glib.get_network_policy()

        sample_api = {
            "NumDistinctPlayersCasual": 100,
            "Achievements": {
                "1": {"ID": 1, "Title": "First Step", "Description": "Start game", "Points": 5, "BadgeName": "00001", "NumAwarded": 50, "DisplayOrder": 1}
            },
        }
        api_bytes = json.dumps(sample_api).encode("utf-8")

        class _ApiResp:
            status = 200
            headers = {"Content-Type": "application/json"}
            def read(self): return api_bytes
            def __enter__(self): return self
            def __exit__(self, *a): return False

        try:
            glib.set_network_policy(offline_mode=False, ra_api_key="test_key_123")
            urllib.request.urlopen = lambda req, timeout=None: _ApiResp()
            items, msg = glib.fetch_retroachievements_web("14402")
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["name"], "First Step")
            self.assertEqual(items[0]["percent"], 50.0)
            self.assertIn("Web API", msg)

            # Теперь проверяем сообщение при Cloudflare 403 без ключа
            glib.set_network_policy(offline_mode=False, ra_api_key="")
            def _cf_403(req, timeout=None):
                raise urllib.error.HTTPError(
                    req.full_url, 403, "Forbidden", {}, io.BytesIO(b"<!DOCTYPE html><title>Just a moment...</title>")
                )
            urllib.request.urlopen = _cf_403
            items2, msg2 = glib.fetch_retroachievements_web("14402")
            self.assertEqual(items2, [])
            self.assertIn("Cloudflare", msg2)
        finally:
            urllib.request.urlopen = orig_urlopen
            glib.set_network_policy(
                offline_mode=orig_pol["offline_mode"],
                enabled_sources=orig_pol["enabled_sources"],
                ra_api_key=orig_pol.get("ra_api_key", ""),
            )

    def test_achievement_manual_meta_counter_and_merge_preservation(self):
        """update_achievement_meta сохраняет тип/уверенность/счётчик/заметку, авто-отмечает цель и переживает пересинк."""
        with tempfile.TemporaryDirectory() as td:
            lib = glib.GameLibraryManager(Path(td))
            meta = glib.GameMeta(slug="sh2-test", title="Silent Hill 2", process_name="sh2pc.exe")
            prof = gtt.GameProfile(process_name="sh2pc.exe")
            lib.save_game(meta, prof)
            add_res = lib.add_custom_achievement(
                "sh2-test",
                "Без радио",
                "Пройти игру не включая радио",
                ach_type="constraint",
                progress_target=0,
            )
            self.assertTrue(add_res["ok"])
            aid = add_res["item"]["id"]

            # Недопустимый тип и уверенность отклоняются
            bad_t = lib.update_achievement_meta("sh2-test", aid, ach_type="invalid")
            self.assertFalse(bad_t["ok"])
            bad_c = lib.update_achievement_meta("sh2-test", aid, confidence="maybe")
            self.assertFalse(bad_c["ok"])

            # Накопительный счётчик с авто-отметкой при достижении цели
            upd = lib.update_achievement_meta(
                "sh2-test",
                aid,
                ach_type="cumulative",
                confidence="likely",
                progress_target=5,
                progress_current=4,
                user_note="остался 1 предмет",
                auto_unlock_on_target=True,
            )
            self.assertTrue(upd["ok"])
            it = upd["data"]["items"][0]
            self.assertFalse(it["unlocked"])
            self.assertEqual(it["ach_type"], "cumulative")
            self.assertEqual(it["confidence"], "likely")
            self.assertEqual(it["progress_current"], 4)
            self.assertEqual(it["progress_target"], 5)
            self.assertEqual(it["user_note"], "остался 1 предмет")

            upd2 = lib.update_achievement_meta("sh2-test", aid, progress_current=5, auto_unlock_on_target=True)
            self.assertTrue(upd2["ok"])
            it2 = upd2["data"]["items"][0]
            self.assertTrue(it2["unlocked"])
            self.assertTrue(it2["manual_unlocked"])

            # _merge_achievement_items сохраняет метаданные при повторной синхронизации каталога
            existing = [{
                "id": "ra_101",
                "name": "No Radio",
                "ach_type": "constraint",
                "confidence": "unsure",
                "progress_current": 1,
                "progress_target": 3,
                "user_note": "проверить в госпитале",
                "manual_unlocked": True,
                "unlocked": True,
            }]
            fetched = [{"id": "ra_101", "name": "No Radio", "description": "Finish without radio", "auto_unlocked": False}]
            merged = lib._merge_achievement_items(existing, fetched)
            self.assertEqual(len(merged), 1)
            self.assertEqual(merged[0]["ach_type"], "constraint")
            self.assertEqual(merged[0]["confidence"], "unsure")
            self.assertEqual(merged[0]["progress_current"], 1)
            self.assertEqual(merged[0]["progress_target"], 3)
            self.assertEqual(merged[0]["user_note"], "проверить в госпитале")

    def test_achievements_import_ta_html_csv_json_and_loud_errors(self):
        """Импорт ачивок парсит TA HTML (с маппингом флагов), CSV/JSON и громко сообщает об ошибках."""
        # 1. TrueAchievements HTML с флагами Missable / Cumulative+ / Main Storyline
        ta_html = """
        <ul class="ach-panels">
          <li class="ach">
            <a class="title" href="/a1001/no-radio">Silent Walk</a>
            <p>Finish the game without turning on the radio.</p>
            <span class="flag" title="Missable"></span>
            <span class="flag" title="Difficulty Specific"></span>
          </li>
          <li class="ach won">
            <a class="title" href="/a1002/hoarder">Hoarder</a>
            <p>Collect 100 items.</p>
            <span class="flag" title="Cumulative+"></span>
          </li>
          <li class="ach">
            <a class="title" href="/a1003/ending">The End</a>
            <p>Complete the story.</p>
            <span class="flag" title="Main Storyline"></span>
          </li>
        </ul>
        """
        r_ta = glib.parse_achievements_import(ta_html, filename="sh2_ta.html")
        self.assertTrue(r_ta["ok"], r_ta)
        self.assertEqual(r_ta["format"], "TrueAchievements HTML")
        self.assertEqual(len(r_ta["items"]), 3)
        self.assertEqual(r_ta["items"][0]["ach_type"], "constraint")
        self.assertIn("Missable", r_ta["items"][0]["user_note"])
        self.assertEqual(r_ta["items"][1]["ach_type"], "cumulative")
        self.assertTrue(r_ta["items"][1]["unlocked"])
        self.assertEqual(r_ta["items"][2]["ach_type"], "event")

        # 2. CSV с точкой с запятой, русскими заголовками и пустой строкой -> предупреждение не теряется
        csv_text = (
            "Название;Описание;Тип;Цель;Прогресс;Уверенность;Заметка\n"
            "Собрать ключи;Найти 10 ключей;Накопительная;10;4;Вероятно;осталось 6\n"
            ";строка без названия;Разовая;0;0;;\n"
        )
        r_csv = glib.parse_achievements_import(csv_text, filename="list.csv")
        self.assertTrue(r_csv["ok"], r_csv)
        self.assertEqual(len(r_csv["items"]), 1)
        self.assertEqual(r_csv["items"][0]["ach_type"], "cumulative")
        self.assertEqual(r_csv["items"][0]["progress_target"], 10)
        self.assertEqual(r_csv["items"][0]["progress_current"], 4)
        self.assertEqual(r_csv["items"][0]["confidence"], "likely")
        self.assertTrue(any("Пропущено" in w for w in r_csv["warnings"]), r_csv["warnings"])

        # 3. Битый JSON -> явная ошибка со строкой и столбцом
        r_bad_json = glib.parse_achievements_import('{"items": [broken}', filename="bad.json")
        self.assertFalse(r_bad_json["ok"])
        self.assertIn("Ошибка синтаксиса JSON", r_bad_json["error"])

        # 4. Cloudflare HTML -> явная ошибка про Cloudflare
        cf_html = "<!DOCTYPE html><html><head><title>Just a moment...</title></head><body>cf-browser-verification</body></html>"
        r_cf = glib.parse_achievements_import(cf_html, filename="ta.html")
        self.assertFalse(r_cf["ok"])
        self.assertIn("Cloudflare", r_cf["error"])

        # 5. Пустой текст -> явная ошибка
        r_empty = glib.parse_achievements_import("   ")
        self.assertFalse(r_empty["ok"])
        self.assertTrue(bool(r_empty["error"]))

    def test_stage5_achievements_manager_atomicity_and_security(self):
        """Этап 5: финализация library/ (achievements_sources, achievements_import, manager), атомарность, imported-ачивки и безопасность."""
        from unittest import mock
        import library
        import library.achievements_import as lib_ach_imp
        import library.achievements_sources as lib_ach_src
        import library.manager as lib_manager

        # 1. Ре-экспорты из library и тонкого фасада game_library совпадают
        self.assertIs(glib.GameLibraryManager, lib_manager.GameLibraryManager)
        self.assertIs(library.GameLibraryManager, lib_manager.GameLibraryManager)
        self.assertIs(glib.parse_achievements_import, lib_ach_imp.parse_achievements_import)
        self.assertIs(glib.search_achievement_sources, lib_ach_src.search_achievement_sources)
        self.assertIs(glib.cache_achievement_icons, lib_ach_src.cache_achievement_icons)
        self.assertIs(glib.clear_ra_api_catalog_cache, lib_ach_src.clear_ra_api_catalog_cache)
        self.assertIs(glib._RA_API_CATALOG, lib_ach_src._RA_API_CATALOG)

        # 2. Импортированные ачивки помечаются imported=True и переживают повторный merge без дублей
        imp_res = glib.parse_achievements_import(
            '[{"id": "ra_10", "name": "Shared Ach", "ach_type": "constraint", "user_note": "keep me"}, '
            '{"id": "imp_only", "name": "Unique Imported", "ach_type": "cumulative", "progress_target": 5}]',
            filename="ach.json",
        )
        self.assertTrue(imp_res["ok"])
        self.assertTrue(all(it.get("imported") is True for it in imp_res["items"]))

        fetched = [{"id": "ra_10", "name": "Shared Ach", "description": "From web", "auto_unlocked": False}]
        merged = glib.GameLibraryManager._merge_achievement_items(imp_res["items"], fetched)
        self.assertEqual(len(merged), 2)
        by_id = {it["id"]: it for it in merged}
        self.assertEqual(by_id["ra_10"]["user_note"], "keep me")
        self.assertTrue(by_id["ra_10"].get("imported"))
        self.assertIn("imp_only", by_id)
        self.assertTrue(by_id["imp_only"].get("imported"))

        # 3. Атомарная запись save_game / save_annotations / save_achievements и защита set_custom_cover
        with tempfile.TemporaryDirectory() as td:
            mgr = glib.GameLibraryManager(Path(td))
            meta, prof = mgr.add_game("Test Game", "test.exe")
            with mock.patch("library.manager.atomic_write_json", wraps=lib_manager.atomic_write_json) as m_awj:
                mgr.save_game(meta, prof)
                mgr.save_annotations(meta.slug, [{"id": "a1", "label": "Boss"}])
                mgr.save_achievements(meta.slug, {"items": []})
                self.assertEqual(m_awj.call_count, 4)

            # set_custom_cover отклоняет не-изображение и чистит старое расширение при замене
            bad_img = Path(td) / "fake.jpg"
            bad_img.write_bytes(b"<html>not an image</html>")
            self.assertIsNone(mgr.set_custom_cover(meta.slug, str(bad_img)))

            png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
            jpg_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 32
            png_src = Path(td) / "cover.png"
            jpg_src = Path(td) / "cover.jpg"
            png_src.write_bytes(png_bytes)
            jpg_src.write_bytes(jpg_bytes)
            updated_png = mgr.set_custom_cover(meta.slug, str(png_src))
            self.assertIsNotNone(updated_png)
            self.assertEqual(updated_png.hero_image, "assets/hero.png")
            self.assertTrue((mgr.game_dir(meta.slug) / "assets" / "hero.png").is_file())
            updated_jpg = mgr.set_custom_cover(meta.slug, str(jpg_src))
            self.assertIsNotNone(updated_jpg)
            self.assertEqual(updated_jpg.hero_image, "assets/hero.jpg")
            self.assertFalse((mgr.game_dir(meta.slug) / "assets" / "hero.png").exists())

            # Битые meta.json и achievements.json не валят get_game / load_achievements
            (mgr.game_dir(meta.slug) / "achievements.json").write_text("{broken", encoding="utf-8")
            doc_recovered = mgr.load_achievements(meta.slug)
            self.assertEqual(doc_recovered["items"], [])
            self.assertTrue((mgr.game_dir(meta.slug) / "achievements.json.bak").is_file())

            (mgr.game_dir(meta.slug) / "meta.json").write_text("{broken", encoding="utf-8")
            self.assertIsNone(mgr.get_game(meta.slug))

        # 4. Политика сети: search_achievement_sources и cache_achievement_icons уважают enabled_sources
        prev_pol = glib.get_network_policy()
        try:
            glib.set_network_policy(offline_mode=False, enabled_sources={"steam": False, "epic": False})
            meta_s = glib.GameMeta(slug="hades", title="Hades", process_name="Hades.exe")
            with mock.patch("urllib.request.urlopen", side_effect=AssertionError("Сеть не должна вызываться")):
                res_steam = glib.search_achievement_sources(meta_s, query="Hades", provider="steam_web")
                self.assertEqual(res_steam["web_candidates"], [])
                self.assertIn("отключён", res_steam["web_error"].lower())

                res_epic = glib.search_achievement_sources(meta_s, query="Hades", provider="epic_web")
                self.assertEqual(res_epic["web_candidates"], [])
                self.assertIn("отключён", res_epic["web_error"].lower())

                with tempfile.TemporaryDirectory() as td2:
                    items_ic = [
                        {"id": "1", "icon": "https://shared.fastly.steamstatic.com/community_assets/images/apps/10/a.jpg"},
                        {"id": "2", "icon": "http://127.0.0.1:8080/secret.png", "icon_local": "../../escape.png"},
                        {"id": "3", "icon": "http://169.254.169.254/latest/meta-data/"},
                    ]
                    cnt = glib.cache_achievement_icons(Path(td2), items_ic)
                    self.assertEqual(cnt, 0)
                    self.assertEqual(items_ic[1]["icon_local"], "")
        finally:
            glib.set_network_policy(
                offline_mode=prev_pol["offline_mode"],
                enabled_sources=prev_pol["enabled_sources"],
                ra_api_key=prev_pol.get("ra_api_key", ""),
            )

        # 5. Безопасность URL изображений и launch_uri
        self.assertTrue(glib.is_safe_remote_image_url("https://shared.fastly.steamstatic.com/img.png"))
        self.assertFalse(glib.is_safe_remote_image_url("http://127.0.0.1/a.png"))
        self.assertFalse(glib.is_safe_remote_image_url("http://localhost:8000/a.png"))
        self.assertFalse(glib.is_safe_remote_image_url("http://192.168.0.1/a.png"))
        self.assertFalse(glib.is_safe_remote_image_url("file:///C:/Windows/win.ini"))

        self.assertTrue(glib.is_safe_launch_uri("steam://rungameid/1145360"))
        self.assertTrue(glib.is_safe_launch_uri("com.epicgames.launcher://apps/abc?action=launch"))
        self.assertFalse(glib.is_safe_launch_uri("file:///C:/Windows/System32/cmd.exe"))
        self.assertFalse(glib.is_safe_launch_uri(r"\\evil\share\payload.exe"))
        self.assertFalse(glib.is_safe_launch_uri("cmd.exe"))

        with tempfile.TemporaryDirectory() as td3:
            mgr3 = glib.GameLibraryManager(Path(td3))
            meta_bad, _ = mgr3.add_game("Unsafe", "u.exe", launch_uri="file:///C:/Windows/System32/cmd.exe")
            ok_launch, msg_launch = mgr3.launch_game(meta_bad.slug)
            self.assertFalse(ok_launch)
            self.assertIn("Недопустимый URI", msg_launch)


    def test_stage8_game_manager_meta_cache_hits_and_invalidates(self):
        """Этап 8: GameLibraryManager кэширует meta.json/profile.json по mtime_ns и инвалидирует при сохранении/удалении."""
        with tempfile.TemporaryDirectory() as td:
            mgr = glib.GameLibraryManager(Path(td))
            meta, prof = mgr.add_game(title="Hollow Knight", process_name="hollow_knight.exe")

            # Первый get_game заполняет кэш
            p1 = mgr.get_game(meta.slug)
            self.assertIsNotNone(p1)
            self.assertIn(meta.slug, mgr._game_cache)

            # Внешняя мутация возвращённого объекта не должна портить кэш
            p1[0].title = "MUTATED"
            with mock.patch("library.manager.json.loads", side_effect=AssertionError("Ожидался cache hit без чтения JSON")):
                p2 = mgr.get_game(meta.slug)
            self.assertIsNotNone(p2)
            self.assertEqual(p2[0].title, "Hollow Knight")

            # Сохранение сбрасывает кэш и возвращает обновлённые данные
            p2[0].title = "Hollow Knight: Voidheart"
            mgr.save_game(p2[0], p2[1])
            self.assertNotIn(meta.slug, mgr._game_cache)
            p3 = mgr.get_game(meta.slug)
            self.assertEqual(p3[0].title, "Hollow Knight: Voidheart")

            # Удаление очищает кэш
            self.assertTrue(mgr.delete_game(meta.slug))
            self.assertNotIn(meta.slug, mgr._game_cache)


if __name__ == "__main__":
    unittest.main()

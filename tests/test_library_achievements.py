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

    def test_achievements_manager_atomicity_and_security(self):
        """Этап 5: финализация library/ (achievements_sources, achievements_import, manager), атомарность, imported-ачивки и безопасность."""
        from unittest import mock
        import library
        import library.achievements_import as lib_ach_imp
        import library.achievements as lib_ach_src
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
            real_write = lib_manager.atomic_write_json
            with (
                mock.patch("library.manager.atomic_write_json", wraps=real_write) as m_awj,
                mock.patch("library.achievement_store.atomic_write_json", wraps=real_write) as m_ach,
            ):
                mgr.save_game(meta, prof)
                mgr.save_annotations(meta.slug, [{"id": "a1", "label": "Boss"}])
                mgr.save_achievements(meta.slug, {"items": []})
                self.assertEqual(m_awj.call_count, 3)
                self.assertEqual(m_ach.call_count, 1)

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


    def test_game_manager_meta_cache_hits_and_invalidates(self):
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


    def test_achievements_import_depth_and_item_limits(self):
        """v3.4: лимиты глубины JSON, числа элементов (JSON/CSV/HTML/текст) и длины полей в achievements_import."""
        import library.achievements_import as ai

        # Глубоко вложенный JSON -> import_limit_exceeded без RecursionError
        deep_json = ("[" * (ai.ACH_IMPORT_MAX_DEPTH + 5)) + "1" + ("]" * (ai.ACH_IMPORT_MAX_DEPTH + 5))
        res_deep = ai.parse_achievements_import(deep_json, filename="deep.json")
        self.assertFalse(res_deep["ok"])
        self.assertEqual(res_deep.get("code"), "import_limit_exceeded")

        # Превышение числа элементов в JSON / CSV / HTML / тексте -> жёсткая ошибка импорта
        with mock.patch.object(ai, "ACH_IMPORT_MAX_ITEMS", 3):
            res_json = ai.parse_achievements_import(
                json.dumps([{"name": f"Ach {i}"} for i in range(4)]),
                filename="many.json",
            )
            self.assertFalse(res_json["ok"])
            self.assertEqual(res_json.get("code"), "import_limit_exceeded")

            csv_text = "Name,Description\n" + "\n".join(f"Ach {i},Desc {i}" for i in range(4))
            res_csv = ai.parse_achievements_import(csv_text, filename="many.csv")
            self.assertFalse(res_csv["ok"])
            self.assertEqual(res_csv.get("code"), "import_limit_exceeded")

            txt_text = "\n".join(f"Ach {i} — Desc {i}" for i in range(4))
            res_txt = ai.parse_achievements_import(txt_text, filename="many.txt")
            self.assertFalse(res_txt["ok"])
            self.assertEqual(res_txt.get("code"), "import_limit_exceeded")

            html_text = "<ul>" + "".join(f'<li><a class="title" href="/a{i}/x">Ach {i}</a></li>' for i in range(4)) + "</ul>"
            res_html = ai.parse_achievements_import(html_text, filename="many.html")
            self.assertFalse(res_html["ok"])
            self.assertEqual(res_html.get("code"), "import_limit_exceeded")

        # Усечение длинных name/description до лимитов
        long_res = ai.parse_achievements_import(
            json.dumps([{"name": "A" * 500, "description": "B" * 2000}]),
            filename="long.json",
        )
        self.assertTrue(long_res["ok"])
        self.assertEqual(len(long_res["items"][0]["name"]), ai.ACH_IMPORT_MAX_NAME_LEN)
        self.assertEqual(len(long_res["items"][0]["description"]), ai.ACH_IMPORT_MAX_DESC_LEN)

    def test_achievements_cache_registry_and_orchestrator_steam_roots(self):
        """v3.5: BoundedStatCache для achievements.json, реестр get_achievement_source и отсутствие NameError в search_achievement_sources."""
        from library.achievements import (
            ACHIEVEMENT_SOURCES,
            get_achievement_source,
            search_achievement_sources,
        )
        from library.manager import GameLibraryManager

        self.assertGreaterEqual(len(ACHIEVEMENT_SOURCES), 4)
        self.assertIsNotNone(get_achievement_source("steam"))
        self.assertIsNotNone(get_achievement_source("epic"))
        self.assertIsNotNone(get_achievement_source("gog"))
        self.assertIsNotNone(get_achievement_source("retroachievements"))
        self.assertIsNone(get_achievement_source("unknown_source"))

        with tempfile.TemporaryDirectory() as td:
            mgr = GameLibraryManager(Path(td))
            meta, _ = mgr.add_game("Hades", "Hades.exe", store="steam", app_id="1145360")
            # Проверка search_achievement_sources со steam app_id (ранее падало NameError: find_steam_roots)
            res = search_achievement_sources(meta, query="Hades", provider="steam_web")
            self.assertTrue(res["ok"])
            self.assertTrue(any(s["source"] == "steam_local" for s in res["local_sources"]))

            # Проверка кэша achievements.json
            mgr.add_custom_achievement(meta.slug, "First Run", "Clear once")
            d1 = mgr.load_achievements(meta.slug)
            self.assertEqual(len(d1["items"]), 1)
            # Повторное чтение идёт из _achievements_cache и возвращает копию
            d1["items"].append({"id": "mutated"})
            d2 = mgr.load_achievements(meta.slug)
            self.assertEqual(len(d2["items"]), 1)
            # После сохранения кэш инвалидируется
            mgr.add_custom_achievement(meta.slug, "Second Run", "Clear twice")
            d3 = mgr.load_achievements(meta.slug)
            self.assertEqual(len(d3["items"]), 2)


    def test_cache_achievement_icons_deduplicates_duplicate_urls(self):
        """v4.5: одинаковые URL иконок у нескольких ачивок качаются ровно один раз без гонки записи."""
        import urllib.request
        from unittest.mock import patch
        from library.achievements.base import cache_achievement_icons

        png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 120
        calls = []

        class _FakeResp:
            status = 200
            headers = {"Content-Type": "image/png"}

            def read(self, n: int = -1) -> bytes:
                return png_bytes if n < 0 else png_bytes[:n]

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def _fake_urlopen(req, timeout=8.0):
            calls.append(req.full_url)
            return _FakeResp()

        with tempfile.TemporaryDirectory() as td:
            gdir = Path(td)
            shared_url = "https://shared.fastly.steamstatic.com/community_assets/images/apps/10/shared.png"
            items = [
                {"id": "a1", "icon": shared_url, "icon_local": ""},
                {"id": "a2", "icon": shared_url, "icon_local": ""},
                {"id": "a3", "icon": shared_url, "icon_local": ""},
            ]
            with patch.object(urllib.request, "urlopen", side_effect=_fake_urlopen):
                cnt = cache_achievement_icons(gdir, items)
            self.assertEqual(cnt, 1)
            self.assertEqual(len(calls), 1)
            self.assertTrue(items[0]["icon_local"].startswith("assets/achievements/"))
            self.assertEqual(items[0]["icon_local"], items[1]["icon_local"])
            self.assertEqual(items[0]["icon_local"], items[2]["icon_local"])

    def test_steam_local_record_ok_and_icon_download_helper(self):
        """v4.6: load_steam_local_achievements вызывает INTEGRATION_HEALTH.record_ok('steam_local'), а cache_achievement_icons использует _http_download_bytes."""
        from library.achievements.base import cache_achievement_icons
        from library.achievements.steam import load_steam_local_achievements
        from library.network import INTEGRATION_HEALTH, set_network_policy

        # 1. load_steam_local_achievements сбрасывает consecutive_errors для steam_local при успешном чтении
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stats_dir = root / "appcache" / "stats"
            stats_dir.mkdir(parents=True, exist_ok=True)
            schema_file = stats_dir / "UserGameStatsSchema_570.bin"
            schema_file.write_bytes(b"fake_vdf")
            fake_vdf = {
                "570": {
                    "stats": {
                        "1": {
                            "bits": {
                                "0": {
                                    "name": "ACH_ONE",
                                    "display": {"name": {"english": "First Win"}, "desc": {"english": "Win once"}},
                                }
                            }
                        }
                    }
                }
            }
            INTEGRATION_HEALTH.record_error("steam_local", "parse_error", "old failure")
            with mock.patch("library.achievements.steam._parse_binary_vdf", return_value=fake_vdf):
                items, _auto, _note = load_steam_local_achievements("570", steam_root_override=root, fetch_percentages=False)
            self.assertEqual(len(items), 1)
            snap = INTEGRATION_HEALTH.get_summary()
            steam_stat = next(i for i in snap["integrations"] if i["key"] == "steam_local")
            self.assertEqual(steam_stat["consecutive_errors"], 0)
            self.assertGreaterEqual(steam_stat["ok_count"], 1)

            # 2. cache_achievement_icons скачивает иконки через _http_download_bytes(..., min_bytes=64)
            png_payload = b"\x89PNG\r\n\x1a\n" + (b"\x00" * 80)
            ach_items = [{"id": "a1", "icon": "https://cdn.example.com/icon1.png"}]
            prev_pol = set_network_policy(offline_mode=False)
            try:
                with mock.patch("library.achievements.base._http_download_bytes", return_value=png_payload) as dl_mock, \
                     mock.patch("library.achievements.base.is_safe_remote_image_url", return_value=True):
                    dl_cnt = cache_achievement_icons(root / "game", ach_items)
                self.assertEqual(dl_cnt, 1)
                dl_mock.assert_called_once()
                self.assertEqual(dl_mock.call_args.kwargs.get("min_bytes"), 64)
                self.assertTrue(ach_items[0].get("icon_local", "").startswith("assets/achievements/"))
            finally:
                set_network_policy(
                    offline_mode=prev_pol.get("offline_mode"),
                    enabled_sources=prev_pol.get("enabled_sources"),
                )


    def test_steam_achievement_source_search_and_registry_dispatch(self):
        """v4.7: SteamAchievementSource.search и orchestrator используют единый реестр для steam_web."""
        from library.achievements.orchestrator import get_achievement_source, search_achievement_sources
        from library.models import GameMeta

        fake_cand = [{"provider": "steam_web", "id": "1145360", "title": "Hades"}]
        with mock.patch(
            "library.achievements.steam.search_steam_web_achievement_candidates",
            return_value=fake_cand,
        ) as m_search:
            steam_src = get_achievement_source("steam")
            self.assertIsNotNone(steam_src)
            direct = steam_src.search("Hades", limit=5)
            self.assertEqual(direct, fake_cand)
            m_search.assert_called_once_with("Hades", limit=5)

            meta = GameMeta(slug="hades", title="Hades", process_name="Hades.exe")
            res = search_achievement_sources(meta, query="Hades", provider="steam_web")
            self.assertTrue(res.get("ok"), res)
            self.assertEqual(res.get("web_candidates"), fake_cand)
            self.assertEqual(m_search.call_count, 2)


    def test_discover_achievement_sources_uniform_offline_mode(self):
        """В офлайн-режиме все веб-провайдеры (steam_web, epic_web, retroachievements) единообразно блокируются с web_error."""
        from library.achievements.orchestrator import search_achievement_sources
        from library.models import GameMeta
        from library.network import get_network_policy, set_network_policy

        meta = GameMeta(slug="hades", title="Hades", process_name="Hades.exe")
        prev_pol = get_network_policy()
        try:
            set_network_policy(offline_mode=True)
            for prov in ("steam_web", "epic_web", "retroachievements"):
                with mock.patch("library.achievements.orchestrator.get_achievement_source") as m_get:
                    res = search_achievement_sources(meta, query="Hades", provider=prov)
                    self.assertTrue(res.get("ok"), (prov, res))
                    self.assertEqual(res.get("web_candidates"), [], prov)
                    self.assertIn("офлайн", str(res.get("web_error") or "").lower(), prov)
                    m_get.assert_not_called()
        finally:
            set_network_policy(
                offline_mode=prev_pol.get("offline_mode"),
                enabled_sources=prev_pol.get("enabled_sources"),
                ra_api_key=prev_pol.get("ra_api_key"),
            )

    def test_gog_achievement_source_fetch_accepts_string_ref(self):
        """GogAchievementSource.fetch() соблюдает AchievementSourceProtocol и принимает строковый source_ref."""
        from library.achievements.base import AchievementSourceProtocol
        from library.achievements.orchestrator import get_achievement_source
        from library.models import GameMeta

        gog_src = get_achievement_source("gog")
        self.assertIsNotNone(gog_src)
        self.assertIsInstance(gog_src, AchievementSourceProtocol)

        items_empty, note_empty = gog_src.fetch("")
        self.assertEqual(items_empty, [])
        self.assertTrue(note_empty)

        captured_meta = []
        def _fake_load(meta, db_path_override=None):
            captured_meta.append(meta)
            return ([{"id": "a1", "name": "Test"}], True, "ok")

        with mock.patch("library.achievements.gog.load_gog_galaxy_achievements", side_effect=_fake_load):
            items, note = gog_src.fetch("1207658924")
        self.assertEqual(len(items), 1)
        self.assertEqual(note, "ok")
        self.assertEqual(len(captured_meta), 1)
        self.assertIsInstance(captured_meta[0], GameMeta)
        self.assertEqual(captured_meta[0].store, "gog")
        self.assertEqual(captured_meta[0].app_id, "1207658924")

    def test_import_achievements_into_doc_preserves_limit_error_code(self):
        """import_achievements_into_doc пробрасывает code='import_limit_exceeded' от парсера."""
        from library.achievements.service import default_achievements_doc, import_achievements_into_doc

        deep_json = ("[" * 30) + "1" + ("]" * 30)
        res = import_achievements_into_doc(default_achievements_doc(), deep_json, filename="bad.json")
        self.assertFalse(res["ok"])
        self.assertEqual(res.get("code"), "import_limit_exceeded")


    def test_auto_mode_emulator_uses_retroachievements_and_gog_uses_registry(self):
        """В режиме auto игры эмуляторов используют RetroAchievements, а gog_local идёт через реестр get_achievement_source."""
        from library.achievements.service import default_achievements_doc, sync_achievements_for_game
        from library.models import GameMeta, make_achievement_item

        emu_meta = GameMeta(
            slug="chrono-trigger",
            title="Chrono Trigger",
            process_name="retroarch.exe",
            store="emulator",
        )
        fake_ra_items = [make_achievement_item(ach_id="ra_1", name="Millennial Fair")]

        class _FakeRaSource:
            source_id = "retroachievements"

            def search(self, query: str):
                return [{"app_id": "319", "title": query}]

            def fetch(self, source_ref: str):
                return fake_ra_items if source_ref == "319" else [], "Загружено с RetroAchievements"

        class _FakeGogSource:
            source_id = "gog"
            calls = []

            def search(self, query: str):
                return []

            def fetch(self, source_ref):
                self.calls.append(source_ref)
                return [make_achievement_item(ach_id="gog_1", name="GOG Ach")], "ok"

        fake_ra = _FakeRaSource()
        fake_gog = _FakeGogSource()

        def _fake_get_source(sid: str):
            return {"retroachievements": fake_ra, "gog": fake_gog}.get(sid)

        with (
            mock.patch("library.achievements.service.get_achievement_source", side_effect=_fake_get_source),
            mock.patch("library.achievements.service.is_offline_mode", return_value=False),
            mock.patch("library.achievements.service.is_source_enabled", return_value=True),
            mock.patch("library.achievements.service.get_ra_api_key", return_value="test_key"),
        ):
            res_emu = sync_achievements_for_game(emu_meta, default_achievements_doc(), source_mode="auto")
            self.assertTrue(res_emu["ok"])
            self.assertEqual(res_emu["data"]["active_source"], "retroachievements")
            self.assertEqual(len(res_emu["data"]["items"]), 1)
            self.assertEqual((res_emu["data"].get("source_ref") or {}).get("app_id"), "319")

            gog_meta = GameMeta(slug="witcher3", title="The Witcher 3", process_name="witcher3.exe", store="gog", app_id="1207658924")
            res_gog = sync_achievements_for_game(gog_meta, default_achievements_doc(), source_mode="auto")
            self.assertTrue(res_gog["ok"])
            self.assertEqual(res_gog["data"]["active_source"], "gog_local")
            self.assertTrue(res_gog["data"]["auto_progress"])
            self.assertEqual(len(fake_gog.calls), 1)

    def test_search_achievement_sources_hydrates_csp_safe_previews(self):
        """LauncherApi.search_achievement_sources переводит внешние icon URL в CSP-безопасный data:image/... URI."""
        from launcher import api_achievements
        from launcher.api import LauncherApi

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            api = LauncherApi(root, asset_port=0)
            try:
                api._lib.add_game(title="Hades", process_name="Hades.exe")
                fake_search = {
                    "ok": True,
                    "query": "Hades",
                    "local_sources": [],
                    "web_candidates": [
                        {
                            "source": "steam_web",
                            "app_id": "1145360",
                            "title": "Hades",
                            "icon": "https://shared.akamai.steamstatic.com/hades.jpg",
                            "hint": "Steam Community",
                        },
                        {
                            "source": "steam_web",
                            "app_id": "999999",
                            "title": "Broken",
                            "icon": "https://shared.akamai.steamstatic.com/broken.jpg",
                            "hint": "Steam Community",
                        },
                    ],
                    "web_error": "",
                }
                with (
                    mock.patch.object(api_achievements, "search_achievement_sources", return_value=fake_search),
                    mock.patch.object(
                        api_achievements,
                        "fetch_image_previews_batch",
                        return_value={
                            "https://shared.akamai.steamstatic.com/hades.jpg": ("data:image/jpeg;base64,AAAA", 231, 87),
                            "https://shared.akamai.steamstatic.com/broken.jpg": ("", 0, 0),
                        },
                    ),
                ):
                    res = api.search_achievement_sources("hades", "Hades", "steam_web")
                self.assertTrue(res.get("ok"))
                cands = res.get("web_candidates") or []
                self.assertEqual(len(cands), 2)
                self.assertTrue(cands[0]["icon"].startswith("data:image/jpeg;base64,"))
                self.assertEqual(cands[1]["icon"], "")
            finally:
                api._shutdown()

if __name__ == "__main__":
    unittest.main()

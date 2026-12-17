"""Тесты сканеров магазинов и онлайн-метаданных (library/scanners.py, library/metadata.py)."""

from __future__ import annotations

import json
import os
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

    def test_scanners_metadata_security_dedup_and_launcher_fix(self):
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
            icon_file = gdir / "assets" / "icon.jpg"
            icon_file.write_bytes(b"custom-icon")
            meta = glib.GameMeta(
                slug="custom_game",
                title="Custom",
                process_name="Custom.exe",
                custom_cover=True,
                custom_icon=True,
                hero_image="assets/hero.jpg",
                icon_image="assets/icon.jpg",
            )
            with mock.patch.object(lib_metadata.base, "_download_best_image", side_effect=AssertionError("Не должно скачиваться")):
                res = lib_metadata._apply_cover_images(meta, gdir, ["https://example.com/h.jpg"], ["https://example.com/i.jpg"], force_cover=False)
                self.assertIsNone(res)
            self.assertEqual(hero_file.read_bytes(), b"custom-art")
            self.assertEqual(icon_file.read_bytes(), b"custom-icon")

        # 6. Регрессия: баг _norm_title в слое launcher исправлен на normalize_title_key
        launcher_api_src = "\n".join(f.read_text(encoding="utf-8") for f in sorted((BASE_DIR / "src" / "launcher").glob("api*.py")))
        self.assertNotIn("_norm_title(", launcher_api_src)
        self.assertIn("normalize_title_key(", launcher_api_src)



    def test_metadata_registry_and_epic_manifest_no_name_errors(self):
        """v3.5: get_metadata_provider() и parse_epic_manifest_file() без NameError."""
        import json as _json
        from library.metadata import METADATA_PROVIDERS, get_metadata_provider
        from library.scanners.epic import parse_epic_manifest_file

        self.assertGreaterEqual(len(METADATA_PROVIDERS), 6)
        for sid in ("steam", "epic", "gog", "wikipedia", "pcgamingwiki", "hltb"):
            self.assertIsNotNone(get_metadata_provider(sid), f"Отсутствует провайдер {sid}")

        with tempfile.TemporaryDirectory() as td:
            install_dir = Path(td) / "MyEpicGame"
            install_dir.mkdir()
            (install_dir / "Game.exe").write_bytes(b"MZ" + b"0" * 64)
            manifest = Path(td) / "test.item"
            manifest.write_text(
                _json.dumps({
                    "DisplayName": "Test Epic Game",
                    "AppName": "TestApp",
                    "InstallLocation": str(install_dir),
                    "LaunchExecutable": "Game.exe",
                    "AppVersionString": "1.2.3",
                }),
                encoding="utf-8",
            )
            scanned = parse_epic_manifest_file(manifest)
            self.assertIsNotNone(scanned)
            self.assertEqual(scanned.title, "Test Epic Game")
            self.assertGreater(scanned.size_bytes, 0)

    def test_all_store_scanners_protocol_and_parsers(self):
        import sqlite3
        from library.scanners import (
            STORE_SCANNERS,
            EaStoreScanner,
            EmulatorRomScanner,
            ItchStoreScanner,
            StoreScannerProtocol,
            UbisoftStoreScanner,
            XboxStoreScanner,
            parse_ea_installerdata_xml,
            parse_ea_manifest_file,
            parse_retroarch_playlist,
            parse_xbox_microsoft_game_config,
        )
        self.assertGreaterEqual(len(STORE_SCANNERS), 8)
        for scanner in STORE_SCANNERS:
            self.assertIsInstance(scanner, StoreScannerProtocol)
            self.assertTrue(bool(scanner.store_id))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # Xbox MicrosoftGame.config
            xdir = root / "XboxGames" / "HaloInfinite" / "Content"
            xdir.mkdir(parents=True)
            (xdir / "Halo.exe").write_bytes(b"MZ")
            xcfg = xdir / "MicrosoftGame.config"
            xcfg.write_text(
                '<Game><Identity Name="Microsoft.HaloInfinite" Version="1.2.3.0"/>'
                '<ShellVisuals DefaultDisplayName="Halo Infinite"/>'
                '<ExecutableList><Executable Name="Halo.exe"/></ExecutableList></Game>',
                encoding="utf-8",
            )
            xg = parse_xbox_microsoft_game_config(xcfg)
            self.assertIsNotNone(xg)
            self.assertEqual(xg.store, "xbox")
            self.assertEqual(xg.title, "Halo Infinite")
            self.assertEqual(len(XboxStoreScanner([root / "XboxGames"]).scan()), 1)

            # Ubisoft
            udir = root / "Ubi" / "ACMirage"
            udir.mkdir(parents=True)
            (udir / "ACMirage.exe").write_bytes(b"MZ")
            ugames = UbisoftStoreScanner([("6100", str(udir), "Assassin's Creed Mirage")]).scan()
            self.assertEqual(len(ugames), 1)
            self.assertEqual(ugames[0].launch_uri, "uplay://launch/6100/0")

            # EA App (.mfst + installerdata.xml)
            eadir = root / "EA" / "DeadSpace"
            (eadir / "__Installer").mkdir(parents=True)
            (eadir / "DeadSpace.exe").write_bytes(b"MZ")
            mfst = root / "EA" / "12345.mfst"
            mfst.write_text(f"?id=Origin.OFR.50.0001&dipinstallpath={eadir}&displayname=Dead+Space", encoding="utf-8")
            eg1 = parse_ea_manifest_file(mfst)
            self.assertIsNotNone(eg1)
            self.assertEqual(eg1.store, "ea")
            self.assertEqual(eg1.title, "Dead Space")

            ixml = eadir / "__Installer" / "installerdata.xml"
            ixml.write_text(
                "<DiPManifest><contentIDs><contentID>197722</contentID></contentIDs>"
                "<gameTitles><gameTitle>Dead Space Remake</gameTitle></gameTitles></DiPManifest>",
                encoding="utf-8",
            )
            eg2 = parse_ea_installerdata_xml(ixml)
            self.assertIsNotNone(eg2)
            self.assertEqual(eg2.app_id, "197722")
            self.assertGreaterEqual(len(EaStoreScanner([root / "EA"]).scan()), 1)

            # Itch.io Butler SQLite DB
            itch_db = root / "butler.db"
            conn = sqlite3.connect(str(itch_db))
            conn.execute("CREATE TABLE install_locations (id TEXT, path TEXT)")
            conn.execute("CREATE TABLE games (id INTEGER, title TEXT)")
            conn.execute(
                "CREATE TABLE caves (game_id INTEGER, install_folder_name TEXT, installed_size INTEGER, install_location_id TEXT)"
            )
            ig_dir = root / "itch_games" / "celeste"
            ig_dir.mkdir(parents=True)
            (ig_dir / "Celeste.exe").write_bytes(b"MZ")
            conn.execute("INSERT INTO install_locations VALUES ('loc1', ?)", (str(root / "itch_games"),))
            conn.execute("INSERT INTO games VALUES (4242, 'Celeste Classic')")
            conn.execute("INSERT INTO caves VALUES (4242, 'celeste', 50000000, 'loc1')")
            conn.commit()
            conn.close()
            igames = ItchStoreScanner(db_path_override=itch_db).scan()
            self.assertEqual(len(igames), 1)
            self.assertEqual(igames[0].launch_uri, "itch://games/4242")

            # Emulators (RetroArch .lpl + RPCS3 + PCSX2)
            ra_dir = root / "retroarch"
            ra_dir.mkdir()
            lpl = ra_dir / "SNES.lpl"
            lpl.write_text(
                json.dumps({"items": [{"label": "Chrono Trigger", "path": str(root / "ct.sfc"), "crc32": "ABCD1234|crc"}]}),
                encoding="utf-8",
            )
            self.assertEqual(len(parse_retroarch_playlist(lpl)), 1)

            rpcs3_dir = root / "rpcs3"
            rpcs3_dir.mkdir()
            (rpcs3_dir / "games.yml").write_text("BLUS30443: /roms/DemonsSouls\n", encoding="utf-8")

            pcsx2_dir = root / "pcsx2_roms"
            pcsx2_dir.mkdir()
            (pcsx2_dir / "Silent Hill 2.chd").write_bytes(b"CHD")

            em_games = EmulatorRomScanner(
                retroarch_playlists_dir=ra_dir,
                rpcs3_dir=rpcs3_dir,
                pcsx2_roms_dir=pcsx2_dir,
            ).scan()
            self.assertEqual(len(em_games), 3)
            self.assertEqual({g.process_name for g in em_games}, {"retroarch.exe", "rpcs3.exe", "pcsx2-qt.exe"})


    def test_scanners_health_ok_and_ubisoft_unc_guard(self):
        """v4.4: 5 новых сканеров пишут record_ok в свои зарегистрированные ключи INTEGRATION_HEALTH; Ubisoft отклоняет UNC."""
        from library.network import INTEGRATION_HEALTH, INTEGRATION_SPECS
        from library.scanners.ea import scan_ea_games
        from library.scanners.emulators import scan_emulator_games
        from library.scanners.ubisoft import build_ubisoft_scanned_game, scan_ubisoft_games
        from library.scanners.xbox import scan_xbox_games

        self.assertIsNone(build_ubisoft_scanned_game("123", r"\\evil-host\share\Game", "Game"))

        with tempfile.TemporaryDirectory() as tmp:
            empty_dir = Path(tmp)
            scan_xbox_games(roots_override=[empty_dir])
            scan_ubisoft_games(installs_override=[])
            scan_ea_games(roots_override=[empty_dir])
            scan_emulator_games(retroarch_playlists_dir=empty_dir, rpcs3_dir=empty_dir, pcsx2_roms_dir=empty_dir)

        snap = {item["key"]: item for item in INTEGRATION_HEALTH.get_summary()["integrations"]}
        for key in ("xbox_local", "ubisoft_local", "ea_local", "emulators_local", "itch_local"):
            self.assertIn(key, INTEGRATION_SPECS)
            self.assertIn(key, snap)
        for key in ("xbox_local", "ubisoft_local", "ea_local", "emulators_local"):
            self.assertGreaterEqual(snap[key]["ok_count"], 1, f"{key} должен фиксировать record_ok")


    def test_scanner_isolation_achievement_protocol_and_timeline_hints(self):
        """v4.8: изоляция сбоев сканеров в scan_all_stores, единый контракт AchievementSourceProtocol.fetch и get_type_hints."""
        import typing
        from unittest import mock
        from library.achievements.gog import GogAchievementSource
        from library.models import GameMeta, ScannedGame
        from library.scanners import orchestrator as sc_orch
        from tracker.timeline_cache import load_timeline_totals_cached

        class _BrokenScanner:
            store_id = "broken"
            def scan(self):
                raise RuntimeError("boom")

        class _GoodScanner:
            store_id = "steam"
            def scan(self):
                return [
                    ScannedGame(
                        title="Portal 2", store="steam", app_id="620",
                        install_dir="", executable_path="", process_name="portal2.exe", launch_uri="",
                    ),
                    ScannedGame(
                        title="Portal 2", store="steam", app_id="620",
                        install_dir="", executable_path="", process_name="portal2.exe", launch_uri="",
                    ),
                ]

        diag = []
        started = []
        done = []
        with mock.patch.object(sc_orch, "STORE_SCANNERS", (_BrokenScanner(), _GoodScanner())):
            found = sc_orch.scan_all_stores(
                debug_log=diag,
                on_scanner_start=lambda i, t, sid: started.append((i, t, sid)),
                on_scanner_done=lambda i, t, sid, cnt: done.append((sid, cnt)),
            )
        self.assertEqual(len(found), 1, "Сбой первого сканера не должен ронять второй, дубли должны быть удалены")
        self.assertEqual(found[0].title, "Portal 2")
        self.assertTrue(any("broken: ошибка" in line for line in diag))
        self.assertEqual(done, [("broken", 0), ("steam", 2)])

        # GogAchievementSource.fetch возвращает кортеж (items, note)
        with mock.patch("library.achievements.gog.load_gog_galaxy_achievements", return_value=([{"id": "1"}], True, "ok")):
            items, note = GogAchievementSource().fetch(GameMeta(slug="g1", title="G1", process_name="g1.exe"))
        self.assertEqual(len(items), 1)
        self.assertEqual(note, "ok")

        # Аннотации load_timeline_totals_cached валидны без NameError
        hints = typing.get_type_hints(load_timeline_totals_cached)
        self.assertIn("process_names", hints)


    def test_emulator_scanners_reject_unc_symlinks_and_clear_rom_executable_path(self):
        """Сканеры эмуляторов блокируют UNC/симлинки и не записывают ROM-файлы в executable_path."""
        from library.scanners.emulators import (
            parse_retroarch_playlist,
            scan_pcsx2_roms,
            scan_rpcs3_games,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rom_file = root / "Metroid.sfc"
            rom_file.write_bytes(b"ROMDATA")

            lpl = root / "snes.lpl"
            lpl.write_text(
                json.dumps({
                    "items": [
                        {"label": "Super Metroid", "path": str(rom_file), "crc32": "AABBCCDD|crc"},
                        {"label": "Remote ROM", "path": r"\\evil-host\share\game.sfc", "crc32": "11223344|crc"},
                    ]
                }),
                encoding="utf-8",
            )
            ra_games = parse_retroarch_playlist(lpl)
            self.assertEqual(len(ra_games), 2)
            by_title = {g.title: g for g in ra_games}
            self.assertEqual(by_title["Super Metroid"].executable_path, "")
            self.assertEqual(by_title["Super Metroid"].size_bytes, 7)
            self.assertEqual(by_title["Remote ROM"].executable_path, "")
            self.assertEqual(by_title["Remote ROM"].size_bytes, 0)
            self.assertFalse(by_title["Remote ROM"].install_dir.startswith("\\"))

            rpcs3_dir = root / "rpcs3"
            rpcs3_dir.mkdir()
            (rpcs3_dir / "games.yml").write_text(
                "BLUS30443: /roms/DemonsSouls\n"
                "BLUS99999: \\\\evil-host\\share\\BadGame\n",
                encoding="utf-8",
            )
            rpcs3_games = scan_rpcs3_games(rpcs3_dir)
            self.assertEqual([g.app_id for g in rpcs3_games], ["rpcs3:BLUS30443"])

            pcsx2_dir = root / "pcsx2"
            pcsx2_dir.mkdir()
            (pcsx2_dir / "Silent Hill 2.chd").write_bytes(b"CHD")
            pcsx2_games = scan_pcsx2_roms(pcsx2_dir)
            self.assertEqual(len(pcsx2_games), 1)
            self.assertEqual(pcsx2_games[0].executable_path, "")


    def test_unique_slug_max_length_collision_and_metadata_provider_dispatch(self):
        """_unique_slug держит <=64 символов при коллизии, а провайдеры метаданных работают через единый протокол."""
        from unittest import mock
        from library.manager import GameLibraryManager
        from library.metadata import (
            HltbMetadataProvider,
            PCGamingWikiMetadataProvider,
            SteamMetadataProvider,
            WikipediaMetadataProvider,
            apply_selected_candidate,
            search_metadata_candidates,
        )
        from library.models import GameMeta, validate_slug
        from library.network import INTEGRATION_HEALTH, set_network_policy

        # 1. _unique_slug при коллизии на 64-символьном slug
        with tempfile.TemporaryDirectory() as td:
            mgr = GameLibraryManager(Path(td))
            long_base = "a" * 64
            (mgr.games_dir / long_base).mkdir(parents=True)
            s2 = mgr._unique_slug(long_base)
            self.assertLessEqual(len(s2), 64)
            self.assertEqual(validate_slug(s2), s2)
            self.assertNotEqual(s2, long_base)
            (mgr.games_dir / s2).mkdir(parents=True)
            s3 = mgr._unique_slug(long_base)
            self.assertLessEqual(len(s3), 64)
            self.assertEqual(validate_slug(s3), s3)
            self.assertNotIn(s3, (long_base, s2))

        # 2. Провайдеры не падают с TypeError и пробрасывают аргументы корректно
        with mock.patch("library.metadata.stores._fetch_steam_source", return_value={"source": "Steam"}) as m_steam:
            res = SteamMetadataProvider().fetch("Half-Life 2", store_app_id="220", year="2004")
            self.assertEqual(res, {"source": "Steam"})
            m_steam.assert_called_once_with("Half-Life 2", known_steam_id="220")

        with mock.patch("library.metadata.wiki._fetch_wikipedia_source", return_value={"source": "Wikipedia (EN)"}) as m_wiki:
            res = WikipediaMetadataProvider().fetch("Half-Life 2", year="2004")
            self.assertEqual(res, {"source": "Wikipedia (EN)"})
            m_wiki.assert_called_once_with("Half-Life 2")

        with mock.patch("library.metadata.wiki._fetch_pcgamingwiki_source", return_value={"source": "PCGamingWiki"}) as m_pcgw:
            res = PCGamingWikiMetadataProvider().fetch("Half-Life 2", year="2004")
            self.assertEqual(res, {"source": "PCGamingWiki"})
            m_pcgw.assert_called_once_with("Half-Life 2", preferred_year="2004")

        with mock.patch("library.metadata.hltb._fetch_hltb_source", return_value={"source": "HLTB"}) as m_hltb:
            res = HltbMetadataProvider().fetch("Half-Life 2", year="2004")
            self.assertEqual(res, {"source": "HLTB"})
            m_hltb.assert_called_once_with("Half-Life 2", preferred_year="2004")

        # 3. search_metadata_candidates и apply_selected_candidate идут через провайдеров и логируют ошибки
        from library.metadata.stores import GogMetadataProvider
        set_network_policy(offline_mode=False)
        with mock.patch.object(SteamMetadataProvider, "search_candidates", side_effect=ValueError("broken steam payload")),              mock.patch.object(GogMetadataProvider, "search_candidates", return_value=[{"source": "gog", "id": "42", "title": "Test GOG"}]),              mock.patch.object(HltbMetadataProvider, "search_candidates", return_value=[]),              mock.patch.object(WikipediaMetadataProvider, "search_candidates", return_value=[]):
            cands = search_metadata_candidates("Test GOG")
            self.assertEqual(len(cands), 1)
            self.assertEqual(cands[0]["source"], "gog")
            summary = INTEGRATION_HEALTH.get_summary()
            steam_st = next((x for x in summary["integrations"] if x["key"] == "steam_store"), None)
            self.assertIsNotNone(steam_st)
            self.assertIn("broken steam payload", steam_st.get("last_error", ""))

        with tempfile.TemporaryDirectory() as td:
            meta = GameMeta(slug="test_gog", title="Test GOG", store="gog", process_name="game.exe")
            cand = {
                "source": "gog",
                "id": "42",
                "title": "Test GOG",
                "year": "2020",
                "payload": {
                    "developers": ["Studio A"],
                    "publishers": ["Pub B"],
                    "releaseDate": "2020-05-01",
                    "genres": [{"name": "RPG"}],
                },
            }
            with mock.patch("library.metadata.orchestrator._cascade_enrich_missing_metadata", return_value=[]):
                updated, ok, _ = apply_selected_candidate(meta, Path(td), cand)
            self.assertTrue(ok)
            self.assertEqual(updated.developer, "Studio A")
            self.assertEqual(updated.publisher, "Pub B")
            self.assertEqual(updated.genres, ["RPG"])

    def test_fs_probe_blocks_unc_control_paths_and_symlinks(self):
        """fs_probe отклоняет UNC-пути, управляющие символы и симлинки до обращения к ФС."""
        from library.models import GameMeta
        from library.scanners.fs_probe import (
            _clean_fs_path,
            guess_game_executable,
            is_game_installed,
            read_pe_version_info,
            resolve_game_install_dir,
        )

        self.assertEqual(_clean_fs_path(r"\\evil-host\share\game"), "")
        self.assertEqual(_clean_fs_path("//evil-host/share/game"), "")
        self.assertEqual(_clean_fs_path("C:\\Games\\bad\x00path"), "")
        self.assertEqual(guess_game_executable(r"\\evil-host\share\game", "Test"), ("", ""))
        self.assertEqual(resolve_game_install_dir(r"\\evil-host\share\game\game.exe", ""), "")
        self.assertEqual(read_pe_version_info(r"\\evil-host\share\game\game.exe"), {"version": "", "company": "", "product": ""})

        # Для метаданных с UNC-путём is_game_installed не обращается к сетевому ресурсу
        unc_meta = GameMeta(slug="unc-test", title="UNC", process_name="", install_dir=r"\\evil-host\share\game")
        self.assertTrue(is_game_installed(unc_meta))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            real_dir = root / "real_game"
            real_dir.mkdir()
            (real_dir / "Game.exe").write_bytes(b"MZ" + b"0" * 1024)
            sym_dir = root / "sym_game"
            try:
                sym_dir.symlink_to(real_dir, target_is_directory=True)
            except OSError:
                sym_dir = None
            if sym_dir is not None:
                self.assertEqual(guess_game_executable(str(sym_dir), "Game"), ("", ""))

    def test_launch_game_and_steam_epic_scanners_block_symlinks(self):
        """launch_game() и сканеры Steam/Epic отклоняют симлинки в пути и родительских каталогах."""
        from library.manager import GameLibraryManager
        from library.scanners.epic import parse_epic_manifest_file
        from library.scanners.steam import parse_steam_acf_file

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            real_dir = root / "real"
            real_dir.mkdir()
            real_exe = real_dir / "game.exe"
            real_exe.write_bytes(b"MZ")
            acf_file = real_dir / "appmanifest_10.acf"
            acf_file.write_text('"AppState" { "appid" "10" "name" "Demo" "installdir" "Demo" }', encoding="utf-8")
            item_file = real_dir / "demo.item"
            item_file.write_text('{"AppName": "Demo", "DisplayName": "Demo", "InstallLocation": "C:\\Games\\Demo"}', encoding="utf-8")

            sym_dir = root / "sym_parent"
            sym_exe = root / "sym_game.exe"
            try:
                sym_dir.symlink_to(real_dir, target_is_directory=True)
                sym_exe.symlink_to(real_exe)
            except (OSError, NotImplementedError):
                self.skipTest("Симлинки недоступны в текущем окружении")

            self.assertIsNone(parse_steam_acf_file(sym_dir / "appmanifest_10.acf"))
            self.assertIsNone(parse_epic_manifest_file(sym_dir / "demo.item"))

            mgr = GameLibraryManager(root / "app")
            meta, _ = mgr.add_game(title="SymGame", process_name="game.exe", executable_path=str(sym_exe))
            ok, msg = mgr.launch_game(meta.slug)
            self.assertFalse(ok)
            self.assertIn("Символическая ссылка", msg)

    def test_separate_custom_cover_and_icon_protection_media_search_and_storage(self):
        """Раздельная защита custom_cover/custom_icon при обновлении метаданных, поиске медиа и очистке хранилища."""
        from unittest import mock
        from library import metadata as lib_metadata
        from library.manager import GameLibraryManager
        from library.storage_maintenance import optimize_storage

        png_1x1 = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x02\x00\x00\x00\x02"
            b"\x08\x02\x00\x00\x00\xfd\xd4\x9as\x00\x00\x00\x0cIDATx\x9cc``\x00\x00"
            b"\x00\x04\x00\x01\xf6\x178U\x00\x00\x00\x00IEND\xaeB`\x82"
        )
        jpg_stub = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 64

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mgr = GameLibraryManager(root)
            meta, _ = mgr.add_game(title="Hollow Knight", process_name="hollow_knight.exe")
            gdir = mgr.game_dir(meta.slug)
            cover_src = root / "my_cover.png"
            icon_src = root / "my_icon.png"
            cover_src.write_bytes(png_1x1)
            icon_src.write_bytes(png_1x1)

            # Установка обложки не затирает отдельную иконку
            m1 = mgr.set_custom_cover(meta.slug, str(cover_src))
            self.assertIsNotNone(m1)
            self.assertTrue(m1.custom_cover)
            self.assertFalse(m1.custom_icon)
            self.assertEqual(m1.hero_image, "assets/hero.png")
            self.assertEqual(m1.icon_image, "")

            # Установка иконки ставит custom_icon=True и не трогает custom_cover
            m2 = mgr.set_custom_icon(meta.slug, str(icon_src))
            self.assertIsNotNone(m2)
            self.assertTrue(m2.custom_cover)
            self.assertTrue(m2.custom_icon)
            self.assertEqual(m2.icon_image, "assets/icon.png")

            # _apply_cover_images с custom_cover=True, custom_icon=False обновляет только icon
            m2.custom_icon = False
            calls = []
            def _fake_dl(urls, dest_stem, min_width=0):
                calls.append(dest_stem.name)
                p = dest_stem.with_suffix(".jpg")
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(jpg_stub)
                return p
            with mock.patch.object(lib_metadata.base, "_download_best_image", side_effect=_fake_dl):
                lib_metadata._apply_cover_images(
                    m2,
                    gdir,
                    ["https://cdn.example.com/hero.jpg"],
                    ["https://cdn.example.com/icon.jpg"],
                    force_cover=False,
                    force_icon=False,
                )
            self.assertEqual(calls, ["icon"])
            self.assertEqual(m2.hero_image, "assets/hero.png")
            self.assertEqual(m2.icon_image, "assets/icon.jpg")

            # Оптимизация хранилища сохраняет активные hero.png и icon.jpg, но удаляет осиротевший icon.png
            m2.custom_icon = True
            mgr.save_game(m2, mgr.get_game(meta.slug)[1])
            opt = optimize_storage(mgr.games_dir, clean_unused_covers=True, clean_orphaned_icons=False, clean_temp_files=False, compact_timelines=False)
            self.assertTrue(opt.get("ok"))
            self.assertTrue((gdir / "assets" / "hero.png").is_file())
            self.assertTrue((gdir / "assets" / "icon.jpg").is_file())
            self.assertFalse((gdir / "assets" / "icon.png").is_file())

            # Поиск медиа-кандидатов уважает офлайн-режим и возвращает превью онлайн
            prev = glib.get_network_policy()
            try:
                glib.set_network_policy(offline_mode=True)
                self.assertEqual(lib_metadata.search_media_candidates("Hollow Knight", kind="cover"), [])

                glib.set_network_policy(offline_mode=False)
                fake_steam = mock.Mock()
                fake_steam.search_candidates.return_value = [
                    {"source": "steam", "source_label": "Steam", "id": "367520", "title": "Hollow Knight", "year": "2017"}
                ]
                with (
                    mock.patch.object(lib_metadata.orchestrator, "get_metadata_provider", side_effect=lambda pid: fake_steam if pid == "steam" else None),
                    mock.patch.object(
                        lib_metadata.orchestrator,
                        "fetch_image_previews_batch",
                        side_effect=lambda urls, **kw: {u: ("data:image/png;base64,AAAA", 600, 900) for u in urls},
                    ),
                ):
                    cands = lib_metadata.search_media_candidates("Hollow Knight", kind="icon", limit=5)
                self.assertGreaterEqual(len(cands), 1)
                self.assertEqual(cands[0]["kind"], "icon")
                self.assertTrue(cands[0]["preview_data_uri"].startswith("data:image/png;base64,"))
                self.assertEqual((cands[0]["width"], cands[0]["height"]), (600, 900))
            finally:
                glib.set_network_policy(
                    offline_mode=prev["offline_mode"],
                    enabled_sources=prev["enabled_sources"],
                    ra_api_key=prev.get("ra_api_key"),
                )
    def test_epic_candidates_included_in_metadata_and_media_search(self):
        """EpicMetadataProvider.search_candidates работает через GraphQL, а search_media_candidates включает Epic и использует MEDIA_PREVIEW_MAX_BYTES."""
        from unittest import mock
        from library import network as lib_net
        from library.media_preview import MEDIA_PREVIEW_MAX_BYTES
        from library.metadata import orchestrator as meta_orch
        from library.metadata import stores as meta_stores

        fake_epic_resp = {
            "data": {
                "Catalog": {
                    "searchStore": {
                        "elements": [
                            {
                                "id": "epic-endfield-1",
                                "title": "Arknights: Endfield",
                                "description": "Action RPG",
                                "effectiveDate": "2026-01-22T00:00:00.000Z",
                                "developerDisplayName": "Hypergryph",
                                "publisherDisplayName": "Gryphline",
                                "keyImages": [
                                    {"type": "DieselGameBoxWide", "url": "https://cdn1.epicgames.com/endfield_wide.jpg"},
                                    {"type": "Thumbnail", "url": "https://cdn1.epicgames.com/endfield_thumb.jpg"},
                                ],
                                "tags": [{"name": "RPG", "groupName": "genre"}],
                            }
                        ]
                    }
                }
            }
        }

        self.assertIn("epic", [pid for pid, _ in meta_orch._CANDIDATE_SEARCH_ORDER])
        self.assertIn("epic", [pid for pid, _ in meta_orch._MEDIA_SEARCH_ORDER])

        prev = lib_net.get_network_policy()
        try:
            lib_net.set_network_policy(offline_mode=False, enabled_sources={"epic": True, "steam": False, "gog": False, "hltb": False, "wikipedia": False})
            with mock.patch.object(meta_stores, "_http_post_json", return_value=fake_epic_resp):
                cands = meta_stores.EpicMetadataProvider().search_candidates("Arknights: Endfield", limit=4)
            self.assertEqual(len(cands), 1)
            self.assertEqual(cands[0]["source"], "epic")
            self.assertEqual(cands[0]["title"], "Arknights: Endfield")
            self.assertIn("payload", cands[0])

            # resolve_candidate использует payload без повторного HTTP-вызова
            from library.models import GameMeta
            with mock.patch.object(meta_stores, "_http_post_json", side_effect=AssertionError("Не должно вызывать сеть")):
                resolved = meta_stores.EpicMetadataProvider().resolve_candidate(
                    GameMeta(slug="endfield", title="Arknights: Endfield", process_name="endfield.exe"),
                    cands[0],
                )
            self.assertIsNotNone(resolved)
            self.assertEqual(resolved["hero_urls"], ["https://cdn1.epicgames.com/endfield_wide.jpg"])
            self.assertEqual(resolved["icon_urls"], ["https://cdn1.epicgames.com/endfield_thumb.jpg"])

            # search_media_candidates включает Epic и передаёт MEDIA_PREVIEW_MAX_BYTES
            captured_max_bytes = []

            def _fake_batch(urls, **kwargs):
                captured_max_bytes.append(kwargs.get("max_bytes"))
                return {u: ("data:image/jpeg;base64,AA==", 1920, 1080) for u in urls}

            with mock.patch.object(meta_stores, "_http_post_json", return_value=fake_epic_resp),                  mock.patch.object(meta_orch, "fetch_image_previews_batch", side_effect=_fake_batch):
                media_cover = meta_orch.search_media_candidates("Arknights: Endfield", kind="cover", limit=6)
                media_icon = meta_orch.search_media_candidates("Arknights: Endfield", kind="icon", limit=6)
            self.assertEqual(len(media_cover), 1)
            self.assertEqual(media_cover[0]["source"], "epic")
            self.assertEqual(media_cover[0]["url"], "https://cdn1.epicgames.com/endfield_wide.jpg")
            self.assertEqual(len(media_icon), 1)
            self.assertEqual(media_icon[0]["url"], "https://cdn1.epicgames.com/endfield_thumb.jpg")
            self.assertEqual(captured_max_bytes, [MEDIA_PREVIEW_MAX_BYTES, MEDIA_PREVIEW_MAX_BYTES])
        finally:
            lib_net.set_network_policy(**prev)


    def test_macos_store_locations_and_gog_galaxy_installed(self):
        """macOS: Steam/Epic/GOG ищутся в Application Support, установленные игры GOG читаются из galaxy-2.0.db."""
        from unittest import mock
        from library.scanners.base import find_gog_galaxy_db, find_steam_roots
        from library.scanners.epic import _discover_epic_paths
        from library.scanners.fs_probe import _guess_macos_app
        from library.scanners.gog import _scan_gog_galaxy_installed
        from library.scanners.steam import parse_steam_acf_file

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            steam = home / "Library" / "Application Support" / "Steam"
            steam.mkdir(parents=True)
            with mock.patch("library.scanners.base.IS_MACOS", True), mock.patch("library.scanners.base.IS_WINDOWS", False), mock.patch("library.scanners.base.Path.home", return_value=home):
                self.assertEqual(find_steam_roots(), [steam])
                dbs = find_gog_galaxy_db()
            self.assertIn(home / "Library" / "Application Support" / "GOG.com" / "Galaxy" / "storage" / "galaxy-2.0.db", dbs)
            self.assertIn(Path("/Users/Shared/GOG.com/Galaxy/storage/galaxy-2.0.db"), dbs)
            self.assertIn(Path("/Users/Shared/GOG.com/Galaxy/Storage/galaxy-2.0.db"), dbs)

            with mock.patch("library.scanners.epic.IS_MACOS", True), mock.patch("library.scanners.epic.Path.home", return_value=home):
                manifest_dirs, dat_files = _discover_epic_paths()
            support = home / "Library" / "Application Support" / "Epic"
            self.assertIn(support / "EpicGamesLauncher" / "Data" / "Manifests", manifest_dirs)
            self.assertIn(support / "Epic Games Launcher" / "Data" / "Manifests", manifest_dirs)
            self.assertIn(support / "EpicGamesLauncher" / "Data" / "LauncherInstalled.dat", dat_files)

            install = home / "steamapps" / "common" / "Demo"
            (install / "Demo.app").mkdir(parents=True)
            acf = home / "steamapps" / "appmanifest_42.acf"
            acf.write_text('"appid" "42" "name" "Demo Game" "installdir" "Demo"\n', encoding="utf-8")
            with (
                mock.patch("library.scanners.fs_probe.IS_MACOS", True),
                mock.patch("library.scanners.macos_bundle.has_symlink_in_path", return_value=False),
                mock.patch("library.scanners.base.has_symlink_in_path", return_value=False),
            ):
                scanned = parse_steam_acf_file(acf)
            self.assertIsNotNone(scanned)
            self.assertEqual(scanned.process_name, "Demo.app")
            self.assertEqual(scanned.launch_uri, "steam://rungameid/42")

            app_dir = home / "Library" / "Application Support" / "GOG.com" / "Galaxy" / "storage"
            app_dir.mkdir(parents=True)
            dbp = app_dir / "galaxy-2.0.db"
            conn = sqlite3.connect(dbp)
            conn.execute("CREATE TABLE LimitedDetails (productId INTEGER, title TEXT)")
            conn.execute("CREATE TABLE InstalledBaseProducts (productId INTEGER, installationPath TEXT)")
            conn.execute("CREATE TABLE GameTimes (releaseKey TEXT, minutesInGame INTEGER)")
            conn.execute("INSERT INTO LimitedDetails VALUES (77, 'Hollow Knight')")
            conn.execute("INSERT INTO InstalledBaseProducts VALUES (77, ?)", (str(install),))
            conn.execute("INSERT INTO GameTimes VALUES ('gog_77', 15)")
            conn.commit()
            conn.close()
            (install / "Hollow Knight.app").mkdir()
            with (
                mock.patch("library.scanners.fs_probe.IS_MACOS", True),
                mock.patch("library.scanners.macos_bundle.has_symlink_in_path", return_value=False),
                mock.patch("tracker.io_utils.has_symlink_in_path", return_value=False),
            ):
                gog_games = _scan_gog_galaxy_installed(dbp)
            self.assertEqual(len(gog_games), 1)
            self.assertEqual(gog_games[0].title, "Hollow Knight")
            self.assertEqual(gog_games[0].store, "gog")
            self.assertEqual(gog_games[0].app_id, "77")
            self.assertEqual(gog_games[0].launch_uri, "goggalaxy://openGameView/77")
            self.assertEqual(gog_games[0].store_playtime_sec, 900)
            self.assertEqual(gog_games[0].process_name, "Hollow Knight.app")

            with mock.patch("library.scanners.macos_bundle.has_symlink_in_path", return_value=False):
                found_apps = _guess_macos_app(str(install), "Demo Game")
            self.assertEqual(found_apps[1], "Demo.app")

            from library.manager import GameLibraryManager
            from library.models import GameMeta
            from library.scanners.fs_probe import is_game_installed

            bundle = install / "Demo.app"
            installed = GameMeta(
                slug="demo",
                title="Demo Game",
                process_name="Demo",
                executable_path=str(bundle),
                install_dir=str(install),
            )
            self.assertTrue(is_game_installed(installed))
            stale = GameMeta(
                slug="demo",
                title="Demo Game",
                process_name="Demo",
                executable_path=str(install / "Old Demo.app"),
                install_dir=str(install),
            )
            self.assertTrue(is_game_installed(stale))
            empty = home / "empty-install"
            empty.mkdir()
            missing = GameMeta(
                slug="demo",
                title="Demo Game",
                process_name="Demo",
                executable_path=str(empty / "Missing.app"),
                install_dir=str(empty),
            )
            self.assertFalse(is_game_installed(missing))

            mgr = GameLibraryManager(home / "library")
            meta, _prof = mgr.add_game(
                title="Demo Game",
                process_name="Demo",
                executable_path=str(bundle),
                install_dir=str(install),
            )
            with (
                mock.patch("library.game_launch.IS_MACOS", True),
                mock.patch("library.game_launch.IS_WINDOWS", False),
                mock.patch("library.models.IS_WINDOWS", False),
                mock.patch("library.game_launch.has_symlink_in_path", return_value=False),
                mock.patch("library.game_launch.subprocess.Popen") as popen,
            ):
                ok, msg = mgr.launch_game(meta.slug)
            self.assertTrue(ok, msg)
            popen.assert_called_once_with(["open", str(bundle.resolve())])


    def test_gog_galaxy_installed_fills_disk_fields_without_exe_stub(self):
        """Galaxy на macOS берёт размер, версию и дату с диска и не подставляет .exe."""
        import plistlib
        import re
        from unittest import mock
        from library.scanners.gog import _scan_gog_galaxy_installed

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            played = home / "Hollow"
            played.mkdir()
            payload = played / "payload.bin"
            payload.write_bytes(b"x" * 1000)
            (played / "goggame-77.info").write_text(
                json.dumps({"version": "1.5.78.11833", "gameId": "77"}),
                encoding="utf-8",
            )
            app = played / "Hollow Knight.app"
            macos = app / "Contents" / "MacOS"
            macos.mkdir(parents=True)
            plist_path = app / "Contents" / "Info.plist"
            plist_path.write_bytes(plistlib.dumps({
                "CFBundleExecutable": "hollow",
                "CFBundleName": "Hollow Knight",
                "CFBundleShortVersionString": "9.9.9",
            }))
            macho = macos / "hollow"
            macho.write_bytes(b"\xfe\xed\xfa\xcf" + b"m" * 64)

            plist_only = home / "PlistOnly"
            plist_app = plist_only / "Plist Game.app"
            (plist_app / "Contents").mkdir(parents=True)
            (plist_app / "Contents" / "Info.plist").write_bytes(plistlib.dumps({
                "CFBundleShortVersionString": "2.1.0",
                "CFBundleExecutable": "plistgame",
            }))

            missing = home / "Missing"
            missing.mkdir()

            dbp = home / "galaxy-2.0.db"
            conn = sqlite3.connect(dbp)
            conn.execute("CREATE TABLE LimitedDetails (productId INTEGER, title TEXT)")
            conn.execute("CREATE TABLE InstalledBaseProducts (productId INTEGER, installationPath TEXT)")
            conn.executemany(
                "INSERT INTO LimitedDetails VALUES (?, ?)",
                [(77, "Hollow Knight"), (88, "Plist Game"), (99, "Lost Title")],
            )
            conn.executemany(
                "INSERT INTO InstalledBaseProducts VALUES (?, ?)",
                [(77, str(played)), (88, str(plist_only)), (99, str(missing))],
            )
            conn.commit()
            conn.close()

            expected_size = (
                payload.stat().st_size
                + (played / "goggame-77.info").stat().st_size
                + plist_path.stat().st_size
                + macho.stat().st_size
            )
            with (
                mock.patch("library.scanners.fs_probe.IS_MACOS", True),
                mock.patch("library.scanners.gog.IS_MACOS", True),
                mock.patch("library.scanners.macos_bundle.has_symlink_in_path", return_value=False),
            ):
                games = _scan_gog_galaxy_installed(dbp)
            by_id = {game.app_id: game for game in games}
            hollow = by_id["77"]
            self.assertEqual(hollow.process_name, "hollow")
            self.assertEqual(hollow.size_bytes, expected_size)
            self.assertEqual(hollow.version, "1.5.78.11833")
            self.assertRegex(hollow.last_updated, r"^\d{4}-\d{2}-\d{2}$")
            self.assertNotIn(".exe", hollow.process_name)

            plist_game = by_id["88"]
            self.assertEqual(plist_game.version, "2.1.0")
            self.assertTrue(plist_game.executable_path.endswith("Plist Game.app"))
            self.assertFalse(plist_game.process_name.lower().endswith(".exe"))

            lost = by_id["99"]
            self.assertEqual(lost.process_name, "lost_title.app")
            self.assertEqual(lost.size_bytes, 0)
            self.assertEqual(lost.version, "")
            self.assertRegex(lost.last_updated, re.compile(r"^\d{4}-\d{2}-\d{2}$"))

            with (
                mock.patch("library.scanners.fs_probe.IS_MACOS", False),
                mock.patch("library.scanners.gog.IS_MACOS", False),
                mock.patch("library.scanners.macos_bundle.has_symlink_in_path", return_value=False),
            ):
                windows_stub = _scan_gog_galaxy_installed(dbp)
            lost_win = next(game for game in windows_stub if game.app_id == "99")
            self.assertEqual(lost_win.process_name, "lost_title.exe")


    def test_guess_game_executable_resolves_macos_bundle(self):
        """На macOS общий резолв берёт бандл .app и не возвращает .exe. Без macOS остаётся .exe."""
        from unittest import mock
        from library.scanners.fs_probe import guess_game_executable

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "Demo"
            root.mkdir()
            (root / "Demo.app").mkdir()
            (root / "Demo.exe").write_bytes(b"MZ" + b"0" * 1024)
            exe_only = Path(td) / "ExeOnly"
            exe_only.mkdir()
            (exe_only / "Game.exe").write_bytes(b"MZ" + b"0" * 2048)
            with (
                mock.patch("library.scanners.fs_probe.IS_MACOS", True),
                mock.patch("library.scanners.macos_bundle.has_symlink_in_path", return_value=False),
                mock.patch("library.scanners.fs_probe.has_symlink_in_path", return_value=False),
            ):
                app_path, app_proc = guess_game_executable(str(root), "Demo")
                exe_path, exe_proc = guess_game_executable(str(exe_only), "Game")
            self.assertTrue(app_path.endswith("Demo.app"), app_path)
            self.assertEqual(app_proc, "Demo.app")
            self.assertEqual(exe_path, "")
            self.assertEqual(exe_proc, "")
            with (
                mock.patch("library.scanners.fs_probe.IS_MACOS", False),
                mock.patch("library.scanners.fs_probe.has_symlink_in_path", return_value=False),
            ):
                win_path, win_proc = guess_game_executable(str(root), "Demo")
            self.assertTrue(win_path.endswith("Demo.exe"), win_path)
            self.assertEqual(win_proc, "Demo.exe")


    def test_horizon_and_minecraft_env_dirs_reject_unc(self):
        """APPDATA, LOCALAPPDATA, Program Files и XDG_DATA_HOME с UNC не становятся каталогом сканера."""
        from unittest import mock
        from tracker.io_utils import is_unc_or_control_path
        from library.scanners.horizon import _horizon_launcher_dirs, _horizon_launcher_executable
        from library.scanners.minecraft import _minecraft_data_dirs, _minecraft_launcher_executable

        unc = r"\\evil\share"
        env = {
            "APPDATA": unc,
            "LOCALAPPDATA": unc,
            "XDG_DATA_HOME": unc,
            "ProgramFiles(x86)": unc,
            "PROGRAMFILES": unc,
        }
        with (
            mock.patch.dict(os.environ, env, clear=False),
            mock.patch("library.scanners.horizon.IS_WINDOWS", True),
            mock.patch("library.scanners.horizon.IS_MACOS", False),
            mock.patch("library.scanners.minecraft.IS_WINDOWS", True),
            mock.patch("library.scanners.minecraft.IS_MACOS", False),
            mock.patch("library.scanners.horizon._safe_dir", return_value=True),
            mock.patch("library.scanners.minecraft._safe_dir", return_value=True),
            mock.patch("library.scanners.base._safe_file", return_value=True),
        ):
            self.assertEqual(_horizon_launcher_dirs(), [])
            self.assertEqual(_horizon_launcher_executable(), "")
            self.assertEqual(_minecraft_data_dirs(), [])
            self.assertEqual(_minecraft_launcher_executable(), "")
        with (
            mock.patch.dict(os.environ, env, clear=False),
            mock.patch("library.scanners.horizon.IS_WINDOWS", False),
            mock.patch("library.scanners.horizon.IS_MACOS", False),
            mock.patch("library.scanners.horizon._safe_dir", return_value=True),
        ):
            dirs = _horizon_launcher_dirs()
            self.assertEqual(len(dirs), 1)
            self.assertFalse(is_unc_or_control_path(str(dirs[0])))
            self.assertTrue(
                str(dirs[0]).endswith(".local/share/horizon-launcher")
                or str(dirs[0]).endswith(".local\\share\\horizon-launcher")
            )


    def test_minecraft_and_horizon_installed_versions(self):
        """Официальный Minecraft берётся по client.jar, Horizon — по выбранной установленной версии."""
        from datetime import datetime
        from unittest import mock
        from library.scanners.horizon import scan_horizon_games
        from library.scanners.minecraft import scan_minecraft_games

        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch("library.scanners.base.has_symlink_in_path", return_value=False),
            mock.patch("library.scanners.macos_bundle.has_symlink_in_path", return_value=False),
            mock.patch("library.scanners.store_clients.has_symlink_in_path", return_value=False),
        ):
            root = Path(td)
            data_dir = root / "minecraft"
            for version_id, with_jar in (("1.21.1", True), ("1.21.2-snapshot", False)):
                ver = data_dir / "versions" / version_id
                ver.mkdir(parents=True)
                (ver / f"{version_id}.json").write_text("{}", encoding="utf-8")
                if with_jar:
                    (ver / f"{version_id}.jar").write_bytes(b"jar")
            extra = data_dir / "versions" / "1.20.4"
            extra.mkdir()
            (extra / "1.20.4.jar").write_bytes(b"jar")
            launcher = root / "Minecraft.app" / "Contents" / "MacOS" / "launcher"
            launcher.parent.mkdir(parents=True)
            launcher.write_bytes(b"bin")

            games = scan_minecraft_games(data_dir, launcher)
            self.assertEqual([g.app_id for g in games], ["1.20.4", "1.21.1"])
            self.assertEqual({g.store for g in games}, {"minecraft"})
            self.assertEqual(games[0].title, "Minecraft 1.20.4")
            self.assertEqual(games[0].executable_path, str(launcher))
            from tracker.platform_gate import IS_MACOS
            self.assertEqual(games[0].process_name, "1.20.4.jar" if IS_MACOS else "launcher")

            horizon_dir = root / "horizon-launcher"
            selected = horizon_dir / "versions" / "nightly-test"
            selected.mkdir(parents=True)
            (selected / ".installed").write_bytes(b"")
            outside = root / "outside"
            outside.mkdir()
            (outside / ".installed").write_bytes(b"")
            (horizon_dir / "settings.json").write_text(
                json.dumps({"selected": "../outside"}),
                encoding="utf-8",
            )
            (horizon_dir / "instances.json").write_text(
                json.dumps({"instances": {"horizon": {"played_secs": 120, "last_played": 1700000000}}}),
                encoding="utf-8",
            )
            binary = root / "Horizon.app" / "Contents" / "MacOS" / "horizon-launcher"
            binary.parent.mkdir(parents=True)
            binary.write_bytes(b"bin")

            skipped = scan_horizon_games(horizon_dir, binary)
            self.assertEqual(len(skipped), 1)
            self.assertEqual(skipped[0].app_id, "nightly-test")
            self.assertEqual(skipped[0].store, "horizon")
            self.assertEqual(skipped[0].title, "Horizon")
            self.assertEqual(skipped[0].store_playtime_sec, 120.0)
            self.assertEqual(skipped[0].executable_path, str(binary))
            self.assertEqual(skipped[0].last_updated, datetime.fromtimestamp(1700000000).strftime("%Y-%m-%d"))


    def test_horizon_broken_json_is_recorded_and_not_marked_ok(self):
        """Битый settings.json / instances.json пишется в INTEGRATION_HEALTH и не затирается record_ok."""
        from unittest import mock
        from library.network import INTEGRATION_HEALTH
        from library.scanners.horizon import scan_horizon_games

        def _health() -> dict:
            for item in INTEGRATION_HEALTH.get_summary()["integrations"]:
                if item["key"] == "horizon_local":
                    return item
            raise AssertionError("horizon_local")

        def _layout(root: Path, settings: str | None, instances: str | None) -> tuple[Path, Path]:
            horizon_dir = root / "horizon-launcher"
            selected = horizon_dir / "versions" / "nightly-test"
            selected.mkdir(parents=True)
            (selected / ".installed").write_bytes(b"")
            if settings is not None:
                (horizon_dir / "settings.json").write_text(settings, encoding="utf-8")
            if instances is not None:
                (horizon_dir / "instances.json").write_text(instances, encoding="utf-8")
            binary = root / "Horizon.app" / "Contents" / "MacOS" / "horizon-launcher"
            binary.parent.mkdir(parents=True)
            binary.write_bytes(b"bin")
            return horizon_dir, binary

        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch("library.scanners.base.has_symlink_in_path", return_value=False),
            mock.patch("library.scanners.macos_bundle.has_symlink_in_path", return_value=False),
            mock.patch("library.scanners.store_clients.has_symlink_in_path", return_value=False),
        ):
            root = Path(td)
            try:
                INTEGRATION_HEALTH.clear()
                ok_before = _health()["ok_count"]
                horizon_dir, binary = _layout(root / "broken-settings", "{", None)
                games = scan_horizon_games(horizon_dir, binary)
                broken = _health()
                self.assertEqual([g.app_id for g in games], ["nightly-test"])
                self.assertEqual(games[0].store_playtime_sec, 0.0)
                self.assertEqual(broken["ok_count"], ok_before)
                self.assertGreaterEqual(broken["consecutive_errors"], 1)
                self.assertEqual(broken["last_category"], "parse_error")
                self.assertIn("settings.json", broken["last_error"])
                self.assertIn("settings.json", broken["last_context"])

                INTEGRATION_HEALTH.clear()
                ok_before = _health()["ok_count"]
                horizon_dir, binary = _layout(
                    root / "broken-instances",
                    json.dumps({"selected": "nightly-test"}),
                    "[]",
                )
                games = scan_horizon_games(horizon_dir, binary)
                broken = _health()
                self.assertEqual(games[0].app_id, "nightly-test")
                self.assertEqual(games[0].store_playtime_sec, 0.0)
                self.assertEqual(broken["ok_count"], ok_before)
                self.assertGreaterEqual(broken["consecutive_errors"], 1)
                self.assertEqual(broken["last_category"], "parse_error")
                self.assertIn("instances.json", broken["last_error"])

                INTEGRATION_HEALTH.clear()
                ok_before = _health()["ok_count"]
                horizon_dir, binary = _layout(root / "missing-json", None, None)
                games = scan_horizon_games(horizon_dir, binary)
                healthy = _health()
                self.assertEqual(games[0].app_id, "nightly-test")
                self.assertEqual(games[0].store_playtime_sec, 0.0)
                self.assertEqual(healthy["ok_count"], ok_before + 1)
                self.assertEqual(healthy["consecutive_errors"], 0)

                INTEGRATION_HEALTH.clear()
                ok_before = _health()["ok_count"]
                horizon_dir, binary = _layout(
                    root / "valid-json",
                    json.dumps({"selected": "nightly-test"}),
                    json.dumps({"instances": {"horizon": {"played_secs": 15, "last_played": 1700000000}}}),
                )
                games = scan_horizon_games(horizon_dir, binary)
                healthy = _health()
                self.assertEqual(games[0].store_playtime_sec, 15.0)
                self.assertEqual(healthy["ok_count"], ok_before + 1)
                self.assertEqual(healthy["consecutive_errors"], 0)
            finally:
                INTEGRATION_HEALTH.clear()


    def test_macos_bundle_process_name_matches_psutil(self):
        """Бандл без суффикса .app и .app с Mach-O дают имя процесса, а не stardew_valley.exe / Foo.app."""
        from unittest import mock
        from library.scanners.fs_probe import _guess_macos_app, macos_launch_process_names

        macho = b"\xcf\xfa\xed\xfe" + b"\x00" * 64
        plist = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleExecutable</key><string>StardewValley</string>
<key>CFBundleName</key><string>Stardew Valley</string>
</dict></plist>
"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "Stardew Valley"
            macos = root / "Contents" / "MacOS"
            macos.mkdir(parents=True)
            (root / "Contents" / "Info.plist").write_text(plist, encoding="utf-8")
            (macos / "StardewValley").write_text("#!/bin/bash\n", encoding="utf-8")
            (macos / "Stardew Valley").write_bytes(macho)
            terraria = Path(td) / "Terraria" / "Terraria.app" / "Contents" / "MacOS"
            terraria.mkdir(parents=True)
            (terraria.parent / "Info.plist").write_text(
                plist.replace("StardewValley", "Terraria").replace("Stardew Valley", "Terraria"),
                encoding="utf-8",
            )
            (terraria / "Terraria").write_text("#!/bin/bash\n", encoding="utf-8")
            (terraria / "Terraria.bin.osx").write_bytes(macho)
            with (
                mock.patch("library.scanners.macos_bundle.has_symlink_in_path", return_value=False),
                mock.patch("library.scanners.store_clients.has_symlink_in_path", return_value=False),
            ):
                bundle, proc = _guess_macos_app(str(root), "Stardew Valley")
                self.assertEqual(Path(bundle).name, "Stardew Valley")
                self.assertEqual(proc, "Stardew Valley")
                aliases = macos_launch_process_names(str(root), "", "stardew_valley.exe")
                self.assertEqual(aliases[0], "Stardew Valley")
                self.assertIn("StardewValley", aliases)
                app_bundle, app_proc = _guess_macos_app(str(Path(td) / "Terraria"), "Terraria")
                self.assertTrue(app_bundle.endswith("Terraria.app"))
                self.assertEqual(app_proc, "Terraria")
                app_aliases = macos_launch_process_names(
                    str(Path(td) / "Terraria"),
                    str(Path(td) / "Terraria" / "Terraria.app"),
                    "Terraria.app",
                )
                self.assertEqual(app_aliases[0], "Terraria")
                self.assertIn("Terraria.bin.osx", app_aliases)
                self.assertIn("Terraria.bin.os", app_aliases)
                kept = macos_launch_process_names(str(root), "", "Stardew Valley")
                self.assertEqual(kept, [])


    def test_macos_bundle_plist_symlink_and_declared_executable(self):
        """Симлинк Info.plist не делает папку бандлом, а CFBundleExecutable выбирает файл внутри .app."""
        import plistlib
        from unittest import mock
        from library.scanners.macos_bundle import _is_macos_bundle, is_macos_app_bundle, macos_bundle_executable

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            valley = root / "Stardew Valley"
            (valley / "Contents").mkdir(parents=True)
            real_plist = root / "real.plist"
            real_plist.write_text("not a link", encoding="utf-8")
            info = valley / "Contents" / "Info.plist"
            try:
                info.symlink_to(real_plist)
            except OSError:
                self.skipTest("Симлинки недоступны в текущем окружении")
            self.assertFalse(_is_macos_bundle(valley))
            self.assertFalse(is_macos_app_bundle(valley))
            info.unlink()
            info.write_text("plist", encoding="utf-8")
            self.assertTrue(_is_macos_bundle(valley))
            self.assertTrue(is_macos_app_bundle(valley))

            empty_app = root / "Game.app"
            empty_app.mkdir()
            self.assertTrue(is_macos_app_bundle(empty_app))
            self.assertFalse(_is_macos_bundle(empty_app))

            app = root / "Demo.app"
            macos = app / "Contents" / "MacOS"
            macos.mkdir(parents=True)
            (app / "Contents" / "Info.plist").write_bytes(plistlib.dumps({"CFBundleExecutable": "RealGame"}))
            (macos / "helper").write_bytes(b"helper")
            (macos / "RealGame").write_bytes(b"game")
            (macos / "Demo").write_bytes(b"stem")
            with mock.patch("library.scanners.macos_bundle.has_symlink_in_path", return_value=False):
                found = macos_bundle_executable(app)
            self.assertTrue(found.endswith("RealGame"), found)


    def test_find_matching_game_skips_different_app_ids_and_strip_demo_suffix(self):
        """Разные app_id одного магазина не склеиваются по общему _clean_proc_key, а strip_demo_suffix точен."""
        from library.models import strip_demo_suffix

        self.assertEqual(strip_demo_suffix("Hades II Demo"), "Hades II")
        self.assertEqual(strip_demo_suffix("Lies of P (Demo)"), "Lies of P")
        self.assertEqual(strip_demo_suffix("My Game - Playtest"), "My Game")
        self.assertEqual(strip_demo_suffix("My Game: Prologue"), "My Game")
        self.assertEqual(strip_demo_suffix("My Game Free Trial"), "My Game")
        # Не затрагивает обычные названия игр
        self.assertEqual(strip_demo_suffix("Demon's Souls"), "Demon's Souls")
        self.assertEqual(strip_demo_suffix("Trials Rising"), "Trials Rising")
        self.assertEqual(strip_demo_suffix("Trials of Mana"), "Trials of Mana")

        with tempfile.TemporaryDirectory() as td:
            mgr = glib.GameLibraryManager(Path(td))
            demo_meta, _ = mgr.add_game(
                title="Awesome RPG Demo",
                process_name="AwesomeRPG-Win64-Shipping.exe",
                store="steam",
                app_id="1001",
                install_dir=r"C:\Games\AwesomeRPG_Demo",
            )
            # Полная игра того же магазина с другим app_id и тем же .exe не должна склеиваться с demo
            matched_full = mgr.find_matching_game(
                "steam",
                "1002",
                "AwesomeRPG-Win64-Shipping.exe",
                "Awesome RPG",
                r"C:\Games\AwesomeRPG",
            )
            self.assertIsNone(matched_full)

            # А тот же app_id продолжает сопоставляться корректно
            matched_same = mgr.find_matching_game(
                "steam",
                "1001",
                "AwesomeRPG-Win64-Shipping.exe",
                "Awesome RPG Demo",
                r"C:\Games\AwesomeRPG_Demo",
            )
            self.assertIsNotNone(matched_same)
            self.assertEqual(matched_same[0].slug, demo_meta.slug)


    def test_ea_scanner_depth_limit_and_xbox_fixed_drives_filter(self):
        """Регрессия: EA-сканер ограничивает глубину обхода, а Xbox-сканер фильтрует только DRIVE_FIXED."""
        import types
        from unittest import mock
        from library.scanners import ea as ea_mod
        from library.scanners import xbox as xbox_mod

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            shallow = root / "Sub1" / "Sub2"
            shallow.mkdir(parents=True)
            (shallow / "game1.mfst").write_text(
                "id=111&dipinstallpath=" + str(shallow).replace("\\", "/"),
                encoding="utf-8",
            )
            deep = root / "a" / "b" / "c" / "d" / "e" / "f"
            deep.mkdir(parents=True)
            (deep / "too_deep.mfst").write_text(
                "id=222&dipinstallpath=" + str(deep).replace("\\", "/"),
                encoding="utf-8",
            )
            mfst_files, _xml = ea_mod._collect_ea_manifests(root, max_depth=4, max_seconds=3.0)
            names = {f.name for f in mfst_files}
            self.assertIn("game1.mfst", names)
            self.assertNotIn("too_deep.mfst", names)

        # Проверка фильтрации DRIVE_FIXED: C (fixed=3), D (cdrom=5), Z (remote=4)
        bitmask = (1 << 2) | (1 << 3) | (1 << 25)  # C, D, Z
        drive_types = {"C:\\": 3, "D:\\": 5, "Z:\\": 4}
        fake_kernel32 = types.SimpleNamespace(
            GetLogicalDrives=lambda: bitmask,
            GetDriveTypeW=lambda path: drive_types.get(path, 1),
        )
        fake_ctypes = types.SimpleNamespace(windll=types.SimpleNamespace(kernel32=fake_kernel32))
        with mock.patch.object(xbox_mod, "IS_WINDOWS", True), mock.patch.dict("sys.modules", {"ctypes": fake_ctypes}):
            self.assertEqual(xbox_mod._iter_local_fixed_drives(), ["C"])

    def test_cross_store_games_do_not_collide_or_leak_launch_uri(self):
        """Регрессия: одна игра в разных магазинах не перезатирает друг друга и не получает чужой launch_uri."""
        from launcher.api_helpers import annotate_scanned_games, apply_scanned_games, merge_local_scan_into_meta
        from library.manager import GameLibraryManager
        from library.models import ScannedGame, is_launch_uri_compatible_with_store, stores_conflict

        self.assertTrue(stores_conflict("steam", "gog"))
        self.assertTrue(stores_conflict("gog", "epic"))
        self.assertFalse(stores_conflict("manual", "gog"))
        self.assertFalse(stores_conflict("steam", "steam"))

        self.assertTrue(is_launch_uri_compatible_with_store("steam://rungameid/1091500", "steam"))
        self.assertFalse(is_launch_uri_compatible_with_store("steam://rungameid/1091500", "gog"))
        self.assertTrue(is_launch_uri_compatible_with_store("goggalaxy://openGameView/1423049311", "gog"))
        self.assertFalse(is_launch_uri_compatible_with_store("goggalaxy://openGameView/1423049311", "steam"))
        self.assertTrue(is_launch_uri_compatible_with_store("", "gog"))

        with tempfile.TemporaryDirectory() as td:
            mgr = GameLibraryManager(Path(td))
            steam_sg = ScannedGame(
                title="Cyberpunk 2077",
                store="steam",
                app_id="1091500",
                install_dir=str(Path(td) / "Steam" / "CP2077"),
                executable_path=str(Path(td) / "Steam" / "CP2077" / "Cyberpunk2077.exe"),
                process_name="Cyberpunk2077.exe",
                launch_uri="steam://rungameid/1091500",
            )
            gog_sg = ScannedGame(
                title="Cyberpunk 2077",
                store="gog",
                app_id="1423049311",
                install_dir=str(Path(td) / "GOG" / "CP2077"),
                executable_path=str(Path(td) / "GOG" / "CP2077" / "Cyberpunk2077.exe"),
                process_name="Cyberpunk2077.exe",
                launch_uri="",
            )

            # Одновременный импорт Steam + GOG копий создаёт 2 независимые записи
            added, updated, _ = apply_scanned_games(mgr, [steam_sg.to_dict(), gog_sg.to_dict()], fetch_covers=False)
            self.assertEqual(added, 2)
            self.assertEqual(updated, 0)

            games = mgr.list_games()
            self.assertEqual(len(games), 2)
            by_store = {m.store: m for m, _ in games}
            self.assertEqual(set(by_store.keys()), {"steam", "gog"})
            self.assertEqual(by_store["steam"].launch_uri, "steam://rungameid/1091500")
            self.assertEqual(by_store["gog"].launch_uri, "")

            # find_matching_game не смешивает магазины
            m_gog = mgr.find_matching_game("gog", "1423049311", "Cyberpunk2077.exe", "Cyberpunk 2077")
            self.assertIsNotNone(m_gog)
            self.assertEqual(m_gog[0].store, "gog")
            m_epic = mgr.find_matching_game("epic", "epic_cp", "Cyberpunk2077.exe", "Cyberpunk 2077")
            self.assertIsNone(m_epic)

            # merge_local_scan_into_meta не позволяет Steam-скану перезаписать GOG-игру
            gog_meta = by_store["gog"]
            self.assertFalse(merge_local_scan_into_meta(gog_meta, steam_sg))
            self.assertEqual(gog_meta.store, "gog")
            self.assertEqual(gog_meta.launch_uri, "")

            # Если у старой сломанной GOG-игры остался steam:// URI, сканер предлагает исправление и очищает его
            gog_meta.launch_uri = "steam://rungameid/1091500"
            _, gog_prof = mgr.get_game(gog_meta.slug)
            mgr.save_game(gog_meta, gog_prof)
            annotated = annotate_scanned_games(mgr, [gog_sg])
            self.assertEqual(len(annotated), 1)
            self.assertIn("исправление URI запуска", annotated[0]["update_reasons"])
            repaired_pair = mgr.update_game_from_scan(gog_meta.slug, gog_sg.to_dict())
            self.assertIsNotNone(repaired_pair)
            self.assertEqual(repaired_pair[0].launch_uri, "")

    def test_launch_game_handles_winerror_740_with_uac_and_friendly_messages(self):
        """Регрессия: при WinError 740 launch_game запускает через UAC и не показывает сырой текст WinError 740."""
        from unittest import mock
        from library import game_launch as launch_mod
        from library.manager import GameLibraryManager

        with tempfile.TemporaryDirectory() as td:
            mgr = GameLibraryManager(Path(td))
            exe_file = Path(td) / "elevated_game.exe"
            exe_file.write_bytes(b"MZ")
            meta, _ = mgr.add_game(
                title="Admin Game",
                process_name="elevated_game.exe",
                executable_path=str(exe_file),
            )

            err_740 = OSError(13, "Запрошенная операция требует повышения")
            err_740.winerror = 740

            # 1. При подтверждении UAC игра запускается успешно
            with mock.patch.object(launch_mod, "IS_WINDOWS", True), \
                 mock.patch.object(launch_mod.subprocess, "Popen", side_effect=err_740), \
                 mock.patch.object(GameLibraryManager, "_launch_exe_elevated", return_value=(True, "")) as mock_uac:
                ok, msg = mgr.launch_game(meta.slug)
            self.assertTrue(ok)
            self.assertIn("от имени администратора", msg)
            self.assertEqual(mock_uac.call_count, 1)

            # 2. При отклонении UAC возвращается понятное сообщение без [WinError 740]
            with mock.patch.object(launch_mod, "IS_WINDOWS", True), \
                 mock.patch.object(launch_mod.subprocess, "Popen", side_effect=err_740), \
                 mock.patch.object(
                     GameLibraryManager,
                     "_launch_exe_elevated",
                     return_value=(False, "Запуск отменён: игра требует прав администратора (запрос UAC отклонён)."),
                 ):
                ok2, msg2 = mgr.launch_game(meta.slug)
            self.assertFalse(ok2)
            self.assertNotIn("WinError", msg2)
            self.assertIn("UAC", msg2)

            # 3. _format_launch_os_error очищает WinError 740 / 1223 / 5
            f740 = GameLibraryManager._format_launch_os_error(err_740)
            self.assertNotIn("WinError", f740)
            self.assertIn("прав", f740.lower())
            err_1223 = OSError(13, "Cancelled")
            err_1223.winerror = 1223
            self.assertIn("UAC", GameLibraryManager._format_launch_os_error(err_1223))

if __name__ == "__main__":
    unittest.main()

"""Тесты подпакета автоподхвата управления src/library/controls/* (ControlConfigParserProtocol)."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from library.controls import (
    CONTROL_PARSERS,
    ControlConfigParserProtocol,
    SourceControlParser,
    UnityJsonControlParser,
    UnrealControlParser,
    detect_game_controls,
    get_control_parser,
    is_safe_config_file,
    list_control_parsers,
    parse_generic_json_bindings,
    parse_source_cfg,
    parse_unreal_input_ini,
)
from library.models import GameMeta


class TestLibraryControls(unittest.TestCase):
    def test_registry_and_protocol_uniformity(self):
        parsers = list_control_parsers()
        ids = tuple(p.parser_id for p in parsers)
        self.assertEqual(ids, ("unreal", "source", "unity_json", "genre_preset"))
        for pid in ids:
            parser = get_control_parser(pid)
            self.assertIsNotNone(parser)
            self.assertIsInstance(parser, ControlConfigParserProtocol)
        self.assertEqual(tuple(p.parser_id for p in CONTROL_PARSERS), ids)

    def test_parse_unreal_input_ini(self):
        ini = """
        [/Script/Engine.InputSettings]
        ActionMappings=(ActionName="OpenInventory",Key=Tab)
        ActionMappings=(ActionName="ToggleWorldMap",Key=G)
        ActionMappings=(ActionName="PauseMenu",Key=Escape)
        ActionMappings=(ActionName="Attack",Key=LeftMouseButton)
        AxisMappings=(AxisName="MoveForward",Key=W,Scale=1.0)
        """
        parsed = parse_unreal_input_ini(ini)
        self.assertIn("TAB", parsed["inventory_toggle"])
        self.assertIn("G", parsed["map_toggle"])
        self.assertIn("ESC", parsed["pause_toggle"])
        self.assertIn("LMB", parsed["action_combat"])
        self.assertIn("W", parsed["move"])

    def test_parse_source_cfg(self):
        cfg = """
        bind "w" "+forward"
        bind "MOUSE1" "+attack"
        bind "m" "toggle_map"
        bind "i" "open_inventory"
        bind "ESCAPE" "cancelselect"
        """
        parsed = parse_source_cfg(cfg)
        self.assertIn("W", parsed["move"])
        self.assertIn("LMB", parsed["action_combat"])
        self.assertIn("M", parsed["map_toggle"])
        self.assertIn("I", parsed["inventory_toggle"])
        self.assertIn("ESC", parsed["pause_toggle"])

    def test_parse_unity_json_bindings(self):
        raw = """
        {
          "bindings": [
            {"action": "OpenInventory", "path": "<Keyboard>/b"},
            {"action": "Interact", "overridePath": "<Keyboard>/f"},
            {"action": "Fire", "effectivePath": "<Mouse>/leftButton"}
          ]
        }
        """
        parsed = parse_generic_json_bindings(raw)
        self.assertIn("B", parsed["inventory_toggle"])
        self.assertIn("F", parsed["interact_dialogue"])
        self.assertIn("LMB", parsed["action_combat"])

    def test_orchestrator_cascade_and_genre_preset_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1. Unreal config найден -> source == "auto_config"
            cfg_dir = root / "Saved" / "Config" / "WindowsNoEditor"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            (cfg_dir / "Input.ini").write_text(
                'ActionMappings=(ActionName="ToggleMap",Key=G)\n',
                encoding="utf-8",
            )
            meta = GameMeta(
                slug="demo-ue",
                title="Demo UE",
                process_name="Demo.exe",
                install_dir=str(root),
                genres=["Action RPG"],
            )
            res = detect_game_controls(meta, search_dirs=[root])
            self.assertEqual(res.source, "auto_config")
            self.assertEqual(res.parser_id, "unreal")
            self.assertIn("G", res.bindings["map_toggle"])

        # 2. Конфига нет -> fallback на жанровый пресет
        meta_vn = GameMeta(
            slug="demo-vn",
            title="Demo VN",
            process_name="DemoVN.exe",
            genres=["Visual Novel"],
        )
        res_vn = detect_game_controls(meta_vn, search_dirs=[])
        self.assertEqual(res_vn.source, "genre_preset")
        self.assertEqual(res_vn.parser_id, "genre_preset")
        self.assertIn("LMB", res_vn.bindings["interact_dialogue"])
        self.assertTrue(len(res_vn.warnings) >= 1)

    def test_security_rejects_unc_and_symlinks(self):
        self.assertFalse(is_safe_config_file(Path(r"\\server\share\Input.ini")))
        with tempfile.TemporaryDirectory() as td:
            real_f = Path(td) / "real.ini"
            real_f.write_text('ActionMappings=(ActionName="Pause",Key=Escape)\n', encoding="utf-8")
            link_f = Path(td) / "Input.ini"
            try:
                os.symlink(real_f, link_f)
            except OSError:
                self.skipTest("Symlinks unsupported in this environment")
            self.assertFalse(is_safe_config_file(link_f))
            meta = GameMeta(slug="sym-game", title="Sym", process_name="Sym.exe", install_dir=td)
            self.assertIsNone(UnrealControlParser().detect(meta, search_dirs=[Path(td)]))
            self.assertIsNone(SourceControlParser().detect(meta, search_dirs=[Path(td)]))
            self.assertIsNone(UnityJsonControlParser().detect(meta, search_dirs=[Path(td)]))



    def test_candidate_game_config_dirs_blocks_title_traversal(self):
        """v4.5: candidate_game_config_dirs отбрасывает разделители пути и '..' в meta.title."""
        from unittest.mock import patch
        from library.controls.base import candidate_game_config_dirs

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            appdata = root / "AppData"
            outside = root / "outside_dir"
            appdata.mkdir()
            outside.mkdir()
            meta = GameMeta(slug="evil", title="../outside_dir", process_name="Game.exe")
            with patch.dict(os.environ, {"LOCALAPPDATA": str(appdata), "APPDATA": str(appdata)}):
                dirs = candidate_game_config_dirs(meta)
            resolved_dirs = {d.resolve() for d in dirs}
            self.assertNotIn(outside.resolve(), resolved_dirs)

if __name__ == "__main__":
    unittest.main()

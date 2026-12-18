"""Регрессионные тесты гигиены портативной сборки, изоляции --self-check и обрыва HTTP-соединений."""

from __future__ import annotations

import importlib
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BASE_DIR = Path(__file__).resolve().parent.parent


def _load_build_release_module():
    spec = importlib.util.spec_from_file_location(
        "gtt_build_release_hygiene",
        str(BASE_DIR / "packaging" / "build_release.py"),
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestReleasePackagingHygiene(unittest.TestCase):
    def test_frozen_user_data_dir_honors_gtt_app_dir_on_windows_and_rejects_unc(self):
        """GTT_APP_DIR работает и для Windows frozen-сборки, но UNC-пути по-прежнему отклоняются."""
        import launcher.runtime as l_rt

        win_exe = Path("/tmp/GameTimeTracker/GameTimeTracker.exe")
        with mock.patch.object(l_rt, "IS_MACOS", False), mock.patch.dict(
            os.environ, {"GTT_APP_DIR": "/tmp/gtt-win-selfcheck"}, clear=False
        ):
            self.assertEqual(l_rt._frozen_user_data_dir(win_exe), Path("/tmp/gtt-win-selfcheck"))

        with mock.patch.object(l_rt, "IS_MACOS", False), mock.patch.dict(
            os.environ, {"GTT_APP_DIR": r"\\evil\share"}, clear=False
        ):
            self.assertEqual(l_rt._frozen_user_data_dir(win_exe), win_exe.parent)

    def test_build_portable_zip_rejects_runtime_artifacts(self):
        """build_portable_zip отказывается упаковывать dist/, если в нём появились logs/, games/ или app_config.json."""
        build_mod = _load_build_release_module()

        for artifact in ("logs", "games", "app_config.json"):
            with self.subTest(artifact=artifact), tempfile.TemporaryDirectory() as td:
                app_dir = Path(td) / "GameTimeTracker"
                (app_dir / "_internal").mkdir(parents=True)
                (app_dir / "GameTimeTracker.exe").write_bytes(b"MZ-DEMO")
                target = app_dir / artifact
                if artifact.endswith(".json"):
                    target.write_text("{}", encoding="utf-8")
                else:
                    target.mkdir()
                    (target / "launcher_boot.log").write_text("x", encoding="utf-8")

                zip_path = Path(td) / "out.zip"
                with self.assertRaisesRegex(RuntimeError, artifact):
                    build_mod.build_portable_zip(app_dir, zip_path)
                self.assertFalse(zip_path.exists())

    def test_build_release_self_check_isolates_gtt_app_dir(self):
        """_run_self_check передаёт временный GTT_APP_DIR вне каталога dist/GameTimeTracker."""
        build_mod = _load_build_release_module()
        captured: dict[str, object] = {}

        def _fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["cwd"] = kwargs.get("cwd")
            captured["env"] = dict(kwargs.get("env") or {})
            return SimpleNamespace(returncode=0, stdout='{"ok": true}\n', stderr="")

        with tempfile.TemporaryDirectory() as td:
            app_dir = Path(td) / "GameTimeTracker"
            app_dir.mkdir()
            exe_path = app_dir / "GameTimeTracker.exe"
            exe_path.write_bytes(b"MZ-DEMO")
            with mock.patch.object(build_mod.subprocess, "run", side_effect=_fake_run):
                build_mod._run_self_check(exe_path, app_dir)

        self.assertEqual(captured["cmd"], [str(exe_path), "--self-check"])
        self.assertEqual(captured["cwd"], str(app_dir))
        env = captured["env"]
        assert isinstance(env, dict)
        gtt_dir = str(env.get("GTT_APP_DIR") or "")
        self.assertTrue(gtt_dir)
        self.assertNotEqual(Path(gtt_dir).resolve(), app_dir.resolve())

    def test_local_http_server_ignores_client_disconnect_without_logging(self):
        """Обрыв соединения клиентом (WinError 10053 / reset / broken pipe) не пишет в boot_log и INTEGRATION_HEALTH."""
        import launcher.http_server as l_http

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            games = root / "games"
            ui_dir = root / "ui"
            games.mkdir()
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text("<!doctype html><html></html>", encoding="utf-8")

            srv, _port = l_http.start_local_asset_server(root, games, ui_dir=ui_dir)
            try:
                handler_cls = srv.RequestHandlerClass
                for exc_cls in (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                    for method_name in ("do_GET", "do_HEAD"):
                        with self.subTest(exc=exc_cls.__name__, method=method_name):
                            handler = handler_cls.__new__(handler_cls)
                            handler.path = "/index.html"
                            with mock.patch.object(handler, "_handle_get", side_effect=exc_cls("aborted")), \
                                mock.patch.object(l_http, "boot_log") as mock_boot_log, \
                                mock.patch.object(l_http.INTEGRATION_HEALTH, "record_error") as mock_record_err:
                                getattr(handler, method_name)()
                            mock_boot_log.assert_not_called()
                            mock_record_err.assert_not_called()
            finally:
                srv.shutdown()
                srv.server_close()

    def test_run_self_check_reads_response_body_before_closing(self):
        """run_self_check полностью вычитывает тело ответа, чтобы не провоцировать обрыв сокета на сервере."""
        l_main = importlib.import_module("launcher.main")

        read_calls = 0

        class _FakeResp:
            status = 200

            def __init__(self, path: str):
                ct = "text/html" if path.endswith(".html") else (
                    "text/javascript" if path.endswith(".js") else "text/css"
                )
                self.headers = {
                    "Content-Type": f"{ct}; charset=utf-8",
                    "Content-Security-Policy": "default-src 'self'",
                }

            def read(self):
                nonlocal read_calls
                read_calls += 1
                return b"ok"

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        class _FakeServer:
            def shutdown(self):
                pass

            def server_close(self):
                pass

        with mock.patch.object(l_main, "start_local_asset_server", return_value=(_FakeServer(), 12345)), \
            mock.patch.object(l_main.urllib.request, "urlopen", side_effect=lambda url, timeout=5: _FakeResp(url)):
            rc = l_main.run_self_check(check_runtime_deps=False)

        self.assertEqual(rc, 0)
        self.assertEqual(read_calls, 8)


    def test_pyproject_readme_and_docs_metadata_sync(self):
        """pyproject.toml указывает на README.md, plan.md совпадает с APP_VERSION, а все test_*.py перечислены в agents.md."""
        import launcher.runtime as l_rt

        pyproject_text = (BASE_DIR / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('readme = "README.md"', pyproject_text)
        self.assertTrue((BASE_DIR / "README.md").is_file())

        plan_text = (BASE_DIR / "plan.md").read_text(encoding="utf-8")
        self.assertIn(f"**Версия:** `{l_rt.APP_VERSION}`", plan_text)

        agents_text = (BASE_DIR / "agents.md").read_text(encoding="utf-8")
        test_files = sorted(p.name for p in (BASE_DIR / "tests").glob("test_*.py"))
        for fname in test_files:
            with self.subTest(test_file=fname):
                self.assertIn(fname, agents_text)

if __name__ == "__main__":
    unittest.main()

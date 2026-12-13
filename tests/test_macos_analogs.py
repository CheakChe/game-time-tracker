"""Аналоги Windows-функций на macOS не подменяют реестр, DPAPI и чистую игру."""

from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path

from unittest import mock

from tracker.analytics_segments import _is_real_state
from tracker.engine import GameTimeTracker
from tracker.models import GameProfile
from tracker.platform_gate import platform_capabilities
from tracker.state import GameState
from tracker.system_probe import PosixProcessProbe


class MacosPresenceTests(unittest.TestCase):
    def test_front_and_idle_do_not_count_as_real_play(self) -> None:
        from launcher.macos_presence import describe_presence

        names = ["horizon-launcher"]
        running = {"horizon-launcher"}
        self.assertEqual(describe_presence(names, running, 30, "horizon-launcher", 1), "front")
        self.assertEqual(describe_presence(names, running, 30, "Horizon-Launcher", 40), "idle")
        self.assertEqual(describe_presence(names, running, 30, "Finder", 0), "")
        self.assertEqual(describe_presence(names, set(), 30, "horizon-launcher", 0), "")
        self.assertFalse(_is_real_state("FOCUSED", "horizon-launcher", {}, {}, {}))
        self.assertFalse(_is_real_state("AFK", "horizon-launcher", {}, {}, {}))

    def test_presence_mark_changes_state_without_capture(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prof = GameProfile(
                process_name="horizon-launcher",
                ocr_enabled=False,
                jsonl_log_file=str(Path(tmp) / "timeline.jsonl"),
            )
            tracker = GameTimeTracker(prof, probe=object(), screen=object())
            try:
                tracker._presence = "front"
                front = asyncio.run(
                    tracker.step(fg_proc="", bounds=(0, 0, 0, 0), running_procs={"horizon-launcher"})
                )
                self.assertEqual(front, GameState.FOCUSED)
                self.assertEqual(tracker.last_decision_reason, "tier0_front")

                tracker._presence = "idle"
                idle = asyncio.run(
                    tracker.step(fg_proc="", bounds=(0, 0, 0, 0), running_procs={"horizon-launcher"})
                )
                self.assertEqual(idle, GameState.AFK)

                tracker._presence = ""
                away = asyncio.run(
                    tracker.step(fg_proc="", bounds=(0, 0, 0, 0), running_procs={"horizon-launcher"})
                )
                self.assertEqual(away, GameState.UNFOCUSED)
                self.assertEqual(tracker.last_decision_reason, "tier0_unfocused")
            finally:
                tracker.finalize()

    def test_window_title_filter_ignores_presence_until_first_match(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prof = GameProfile(
                process_name="horizon-launcher",
                ocr_enabled=False,
                window_title_filter="Horizon",
                jsonl_log_file=str(Path(tmp) / "timeline.jsonl"),
            )
            tracker = GameTimeTracker(prof, probe=object(), screen=object())
            try:
                tracker._presence = "front"
                state = asyncio.run(
                    tracker.step(fg_proc="", bounds=(0, 0, 0, 0), running_procs={"horizon-launcher"})
                )
                self.assertEqual(state, GameState.NOT_RUNNING)
            finally:
                tracker.finalize()

    def test_java_cmdline_jar_is_a_running_process_name(self) -> None:
        """Minecraft идёт как java, а не как процесс launcher: в набор попадает имя jar."""
        proc = mock.Mock()
        proc.info = {"name": "java"}
        proc.cmdline.return_value = [
            "/usr/bin/java",
            "-cp",
            "/Games/versions/26.3/26.3.jar:/libs/gson.jar",
            "net.minecraft.client.main.Main",
        ]
        with mock.patch("tracker.system_probe.psutil") as psutil_mod:
            psutil_mod.process_iter.return_value = [proc]
            psutil_mod.NoSuchProcess = type("NoSuchProcess", (Exception,), {})
            psutil_mod.AccessDenied = type("AccessDenied", (Exception,), {})
            names = PosixProcessProbe().get_running_process_names()
        self.assertIn("java", names)
        self.assertIn("26.3.jar", names)
        self.assertIn("gson.jar", names)
        self.assertNotIn("launcher", names)
        dotnet = mock.Mock()
        dotnet.info = {"name": "dotnet"}
        dotnet.cmdline.return_value = ["/Game/dotnet", "../bin/SS14.Loader.dll"]
        with mock.patch("tracker.system_probe.psutil") as psutil_mod:
            psutil_mod.process_iter.return_value = [dotnet]
            psutil_mod.NoSuchProcess = type("NoSuchProcess", (Exception,), {})
            psutil_mod.AccessDenied = type("AccessDenied", (Exception,), {})
            dotnet_names = PosixProcessProbe().get_running_process_names()
        self.assertIn("dotnet", dotnet_names)
        self.assertIn("ss14.loader.dll", dotnet_names)


class TempdirSymlinkTests(unittest.TestCase):
    def test_temporary_directory_has_no_symlink_component(self) -> None:
        """Фикстуры tempfile не должны лежать под симлинком /var, иначе проверки пути их отвергают."""
        from tracker.io_utils import has_symlink_in_path

        with tempfile.TemporaryDirectory() as folder:
            self.assertFalse(has_symlink_in_path(Path(folder)))
            self.assertFalse(has_symlink_in_path(Path(tempfile.gettempdir())))


class MacosLockTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform != "win32", "flock есть только вне Windows")
    def test_second_instance_does_not_erase_lock_pid(self) -> None:
        """Вторая копия не обнуляет pid в lock-файле, иначе окно первой не поднять."""
        import subprocess
        import textwrap
        import time

        from launcher import runtime as rt

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lock = root / ".launcher.lock"
            holder = root / "hold_lock.py"
            holder.write_text(
                textwrap.dedent(
                    f"""
                    import fcntl
                    import time
                    from pathlib import Path
                    path = Path({str(lock)!r})
                    handle = open(path, "a+", encoding="utf-8")
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    handle.seek(0)
                    handle.truncate()
                    handle.write("424242")
                    handle.flush()
                    time.sleep(20)
                    """
                ),
                encoding="utf-8",
            )
            proc = subprocess.Popen([sys.executable, str(holder)])
            try:
                for _ in range(50):
                    if lock.is_file() and lock.read_text(encoding="utf-8").strip() == "424242":
                        break
                    time.sleep(0.05)
                else:
                    self.fail("держатель блокировки не записал pid")
                with mock.patch.object(rt, "APP_DIR", root), mock.patch.object(rt, "IS_WINDOWS", False):
                    self.assertFalse(rt.acquire_single_instance("Game Time Tracker"))
                self.assertEqual(lock.read_text(encoding="utf-8").strip(), "424242")
            finally:
                proc.kill()
                proc.wait(timeout=5)
                handle = rt._SINGLE_INSTANCE_HANDLE
                if handle not in (None, 0) and hasattr(handle, "close"):
                    handle.close()
                    rt._SINGLE_INSTANCE_HANDLE = None


class MacosLoginAndMenuTests(unittest.TestCase):
    def test_capabilities_keep_windows_flags(self) -> None:
        caps = platform_capabilities()
        if sys.platform == "win32":
            self.assertTrue(caps["system_tray"])
            self.assertTrue(caps["autostart"])
            self.assertTrue(caps["dpapi"])
            self.assertFalse(caps["menu_bar"])
            self.assertFalse(caps["keychain"])
            return
        self.assertFalse(caps["system_tray"])
        self.assertFalse(caps["autostart"])
        self.assertFalse(caps["dpapi"])
        self.assertFalse(caps["dxgi_capture"])
        if sys.platform == "darwin":
            self.assertTrue(caps["menu_bar"])
            self.assertTrue(caps["login_item"])
            self.assertTrue(caps["keychain"])
            self.assertEqual(caps["os"], "macos")
        else:
            self.assertFalse(caps["menu_bar"])
            self.assertFalse(caps["login_item"])
            self.assertFalse(caps["keychain"])

    @unittest.skipUnless(sys.platform == "darwin", "LaunchAgent только на macOS")
    def test_login_agent_roundtrip_does_not_use_winreg(self) -> None:
        from launcher.autostart import get_autostart_status, set_autostart_enabled

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            exe = root / "GameTimeTracker"
            exe.write_text("bin", encoding="utf-8")
            agents = root / "LaunchAgents"
            before = get_autostart_status(agents_dir=agents, frozen=True, executable=exe, app_dir=root)
            self.assertTrue(before["supported"])
            self.assertFalse(before["enabled"])

            enabled = set_autostart_enabled(True, agents_dir=agents, frozen=True, executable=exe, app_dir=root)
            self.assertTrue(enabled["ok"], enabled)
            plist = agents / "com.gametimetracker.launcher.plist"
            self.assertTrue(plist.is_file())
            body = plist.read_text(encoding="utf-8")
            self.assertIn("--autostart", body)
            self.assertIn(str(exe.resolve()), body)

            after = get_autostart_status(agents_dir=agents, frozen=True, executable=exe, app_dir=root)
            self.assertTrue(after["enabled"])
            self.assertTrue(after["path_matches"])

            class _Winreg:
                HKEY_CURRENT_USER = 1
                KEY_SET_VALUE = 2
                KEY_READ = 1
                REG_SZ = 1

                def CreateKeyEx(self, *_args, **_kwargs):
                    raise AssertionError("реестр Windows не должен открываться")

                def OpenKey(self, *_args, **_kwargs):
                    raise AssertionError("реестр Windows не должен открываться")

            with self.assertRaises(AssertionError):
                set_autostart_enabled(True, winreg_mod=_Winreg(), frozen=True, executable=exe, app_dir=root)

            disabled = set_autostart_enabled(False, agents_dir=agents, frozen=True, executable=exe, app_dir=root)
            self.assertTrue(disabled["ok"], disabled)
            self.assertFalse(plist.exists())

    def test_status_menu_labels_and_dispatch(self) -> None:
        from launcher.macos_status import MacStatusController, build_status_menu_labels

        self.assertEqual(dict(build_status_menu_labels(False))["toggle"], "Считать время запуска")
        self.assertEqual(dict(build_status_menu_labels(True))["toggle"], "Остановить учёт запуска")
        seen: list[str] = []
        menu = MacStatusController(on_show=lambda: seen.append("open"), on_quit=lambda: seen.append("quit"))
        self.assertTrue(menu.dispatch("open"))
        self.assertTrue(menu.dispatch("quit"))
        self.assertFalse(menu.dispatch("missing"))
        self.assertEqual(seen, ["open", "quit"])
        self.assertFalse(menu.is_active)
        if sys.platform != "darwin":
            self.assertFalse(menu.start())


class KeychainSecretTests(unittest.TestCase):
    def test_keychain_reference_hides_secret_and_dpapi_backend_still_wins(self) -> None:
        import library.secrets as sec
        from library.keychain_store import reset_keychain_hooks, set_keychain_hooks

        box: dict[str, str] = {}

        def _store(account: str, plaintext: str) -> None:
            box[account] = plaintext

        def _load(account: str) -> str:
            if account not in box:
                raise OSError("missing")
            return box[account]

        set_keychain_hooks(_store, _load)
        sec.reset_secret_backend()
        try:
            with mock.patch("library.secrets.SUPPORTS_DPAPI", False):
                stored, encrypted = sec.protect_secret("super-secret", account="ra_api_key")
            self.assertTrue(encrypted)
            self.assertEqual(stored, "keychain:ra_api_key")
            self.assertNotIn("super-secret", stored)
            self.assertEqual(box["ra_api_key"], "super-secret")
            plain, was_protected, failed = sec.unprotect_secret(stored)
            self.assertEqual((plain, was_protected, failed), ("super-secret", True, False))
            self.assertTrue(sec.is_protected_secret(stored))

            sec.set_secret_backend(lambda raw: b"X" + raw, lambda raw: raw[1:])
            wrapped, wrapped_ok = sec.protect_secret("abc", account="ra_api_key")
            self.assertTrue(wrapped_ok)
            self.assertTrue(wrapped.startswith(sec.DPAPI_PREFIX))
            self.assertNotIn("abc", wrapped)
        finally:
            sec.reset_secret_backend()
            reset_keychain_hooks()

    def test_store_secret_updates_in_place_and_adds_only_when_missing(self) -> None:
        """Сбой записи не должен стирать уже лежащий секрет: сначала SecItemUpdate, не Delete."""
        import sys
        import types

        from library.keychain_store import reset_keychain_hooks, store_secret

        calls: list[str] = []

        def _install(update_status: int, add_status: int = 0) -> types.ModuleType:
            security = types.ModuleType("Security")
            security.kSecClass = "class"
            security.kSecClassGenericPassword = "generic"
            security.kSecAttrService = "service"
            security.kSecAttrAccount = "account"
            security.kSecValueData = "value"

            def _update(_query, attrs):
                calls.append("update")
                self.assertEqual(attrs["value"], b"new-secret")
                return update_status

            def _add(attrs, _result):
                calls.append("add")
                self.assertEqual(attrs["value"], b"new-secret")
                return add_status

            def _delete(_query):
                calls.append("delete")
                return 0

            security.SecItemUpdate = _update
            security.SecItemAdd = _add
            security.SecItemDelete = _delete
            return security

        reset_keychain_hooks()
        previous = sys.modules.get("Security")
        try:
            sys.modules["Security"] = _install(0)
            store_secret("ra_api_key", "new-secret")
            self.assertEqual(calls, ["update"])

            calls.clear()
            sys.modules["Security"] = _install(-25300)
            store_secret("ra_api_key", "new-secret")
            self.assertEqual(calls, ["update", "add"])

            calls.clear()
            sys.modules["Security"] = _install(-25293)
            with self.assertRaises(OSError):
                store_secret("ra_api_key", "new-secret")
            self.assertEqual(calls, ["update"])
        finally:
            if previous is None:
                sys.modules.pop("Security", None)
            else:
                sys.modules["Security"] = previous
            reset_keychain_hooks()


if __name__ == "__main__":
    unittest.main()

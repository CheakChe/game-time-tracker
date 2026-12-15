"""Аналоги Windows-функций на macOS не подменяют реестр, DPAPI и чистую игру."""

from __future__ import annotations

import ast
import asyncio
import copy
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from unittest import mock

from launcher.api_helpers import close_game_processes, compute_live_game_status
from launcher.launched_time import advance_auto_stop, run_launched_time_loop
from launcher.process_match import (
    clear_resolve_cache,
    matching_game_processes,
    runtime_match_profile,
    snapshot_running_process_names,
)
from launcher.tracking_loop import TrackingController
from library.models import GameMeta
from tracker.analytics_segments import _is_real_state
from tracker.engine import GameTimeTracker
from tracker.models import GameProfile
from tracker.platform_gate import platform_capabilities
from tracker.state import GameState
from tracker.storage import JsonlSessionLogger
from tracker.system_probe import PosixProcessProbe


class MacosPresenceTests(unittest.TestCase):
    def test_front_counts_as_gameplay_idle_does_not(self) -> None:
        from launcher.macos_presence import describe_presence

        names = ["horizon-launcher"]
        running = {"horizon-launcher"}
        self.assertEqual(describe_presence(names, running, 30, "horizon-launcher", 1), "front")
        self.assertEqual(describe_presence(names, running, 30, "Horizon-Launcher", 40), "idle")
        self.assertEqual(describe_presence(names, running, 30, "Finder", 0), "")
        self.assertEqual(describe_presence(names, set(), 30, "horizon-launcher", 0), "")
        self.assertTrue(_is_real_state("FOCUSED", "horizon-launcher", {}, {}, {}))
        self.assertTrue(_is_real_state("GAMEPLAY", "horizon-launcher", {}, {}, {}))

    def test_gamepad_holds_gameplay_until_idle_timeout(self) -> None:
        """Игра с контроллера не становится AFK, пока стик или кнопка живы короче idle_timeout."""
        import launcher.macos_presence as presence

        presence._reset_gamepad_idle()
        clock = {"now": 1000.0}
        samples = [[(1, 0, 0, 0, 0, 0, 0)]]

        def _mono() -> float:
            return clock["now"]

        try:
            with mock.patch("launcher.macos_presence.time.monotonic", _mono), mock.patch.object(
                presence, "idle_seconds", return_value=90.0
            ), mock.patch.object(presence, "_connected_gamepad_samples", side_effect=lambda: list(samples[0])):
                idle = presence._session_idle_seconds(7849, 30)
                self.assertEqual(presence.describe_presence(["hades"], {"hades"}, 30, "hades", idle), "front")

                samples[0] = [(0, 0, 0, 100, 0, 0, 0)]
                clock["now"] = 1020.0
                idle = presence._session_idle_seconds(7849, 30)
                self.assertEqual(presence.describe_presence(["hades"], {"hades"}, 30, "hades", idle), "front")

                clock["now"] = 1040.0
                idle = presence._session_idle_seconds(7849, 30)
                self.assertEqual(presence.describe_presence(["hades"], {"hades"}, 30, "hades", idle), "idle")

                presence._reset_gamepad_idle()
                samples[0] = [(0, 0, 0, 15000, 0, 0, 0)]
                idle = presence._session_idle_seconds(20000, 30)
                self.assertEqual(idle, 90.0)
                idle = presence._session_idle_seconds(1000, 30)
                self.assertEqual(presence.describe_presence(["hades"], {"hades"}, 30, "hades", idle), "front")

            with mock.patch.object(presence, "IS_MACOS", True), mock.patch.object(
                presence, "_frontmost_application", return_value=("hades", 7)
            ), mock.patch.object(presence, "_frontmost_runtime_markers", return_value=set()), mock.patch.object(
                presence, "_session_idle_seconds", return_value=1.0
            ) as session_idle:
                mark = presence.current_presence(
                    ["hades"], {"hades"}, 30, stick_deadzone=111, trigger_deadzone=9
                )
            self.assertEqual(mark, "front")
            session_idle.assert_called_once_with(111, 9)
        finally:
            presence._reset_gamepad_idle()

    def test_hid_controls_match_xinput_deadzone(self) -> None:
        """Ось HID в центре — покой, край и кнопка — тот же порог, что у XInput."""
        from launcher.macos_presence import _connected_gamepad_samples, _xinput_sample_from_controls
        from tracker.system_probe import is_gamepad_active_sample

        center = _xinput_sample_from_controls((
            (1, 0x30, 128, 0, 255),
            (1, 0x31, 128, 0, 255),
            (1, 0x32, 0, 0, 255),
            (1, 0x39, 8, 0, 8),
        ))
        self.assertFalse(is_gamepad_active_sample(*center, 7849, 30))
        held = _xinput_sample_from_controls(((1, 0x30, 255, 0, 255),))
        self.assertTrue(is_gamepad_active_sample(*held, 7849, 30))
        pressed = _xinput_sample_from_controls(((9, 1, 1, 0, 1),))
        self.assertEqual(pressed[0], 1)
        self.assertTrue(is_gamepad_active_sample(*pressed, 7849, 30))
        self.assertEqual(_xinput_sample_from_controls(((1, 0x39, 0, 0, 8),))[0], 1)
        self.assertIsInstance(_connected_gamepad_samples(), list)

    def test_hid_manager_schedules_run_loop_before_devices_are_copied(self) -> None:
        """Без ScheduleWithRunLoop и прокрутки цикла CopyDevices пуст, и геймпад не входит в простой."""
        import inspect

        import launcher.macos_presence as presence

        self.assertIn("_schedule_and_open_hid_manager", inspect.getsource(presence._load_hid_api))
        order = []
        iokit = mock.Mock()
        cf = mock.Mock()
        cf.CFRunLoopGetCurrent.return_value = 42

        def _schedule(*args):
            order.append(("schedule", args))

        def _open(*args):
            order.append(("open", args))
            return 0

        def _pump(*args):
            order.append(("pump", args))
            return 3

        iokit.IOHIDManagerScheduleWithRunLoop.side_effect = _schedule
        iokit.IOHIDManagerOpen.side_effect = _open
        cf.CFRunLoopRunInMode.side_effect = _pump
        presence._schedule_and_open_hid_manager(iokit, cf, 99, 7)
        self.assertEqual([name for name, _args in order], ["schedule", "open", "pump"])
        self.assertEqual(order[0][1], (99, 42, 7))
        self.assertEqual(order[2][1][0], 7)

        copy_order = []
        copy_iokit = mock.Mock()
        copy_iokit.IOHIDManagerCopyDevices.side_effect = lambda _manager: copy_order.append("copy")
        api = (copy_iokit, mock.Mock(), 1, object())
        with mock.patch.object(presence, "IS_MACOS", True), mock.patch.object(
            presence, "_hid_api_or_none", return_value=api
        ), mock.patch.object(
            presence, "_pump_hid_run_loop", side_effect=lambda *_args, **_kwargs: copy_order.append("pump")
        ):
            self.assertEqual(presence._connected_gamepad_samples(), [])
        self.assertEqual(copy_order, ["pump", "copy"])

    def test_hid_manager_follows_the_tracking_thread(self) -> None:
        """Второй запуск трекинга — новый поток. Менеджер мёртвого run loop не опрашивается."""
        import inspect

        import launcher.macos_presence as presence
        from launcher.tracking_loop import TrackingController

        self.assertIn("release_gamepad_monitor", inspect.getsource(TrackingController._run_worker))
        saved = (
            presence._hid_api,
            presence._hid_unavailable,
            presence._hid_owner_ident,
            presence._hid_run_loop,
            presence._hid_run_loop_mode,
        )
        presence._hid_unavailable = False
        presence._hid_run_loop_mode = 7
        stale_iokit = mock.Mock()
        stale_cf = mock.Mock()
        presence._hid_api = (stale_iokit, stale_cf, 1, object())
        presence._hid_owner_ident = threading.get_ident()
        presence._hid_run_loop = 99
        try:
            presence.release_gamepad_monitor()
            stale_iokit.IOHIDManagerUnscheduleFromRunLoop.assert_called_once_with(1, 99, 7)
            stale_iokit.IOHIDManagerClose.assert_called_once_with(1, 0)
            stale_cf.CFRelease.assert_called_once_with(1)
            self.assertIsNone(presence._hid_api)
            self.assertIsNone(presence._hid_owner_ident)

            presence._hid_api = (stale_iokit, stale_cf, 1, object())
            presence._hid_owner_ident = threading.get_ident() + 1
            presence._hid_run_loop = 99
            new_iokit = mock.Mock()
            new_cf = mock.Mock()
            new_cf.CFRunLoopRunInMode.return_value = 3
            new_iokit.IOHIDManagerCopyDevices.return_value = None
            new_api = (new_iokit, new_cf, 2, object())
            with mock.patch.object(presence, "IS_MACOS", True), mock.patch.object(
                presence, "_load_hid_api", return_value=new_api
            ) as load:
                self.assertEqual(presence._connected_gamepad_samples(), [])
                self.assertEqual(presence._connected_gamepad_samples(), [])
            self.assertEqual(load.call_count, 1)
            stale_iokit.IOHIDManagerCopyDevices.assert_not_called()
            self.assertEqual(new_iokit.IOHIDManagerCopyDevices.call_count, 2)
            new_iokit.IOHIDManagerCopyDevices.assert_called_with(2)
            self.assertEqual(presence._hid_owner_ident, threading.get_ident())
            self.assertIs(presence._hid_api, new_api)
        finally:
            (
                presence._hid_api,
                presence._hid_unavailable,
                presence._hid_owner_ident,
                presence._hid_run_loop,
                presence._hid_run_loop_mode,
            ) = saved

    def test_java_front_uses_only_that_process_jar(self) -> None:
        """Minecraft в фокусе, если jar есть в cmdline передней java, а не любой java в системе.

        Имя java в профиле (ручной ввод, так процесс виден в Activity Monitor) само по себе
        передний план не включает: cmdline idea.jar остаётся пустой меткой.
        """
        from launcher.macos_presence import _frontmost_runtime_markers, describe_presence

        names = ["java", "1.20.4.jar"]
        running = {"java", "javaw", "dotnet", "1.20.4.jar", "gson.jar", "idea.jar", "game.dll"}
        self.assertEqual(describe_presence(names, running, 30, "java", 1, ["1.20.4.jar", "gson.jar"]), "front")
        self.assertEqual(describe_presence(names, running, 30, "java", 40, ["1.20.4.jar"]), "idle")
        self.assertEqual(describe_presence(names, running, 30, "java", 1, ["idea.jar"]), "")
        self.assertEqual(describe_presence(names, running, 30, "Java", 1, ["idea.jar"]), "")
        self.assertEqual(describe_presence(names, running, 30, "java", 1), "")
        self.assertEqual(describe_presence(["java"], running, 30, "java", 1, ["1.20.4.jar"]), "")
        self.assertEqual(describe_presence(["javaw", "1.20.4.jar"], running, 30, "javaw", 1, ["idea.jar"]), "")
        self.assertEqual(describe_presence(["dotnet", "game.dll"], running, 30, "dotnet", 1, ["other.dll"]), "")
        self.assertEqual(describe_presence(["dotnet", "game.dll"], running, 30, "dotnet", 1, ["game.dll"]), "front")
        self.assertEqual(describe_presence(["1.20.4.jar"], running, 30, "java", 1, ["1.20.4.jar"]), "front")
        shared = {"java", "client.jar", "1.20.1/client.jar", "1.21.1/client.jar", "gson.jar"}
        front_markers = ["client.jar", "1.20.1/client.jar", "gson.jar", "libs/gson.jar"]
        self.assertEqual(
            describe_presence(["client.jar", "1.20.1/client.jar"], shared, 30, "java", 1, front_markers),
            "front",
        )
        self.assertEqual(
            describe_presence(["client.jar", "1.21.1/client.jar"], shared, 30, "java", 1, front_markers),
            "",
        )
        self.assertEqual(describe_presence(["client.jar"], shared, 30, "java", 1, ["client.jar"]), "front")

        proc = mock.Mock()
        proc.cmdline.return_value = ["/usr/bin/java", "/Games/1.20.4/1.20.4.jar", "/libs/gson.jar"]
        fake = mock.Mock()
        fake.Process.return_value = proc
        fake.Error = type("PsutilError", (Exception,), {})
        with mock.patch("launcher.macos_presence.psutil", fake):
            markers = _frontmost_runtime_markers("java", 42)
            ignored = _frontmost_runtime_markers("Finder", 42)
        fake.Process.assert_called_once_with(42)
        self.assertEqual(
            markers,
            {
                "1.20.4.jar",
                "1.20.4/1.20.4.jar",
                "games/1.20.4/1.20.4.jar",
                "gson.jar",
                "libs/gson.jar",
            },
        )
        self.assertEqual(ignored, set())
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
                front = asyncio.run(
                    tracker.step(
                        fg_proc="",
                        bounds=(0, 0, 0, 0),
                        running_procs={"horizon-launcher"},
                        presence="front",
                    )
                )
                self.assertEqual(front, GameState.GAMEPLAY)
                self.assertEqual(tracker.last_decision_reason, "tier0_front")

                idle = asyncio.run(
                    tracker.step(
                        fg_proc="",
                        bounds=(0, 0, 0, 0),
                        running_procs={"horizon-launcher"},
                        presence="idle",
                    )
                )
                self.assertEqual(idle, GameState.AFK)

                away = asyncio.run(
                    tracker.step(
                        fg_proc="",
                        bounds=(0, 0, 0, 0),
                        running_procs={"horizon-launcher"},
                        presence="",
                    )
                )
                self.assertEqual(away, GameState.UNFOCUSED)
                self.assertEqual(tracker.last_decision_reason, "tier0_unfocused")
            finally:
                tracker.finalize()

    def test_old_focused_interval_counts_as_gameplay(self) -> None:
        """Уже записанный FOCUSED в хронологии читается как GAMEPLAY и входит в чистую игру."""
        from tracker.analytics import load_session_detail

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "timeline.jsonl"
            logger = JsonlSessionLogger(path, "horizon-launcher")
            logger.log_interval(
                GameState.FOCUSED, "2026-01-01T00:00:00", "2026-01-01T00:00:10", 10.0
            )
            detail = load_session_detail([path], logger.session_id)
        self.assertIsNotNone(detail)
        assert detail is not None
        states = [row["state"] for row in detail["intervals"] if row.get("type") == "interval"]
        self.assertEqual(states, ["GAMEPLAY"])
        self.assertGreater(detail["real_play_sec"], 0.0)
        self.assertNotIn("FOCUSED", detail["breakdown_sec"])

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
                state = asyncio.run(
                    tracker.step(
                        fg_proc="",
                        bounds=(0, 0, 0, 0),
                        running_procs={"horizon-launcher"},
                        presence="front",
                    )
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
                with (
                    mock.patch.object(rt, "APP_DIR", root),
                    mock.patch.object(rt, "IS_WINDOWS", False),
                    mock.patch.object(rt, "_post_show_window_notification", return_value=True) as posted,
                ):
                    self.assertFalse(rt.acquire_single_instance("Game Time Tracker"))
                self.assertEqual(lock.read_text(encoding="utf-8").strip(), "424242")
                if sys.platform == "darwin":
                    posted.assert_called_once()
            finally:
                proc.kill()
                proc.wait(timeout=5)
                handle = rt._SINGLE_INSTANCE_HANDLE
                if handle not in (None, 0) and hasattr(handle, "close"):
                    handle.close()
                    rt._SINGLE_INSTANCE_HANDLE = None

    def test_second_instance_asks_running_copy_to_show_window(self) -> None:
        """Повторный запуск шлёт тот же сигнал, что трей Windows, и не переписывает lock-файл."""
        import types

        from launcher import runtime as rt

        events: list[tuple] = []

        class _RunningApp:
            def activateWithOptions_(self, options: int) -> None:
                events.append(("activate", int(options)))

        class _Running:
            @staticmethod
            def runningApplicationWithProcessIdentifier_(pid: int):
                events.append(("lookup", int(pid)))
                return _RunningApp() if int(pid) == 424242 else None

        class _Center:
            @staticmethod
            def defaultCenter():
                return _Center

            @staticmethod
            def postNotificationName_object_userInfo_deliverImmediately_(name, obj, info, immediate) -> None:
                events.append(("post", name, obj, info, bool(immediate)))

        appkit = types.ModuleType("AppKit")
        appkit.NSRunningApplication = _Running
        appkit.NSApplicationActivateIgnoringOtherApps = 2
        appkit.NSApplicationActivateAllWindows = 1
        foundation = types.ModuleType("Foundation")
        foundation.NSDistributedNotificationCenter = _Center
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / ".launcher.lock"
            lock.write_text("424242", encoding="utf-8")
            with (
                mock.patch.object(rt, "IS_MACOS", True),
                mock.patch.dict(sys.modules, {"AppKit": appkit, "Foundation": foundation}),
            ):
                rt._activate_locked_macos_instance(lock)
            self.assertEqual(lock.read_text(encoding="utf-8").strip(), "424242")
        self.assertEqual(
            events,
            [
                ("post", rt.SHOW_WINDOW_SIGNAL, None, None, True),
                ("lookup", 424242),
                ("activate", 3),
            ],
        )

    def test_missing_running_app_still_posts_show_without_touching_lock(self) -> None:
        """Даже если pid в файле уже не процесс, живая копия получает просьбу показать окно."""
        import types

        from launcher import runtime as rt

        events: list[str] = []

        class _Running:
            @staticmethod
            def runningApplicationWithProcessIdentifier_(_pid: int):
                events.append("lookup")
                return None

        class _Center:
            @staticmethod
            def defaultCenter():
                return _Center

            @staticmethod
            def postNotificationName_object_userInfo_deliverImmediately_(*_args) -> None:
                events.append("post")

        appkit = types.ModuleType("AppKit")
        appkit.NSRunningApplication = _Running
        appkit.NSApplicationActivateIgnoringOtherApps = 2
        appkit.NSApplicationActivateAllWindows = 1
        foundation = types.ModuleType("Foundation")
        foundation.NSDistributedNotificationCenter = _Center
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / ".launcher.lock"
            lock.write_text("7", encoding="utf-8")
            with (
                mock.patch.object(rt, "IS_MACOS", True),
                mock.patch.dict(sys.modules, {"AppKit": appkit, "Foundation": foundation}),
            ):
                rt._activate_locked_macos_instance(lock)
            self.assertEqual(lock.read_text(encoding="utf-8").strip(), "7")
        self.assertEqual(events, ["post", "lookup"])

    def test_dock_window_is_deminiaturized_without_unzooming(self) -> None:
        """Свёрнутое в Dock окно разворачивается, развёрнутое на весь экран не уменьшается."""
        import types

        from launcher import runtime as rt

        calls: list[str] = []

        class _Mini:
            def isMiniaturized(self) -> bool:
                return True

            def deminiaturize_(self, sender) -> None:
                calls.append(f"demini:{sender!r}")

            def zoom_(self, _sender) -> None:
                calls.append("zoom")

        class _Zoomed:
            def isMiniaturized(self) -> bool:
                return False

            def deminiaturize_(self, _sender) -> None:
                calls.append("demini-zoomed")

            def zoom_(self, _sender) -> None:
                calls.append("zoom")

        class _App:
            def windows(self):
                return [_Zoomed(), _Mini()]

        class _Thread:
            @staticmethod
            def isMainThread() -> bool:
                return True

        appkit = types.ModuleType("AppKit")
        appkit.NSApp = _App()
        foundation = types.ModuleType("Foundation")
        foundation.NSThread = _Thread
        with (
            mock.patch.object(rt, "IS_WINDOWS", False),
            mock.patch.object(rt, "IS_MACOS", True),
            mock.patch.dict(sys.modules, {"AppKit": appkit, "Foundation": foundation}),
        ):
            self.assertTrue(rt.focus_existing_launcher_window("Game Time Tracker", via_tray=False))
        self.assertEqual(calls, ["demini:None"])

    def test_show_signal_uses_the_same_open_path_as_the_menu(self) -> None:
        """Сигнал повторного запуска вызывает window.show(), как пункт «Открыть», и не вызывает restore()."""
        from launcher.macos_status import MacStatusController
        from launcher.main import _status_callbacks

        shown: list[str] = []

        class _Win:
            def show(self) -> None:
                shown.append("show")

            def restore(self) -> None:
                shown.append("restore")

            def maximize(self) -> None:
                shown.append("maximize")

        on_show, _toggle, _quit, _running = _status_callbacks(
            win_title="Game Time Tracker",
            api=mock.Mock(_tracking_running=False),
            get_window=lambda: _Win(),
            force_quit_event=threading.Event(),
            cleanup_once=lambda: None,
        )
        menu = MacStatusController(on_show=on_show)
        with mock.patch("launcher.main.focus_existing_launcher_window", return_value=True) as focus:
            self.assertTrue(menu.dispatch("open"))
        self.assertEqual(shown, ["show"])
        focus.assert_called_once_with("Game Time Tracker", via_tray=False)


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

    def test_pick_exe_dialog_filter_follows_platform(self) -> None:
        """На macOS диалог ручного добавления предлагает .app, на остальных ОС — .exe."""
        from launcher.api import LauncherApi

        captured: dict[str, object] = {}

        class _FakeWebview:
            OPEN_DIALOG = 10

        class _FakeWindow:
            def create_file_dialog(self, mode: object, **kwargs: object) -> None:
                captured["file_types"] = kwargs.get("file_types")
                return None

        with tempfile.TemporaryDirectory() as tmp:
            api = LauncherApi(Path(tmp), asset_port=0)
            api._window = _FakeWindow()
            api._webview = _FakeWebview()
            try:
                with mock.patch("launcher.api_library.IS_MACOS", True):
                    cancelled = api.pick_exe_file()
                self.assertFalse(cancelled["ok"])
                self.assertTrue(cancelled.get("cancelled"))
                self.assertEqual(captured["file_types"], ("Приложения (*.app)", "Все файлы (*.*)"))
                with mock.patch("launcher.api_library.IS_MACOS", False):
                    api.pick_exe_file()
                self.assertEqual(captured["file_types"], ("Исполняемые файлы (*.exe)", "Все файлы (*.*)"))
            finally:
                api._shutdown()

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

    def test_autostart_support_includes_macos_login_item(self) -> None:
        """is_autostart_supported совпадает с реестром Windows или агентом входа macOS."""
        from launcher import autostart as mod

        self.assertEqual(mod.is_autostart_supported(), mod.SUPPORTS_AUTOSTART or mod.SUPPORTS_LOGIN_ITEM)
        self.assertTrue(mod.is_autostart_supported(winreg_mod=object()))
        with (
            mock.patch.object(mod, "SUPPORTS_AUTOSTART", False),
            mock.patch.object(mod, "SUPPORTS_LOGIN_ITEM", False),
        ):
            self.assertFalse(mod.is_autostart_supported())

        with mock.patch.object(mod, "IS_MACOS", False), mock.patch.object(mod, "IS_WINDOWS", False):
            denied = mod.set_autostart_enabled(True)
        self.assertFalse(denied["ok"])
        self.assertFalse(denied["supported"])
        self.assertIn("Windows и macOS", denied["error"])

    def test_login_agent_errors_do_not_mention_windows_registry(self) -> None:
        """Сбой записи и удаления LaunchAgent не ссылается на реестр Windows."""
        from launcher.macos_login import set_macos_login_enabled

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            exe = root / "GameTimeTracker"
            exe.write_text("bin", encoding="utf-8")
            agents = root / "LaunchAgents"
            agents.mkdir()
            plist = agents / "com.gametimetracker.launcher.plist"
            plist.write_text("plist", encoding="utf-8")
            with mock.patch.object(Path, "unlink", side_effect=OSError("denied")):
                removed = set_macos_login_enabled(
                    False, agents_dir=agents, frozen=True, executable=exe, app_dir=root
                )
            self.assertFalse(removed["ok"])
            self.assertNotIn("Windows", removed["error"])
            self.assertNotIn("реестр", removed["error"])
            self.assertIn("автозапуск системы", removed["error"])

            with mock.patch("launcher.macos_login.atomic_write_bytes", side_effect=OSError("denied")):
                written = set_macos_login_enabled(
                    True, agents_dir=agents, frozen=True, executable=exe, app_dir=root
                )
            self.assertFalse(written["ok"])
            self.assertNotIn("Windows", written["error"])
            self.assertNotIn("реестр", written["error"])
            self.assertIn("автозапуск системы", written["error"])

    def test_status_menu_labels_and_dispatch(self) -> None:
        from launcher.macos_status import MacStatusController, build_status_menu_labels

        self.assertEqual(dict(build_status_menu_labels(False))["toggle"], "Запустить трекинг")
        self.assertEqual(dict(build_status_menu_labels(True))["toggle"], "Остановить трекинг")
        seen: list[str] = []
        menu = MacStatusController(on_show=lambda: seen.append("open"), on_quit=lambda: seen.append("quit"))
        self.assertTrue(menu.dispatch("open"))
        self.assertTrue(menu.dispatch("quit"))
        self.assertFalse(menu.dispatch("missing"))
        self.assertEqual(seen, ["open", "quit"])
        self.assertFalse(menu.is_active)
        if sys.platform != "darwin":
            self.assertFalse(menu.start())


class MacStatusControllerTests(unittest.TestCase):
    def _patched_status_runtime(self, *, main_thread: bool, pyobjc_tools: object | None = None):
        removed: list[object] = []
        scheduled: list = []

        class _NSThread:
            @staticmethod
            def isMainThread() -> bool:
                return main_thread

        class _Item:
            def setMenu_(self, menu) -> None:
                self.menu = menu

            def button(self):
                return self

            def setTitle_(self, _title: str) -> None:
                return None

            def setToolTip_(self, _tip: str) -> None:
                return None

        class _StatusBar:
            @staticmethod
            def systemStatusBar():
                return _StatusBar

            @staticmethod
            def statusItemWithLength_(_length: object) -> _Item:
                return _Item()

            @staticmethod
            def removeStatusItem_(item: object) -> None:
                removed.append(item)

        class _AppHelper:
            @staticmethod
            def callAfter(fn) -> None:
                scheduled.append(fn)

        appkit = mock.Mock()
        appkit.NSStatusBar = _StatusBar
        foundation = mock.Mock()
        foundation.NSThread = _NSThread
        if pyobjc_tools is None:
            tools = mock.Mock()
            tools.AppHelper = _AppHelper
        else:
            tools = pyobjc_tools
        modules = {"AppKit": appkit, "Foundation": foundation, "PyObjCTools": tools}
        return modules, removed, scheduled

    def test_show_notification_calls_the_open_callback(self) -> None:
        """Слушатель строки меню на сигнал повторного запуска вызывает тот же показ, что пункт «Открыть»."""
        import launcher.macos_status as status
        from launcher.runtime import SHOW_WINDOW_SIGNAL

        recorded: dict[str, object] = {}
        seen: list[str] = []

        class _Center:
            @staticmethod
            def defaultCenter():
                return _Center

            @staticmethod
            def addObserver_selector_name_object_(observer, selector, name, obj) -> None:
                recorded["add"] = (observer, selector, name, obj)

            @staticmethod
            def removeObserver_(observer) -> None:
                recorded["removed"] = observer

        class _NSObject:
            @classmethod
            def alloc(cls):
                return cls.__new__(cls)

        def _objc_super(_cls, obj):
            proxy = mock.Mock()
            proxy.init.return_value = obj
            return proxy

        objc_mod = mock.Mock()
        objc_mod.super = _objc_super
        modules, _removed, _scheduled = self._patched_status_runtime(main_thread=True)
        modules["objc"] = objc_mod
        modules["Foundation"].NSObject = _NSObject
        modules["Foundation"].NSDistributedNotificationCenter = _Center
        saved = status._DELEGATE_CLS
        status._DELEGATE_CLS = None
        try:
            with (
                mock.patch.dict(sys.modules, modules),
                mock.patch.object(status, "IS_MACOS", True),
            ):
                menu = status.MacStatusController(on_show=lambda: seen.append("open"))
                self.assertTrue(menu.start())
                observer, selector, name, obj = recorded["add"]
                self.assertIs(observer, menu._delegate)
                self.assertEqual(selector, "onShowRequested:")
                self.assertEqual(name, SHOW_WINDOW_SIGNAL)
                self.assertIsNone(obj)
                menu._delegate.onShowRequested_(None)
                self.assertEqual(seen, ["open"])
                menu.stop()
                self.assertIs(recorded["removed"], observer)
        finally:
            status._DELEGATE_CLS = saved

    def test_delegate_class_is_created_once(self) -> None:
        """Повторный start() и второй экземпляр не объявляют ObjC-класс заново."""
        import launcher.macos_status as status

        creations: list[str] = []

        class _NSObject:
            def __init_subclass__(cls, **kwargs) -> None:
                super().__init_subclass__(**kwargs)
                creations.append(cls.__name__)

            @classmethod
            def alloc(cls):
                return cls.__new__(cls)

        def _objc_super(_cls, obj):
            proxy = mock.Mock()
            proxy.init.return_value = obj
            return proxy

        objc_mod = mock.Mock()
        objc_mod.super = _objc_super
        modules, removed, scheduled = self._patched_status_runtime(main_thread=True)
        modules["objc"] = objc_mod
        modules["Foundation"].NSObject = _NSObject
        saved = status._DELEGATE_CLS
        status._DELEGATE_CLS = None
        try:
            with (
                mock.patch.dict(sys.modules, modules),
                mock.patch.object(status, "IS_MACOS", True),
                mock.patch("launcher.macos_status.boot_log") as boot,
            ):
                first = status.MacStatusController()
                self.assertTrue(first.start(), boot.call_args_list)
                first_cls = type(first._delegate)
                first.stop()
                second = status.MacStatusController()
                self.assertTrue(second.start(), boot.call_args_list)
                self.assertIs(type(second._delegate), first_cls)
                second.stop()
                self.assertTrue(first.start(), boot.call_args_list)
                self.assertIs(type(first._delegate), first_cls)
                first.stop()
        finally:
            status._DELEGATE_CLS = saved
        self.assertEqual(creations, ["StatusMenuDelegate"])
        self.assertEqual(len(removed), 3)
        self.assertEqual(scheduled, [])

    def test_stop_on_main_thread_removes_item_directly(self) -> None:
        import launcher.macos_status as status

        item = object()
        modules, removed, scheduled = self._patched_status_runtime(main_thread=True)
        ctrl = status.MacStatusController()
        ctrl._item = item
        ctrl._delegate = object()
        ctrl._active = True
        with mock.patch.dict(sys.modules, modules), mock.patch.object(status, "IS_MACOS", True):
            ctrl.stop()
        self.assertEqual(removed, [item])
        self.assertEqual(scheduled, [])
        self.assertIsNone(ctrl._item)
        self.assertIsNone(ctrl._delegate)
        self.assertFalse(ctrl.is_active)

    def test_stop_off_main_thread_defers_removal(self) -> None:
        """removeStatusItem_ с фонового потока не вызывается, только ставится в callAfter."""
        import launcher.macos_status as status

        item = object()
        modules, removed, scheduled = self._patched_status_runtime(main_thread=False)
        ctrl = status.MacStatusController()
        ctrl._item = item
        ctrl._active = True
        with mock.patch.dict(sys.modules, modules), mock.patch.object(status, "IS_MACOS", True):
            ctrl.stop()
            self.assertEqual(removed, [])
            self.assertEqual(len(scheduled), 1)
            self.assertIsNone(ctrl._item)
            self.assertFalse(ctrl.is_active)
            scheduled[0]()
            self.assertEqual(removed, [item])
            ctrl.stop()
            self.assertEqual(len(scheduled), 1)

    def test_stop_off_main_thread_does_not_fallback_to_direct_call(self) -> None:
        import types

        import launcher.macos_status as status

        modules, removed, _scheduled = self._patched_status_runtime(
            main_thread=False,
            pyobjc_tools=types.ModuleType("PyObjCTools"),
        )
        ctrl = status.MacStatusController()
        ctrl._item = object()
        ctrl._active = True
        with (
            mock.patch.dict(sys.modules, modules),
            mock.patch.object(status, "IS_MACOS", True),
            mock.patch("launcher.macos_status.boot_log") as boot,
        ):
            ctrl.stop()
        self.assertEqual(removed, [])
        self.assertTrue(boot.called)
        self.assertIn("иконку строки меню", boot.call_args.args[0])

    def test_stop_failure_on_main_thread_is_logged(self) -> None:
        import launcher.macos_status as status

        modules, _removed, scheduled = self._patched_status_runtime(main_thread=True)

        def _boom(_item: object) -> None:
            raise AttributeError("status item")

        modules["AppKit"].NSStatusBar.removeStatusItem_ = staticmethod(_boom)
        ctrl = status.MacStatusController()
        ctrl._item = object()
        ctrl._active = True
        with (
            mock.patch.dict(sys.modules, modules),
            mock.patch.object(status, "IS_MACOS", True),
            mock.patch("launcher.macos_status.boot_log") as boot,
        ):
            ctrl.stop()
        self.assertEqual(scheduled, [])
        self.assertIn("AttributeError", boot.call_args.args[0])

    def test_stop_outside_darwin_does_not_touch_appkit(self) -> None:
        import launcher.macos_status as status

        ctrl = status.MacStatusController()
        ctrl._item = object()
        ctrl._active = True
        with (
            mock.patch.object(status, "_remove_status_item") as remove,
            mock.patch.object(status, "IS_MACOS", False),
        ):
            ctrl.stop()
        remove.assert_not_called()
        self.assertIsNone(ctrl._item)
        self.assertFalse(ctrl.is_active)

    def test_pyobjc_delegate_class_is_reused(self) -> None:
        """В живом Objective-C runtime второй lookup не переобъявляет класс."""
        import importlib.util
        import os
        import subprocess

        if importlib.util.find_spec("objc") is None or importlib.util.find_spec("Foundation") is None:
            self.skipTest("PyObjC недоступен")
        src = str(Path(__file__).resolve().parents[1] / "src")
        script = """
import os, sys
sys.path.insert(0, os.environ["GTT_SRC"])
from launcher.macos_status import _status_delegate_class
first = _status_delegate_class()
second = _status_delegate_class()
if first is not second:
    raise SystemExit("class was recreated")
a = first.alloc().init()
b = first.alloc().init()
if a is None or b is None or a is b:
    raise SystemExit("init failed")
print("ok")
"""
        env = os.environ.copy()
        env["GTT_SRC"] = src
        proc = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            env=env,
            check=False,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("ok", proc.stdout)


class _MemoryKeychain:
    """Тестовый бэкенд связки ключей: тот же протокол, без Security."""

    def __init__(self) -> None:
        self.box: dict[str, str] = {}

    def protect(self, plaintext: str, *, account: str) -> str:
        name = account.strip() or "secret"
        self.box[name] = plaintext
        return f"keychain:{name}"

    def unprotect(self, stored: str) -> str:
        account = stored.split(":", 1)[1]
        if account not in self.box:
            raise OSError("missing")
        return self.box[account]

    def delete(self, account: str) -> None:
        self.box.pop(account, None)


class KeychainSecretTests(unittest.TestCase):
    def test_keychain_reference_hides_secret_and_dpapi_backend_still_wins(self) -> None:
        import library.secrets as sec

        memory = _MemoryKeychain()
        sec.set_secret_backend(memory)
        try:
            stored, encrypted = sec.protect_secret("super-secret", account="ra_api_key")
            self.assertTrue(encrypted)
            self.assertEqual(stored, "keychain:ra_api_key")
            self.assertNotIn("super-secret", stored)
            self.assertEqual(memory.box["ra_api_key"], "super-secret")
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

    def test_keychain_reference_is_not_read_until_backend_is_enabled(self) -> None:
        """Чужой keychain: в app_config.json не вызывает SecItemCopyMatching, пока бэкенд выключен."""
        import sys
        import types

        import library.secrets as sec

        calls: list[str] = []
        security = types.ModuleType("Security")
        security.kSecClass = "class"
        security.kSecClassGenericPassword = "generic"
        security.kSecAttrService = "service"
        security.kSecAttrAccount = "account"
        security.kSecReturnData = "return"
        security.kSecMatchLimit = "limit"
        security.kSecMatchLimitOne = "one"

        def _copy(*_args: object, **_kwargs: object) -> int:
            calls.append("copy")
            raise OSError("SecItemCopyMatching")

        security.SecItemCopyMatching = _copy
        sec.reset_secret_backend()
        sec.disable_keychain_backend()
        try:
            with mock.patch.dict(sys.modules, {"Security": security}):
                plain, was_protected, failed = sec.unprotect_secret("keychain:ra_api_key")
                decrypted, _needs_migration, unreadable = sec.unprotect_config_secrets(
                    {"ra_api_key": "keychain:ra_api_key"}
                )
            self.assertEqual(calls, [])
            self.assertEqual((plain, was_protected, failed), ("", True, True))
            self.assertEqual(decrypted["ra_api_key"], "")
            self.assertEqual(unreadable, ["ra_api_key"])

            if sys.platform != "darwin":
                return
            sec.enable_keychain_backend()
            with mock.patch.dict(sys.modules, {"Security": security}):
                plain, was_protected, failed = sec.unprotect_secret("keychain:ra_api_key")
            self.assertEqual(calls, ["copy"])
            self.assertEqual((plain, was_protected, failed), ("", True, True))
        finally:
            sec.disable_keychain_backend()
            sec.reset_secret_backend()
            import library.keychain_store as keychain_store
            from library.network import INTEGRATION_HEALTH

            keychain_store._SECURITY_OK = None
            INTEGRATION_HEALTH.clear()

    def test_store_secret_updates_in_place_and_adds_only_when_missing(self) -> None:
        """Сбой записи не должен стирать уже лежащий секрет: сначала SecItemUpdate, не Delete."""
        import sys
        import types

        from library.keychain_store import store_secret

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

        previous = sys.modules.get("Security")
        try:
            sys.modules["Security"] = _install(0)
            store_secret("ra_api_key", "new-secret")
            self.assertEqual(calls, ["update"])

            calls.clear()
            sys.modules["Security"] = _install(-25300)
            store_secret("ra_api_key", "new-secret")
            self.assertEqual(calls, ["update", "add"])

            for status in (-128, -25293, -25308):
                calls.clear()
                sys.modules["Security"] = _install(status)
                with self.assertRaises(OSError):
                    store_secret("ra_api_key", "new-secret")
                self.assertEqual(calls, ["update"], status)
        finally:
            if previous is None:
                sys.modules.pop("Security", None)
            else:
                sys.modules["Security"] = previous

    def test_rejected_keychain_write_does_not_store_plaintext(self) -> None:
        """Отмена, отказ и запрет UI не затирают keychain: и не отвечают успехом."""
        import json
        import types

        import launcher.config as l_cfg
        import library.secrets as sec
        from launcher.api_system import SystemApiMixin
        from library.network import INTEGRATION_HEALTH, get_network_policy, get_ra_api_key, set_network_policy

        calls: list[str] = []

        def _security(status: int) -> types.ModuleType:
            security = types.ModuleType("Security")
            security.kSecClass = "class"
            security.kSecClassGenericPassword = "generic"
            security.kSecAttrService = "service"
            security.kSecAttrAccount = "account"
            security.kSecValueData = "value"

            def _update(_query, _attrs):
                calls.append("update")
                return status

            def _add(_attrs, _result):
                calls.append("add")
                return 0

            def _delete(_query):
                calls.append("delete")
                return 0

            security.SecItemUpdate = _update
            security.SecItemAdd = _add
            security.SecItemDelete = _delete
            return security

        class _Host:
            def __init__(self, path: Path) -> None:
                self._path = path

            def _reject_if_maintenance(self):
                return None

            @property
            def _config_path(self) -> Path:
                return self._path

        previous_security = sys.modules.get("Security")
        previous_policy = get_network_policy()
        sec.reset_secret_backend()
        sec.disable_keychain_backend()
        try:
            with mock.patch("library.secrets.SUPPORTS_DPAPI", False):
                stored, encrypted = sec.protect_secret("plain-without-backend", account="ra_api_key")
                self.assertEqual((stored, encrypted), ("plain-without-backend", False))

            sec.enable_keychain_backend()
            with tempfile.TemporaryDirectory() as td:
                cfg_path = Path(td) / "app_config.json"
                original = json.dumps(
                    {"network": {"offline_mode": False, "ra_api_key": "keychain:ra_api_key"}},
                    ensure_ascii=False,
                )
                cfg_path.write_text(original, encoding="utf-8")
                set_network_policy(offline_mode=False, ra_api_key="old-secret")
                l_cfg._set_secret_status(protected=True, unreadable=False)

                for status in (-128, -25293, -25308):
                    calls.clear()
                    sys.modules["Security"] = _security(status)
                    with mock.patch("library.secrets.SUPPORTS_DPAPI", False), mock.patch(
                        "library.secrets.keychain_available", return_value=True
                    ):
                        with self.assertRaises(sec.SecretProtectError):
                            sec.protect_secret("new-secret", account="ra_api_key")
                        self.assertEqual(calls, ["update"])

                        calls.clear()
                        with self.assertRaises(sec.SecretProtectError):
                            l_cfg.save_network_policy(
                                {"offline_mode": True, "ra_api_key": "new-secret"},
                                config_path=cfg_path,
                            )
                        self.assertEqual(cfg_path.read_text(encoding="utf-8"), original)
                        self.assertEqual(get_ra_api_key(), "old-secret")
                        self.assertFalse(get_network_policy()["offline_mode"])
                        self.assertNotIn("delete", calls)
                        self.assertNotIn("add", calls)
                        pub = l_cfg.get_public_network_policy()
                        self.assertTrue(pub["ra_api_key_protected"])

                        calls.clear()
                        res = SystemApiMixin.set_network_policy(
                            _Host(cfg_path),
                            {"offline_mode": True, "ra_api_key": "new-secret"},
                        )
                    self.assertFalse(res["ok"])
                    self.assertEqual(res.get("code"), "secret_protect_failed")
                    self.assertNotIn("new-secret", res.get("message") or "")
                    self.assertEqual(cfg_path.read_text(encoding="utf-8"), original)
                    self.assertEqual(get_ra_api_key(), "old-secret")
                    self.assertNotIn("delete", calls)

                plain_original = json.dumps(
                    {"network": {"offline_mode": False, "ra_api_key": "PLAIN_KEY"}},
                    ensure_ascii=False,
                )
                cfg_path.write_text(plain_original, encoding="utf-8")
                calls.clear()
                sys.modules["Security"] = _security(-128)
                with mock.patch("library.secrets.SUPPORTS_DPAPI", False), mock.patch(
                    "library.secrets.keychain_available", return_value=True
                ):
                    loaded = l_cfg.load_network_policy(config_path=cfg_path)
                self.assertEqual(loaded["ra_api_key"], "PLAIN_KEY")
                self.assertEqual(cfg_path.read_text(encoding="utf-8"), plain_original)
                self.assertEqual(calls, ["update"])
        finally:
            if previous_security is None:
                sys.modules.pop("Security", None)
            else:
                sys.modules["Security"] = previous_security
            sec.disable_keychain_backend()
            sec.reset_secret_backend()
            set_network_policy(
                offline_mode=previous_policy.get("offline_mode"),
                enabled_sources=previous_policy.get("enabled_sources"),
                ra_api_key=previous_policy.get("ra_api_key", ""),
            )
            l_cfg._set_secret_status(protected=False, unreadable=False)
            import library.keychain_store as keychain_store

            keychain_store._SECURITY_OK = None
            INTEGRATION_HEALTH.clear()

    def test_config_write_failure_after_keychain_store_is_not_success(self) -> None:
        """Связка не должна пережить сбой app_config.json, а API не закрывает сохранение успехом."""
        import json
        import types

        import launcher.config as l_cfg
        import library.secrets as sec
        from launcher.api_system import SystemApiMixin
        from library.network import INTEGRATION_HEALTH, get_network_policy, get_ra_api_key, set_network_policy

        calls: list[tuple[str, bytes]] = []

        def _security(update_status: int, add_status: int = 0) -> types.ModuleType:
            security = types.ModuleType("Security")
            security.kSecClass = "class"
            security.kSecClassGenericPassword = "generic"
            security.kSecAttrService = "service"
            security.kSecAttrAccount = "account"
            security.kSecValueData = "value"

            def _update(_query, attrs):
                calls.append(("update", bytes(attrs["value"])))
                return update_status

            def _add(attrs, _result):
                calls.append(("add", bytes(attrs["value"])))
                return add_status

            def _delete(_query):
                calls.append(("delete", b""))
                return 0

            security.SecItemUpdate = _update
            security.SecItemAdd = _add
            security.SecItemDelete = _delete
            return security

        def _boxed(initial: dict[str, bytes], *, delete_status: int = 0) -> types.ModuleType:
            items = dict(initial)
            security = types.ModuleType("Security")
            security.kSecClass = "class"
            security.kSecClassGenericPassword = "generic"
            security.kSecAttrService = "service"
            security.kSecAttrAccount = "account"
            security.kSecValueData = "value"
            security.items = items

            def _update(query, attrs):
                payload = bytes(attrs["value"])
                calls.append(("update", payload))
                account = query["account"]
                if account not in items:
                    return -25300
                items[account] = payload
                return 0

            def _add(attrs, _result):
                payload = bytes(attrs["value"])
                calls.append(("add", payload))
                items[attrs["account"]] = payload
                return 0

            def _delete(query):
                calls.append(("delete", b""))
                if delete_status != 0:
                    return delete_status
                items.pop(query["account"], None)
                return 0

            security.SecItemUpdate = _update
            security.SecItemAdd = _add
            security.SecItemDelete = _delete
            return security

        class _Host:
            def __init__(self, path: Path) -> None:
                self._path = path

            def _reject_if_maintenance(self):
                return None

            @property
            def _config_path(self) -> Path:
                return self._path

        def _boom(*_args: object, **_kwargs: object) -> None:
            raise OSError("disk full")

        previous_security = sys.modules.get("Security")
        previous_policy = get_network_policy()
        sec.reset_secret_backend()
        sec.disable_keychain_backend()
        try:
            sec.enable_keychain_backend()
            with tempfile.TemporaryDirectory() as td:
                cfg_path = Path(td) / "app_config.json"
                original = json.dumps({"network": {"offline_mode": False}}, ensure_ascii=False)
                cfg_path.write_text(original, encoding="utf-8")
                set_network_policy(offline_mode=False, ra_api_key="")
                sys.modules["Security"] = _security(-25300)
                with mock.patch("library.secrets.SUPPORTS_DPAPI", False), mock.patch(
                    "library.secrets.keychain_available", return_value=True
                ), mock.patch("launcher.config.write_config_atomic", side_effect=_boom):
                    with self.assertRaises(OSError):
                        l_cfg.save_network_policy(
                            {"offline_mode": True, "ra_api_key": "new-secret"},
                            config_path=cfg_path,
                        )
                    self.assertEqual(cfg_path.read_text(encoding="utf-8"), original)
                    self.assertEqual(get_ra_api_key(), "")
                    self.assertFalse(get_network_policy()["offline_mode"])
                    self.assertEqual([name for name, _payload in calls], ["update", "add", "delete"])
                    self.assertNotIn(b"new-secret", cfg_path.read_bytes())

                    calls.clear()
                    res = SystemApiMixin.set_network_policy(
                        _Host(cfg_path),
                        {"offline_mode": True, "ra_api_key": "new-secret"},
                    )
                self.assertFalse(res["ok"])
                self.assertEqual(res.get("code"), "config_write_failed")
                self.assertNotIn("new-secret", res.get("message") or "")
                self.assertEqual(cfg_path.read_text(encoding="utf-8"), original)
                self.assertEqual(get_ra_api_key(), "")

                held = json.dumps(
                    {"network": {"offline_mode": False, "ra_api_key": "keychain:ra_api_key"}},
                    ensure_ascii=False,
                )
                cfg_path.write_text(held, encoding="utf-8")
                set_network_policy(offline_mode=False, ra_api_key="old-secret")
                calls.clear()
                box = _boxed({"ra_api_key": b"old-secret"})
                sys.modules["Security"] = box
                with mock.patch("library.secrets.SUPPORTS_DPAPI", False), mock.patch(
                    "library.secrets.keychain_available", return_value=True
                ), mock.patch("launcher.config.write_config_atomic", side_effect=_boom):
                    with self.assertRaises(OSError):
                        l_cfg.save_network_policy(
                            {"offline_mode": True, "ra_api_key": "new-secret"},
                            config_path=cfg_path,
                        )
                    self.assertEqual([item[0] for item in calls], ["update", "add", "delete"])
                    self.assertEqual(calls[0][1], b"new-secret")
                    self.assertEqual(box.items, {"ra_api_key": b"old-secret"})
                    self.assertEqual(cfg_path.read_text(encoding="utf-8"), held)
                    self.assertEqual(get_ra_api_key(), "old-secret")
                    self.assertFalse(get_network_policy()["offline_mode"])

                    set_network_policy(offline_mode=False, ra_api_key="")
                    calls.clear()
                    with self.assertRaises(OSError):
                        l_cfg.save_network_policy(
                            {"offline_mode": True, "ra_api_key": "new-secret"},
                            config_path=cfg_path,
                        )
                    self.assertEqual(box.items, {"ra_api_key": b"old-secret"})
                    self.assertEqual(cfg_path.read_text(encoding="utf-8"), held)
                    self.assertEqual(get_ra_api_key(), "")

                    set_network_policy(offline_mode=False, ra_api_key="old-secret")
                    calls.clear()
                    refused = _boxed({"ra_api_key": b"old-secret"}, delete_status=-128)
                    sys.modules["Security"] = refused
                    with self.assertRaises(OSError):
                        l_cfg.save_network_policy(
                            {"offline_mode": True, "ra_api_key": "new-secret"},
                            config_path=cfg_path,
                        )
                    self.assertEqual(refused.items["ra_api_key"], b"old-secret")
                    self.assertEqual(cfg_path.read_text(encoding="utf-8"), held)
                    self.assertEqual(get_ra_api_key(), "old-secret")
                    res = SystemApiMixin.set_network_policy(
                        _Host(cfg_path),
                        {"offline_mode": True, "ra_api_key": "new-secret"},
                    )
                    self.assertFalse(res["ok"])
                    self.assertEqual(res.get("code"), "config_write_failed")
                    self.assertEqual(refused.items["ra_api_key"], b"old-secret")
                    self.assertEqual(cfg_path.read_text(encoding="utf-8"), held)
                    self.assertEqual(get_ra_api_key(), "old-secret")

                    calls.clear()
                    with self.assertRaises(OSError):
                        l_cfg.save_network_policy({"offline_mode": True}, config_path=cfg_path)
                    self.assertEqual(calls, [])
                    self.assertEqual(cfg_path.read_text(encoding="utf-8"), held)
                    self.assertEqual(get_ra_api_key(), "old-secret")
                    self.assertFalse(get_network_policy()["offline_mode"])

                calls.clear()
                kept = _boxed({"ra_api_key": b"old-secret"})
                sys.modules["Security"] = kept
                with mock.patch("library.secrets.SUPPORTS_DPAPI", False), mock.patch(
                    "library.secrets.keychain_available", return_value=True
                ):
                    saved = l_cfg.save_network_policy(
                        {"offline_mode": False, "ra_api_key": "new-secret"},
                        config_path=cfg_path,
                    )
                self.assertEqual(saved.get("ra_api_key"), "new-secret")
                written = json.loads(cfg_path.read_text(encoding="utf-8"))
                stored_ref = written["network"]["ra_api_key"]
                self.assertTrue(str(stored_ref).startswith("keychain:"))
                self.assertNotEqual(stored_ref, "keychain:ra_api_key")
                self.assertNotIn("ra_api_key", kept.items)
                account = stored_ref.split(":", 1)[1]
                self.assertEqual(kept.items[account], b"new-secret")

            sec.set_secret_backend(lambda raw: b"B" + raw, lambda raw: raw[1:])
            with tempfile.TemporaryDirectory() as td:
                cfg_path = Path(td) / "app_config.json"
                original = json.dumps(
                    {"network": {"offline_mode": False, "enabled_sources": {"steam": True}}},
                    ensure_ascii=False,
                )
                cfg_path.write_text(original, encoding="utf-8")
                set_network_policy(offline_mode=False, enabled_sources={"steam": True}, ra_api_key="old-secret")
                with mock.patch("launcher.config.write_config_atomic", side_effect=_boom):
                    with self.assertRaises(OSError):
                        l_cfg.save_network_policy(
                            {"offline_mode": True, "enabled_sources": {"steam": False}},
                            config_path=cfg_path,
                        )
                self.assertEqual(cfg_path.read_text(encoding="utf-8"), original)
                self.assertFalse(get_network_policy()["offline_mode"])
                self.assertEqual(get_ra_api_key(), "old-secret")
                self.assertNotIn(b"dpapi:", cfg_path.read_bytes())
        finally:
            if previous_security is None:
                sys.modules.pop("Security", None)
            else:
                sys.modules["Security"] = previous_security
            sec.disable_keychain_backend()
            sec.reset_secret_backend()
            set_network_policy(
                offline_mode=previous_policy.get("offline_mode"),
                enabled_sources=previous_policy.get("enabled_sources"),
                ra_api_key=previous_policy.get("ra_api_key", ""),
            )
            l_cfg._set_secret_status(protected=False, unreadable=False)
            import library.keychain_store as keychain_store

            keychain_store._SECURITY_OK = None
            INTEGRATION_HEALTH.clear()

    def test_clear_removes_rotated_keychain_entry_after_json(self) -> None:
        """Смена ключа ротирует имя. Очистка удаляет эту запись после JSON, а не логическое ra_api_key."""
        import json
        import types

        import launcher.config as l_cfg
        import library.secrets as sec
        from library.network import INTEGRATION_HEALTH, get_network_policy, get_ra_api_key, set_network_policy

        deleted: list[str] = []

        def _boxed(initial: dict[str, bytes]) -> types.ModuleType:
            items = dict(initial)
            security = types.ModuleType("Security")
            security.kSecClass = "class"
            security.kSecClassGenericPassword = "generic"
            security.kSecAttrService = "service"
            security.kSecAttrAccount = "account"
            security.kSecValueData = "value"
            security.items = items

            def _update(query, attrs):
                account = query["account"]
                if account not in items:
                    return -25300
                items[account] = bytes(attrs["value"])
                return 0

            def _add(attrs, _result):
                items[attrs["account"]] = bytes(attrs["value"])
                return 0

            def _delete(query):
                deleted.append(query["account"])
                items.pop(query["account"], None)
                return 0

            security.SecItemUpdate = _update
            security.SecItemAdd = _add
            security.SecItemDelete = _delete
            return security

        def _boom(*_args: object, **_kwargs: object) -> None:
            raise OSError("disk full")

        previous_security = sys.modules.get("Security")
        previous_policy = get_network_policy()
        sec.reset_secret_backend()
        sec.disable_keychain_backend()
        try:
            sec.enable_keychain_backend()
            with tempfile.TemporaryDirectory() as td:
                cfg_path = Path(td) / "app_config.json"
                cfg_path.write_text(
                    json.dumps({"network": {"offline_mode": False}}, ensure_ascii=False),
                    encoding="utf-8",
                )
                set_network_policy(offline_mode=False, ra_api_key="")
                box = _boxed({})
                sys.modules["Security"] = box
                with mock.patch("library.secrets.SUPPORTS_DPAPI", False), mock.patch(
                    "library.secrets.keychain_available", return_value=True
                ):
                    l_cfg.save_network_policy(
                        {"offline_mode": False, "ra_api_key": "first-secret"},
                        config_path=cfg_path,
                    )
                    self.assertEqual(box.items, {"ra_api_key": b"first-secret"})
                    deleted.clear()
                    l_cfg.save_network_policy(
                        {"offline_mode": False, "clear_ra_api_key": True},
                        config_path=cfg_path,
                    )
                    self.assertEqual(deleted, ["ra_api_key"])
                    self.assertEqual(box.items, {})
                    self.assertEqual(get_ra_api_key(), "")
                    on_disk = json.loads(cfg_path.read_text(encoding="utf-8"))
                    self.assertEqual(on_disk["network"]["ra_api_key"], "")

                    l_cfg.save_network_policy(
                        {"offline_mode": False, "ra_api_key": "second-secret"},
                        config_path=cfg_path,
                    )
                    self.assertEqual(box.items, {"ra_api_key": b"second-secret"})
                    deleted.clear()
                    l_cfg.save_network_policy(
                        {"offline_mode": False, "ra_api_key": "third-secret"},
                        config_path=cfg_path,
                    )
                    held = cfg_path.read_text(encoding="utf-8")
                    written = json.loads(held)
                    stored_ref = written["network"]["ra_api_key"]
                    rotated = stored_ref.split(":", 1)[1]
                    self.assertNotEqual(rotated, "ra_api_key")
                    self.assertEqual(deleted, ["ra_api_key"])
                    self.assertEqual(box.items, {rotated: b"third-secret"})

                    deleted.clear()
                    with mock.patch("launcher.config.write_config_atomic", side_effect=_boom):
                        with self.assertRaises(OSError):
                            l_cfg.save_network_policy(
                                {"offline_mode": False, "clear_ra_api_key": True},
                                config_path=cfg_path,
                            )
                    self.assertEqual(deleted, [])
                    self.assertEqual(box.items, {rotated: b"third-secret"})
                    self.assertEqual(cfg_path.read_text(encoding="utf-8"), held)
                    self.assertEqual(get_ra_api_key(), "third-secret")

                    deleted.clear()
                    l_cfg.save_network_policy(
                        {"offline_mode": False, "clear_ra_api_key": True},
                        config_path=cfg_path,
                    )
                    self.assertEqual(deleted, [rotated])
                    self.assertEqual(box.items, {})
                    cleared = json.loads(cfg_path.read_text(encoding="utf-8"))
                    self.assertEqual(cleared["network"]["ra_api_key"], "")
                    self.assertEqual(get_ra_api_key(), "")
        finally:
            if previous_security is None:
                sys.modules.pop("Security", None)
            else:
                sys.modules["Security"] = previous_security
            sec.disable_keychain_backend()
            sec.reset_secret_backend()
            set_network_policy(
                offline_mode=previous_policy.get("offline_mode"),
                enabled_sources=previous_policy.get("enabled_sources"),
                ra_api_key=previous_policy.get("ra_api_key", ""),
            )
            l_cfg._set_secret_status(protected=False, unreadable=False)
            import library.keychain_store as keychain_store

            keychain_store._SECURITY_OK = None
            INTEGRATION_HEALTH.clear()


class BundleOpenTests(unittest.TestCase):
    def test_app_bundle_is_revealed_in_finder_not_launched(self) -> None:
        """«Открыть папку» для .app показывает бандл в Finder и не собирает `open <bundle>`."""
        from launcher.runtime import open_argv_for_path, open_path_in_os

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bundle = root / "Notes.app"
            (bundle / "Contents").mkdir(parents=True)
            (bundle / "Contents" / "Info.plist").write_text("{}", encoding="utf-8")
            plain = root / "Hades"
            plain.mkdir()
            log_file = root / "session_debug.log"
            log_file.write_text("log", encoding="utf-8")
            bare = root / "PythonBundle"
            (bare / "Contents").mkdir(parents=True)
            (bare / "Contents" / "Info.plist").write_text("{}", encoding="utf-8")

            self.assertEqual(open_argv_for_path(bundle, "darwin"), ["open", "-R", str(bundle)])
            self.assertEqual(open_argv_for_path(bare, "darwin"), ["open", "-R", str(bare)])
            self.assertEqual(open_argv_for_path(plain, "darwin"), ["open", str(plain)])
            self.assertEqual(open_argv_for_path(log_file, "darwin"), ["open", str(log_file)])
            self.assertEqual(open_argv_for_path(plain, "linux"), ["xdg-open", str(plain)])

            with mock.patch("launcher.runtime.IS_WINDOWS", False), mock.patch(
                "launcher.runtime.IS_MACOS", True
            ), mock.patch("launcher.runtime.subprocess.Popen") as popen:
                open_path_in_os(bundle)
            popen.assert_called_once_with(["open", "-R", str(bundle)])


class ProcessResolveTests(unittest.TestCase):
    """Живой статус, учёт запуска и «Закрыть игру» видят один и тот же процесс."""

    def setUp(self) -> None:
        clear_resolve_cache()

    def tearDown(self) -> None:
        clear_resolve_cache()

    def _proc(self, name: str, cmdline: list[str] | None = None, pid: int = 10) -> mock.Mock:
        proc = mock.Mock()
        proc.info = {"name": name, "pid": pid}
        proc.pid = pid
        if cmdline is None:
            proc.cmdline.side_effect = AssertionError("cmdline")
        else:
            proc.cmdline.return_value = cmdline
        return proc

    def _psutil(self, procs: list[mock.Mock]) -> mock.Mock:
        mod = mock.Mock()
        mod.process_iter.return_value = procs
        mod.NoSuchProcess = type("NoSuchProcess", (Exception,), {})
        mod.AccessDenied = type("AccessDenied", (Exception,), {})
        mod.Error = type("PsutilError", (Exception,), {})
        mod.wait_procs.return_value = ([], [])
        return mod

    def test_fast_cache_includes_jar_from_java_cmdline(self) -> None:
        """Пока трекинг выключен, снимок процессов содержит jar, а не только имя java."""
        import threading

        java = self._proc("java", ["/usr/bin/java", "/Games/1.20.4/1.20.4.jar"])
        fake = self._psutil([java])
        ctrl = TrackingController(mock.Mock(), threading.Lock(), lambda _message: None, lambda: None)
        with mock.patch("launcher.process_match.IS_WINDOWS", False), mock.patch("tracker.system_probe.psutil", fake):
            first = ctrl.get_running_procs_fast()
            java.cmdline.return_value = ["/usr/bin/java", "/Games/9/9.jar"]
            second = ctrl.get_running_procs_fast()
        self.assertIn("java", first)
        self.assertIn("1.20.4.jar", first)
        self.assertEqual(second, first)
        self.assertNotIn("9.jar", second)

    def test_windows_snapshot_uses_process_name_only(self) -> None:
        """На Windows снимок остаётся списком имён, без чтения командной строки."""
        game = self._proc("Game.exe")
        fake = self._psutil([game])
        with mock.patch("launcher.process_match.IS_WINDOWS", True), mock.patch("tracker.system_probe.psutil", fake):
            names = snapshot_running_process_names()
        self.assertEqual(names, {"game.exe"})

    def test_close_match_does_not_construct_posix_probe(self) -> None:
        """«Закрыть игру» матчит процессы общей функцией, без класса PosixProcessProbe."""
        meta = GameMeta(slug="game", title="Game", process_name="game.exe")
        prof = GameProfile(process_name="game.exe")
        game = self._proc("game.exe", pid=4)
        fake = self._psutil([game])
        with mock.patch("tracker.system_probe.psutil", fake), mock.patch(
            "tracker.system_probe.PosixProcessProbe", side_effect=AssertionError("posix")
        ):
            matched = matching_game_processes(meta, prof)
        self.assertEqual([proc.pid for proc in matched], [4])

    def test_close_matches_saved_name_and_reports_missing(self) -> None:
        """Точное имя по-прежнему закрывается, чужой процесс — нет."""
        meta = GameMeta(slug="game", title="Game", process_name="game.exe")
        prof = GameProfile(process_name="game.exe")
        game = self._proc("game.exe", pid=4)
        other = self._proc("notepad.exe", pid=5)
        fake = self._psutil([game, other])
        with mock.patch("launcher.api_helpers.IS_WINDOWS", False), mock.patch("tracker.system_probe.psutil", fake):
            closed = close_game_processes(meta, prof)
        self.assertTrue(closed["ok"], closed)
        game.terminate.assert_called_once()
        other.terminate.assert_not_called()

        missing = self._proc("notepad.exe", pid=6)
        fake_missing = self._psutil([missing])
        invalidated: list[int] = []
        with mock.patch("launcher.api_helpers.IS_WINDOWS", False), mock.patch("tracker.system_probe.psutil", fake_missing):
            missed = close_game_processes(meta, prof, invalidate_procs_cb=lambda: invalidated.append(1))
        self.assertFalse(missed["ok"])
        self.assertIn("уже не запущен", missed["message"])
        self.assertEqual(invalidated, [1])
        missing.terminate.assert_not_called()

    def test_close_matches_dotnet_dll_in_cmdline(self) -> None:
        """dotnet-игра закрывается по dll из командной строки, а не по имени dotnet."""
        meta = GameMeta(slug="stardew", title="Stardew Valley", process_name="StardewValley.dll")
        prof = GameProfile(process_name="StardewValley.dll")
        dotnet = self._proc("dotnet", ["/Game/dotnet", "../bin/StardewValley.dll"], pid=8)
        java = self._proc("java", ["/usr/bin/java", "/other/other.jar"], pid=9)
        fake = self._psutil([dotnet, java])
        with mock.patch("launcher.api_helpers.IS_WINDOWS", False), mock.patch("tracker.system_probe.psutil", fake):
            closed = close_game_processes(meta, prof)
        self.assertTrue(closed["ok"], closed)
        dotnet.terminate.assert_called_once()
        java.terminate.assert_not_called()

    def test_horizon_launcher_resolves_to_client_process(self) -> None:
        """Профиль horizon-launcher считается запущенным по клиенту, а не по процессу лаунчера."""
        macho = b"\xcf\xfa\xed\xfe" + b"\x00" * 32
        with tempfile.TemporaryDirectory() as tmp:
            install = Path(tmp) / "horizon-instance"
            install.mkdir()
            (install / "HorizonClient").write_bytes(macho)
            meta = GameMeta(
                slug="horizon",
                title="Horizon",
                process_name="horizon-launcher",
                install_dir=str(install),
            )
            prof = GameProfile(process_name="horizon-launcher")
            with mock.patch("launcher.process_match.IS_MACOS", True), mock.patch(
                "library.scanners.macos_bundle.has_symlink_in_path", return_value=False
            ), mock.patch(
                "library.scanners.store_clients.has_symlink_in_path", return_value=False
            ):
                _label, running_client = compute_live_game_status(prof, None, False, {"horizonclient"}, meta)
                _label, running_launcher = compute_live_game_status(prof, None, False, {"horizon-launcher"}, meta)
        self.assertTrue(running_client)
        self.assertFalse(running_launcher)

    def test_stored_macho_name_matches_truncated_comm(self) -> None:
        """Полное имя бинарника в профиле совпадает с comm, который psutil обрезал."""
        full = "SuperLongProcessName"
        meta = GameMeta(slug="game", title="Game", process_name=full)
        prof = GameProfile(process_name=full)
        with mock.patch("launcher.process_match.IS_MACOS", True):
            resolved = runtime_match_profile(meta, prof, fresh=True)
        self.assertEqual(resolved.process_name, full)
        self.assertFalse(getattr(resolved, "_omit_primary_from_match", False))
        self.assertEqual(prof.process_names, [])
        match_names = resolved.all_process_names()
        self.assertIn(full.lower(), match_names)
        self.assertIn(full[:15].lower(), match_names)
        self.assertIn(full[:16].lower(), match_names)
        self.assertNotIn("_omit_primary_from_match", resolved.to_dict())

    def test_jar_name_is_not_cut_to_comm(self) -> None:
        """Имя jar сравнивается целиком: усечённый comm от него не появляется."""
        jar = "fabric-loader-0.16.9.jar"
        meta = GameMeta(slug="game", title="Game", process_name=jar)
        prof = GameProfile(process_name=jar)
        with mock.patch("launcher.process_match.IS_MACOS", True):
            resolved = runtime_match_profile(meta, prof, fresh=True)
        self.assertEqual(resolved.all_process_names(), [jar])
        self.assertEqual(prof.process_names, [])

    def test_exe_profile_matches_truncated_macho_name(self) -> None:
        """Профиль .exe совпадает с comm, который psutil на macOS обрезал до 15 символов."""
        import launcher.launched_time as launched_time

        full = "SuperLongProcessName"
        short = full[:15]
        macho = b"\xcf\xfa\xed\xfe" + b"\x00" * 32
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "Game.app" / "Contents" / "MacOS"
            app.mkdir(parents=True)
            (app / full).write_bytes(macho)
            bundle = app.parent.parent
            meta = GameMeta(
                slug="game",
                title="Game",
                process_name="game.exe",
                executable_path=str(bundle),
                install_dir=str(bundle),
            )
            prof = GameProfile(process_name="game.exe")
            host = mock.Mock()
            host._lib.list_games.return_value = [(meta, prof)]
            proc = self._proc(short, pid=15)
            fake = self._psutil([proc])
            with mock.patch("launcher.process_match.IS_MACOS", True), mock.patch(
                "library.scanners.macos_bundle.has_symlink_in_path", return_value=False
            ), mock.patch("launcher.api_helpers.IS_WINDOWS", False), mock.patch("tracker.system_probe.psutil", fake):
                enabled = launched_time._enabled_games(host)
                cached = runtime_match_profile(meta, prof)
                _label, is_run = compute_live_game_status(prof, None, False, {short.lower()}, meta)
                closed = close_game_processes(meta, prof)
                log_path = Path(tmp) / "timeline.jsonl"
                recorded = JsonlSessionLogger(log_path, enabled["game"].process_name).log_interval(
                    GameState.FOCUSED, "2026-01-01T00:00:00", "2026-01-01T00:00:01", 1.0
                )
        match_names = enabled["game"].all_process_names()
        self.assertEqual(enabled["game"].process_name, "game.exe")
        self.assertEqual(recorded["process"], "game.exe")
        self.assertIn(short.lower(), match_names)
        self.assertNotIn("game.exe", match_names)
        self.assertEqual(cached.process_name, "game.exe")
        self.assertIn(short.lower(), cached.all_process_names())
        self.assertNotIn("game.exe", cached.all_process_names())
        cloned = copy.deepcopy(enabled["game"])
        self.assertEqual(cloned.process_name, "game.exe")
        self.assertIn(short.lower(), cloned.all_process_names())
        self.assertNotIn("game.exe", cloned.all_process_names())
        self.assertNotIn("_omit_primary_from_match", enabled["game"].to_dict())
        self.assertEqual(prof.process_name, "game.exe")
        self.assertEqual(prof.process_names, [])
        self.assertIn("game.exe", prof.all_process_names())
        self.assertTrue(is_run)
        self.assertTrue(closed["ok"], closed)
        proc.terminate.assert_called_once()

    def test_shared_client_jar_keeps_each_slug(self) -> None:
        """Две версии с client.jar остаются в учёте, process_name для журнала берётся из профиля."""
        import launcher.launched_time as launched_time

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rows = []
            for version, slug, enabled_flag in (
                ("1.20.4", "mc_1204", True),
                ("1.21.4", "mc_1214", True),
                ("1.21.5", "mc_1215", False),
            ):
                ver = root / version
                ver.mkdir()
                (ver / "client.jar").write_bytes(b"PK")
                meta = GameMeta(
                    slug=slug,
                    title=f"Minecraft {version}",
                    process_name="Minecraft.app",
                    install_dir=str(ver),
                )
                prof = GameProfile(process_name="Minecraft.app", enabled=enabled_flag)
                rows.append((meta, prof))
            host = mock.Mock()
            host._lib.list_games.return_value = rows
            with mock.patch("launcher.process_match.IS_MACOS", True), mock.patch(
                "library.scanners.macos_bundle.has_symlink_in_path", return_value=False
            ), mock.patch(
                "library.scanners.store_clients.has_symlink_in_path", return_value=False
            ):
                enabled = launched_time._enabled_games(host)
        self.assertEqual(set(enabled), {"mc_1204", "mc_1214"})
        for slug in ("mc_1204", "mc_1214"):
            resolved = enabled[slug]
            self.assertEqual(resolved.process_name, "Minecraft.app")
            self.assertIn("client.jar", resolved.all_process_names())
            self.assertNotIn("minecraft.app", resolved.all_process_names())
        self.assertIn("1.20.4/client.jar", enabled["mc_1204"].all_process_names())
        self.assertIn("1.21.4/client.jar", enabled["mc_1214"].all_process_names())
        self.assertEqual(rows[0][1].process_name, "Minecraft.app")
        self.assertEqual(rows[0][1].process_names, [])

    def test_shared_jar_and_dll_front_follow_install_dir(self) -> None:
        """Две игры с одним client.jar или Game.dll: передний план только у той, чей файл в cmdline."""
        from launcher.macos_presence import describe_presence
        from tracker.system_probe import runtime_markers_for_name

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jars = {}
            dlls = {}
            for version in ("1.20.1", "1.21.1"):
                ver = root / version
                ver.mkdir()
                (ver / "client.jar").write_bytes(b"PK")
                meta = GameMeta(
                    slug=version.replace(".", ""),
                    title=version,
                    process_name="Minecraft.app",
                    install_dir=str(ver),
                )
                prof = GameProfile(process_name="Minecraft.app")
                with mock.patch("launcher.process_match.IS_MACOS", True), mock.patch(
                    "library.scanners.macos_bundle.has_symlink_in_path", return_value=False
                ), mock.patch("library.scanners.store_clients.has_symlink_in_path", return_value=False):
                    jars[version] = runtime_match_profile(meta, prof, fresh=True)
            for slug in ("alpha", "beta"):
                game = root / slug
                (game / "bin").mkdir(parents=True)
                (game / "bin" / "Game.dll").write_bytes(b"MZ")
                meta = GameMeta(slug=slug, title=slug, process_name="Game.dll", install_dir=str(game))
                prof = GameProfile(process_name="Game.dll")
                with mock.patch("launcher.process_match.IS_MACOS", True):
                    dlls[slug] = runtime_match_profile(meta, prof, fresh=True)

            jar_cmd = ["/usr/bin/java", str(root / "1.20.1" / "client.jar")]
            jar_markers = runtime_markers_for_name("java", jar_cmd)
            jar_running = {"java", *jar_markers}
            self.assertEqual(
                describe_presence(jars["1.20.1"].all_process_names(), jar_running, 30, "java", 1, jar_markers),
                "front",
            )
            self.assertEqual(
                describe_presence(jars["1.21.1"].all_process_names(), jar_running, 30, "java", 1, jar_markers),
                "",
            )

            dll_cmd = ["/Game/dotnet", str(root / "alpha" / "bin" / "Game.dll")]
            dll_markers = runtime_markers_for_name("dotnet", dll_cmd)
            dll_running = {"dotnet", *dll_markers}
            self.assertIn("alpha/bin/game.dll", dlls["alpha"].all_process_names())
            self.assertEqual(
                describe_presence(dlls["alpha"].all_process_names(), dll_running, 30, "dotnet", 1, dll_markers),
                "front",
            )
            self.assertEqual(
                describe_presence(dlls["beta"].all_process_names(), dll_running, 30, "dotnet", 1, dll_markers),
                "",
            )
            self.assertEqual(jars["1.20.1"].process_name, "Minecraft.app")
            self.assertEqual(dlls["alpha"].process_name, "Game.dll")

    def test_shared_jar_path_does_not_run_or_close_the_other_version(self) -> None:
        """Хвост пути выбирает одну версию: вторая не UNFOCUSED и не закрывает тот же java."""
        import launcher.launched_time as launched_time

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            games: dict[str, tuple[GameMeta, GameProfile]] = {}
            for version in ("1.20.1", "1.21.1"):
                ver = root / version
                ver.mkdir()
                (ver / "client.jar").write_bytes(b"PK")
                meta = GameMeta(
                    slug=version.replace(".", ""),
                    title=version,
                    process_name="Minecraft.app",
                    install_dir=str(ver),
                )
                prof = GameProfile(
                    process_name="Minecraft.app",
                    ocr_enabled=False,
                    jsonl_log_file=str(root / f"{version}.jsonl"),
                )
                games[version] = (meta, prof)
            java = self._proc("java", ["/usr/bin/java", str(root / "1.20.1" / "client.jar")], pid=7)
            bare = self._proc("java", ["/usr/bin/java", "client.jar"], pid=9)
            fake = self._psutil([java])
            mac = mock.patch("launcher.process_match.IS_MACOS", True)
            sym_bundle = mock.patch("library.scanners.macos_bundle.has_symlink_in_path", return_value=False)
            sym_store = mock.patch("library.scanners.store_clients.has_symlink_in_path", return_value=False)
            sym_match = mock.patch("launcher.process_match.has_symlink_in_path", return_value=False)
            win = mock.patch("launcher.api_helpers.IS_WINDOWS", False)
            with mac, sym_bundle, sym_store, sym_match, win, mock.patch("tracker.system_probe.psutil", fake):
                resolved = {
                    version: runtime_match_profile(meta, prof, fresh=True) for version, (meta, prof) in games.items()
                }
                running = PosixProcessProbe().get_running_process_names()
                platform = launched_time._LaunchedTimePlatform(mock.Mock())
                platform._running = running
                slugs = platform.running_slugs(resolved)
                live = {
                    version: compute_live_game_status(prof, None, False, running, meta)[1]
                    for version, (meta, prof) in games.items()
                }
                closed_other = close_game_processes(games["1.21.1"][0], games["1.21.1"][1])
                other_killed = java.terminate.called
                closed_this = close_game_processes(games["1.20.1"][0], games["1.20.1"][1])
                states = {}
                for version, prof in resolved.items():
                    tracker = GameTimeTracker(prof, probe=object(), screen=object())
                    try:
                        states[version] = asyncio.run(
                            tracker.step(fg_proc="", bounds=(0, 0, 0, 0), running_procs=running, presence="")
                        )
                    finally:
                        tracker.finalize()
                front_tracker = GameTimeTracker(resolved["1.20.1"], probe=object(), screen=object())
                try:
                    front = asyncio.run(
                        front_tracker.step(
                            fg_proc="", bounds=(0, 0, 0, 0), running_procs=running, presence="front"
                        )
                    )
                finally:
                    front_tracker.finalize()
                other_java = self._proc(
                    "java", ["/usr/bin/java", str(root / "1.21.1" / "client.jar")], pid=8
                )
                java.terminate.reset_mock()
                fake.process_iter.return_value = [java, other_java]
                both_running = PosixProcessProbe().get_running_process_names()
                platform._running = both_running
                both_slugs = platform.running_slugs(resolved)
                closed_one = close_game_processes(games["1.20.1"][0], games["1.20.1"][1])
                fake.process_iter.return_value = [bare]
                platform._running = PosixProcessProbe().get_running_process_names()
                bare_slugs = platform.running_slugs(resolved)
        self.assertEqual(slugs, {"1.20.1"})
        self.assertEqual(both_slugs, {"1.20.1", "1.21.1"})
        self.assertTrue(live["1.20.1"])
        self.assertFalse(live["1.21.1"])
        self.assertFalse(closed_other["ok"], closed_other)
        self.assertFalse(other_killed)
        self.assertTrue(closed_this["ok"], closed_this)
        self.assertTrue(closed_one["ok"], closed_one)
        java.terminate.assert_called_once()
        other_java.terminate.assert_not_called()
        self.assertEqual(states["1.20.1"], GameState.UNFOCUSED)
        self.assertEqual(states["1.21.1"], GameState.NOT_RUNNING)
        self.assertEqual(front, GameState.GAMEPLAY)
        self.assertEqual(bare_slugs, {"1.20.1", "1.21.1"})

    def test_dotnet_host_name_does_not_run_or_close_the_other_game(self) -> None:
        """Чужой dotnet не включает вторую игру: хост не совпадает раньше хвоста dll."""
        import launcher.launched_time as launched_time
        from library.scanners.macos_bundle import stored_name_needs_macos_resolve
        from tracker.system_probe import process_names_match

        self.assertTrue(stored_name_needs_macos_resolve("dotnet"))
        self.assertTrue(stored_name_needs_macos_resolve("java"))
        self.assertFalse(stored_name_needs_macos_resolve("Game"))
        self.assertFalse(process_names_match(
            ["dotnet", "alpha/bin/game.dll", "game.dll"],
            ["dotnet", "beta/bin/game.dll", "game.dll"],
        ))
        self.assertTrue(process_names_match(
            ["dotnet", "alpha/bin/game.dll", "game.dll"],
            ["dotnet", "alpha/bin/game.dll", "game.dll"],
        ))
        self.assertFalse(process_names_match(["dotnet"], ["dotnet"]))
        self.assertTrue(process_names_match(["hades"], ["hades"]))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            games: dict[str, tuple[GameMeta, GameProfile]] = {}
            for slug in ("alpha", "beta"):
                game = root / slug
                (game / "bin").mkdir(parents=True)
                (game / "bin" / "Game.dll").write_bytes(b"MZ")
                meta = GameMeta(slug=slug, title=slug, process_name="dotnet", install_dir=str(game))
                prof = GameProfile(
                    process_name="dotnet",
                    process_names=["Game.dll"],
                    ocr_enabled=False,
                    jsonl_log_file=str(root / f"{slug}.jsonl"),
                )
                games[slug] = (meta, prof)
            alpha = self._proc("dotnet", ["/Game/dotnet", str(root / "alpha" / "bin" / "Game.dll")], pid=3)
            beta = self._proc("dotnet", ["/Game/dotnet", str(root / "beta" / "bin" / "Game.dll")], pid=4)
            fake = self._psutil([beta])
            mac = mock.patch("launcher.process_match.IS_MACOS", True)
            sym = mock.patch("launcher.process_match.has_symlink_in_path", return_value=False)
            win = mock.patch("launcher.api_helpers.IS_WINDOWS", False)
            with mac, sym, win, mock.patch("tracker.system_probe.psutil", fake):
                resolved = {
                    slug: runtime_match_profile(meta, prof, fresh=True) for slug, (meta, prof) in games.items()
                }
                self.assertNotIn("dotnet", resolved["alpha"].all_process_names())
                self.assertEqual(resolved["alpha"].process_name, "dotnet")
                running = PosixProcessProbe().get_running_process_names()
                platform = launched_time._LaunchedTimePlatform(mock.Mock())
                platform._running = running
                slugs = platform.running_slugs(resolved)
                matched = PosixProcessProbe().iter_matching_processes(
                    {"dotnet", "alpha/bin/game.dll", "game.dll"}
                )
                closed_alpha = close_game_processes(games["alpha"][0], games["alpha"][1])
                closed_beta = close_game_processes(games["beta"][0], games["beta"][1])
                states = {}
                for slug, prof in resolved.items():
                    tracker = GameTimeTracker(prof, probe=object(), screen=object())
                    try:
                        states[slug] = asyncio.run(
                            tracker.step(fg_proc="", bounds=(0, 0, 0, 0), running_procs=running, presence="")
                        )
                    finally:
                        tracker.finalize()
        self.assertEqual(slugs, {"beta"})
        self.assertEqual([proc.pid for proc in matched], [])
        self.assertFalse(closed_alpha["ok"], closed_alpha)
        self.assertTrue(closed_beta["ok"], closed_beta)
        alpha.terminate.assert_not_called()
        beta.terminate.assert_called_once()
        self.assertEqual(states["alpha"], GameState.NOT_RUNNING)
        self.assertEqual(states["beta"], GameState.UNFOCUSED)

    def test_live_state_and_close_see_minecraft_jar_while_tracking_off(self) -> None:
        """Выключенный трекинг и «Закрыть игру» видят Minecraft по jar внутри java."""
        from launcher.api import LauncherApi

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            version = root / "1.20.4"
            version.mkdir()
            (version / "1.20.4.jar").write_bytes(b"PK")
            api = LauncherApi(root, asset_port=0)
            try:
                minecraft, _prof = api._lib.add_game(
                    "Minecraft",
                    "Minecraft.app",
                    store="minecraft",
                    install_dir=str(version),
                )
                other, _other_prof = api._lib.add_game("Other", "other.jar")
                java = self._proc(
                    "java",
                    ["/usr/bin/java", str(version / "1.20.4.jar"), "/libs/gson.jar"],
                    pid=21,
                )
                finder = self._proc("Finder", pid=22)
                fake = self._psutil([java, finder])
                with mock.patch("launcher.process_match.IS_MACOS", True), mock.patch(
                    "launcher.process_match.IS_WINDOWS", False
                ), mock.patch("launcher.api_helpers.IS_WINDOWS", False                ), mock.patch(
                    "library.scanners.macos_bundle.has_symlink_in_path", return_value=False
                ), mock.patch(
                    "library.scanners.store_clients.has_symlink_in_path", return_value=False
                ), mock.patch("tracker.system_probe.psutil", fake):
                    live = api.get_live_state()
                    boot = api.get_bootstrap()
                    closed = api.close_game(minecraft.slug)
            finally:
                api._shutdown()
        self.assertTrue(live["ok"], live)
        self.assertTrue(live["running"][minecraft.slug])
        self.assertFalse(live["running"][other.slug])
        boot_games = {row["meta"]["slug"]: row for row in boot["games"]}
        self.assertTrue(boot_games[minecraft.slug]["is_running"])
        self.assertTrue(closed["ok"], closed)
        java.terminate.assert_called_once()
        finder.terminate.assert_not_called()

    def test_resolve_cache_hits_until_cleared_or_expired(self) -> None:
        """Повторный резолв берётся из кэша, сброс и TTL заставляют снова читать имена."""
        meta = GameMeta(slug="game", title="Game", process_name="Game.exe")
        prof = GameProfile(process_name="Game.exe")
        calls = {"n": 0}
        clock = {"t": 1_000.0}

        def _count(_meta: object, source: GameProfile) -> GameProfile:
            calls["n"] += 1
            updated = copy.copy(source)
            updated.process_names = ["Game"]
            return updated

        with mock.patch("launcher.process_match.IS_MACOS", True), mock.patch(
            "launcher.process_match._profile_with_macos_names", side_effect=_count
        ), mock.patch("launcher.process_match.time.monotonic", side_effect=lambda: clock["t"]):
            first = runtime_match_profile(meta, prof)
            second = runtime_match_profile(meta, prof)
            self.assertEqual(calls["n"], 1)
            self.assertEqual(second.process_names, ["Game"])
            self.assertEqual(first.process_name, "Game.exe")
            clock["t"] = 1_009.9
            runtime_match_profile(meta, prof)
            self.assertEqual(calls["n"], 1)
            clock["t"] = 1_010.0
            runtime_match_profile(meta, prof)
            self.assertEqual(calls["n"], 2)
            runtime_match_profile(meta, prof)
            self.assertEqual(calls["n"], 2)
            clear_resolve_cache()
            runtime_match_profile(meta, prof)
            self.assertEqual(calls["n"], 3)
            self.assertEqual(prof.process_names, [])

    def test_resolve_cache_evicts_least_recent(self) -> None:
        """Сверх лимита вытесняется самая старая запись, недавние остаются."""
        from tracker.io_utils import BoundedStatCache

        calls: list[str] = []

        def _count(_meta: object, source: GameProfile) -> GameProfile:
            calls.append(source.process_name)
            return source

        small = BoundedStatCache(maxsize=2)
        names = ("Alpha.exe", "Beta.exe", "Gamma.exe")
        with mock.patch("launcher.process_match.IS_MACOS", True), mock.patch(
            "launcher.process_match._RESOLVE_CACHE", small
        ), mock.patch("launcher.process_match._profile_with_macos_names", side_effect=_count):
            for name in names:
                runtime_match_profile(
                    GameMeta(slug="game", title="Game", process_name=name),
                    GameProfile(process_name=name),
                )
            self.assertEqual(len(small), 2)
            calls.clear()
            runtime_match_profile(
                GameMeta(slug="game", title="Game", process_name="Gamma.exe"),
                GameProfile(process_name="Gamma.exe"),
            )
            runtime_match_profile(
                GameMeta(slug="game", title="Game", process_name="Alpha.exe"),
                GameProfile(process_name="Alpha.exe"),
            )
        self.assertEqual(calls, ["Alpha.exe"])

    def test_games_dirty_clears_resolve_cache(self) -> None:
        """Сохранение игры сбрасывает резолв, не дожидаясь десятисекундного TTL."""
        from launcher.api import LauncherApi

        meta = GameMeta(slug="game", title="Game", process_name="Game.exe")
        prof = GameProfile(process_name="Game.exe")
        calls = {"n": 0}

        def _count(_meta: object, source: GameProfile) -> GameProfile:
            calls["n"] += 1
            return source

        with tempfile.TemporaryDirectory() as tmp:
            api = LauncherApi(Path(tmp), asset_port=0)
            try:
                with mock.patch("launcher.process_match.IS_MACOS", True), mock.patch(
                    "launcher.process_match._profile_with_macos_names", side_effect=_count
                ):
                    runtime_match_profile(meta, prof)
                    runtime_match_profile(meta, prof)
                    self.assertEqual(calls["n"], 1)
                    api._games_dirty = False
                    api._games_dirty = True
                    runtime_match_profile(meta, prof)
                    self.assertEqual(calls["n"], 2)
            finally:
                api._shutdown()


class _AutoHost:
    """Минимальный хост цикла учёта запуска для автоостановки."""

    def __init__(self) -> None:
        self.games_dirty = True
        self.debug_enabled = False
        self.trackers: dict = {}
        self._lock = threading.Lock()
        self._lib = mock.Mock()
        self._lib.list_games.return_value = []
        self._lib.game_dir.return_value = Path(".")
        self._last_running_procs: set[str] = set()
        self._last_procs_ts = 0.0
        self.auto_started = True
        self.auto_seen_any_game = False
        self.auto_start_ts = 0.0
        self.logs: list[str] = []
        self._on_history_changed = mock.Mock()

    def _push_log(self, message: str) -> None:
        self.logs.append(message)


class LaunchedAutoStopTests(unittest.TestCase):
    def test_auto_stop_rules_match_grace_and_timeout(self) -> None:
        """90 с без игры, 3 с после закрытия, живой трекер и ручной режим."""
        host = _AutoHost()
        empty, stop = advance_auto_stop(host, now_m=89.9, running_slugs=set(), empty_since=0.0)
        self.assertFalse(stop)
        self.assertEqual(empty, 0.0)
        self.assertFalse(host.auto_seen_any_game)

        empty, stop = advance_auto_stop(host, now_m=90.0, running_slugs=set(), empty_since=0.0)
        self.assertTrue(stop)
        self.assertTrue(any("90с" in line for line in host.logs))

        host = _AutoHost()
        host.auto_start_ts = 0.0
        empty, stop = advance_auto_stop(host, now_m=100.0, running_slugs={"game"}, empty_since=0.0)
        self.assertFalse(stop)
        self.assertTrue(host.auto_seen_any_game)
        self.assertEqual(empty, 0.0)

        empty, stop = advance_auto_stop(host, now_m=100.0, running_slugs=set(), empty_since=0.0)
        self.assertFalse(stop)
        self.assertEqual(empty, 100.0)
        empty, stop = advance_auto_stop(host, now_m=102.9, running_slugs=set(), empty_since=empty)
        self.assertFalse(stop)
        empty, stop = advance_auto_stop(host, now_m=103.0, running_slugs=set(), empty_since=empty)
        self.assertTrue(stop)
        self.assertTrue(any("Все игры закрыты" in line for line in host.logs))
        self.assertFalse(any("90с" in line for line in host.logs))

        host = _AutoHost()
        host.auto_seen_any_game = True
        host.trackers["game"] = object()
        empty, stop = advance_auto_stop(host, now_m=200.0, running_slugs=set(), empty_since=50.0)
        self.assertFalse(stop)
        self.assertEqual(empty, 0.0)

        host.auto_started = False
        host.auto_seen_any_game = True
        empty, stop = advance_auto_stop(host, now_m=500.0, running_slugs=set(), empty_since=10.0)
        self.assertFalse(stop)
        self.assertEqual(empty, 10.0)

    def test_launched_loop_stops_after_game_closes(self) -> None:
        """Автозапуск видит игру даже после 90 с и останавливается через 3 с после закрытия."""
        host = _AutoHost()
        meta = GameMeta(slug="game", title="Game", process_name="game")
        prof = GameProfile(process_name="game")
        host._lib.list_games.return_value = [(meta, prof)]
        clock = {"t": 100.0}
        script = [{"game"}, set(), set()]
        sleeps = {"n": 0}
        stop_evt = threading.Event()

        class _FakeTracker:
            def __init__(self, profile: GameProfile, **_kwargs: object) -> None:
                self.profile = profile
                self.debug = False
                self.accumulator = mock.Mock()

            async def step(self, **kwargs: object) -> GameState:
                running = kwargs.get("running_procs")
                names = set(self.profile.all_process_names())
                if isinstance(running, (set, frozenset)) and names.intersection(running):
                    return GameState.FOCUSED
                return GameState.NOT_RUNNING

            def finalize(self) -> None:
                return None

        def _mono() -> float:
            return clock["t"]

        def _names() -> set[str]:
            if script:
                return set(script.pop(0))
            return set()

        async def _sleep(_sec: float) -> None:
            sleeps["n"] += 1
            clock["t"] += 3.0
            if sleeps["n"] > 4:
                stop_evt.set()
                raise AssertionError("автотрекинг не остановился после закрытия игры")

        probe = mock.Mock()
        probe.get_running_process_names.side_effect = _names
        presence = mock.Mock(return_value="")
        with mock.patch("launcher.launched_time.PosixProcessProbe", return_value=probe), mock.patch(
            "launcher.launched_time.GameTimeTracker", _FakeTracker
        ), mock.patch("launcher.launched_time.current_presence", presence), mock.patch(
            "launcher.launched_time.time.monotonic", _mono
        ), mock.patch("launcher.launched_time.asyncio.sleep", _sleep):
            asyncio.run(run_launched_time_loop(host, stop_evt))

        self.assertGreaterEqual(presence.call_count, 1)
        for call in presence.call_args_list:
            self.assertEqual(call.kwargs["stick_deadzone"], prof.gamepad_stick_deadzone)
            self.assertEqual(call.kwargs["trigger_deadzone"], prof.gamepad_trigger_deadzone)

        self.assertEqual(sleeps["n"], 2)
        self.assertTrue(host.auto_seen_any_game)
        self.assertTrue(any("Все игры закрыты" in line for line in host.logs))
        self.assertFalse(any("90с" in line for line in host.logs))
        self.assertEqual(host.trackers, {})

    def test_launched_loop_stops_when_game_never_appears(self) -> None:
        """Автозапуск без процесса завершается на 90-й секунде, не дожидаясь ручной остановки."""
        host = _AutoHost()
        stop_evt = threading.Event()

        async def _sleep(_sec: float) -> None:
            stop_evt.set()
            raise AssertionError("цикл ушёл в сон вместо остановки по таймауту")

        probe = mock.Mock()
        probe.get_running_process_names.return_value = set()
        with mock.patch("launcher.launched_time.PosixProcessProbe", return_value=probe), mock.patch(
            "launcher.launched_time.time.monotonic", return_value=90.0
        ), mock.patch("launcher.launched_time.asyncio.sleep", _sleep):
            asyncio.run(run_launched_time_loop(host, stop_evt))

        self.assertFalse(stop_evt.is_set())
        self.assertTrue(any("90с" in line for line in host.logs))

    def test_manual_launched_loop_does_not_stop_itself(self) -> None:
        """Ручной учёт не смотрит ни на 90 с ожидания, ни на пустой список процессов."""
        host = _AutoHost()
        host.auto_started = False
        stop_evt = threading.Event()
        sleeps = {"n": 0}

        async def _sleep(_sec: float) -> None:
            sleeps["n"] += 1
            stop_evt.set()

        probe = mock.Mock()
        probe.get_running_process_names.return_value = set()
        with mock.patch("launcher.launched_time.PosixProcessProbe", return_value=probe), mock.patch(
            "launcher.launched_time.time.monotonic", return_value=500.0
        ), mock.patch("launcher.launched_time.asyncio.sleep", _sleep):
            asyncio.run(run_launched_time_loop(host, stop_evt))

        self.assertEqual(sleeps["n"], 1)
        self.assertEqual(host.logs, [])
        self.assertFalse(host.auto_seen_any_game)

    def test_main_does_not_start_tracking_on_boot(self) -> None:
        """Окно на macOS не включает учёт само: только вручную или из запуска игры."""
        tree = ast.parse(Path("src/launcher/main.py").read_text(encoding="utf-8"))
        main_fn = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main")
        calls = [
            node.func.attr
            for node in ast.walk(main_fn)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "start_tracking"
        ]
        self.assertEqual(calls, [])


class ClipboardCopyTests(unittest.TestCase):
    """Копирование мастер-промпта на macOS идёт в системный буфер, не только в WKWebView."""

    def test_darwin_writes_general_pasteboard(self) -> None:
        import types

        from launcher import api_helpers

        recorded: dict = {}

        class _Pasteboard:
            @staticmethod
            def generalPasteboard():
                return _Pasteboard()

            def clearContents(self) -> None:
                recorded["cleared"] = True

            def writeObjects_(self, objects) -> bool:
                recorded["objects"] = list(objects)
                return True

        class _NSString:
            @staticmethod
            def stringWithString_(text: str) -> str:
                return text

        appkit = types.ModuleType("AppKit")
        appkit.NSPasteboard = _Pasteboard
        foundation = types.ModuleType("Foundation")
        foundation.NSString = _NSString
        with mock.patch.object(api_helpers, "IS_MACOS", True), mock.patch.object(
            api_helpers, "IS_WINDOWS", False
        ), mock.patch.dict(
            sys.modules, {"AppKit": appkit, "Foundation": foundation}
        ):
            self.assertTrue(api_helpers.copy_text_to_clipboard("привет"))
        self.assertTrue(recorded["cleared"])
        self.assertEqual(recorded["objects"], ["привет"])

    def test_darwin_pbcopy_when_appkit_missing(self) -> None:
        import subprocess

        from launcher import api_helpers

        calls: dict = {}

        def _run(cmd, input=None, **kwargs):
            calls["cmd"] = list(cmd)
            calls["input"] = input
            calls["kwargs"] = kwargs
            return subprocess.CompletedProcess(cmd, 0)

        with mock.patch.object(api_helpers, "IS_MACOS", True), mock.patch.object(
            api_helpers, "IS_WINDOWS", False
        ), mock.patch.dict(
            sys.modules, {"AppKit": None}
        ), mock.patch("launcher.api_helpers.boot_log"), mock.patch("subprocess.run", _run):
            self.assertTrue(api_helpers.copy_text_to_clipboard("ёжик"))
        self.assertEqual(calls["cmd"], ["/usr/bin/pbcopy"])
        self.assertEqual(calls["input"], "ёжик".encode("utf-8"))
        self.assertNotIn("shell", calls["kwargs"])

    def test_darwin_pbcopy_after_pasteboard_error(self) -> None:
        import subprocess
        import types

        from launcher import api_helpers

        calls: dict = {}

        class _Pasteboard:
            @staticmethod
            def generalPasteboard():
                raise RuntimeError("pasteboard")

        class _NSString:
            @staticmethod
            def stringWithString_(text: str) -> str:
                return text

        def _run(cmd, input=None, **_kwargs):
            calls["input"] = input
            return subprocess.CompletedProcess(cmd, 0)

        appkit = types.ModuleType("AppKit")
        appkit.NSPasteboard = _Pasteboard
        foundation = types.ModuleType("Foundation")
        foundation.NSString = _NSString
        with mock.patch.object(api_helpers, "IS_MACOS", True), mock.patch.object(
            api_helpers, "IS_WINDOWS", False
        ), mock.patch.dict(
            sys.modules, {"AppKit": appkit, "Foundation": foundation}
        ), mock.patch("launcher.api_helpers.boot_log"), mock.patch("subprocess.run", _run):
            self.assertTrue(api_helpers.copy_text_to_clipboard("промпт"))
        self.assertEqual(calls["input"], "промпт".encode("utf-8"))

    def test_pbcopy_nonzero_returns_false(self) -> None:
        import subprocess

        from launcher import api_helpers

        def _run(cmd, input=None, **_kwargs):
            return subprocess.CompletedProcess(cmd, 1)

        with mock.patch.object(api_helpers, "IS_MACOS", True), mock.patch.object(
            api_helpers, "IS_WINDOWS", False
        ), mock.patch.dict(
            sys.modules, {"AppKit": None}
        ), mock.patch("launcher.api_helpers.boot_log"), mock.patch("subprocess.run", _run):
            self.assertFalse(api_helpers.copy_text_to_clipboard("x"))

    def test_other_platform_leaves_clipboard_alone(self) -> None:
        from launcher import api_helpers

        with mock.patch.object(api_helpers, "IS_MACOS", False), mock.patch.object(
            api_helpers, "IS_WINDOWS", False
        ), mock.patch("subprocess.run") as run:
            self.assertFalse(api_helpers.copy_text_to_clipboard("x"))
        run.assert_not_called()

    def test_windows_keeps_unicode_clipboard_path(self) -> None:
        from launcher import api_helpers

        with mock.patch.object(api_helpers, "IS_WINDOWS", True), mock.patch.object(
            api_helpers, "IS_MACOS", False
        ), mock.patch.object(
            api_helpers, "_copy_text_to_windows_clipboard", return_value=True
        ) as win, mock.patch("subprocess.run") as run:
            self.assertTrue(api_helpers.copy_text_to_clipboard(None))
        win.assert_called_once_with("")
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()

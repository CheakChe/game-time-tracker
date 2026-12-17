"""Учёт запуска на macOS пишет те же состояния, что Windows, и видит тот же процесс."""

from __future__ import annotations

import asyncio
import copy
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from unittest import mock

from launcher.api_helpers import close_game_processes, compute_live_game_status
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
from tracker.state import GameState
from tracker.storage import JsonlSessionLogger
from tracker.system_probe import PosixProcessProbe


class MacosPresenceTests(unittest.TestCase):
    def test_front_counts_as_gameplay_idle_does_not(self) -> None:
        from tracker.macos_probe import describe_presence

        names = ["horizon-launcher"]
        running = {"horizon-launcher"}
        self.assertEqual(describe_presence(names, running, 30, "horizon-launcher", 1), "front")
        self.assertEqual(describe_presence(names, running, 30, "Horizon-Launcher", 40), "idle")
        self.assertEqual(describe_presence(names, running, 30, "Finder", 0), "")
        self.assertEqual(describe_presence(names, set(), 30, "horizon-launcher", 0), "")
        for bad in (None, "нет", object()):
            with self.subTest(bad=type(bad).__name__):
                self.assertEqual(describe_presence(names, running, 30, "horizon-launcher", bad), "idle")
        self.assertTrue(_is_real_state("FOCUSED", "horizon-launcher", {}, {}, {}))
        self.assertTrue(_is_real_state("GAMEPLAY", "horizon-launcher", {}, {}, {}))

    def test_launched_tracker_keeps_profile_checkpoint_interval(self) -> None:
        """Копия для учёта запуска не подменяет checkpoint_interval_sec и не пишет профиль."""
        import launcher.launched_time as launched_time

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            host = mock.Mock()
            host.debug_enabled = False
            host._lib.game_dir.return_value = root
            prof = GameProfile(
                process_name="Game",
                checkpoint_interval_sec=90.0,
                jsonl_log_file=str(root / "session.jsonl"),
                ocr_enabled=False,
            )
            platform = launched_time._LaunchedTimePlatform(host)
            tracker = platform.create_tracker("game", prof)
            try:
                self.assertEqual(tracker.profile.checkpoint_interval_sec, 90.0)
                self.assertEqual(tracker.profile.window_title_filter, "")
            finally:
                tracker.finalize()
            self.assertEqual(prof.checkpoint_interval_sec, 90.0)

    def test_gamepad_holds_gameplay_until_idle_timeout(self) -> None:
        """Игра с контроллера не становится AFK, пока стик или кнопка живы короче idle_timeout."""
        import tracker.macos_probe as presence

        presence._reset_gamepad_idle()
        clock = {"now": 1000.0}
        samples = [[(1, 0, 0, 0, 0, 0, 0)]]

        def _mono() -> float:
            return clock["now"]

        try:
            with mock.patch("tracker.macos_probe.time.monotonic", _mono), mock.patch.object(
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

    def test_imported_quartz_call_failure_is_logged_and_counts_as_idle(self) -> None:
        """Сбой уже импортированного Quartz не выглядит как активная игра и один раз пишется в лог."""
        import tracker.macos_probe as presence

        quartz = mock.Mock()
        quartz.kCGEventSourceStateCombinedSessionState = 0
        quartz.kCGAnyInputEventType = 1
        quartz.CGEventSourceSecondsSinceLastEventType.side_effect = OSError("event source")
        logs: list[str] = []
        saved_flag = presence._quartz_idle_error_logged
        presence._quartz_idle_error_logged = False
        presence._reset_gamepad_idle()
        presence.set_presence_log(logs.append)
        try:
            with mock.patch.object(presence, "IS_MACOS", True), mock.patch.dict(sys.modules, {"Quartz": quartz}):
                self.assertEqual(presence.idle_seconds(), float("inf"))
                self.assertEqual(presence.idle_seconds(), float("inf"))
                self.assertEqual(
                    presence.describe_presence(["hades"], {"hades"}, 30, "hades", presence.idle_seconds()),
                    "idle",
                )
                with mock.patch.object(
                    presence, "_connected_gamepad_samples", return_value=[(1, 0, 0, 0, 0, 0, 0)]
                ), mock.patch("tracker.macos_probe.time.monotonic", return_value=1000.0):
                    session = presence._session_idle_seconds(7849, 30)
                self.assertEqual(session, 0.0)
                self.assertEqual(
                    presence.describe_presence(["hades"], {"hades"}, 30, "hades", session),
                    "front",
                )
            self.assertEqual(len(logs), 1)
            self.assertIn("OSError", logs[0])
            self.assertIn("AFK", logs[0])
            logs.clear()
            presence._quartz_idle_error_logged = False
            with mock.patch.object(presence, "IS_MACOS", True), mock.patch.dict(sys.modules, {"Quartz": None}):
                self.assertEqual(presence.idle_seconds(), 0.0)
            self.assertEqual(logs, [])
        finally:
            presence._quartz_idle_error_logged = saved_flag
            presence._reset_gamepad_idle()
            presence.set_presence_log(None)

    def test_hid_controls_match_xinput_deadzone(self) -> None:
        """Ось HID в центре — покой, край и кнопка — тот же порог, что у XInput."""
        from tracker.macos_probe import _xinput_sample_from_controls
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

    def test_hid_device_value_is_not_released_by_caller(self) -> None:
        """IOHIDDeviceGetValue следует Get Rule: освобождается только CopyMatchingElements, не value_ref."""
        import ctypes

        import tracker.macos_probe as presence

        elements = 50
        element = 11
        value_ref = 77
        iokit = mock.Mock()
        cf = mock.Mock()
        cf.CFArrayGetCount.return_value = 1
        cf.CFArrayGetValueAtIndex.return_value = element
        iokit.IOHIDElementGetType.return_value = 1
        iokit.IOHIDElementGetLogicalMin.return_value = 0
        iokit.IOHIDElementGetLogicalMax.return_value = 1
        iokit.IOHIDElementGetUsagePage.return_value = 9
        iokit.IOHIDElementGetUsage.return_value = 1
        iokit.IOHIDValueGetIntegerValue.return_value = 1
        iokit.IOHIDDeviceCopyMatchingElements.return_value = elements

        def _get_value(_device, _element, out_ptr):
            out_ptr._obj.value = value_ref
            return 0

        iokit.IOHIDDeviceGetValue.side_effect = _get_value
        released: list[int] = []
        cf.CFRelease.side_effect = released.append
        api = (iokit, cf, 1, ctypes)
        controls = presence._device_controls(api, 3)
        self.assertEqual(controls, [(9, 1, 1, 0, 1)])
        self.assertEqual(released, [elements])
        iokit.IOHIDValueGetIntegerValue.assert_called_once_with(value_ref)

        released.clear()
        iokit.IOHIDValueGetIntegerValue.reset_mock()

        def _get_value_failed(_device, _element, out_ptr):
            out_ptr._obj.value = value_ref
            return -1

        iokit.IOHIDDeviceGetValue.side_effect = _get_value_failed
        self.assertEqual(presence._device_controls(api, 3), [])
        self.assertEqual(released, [elements])
        iokit.IOHIDValueGetIntegerValue.assert_not_called()

    def test_current_presence_skips_idle_and_hid_when_game_is_background(self) -> None:
        """Пока игра не на переднем плане, Quartz и IOHID не опрашиваются."""
        import tracker.macos_probe as presence

        with (
            mock.patch.object(presence, "IS_MACOS", True),
            mock.patch.object(presence, "_frontmost_application", return_value=("safari", 500)),
            mock.patch.object(presence, "_session_idle_seconds") as idle_mock,
        ):
            mark = presence.current_presence(["hollow_knight"], {"hollow_knight"}, 30.0)
        self.assertEqual(mark, "")
        idle_mock.assert_not_called()

        with (
            mock.patch.object(presence, "IS_MACOS", True),
            mock.patch.object(presence, "_frontmost_application") as front_mock,
            mock.patch.object(presence, "_session_idle_seconds", return_value=2.0) as idle_mock,
        ):
            mark_front = presence.current_presence(
                ["hollow_knight"],
                {"hollow_knight"},
                30.0,
                front=("hollow_knight", set()),
            )
        self.assertEqual(mark_front, "front")
        front_mock.assert_not_called()
        idle_mock.assert_called_once_with(7849, 30)

    def test_background_gamepad_does_not_reset_afk_when_game_returns(self) -> None:
        """Нажатие геймпада, пока игра свёрнута, не обновляет простой и не держит GAMEPLAY."""
        import tracker.macos_probe as presence

        presence._reset_gamepad_idle()
        clock = {"now": 5000.0}
        polls = {"n": 0}
        hidden_phase = {"on": True}

        def _mono() -> float:
            return clock["now"]

        def _samples() -> list:
            polls["n"] += 1
            if hidden_phase["on"]:
                return [(1, 0, 0, 0, 0, 0, 0)]
            return [(0, 0, 0, 0, 0, 0, 0)]

        try:
            with mock.patch.object(presence, "IS_MACOS", True), mock.patch(
                "tracker.macos_probe.time.monotonic", _mono
            ), mock.patch.object(presence, "idle_seconds", return_value=90.0), mock.patch.object(
                presence, "_connected_gamepad_samples", side_effect=_samples
            ):
                hidden = presence.current_presence(
                    ["hades"], {"hades"}, 30, front=("Finder", set())
                )
                self.assertEqual(hidden, "")
                self.assertEqual(polls["n"], 0)
                hidden_phase["on"] = False
                clock["now"] = 5010.0
                back = presence.current_presence(
                    ["hades"], {"hades"}, 30, front=("hades", set())
                )
            self.assertEqual(back, "idle")
            self.assertEqual(polls["n"], 1)
        finally:
            presence._reset_gamepad_idle()

    def test_front_snapshot_is_once_per_tick_and_idle_only_for_that_game(self) -> None:
        """Две запущенные игры: AppKit один раз, Quartz и HID только у той, что на переднем плане."""
        import launcher.launched_time as launched_time
        import tracker.macos_probe as presence

        host = mock.Mock()
        platform = launched_time._LaunchedTimePlatform(host)
        platform._probe = mock.Mock()
        platform._probe.get_running_process_names.return_value = {"hades", "celeste"}
        snapshots = {"n": 0}
        idle_calls: list[tuple[int, int]] = []

        def _snap() -> tuple[str, set[str]]:
            snapshots["n"] += 1
            return "hades", set()

        def _idle(stick: int, trigger: int) -> float:
            idle_calls.append((stick, trigger))
            return 1.0

        class _Tick:
            def __init__(self, name: str, stick: int) -> None:
                self.profile = GameProfile(
                    process_name=name,
                    gamepad_stick_deadzone=stick,
                    gamepad_trigger_deadzone=9,
                    idle_timeout_sec=30,
                )
                self.debug = False
                self.seen = ""

            async def step(self, **kwargs: object) -> GameState:
                self.seen = str(kwargs.get("presence") or "")
                return GameState.UNFOCUSED

        hades = _Tick("hades", 111)
        celeste = _Tick("celeste", 222)
        with mock.patch.object(presence, "IS_MACOS", True), mock.patch.object(
            launched_time, "frontmost_snapshot", _snap
        ), mock.patch.object(presence, "_session_idle_seconds", _idle), mock.patch.object(
            launched_time, "apply_tick_sample", return_value=0.0
        ):
            platform.observe(1.0)
            platform.observe(2.0)
            asyncio.run(
                platform.tick(
                    [("hades", hades), ("celeste", celeste)],
                    {},
                    {},
                    threading.Event(),
                )
            )
        self.assertEqual(snapshots["n"], 2)
        self.assertEqual(idle_calls, [(111, 9)])
        self.assertEqual(hades.seen, "front")
        self.assertEqual(celeste.seen, "")
        self.assertEqual(host._last_running_procs, {"hades", "celeste"})

    def test_macos_codesign_adhoc_raises_on_nonzero_exit(self) -> None:
        """Сбой codesign в build_macos_dmg.py не замалчивается."""
        import importlib.util
        import types

        spec = importlib.util.spec_from_file_location(
            "_test_build_macos_dmg",
            Path(__file__).resolve().parent.parent / "packaging" / "build_macos_dmg.py",
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        failed = types.SimpleNamespace(returncode=1, stdout="", stderr="code object is not signed")
        with mock.patch.object(mod.subprocess, "run", return_value=failed):
            with self.assertRaises(RuntimeError) as raised:
                mod._codesign_adhoc(Path("/tmp/GameTimeTracker.app"))
        self.assertIn("code object is not signed", str(raised.exception))

    def test_build_macos_dmg_codesigns_before_self_check_and_supports_check_version_only(self) -> None:
        """build_macos_dmg.py поддерживает --check-version-only и подписывает .app до --self-check."""
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "_test_build_macos_dmg_order",
            Path(__file__).resolve().parent.parent / "packaging" / "build_macos_dmg.py",
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        # --check-version-only работает без macOS и без запуска PyInstaller
        with mock.patch.object(mod, "_host_is_macos", return_value=False), mock.patch.object(
            mod.subprocess, "run"
        ) as run_mock:
            rc = mod.main(["--check-version-only"])
        self.assertEqual(rc, 0)
        run_mock.assert_not_called()

        # В полной сборке ad-hoc codesign вызывается раньше --self-check
        events: list[str] = []
        with tempfile.TemporaryDirectory() as td:
            root_tmp = Path(td)
            dist_dir = root_tmp / "dist"
            build_dir = root_tmp / "build"
            app_dir = dist_dir / "GameTimeTracker.app"

            def _fake_pyinstaller(cmd, **_kwargs):
                events.append("pyinstaller")
                app_dir.mkdir(parents=True, exist_ok=True)
                return mock.Mock(returncode=0)

            def _fake_create_dmg(app_p, dmg_p):
                events.append("create_dmg")
                dmg_p.parent.mkdir(parents=True, exist_ok=True)
                dmg_p.write_bytes(b"dmg-bytes")
                return dmg_p

            with mock.patch.object(mod, "_host_is_macos", return_value=True), mock.patch.object(
                mod.platform, "machine", return_value="x86_64"
            ), mock.patch.object(
                mod, "ROOT_DIR", root_tmp
            ), mock.patch.object(mod, "BUILD_DIR", build_dir), mock.patch.object(
                mod, "DIST_DIR", dist_dir
            ), mock.patch.object(
                mod.subprocess, "run", side_effect=_fake_pyinstaller
            ), mock.patch.object(
                mod, "_codesign_adhoc", side_effect=lambda _p: events.append("codesign")
            ), mock.patch.object(
                mod, "_run_self_check", side_effect=lambda _p: events.append("self_check")
            ), mock.patch.object(
                mod, "create_dmg", side_effect=_fake_create_dmg
            ):
                rc = mod.main([])
            self.assertEqual(rc, 0)
            self.assertEqual(events, ["pyinstaller", "codesign", "self_check", "create_dmg"])

    def test_hid_manager_schedules_run_loop_before_devices_are_copied(self) -> None:
        """Без ScheduleWithRunLoop и прокрутки цикла CopyDevices пуст, и геймпад не входит в простой."""
        import inspect

        import tracker.macos_probe as presence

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

    def test_hid_manager_open_failure_releases_scheduled_manager(self) -> None:
        """Ошибка IOHIDManagerOpen после Schedule снимает менеджер и не пишет глобальное состояние."""
        import inspect

        import tracker.macos_probe as presence

        self.assertIn(
            "IOHIDManagerUnscheduleFromRunLoop.restype = None",
            inspect.getsource(presence._load_hid_api),
        )
        saved = (presence._hid_owner_ident, presence._hid_run_loop)
        iokit = mock.Mock()
        cf = mock.Mock()
        cf.CFRunLoopGetCurrent.return_value = 42
        iokit.IOHIDManagerOpen.return_value = -1
        try:
            with self.assertRaises(presence._HidOpenRetry):
                presence._schedule_and_open_hid_manager(iokit, cf, 99, 7)
            iokit.IOHIDManagerUnscheduleFromRunLoop.assert_called_once_with(99, 42, 7)
            cf.CFRelease.assert_called_once_with(99)
            iokit.IOHIDManagerClose.assert_not_called()
            self.assertEqual((presence._hid_owner_ident, presence._hid_run_loop), saved)
        finally:
            presence._hid_owner_ident, presence._hid_run_loop = saved

    def test_hid_manager_missing_run_loop_releases_manager(self) -> None:
        """Нулевой CFRunLoopGetCurrent освобождает менеджер до Schedule."""
        import tracker.macos_probe as presence

        saved = (presence._hid_owner_ident, presence._hid_run_loop)
        iokit = mock.Mock()
        cf = mock.Mock()
        cf.CFRunLoopGetCurrent.return_value = 0
        try:
            with self.assertRaises(OSError) as ctx:
                presence._schedule_and_open_hid_manager(iokit, cf, 99, 7)
            self.assertNotIsInstance(ctx.exception, presence._HidOpenRetry)
            iokit.IOHIDManagerScheduleWithRunLoop.assert_not_called()
            iokit.IOHIDManagerUnscheduleFromRunLoop.assert_not_called()
            cf.CFRelease.assert_called_once_with(99)
            self.assertEqual((presence._hid_owner_ident, presence._hid_run_loop), saved)
        finally:
            presence._hid_owner_ident, presence._hid_run_loop = saved

    def test_hid_manager_missing_run_loop_mode_releases_manager(self) -> None:
        """Пустой kCFRunLoopDefaultMode освобождает менеджер до Open."""
        import tracker.macos_probe as presence

        iokit = mock.Mock()
        cf = mock.Mock()
        ctypes_mod = mock.Mock()
        mode_ref = mock.Mock()
        mode_ref.value = 0
        ctypes_mod.c_void_p.in_dll.return_value = mode_ref
        with self.assertRaises(OSError) as ctx:
            presence._configure_hid_manager(iokit, cf, ctypes_mod, mock.Mock(), mock.Mock(), mock.Mock(), 99)
        self.assertNotIsInstance(ctx.exception, presence._HidOpenRetry)
        cf.CFRelease.assert_called_once_with(99)
        iokit.IOHIDManagerUnscheduleFromRunLoop.assert_not_called()
        mode_ref.value = 7
        cf.CFRelease.reset_mock()
        self.assertEqual(
            presence._configure_hid_manager(iokit, cf, ctypes_mod, mock.Mock(), mock.Mock(), mock.Mock(), 99),
            7,
        )
        cf.CFRelease.assert_not_called()

    def test_hid_open_failure_retries_after_pause(self) -> None:
        """Сбой IOHIDManagerOpen не отключает геймпад навсегда: после паузы менеджер создаётся снова."""
        import tracker.macos_probe as presence

        saved = (
            presence._hid_api,
            presence._hid_unavailable,
            presence._hid_owner_ident,
            presence._hid_run_loop,
            presence._hid_retry_after,
            presence._gamepad_error_logged,
            presence._gamepad_open_retry_logged,
        )
        presence._hid_api = None
        presence._hid_unavailable = False
        presence._hid_owner_ident = None
        presence._hid_run_loop = None
        presence._hid_retry_after = 0.0
        presence._gamepad_error_logged = False
        presence._gamepad_open_retry_logged = False
        clock = {"t": 100.0}
        new_api = (mock.Mock(), mock.Mock(), 2, object())

        def _load() -> object:
            if clock["t"] < 100.0 + presence._HID_OPEN_RETRY_SEC:
                raise presence._HidOpenRetry("IOHIDManagerOpen")
            return new_api

        try:
            with mock.patch.object(presence, "_presence_log") as log, mock.patch.object(
                presence, "_load_hid_api", side_effect=_load
            ) as load, mock.patch.object(
                presence.time, "monotonic", side_effect=lambda: clock["t"]
            ):
                self.assertIsNone(presence._hid_api_or_none())
                self.assertFalse(presence._hid_unavailable)
                self.assertIsNone(presence._hid_api)
                self.assertIsNone(presence._hid_api_or_none())
                self.assertEqual(load.call_count, 1)
                clock["t"] = 100.0 + presence._HID_OPEN_RETRY_SEC
                self.assertIs(presence._hid_api_or_none(), new_api)
                self.assertEqual(load.call_count, 2)
                self.assertFalse(presence._hid_unavailable)
                self.assertEqual(presence._hid_retry_after, 0.0)
            self.assertEqual(log.call_count, 1)
        finally:
            (
                presence._hid_api,
                presence._hid_unavailable,
                presence._hid_owner_ident,
                presence._hid_run_loop,
                presence._hid_retry_after,
                presence._gamepad_error_logged,
                presence._gamepad_open_retry_logged,
            ) = saved

    def test_hid_framework_load_failure_disables_gamepad(self) -> None:
        """ImportError и OSError загрузки библиотеки отключают геймпад до конца процесса."""
        import tracker.macos_probe as presence

        saved = (
            presence._hid_api,
            presence._hid_unavailable,
            presence._hid_retry_after,
            presence._gamepad_error_logged,
            presence._gamepad_open_retry_logged,
            presence._gamepad_unavailable_hook,
        )
        presence.set_gamepad_unavailable_hook(None)
        try:
            for exc in (ImportError("objc"), OSError("dlopen")):
                with self.subTest(exc=type(exc).__name__):
                    presence._hid_api = None
                    presence._hid_unavailable = False
                    presence._hid_retry_after = 0.0
                    presence._gamepad_error_logged = False
                    presence._gamepad_open_retry_logged = False
                    with mock.patch.object(presence, "_presence_log"), mock.patch.object(
                        presence, "_load_hid_api", side_effect=exc
                    ) as load:
                        self.assertIsNone(presence._hid_api_or_none())
                        self.assertTrue(presence._hid_unavailable)
                        self.assertEqual(presence._hid_retry_after, 0.0)
                        self.assertIsNone(presence._hid_api_or_none())
                    self.assertEqual(load.call_count, 1)
        finally:
            (
                presence._hid_api,
                presence._hid_unavailable,
                presence._hid_retry_after,
                presence._gamepad_error_logged,
                presence._gamepad_open_retry_logged,
                presence._gamepad_unavailable_hook,
            ) = saved

    def test_hid_import_error_notifies_once_and_oserror_does_not(self) -> None:
        """ImportError objc/Foundation зовёт подписчика один раз. OSError IOKit — только лог."""
        import tracker.macos_probe as presence

        saved = (
            presence._hid_api,
            presence._hid_unavailable,
            presence._hid_retry_after,
            presence._gamepad_error_logged,
            presence._gamepad_unavailable_hook,
        )
        seen: list[BaseException] = []
        try:
            presence.set_gamepad_unavailable_hook(seen.append)
            presence._hid_api = None
            presence._hid_unavailable = False
            presence._hid_retry_after = 0.0
            presence._gamepad_error_logged = False
            with mock.patch.object(presence, "_presence_log"), mock.patch.object(
                presence, "_load_hid_api", side_effect=ImportError("objc")
            ):
                self.assertIsNone(presence._hid_api_or_none())
                self.assertIsNone(presence._hid_api_or_none())
            self.assertEqual(len(seen), 1)
            self.assertIsInstance(seen[0], ImportError)
            presence._hid_unavailable = False
            presence._gamepad_error_logged = False
            with mock.patch.object(presence, "_presence_log"), mock.patch.object(
                presence, "_load_hid_api", side_effect=OSError("dlopen")
            ):
                self.assertIsNone(presence._hid_api_or_none())
            self.assertEqual(len(seen), 1)
        finally:
            (
                presence._hid_api,
                presence._hid_unavailable,
                presence._hid_retry_after,
                presence._gamepad_error_logged,
                presence._gamepad_unavailable_hook,
            ) = saved

    def test_hid_manager_follows_the_tracking_thread(self) -> None:
        """Второй запуск трекинга — новый поток. Менеджер мёртвого run loop не опрашивается."""
        import inspect

        import tracker.macos_probe as presence
        from launcher.tracking_loop import TrackingController

        self.assertIn("release_gamepad_monitor", inspect.getsource(TrackingController._run_worker))
        saved = (
            presence._hid_api,
            presence._hid_unavailable,
            presence._hid_owner_ident,
            presence._hid_run_loop,
            presence._hid_run_loop_mode,
            presence._hid_retry_after,
            presence._gamepad_open_retry_logged,
        )
        presence._hid_unavailable = False
        presence._hid_retry_after = 0.0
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
                presence._hid_retry_after,
                presence._gamepad_open_retry_logged,
            ) = saved

    def test_java_front_uses_only_that_process_jar(self) -> None:
        """Minecraft в фокусе, если jar есть в cmdline передней java, а не любой java в системе.

        Имя java в профиле (ручной ввод, так процесс виден в Activity Monitor) само по себе
        передний план не включает: cmdline idea.jar остаётся пустой меткой.
        """
        from tracker.macos_probe import _frontmost_runtime_markers, describe_presence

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
        with mock.patch("tracker.macos_probe.psutil", fake):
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


class ProcessResolveTests(unittest.TestCase):
    """Живой статус, учёт запуска и «Закрыть игру» видят один и тот же процесс."""

    def setUp(self) -> None:
        clear_resolve_cache()

    def tearDown(self) -> None:
        clear_resolve_cache()

    def test_host_process_names_come_from_one_table(self) -> None:
        """java, javaw и dotnet — одна таблица: суффикс jar/dll и проверка хоста не расходятся."""
        import library.scanners.macos_bundle as macos_bundle
        import tracker.macos_probe as macos_probe
        import tracker.system_probe as system_probe
        from library.scanners.macos_bundle import stored_name_needs_macos_resolve

        names = system_probe.HOST_PROCESS_NAMES
        suffixes = system_probe.HOST_RUNTIME_SUFFIXES
        self.assertEqual(names, frozenset({"java", "javaw", "dotnet"}))
        self.assertEqual(suffixes, (".jar", ".dll"))
        self.assertEqual(set(suffixes), set(system_probe._HOST_RUNTIME_SUFFIX.values()))
        self.assertIs(macos_probe.HOST_PROCESS_NAMES, names)
        self.assertIs(macos_bundle.HOST_RUNTIME_SUFFIXES, suffixes)
        self.assertEqual(system_probe._runtime_suffix("java"), ".jar")
        self.assertEqual(system_probe._runtime_suffix("javaw"), ".jar")
        self.assertEqual(system_probe._runtime_suffix("dotnet"), ".dll")
        self.assertEqual(system_probe._runtime_suffix("game"), "")
        for name in names:
            self.assertTrue(stored_name_needs_macos_resolve(name))
        self.assertTrue(stored_name_needs_macos_resolve("launcher"))
        self.assertFalse(stored_name_needs_macos_resolve("Game"))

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
        from library.scanners.macos_bundle import MAC_COMM_LIMITS, macos_comm_aliases

        full = "SuperLongProcessName"
        meta = GameMeta(slug="game", title="Game", process_name=full)
        prof = GameProfile(process_name=full)
        with mock.patch("launcher.process_match.IS_MACOS", True):
            resolved = runtime_match_profile(meta, prof, fresh=True)
        self.assertEqual(resolved.process_name, full)
        self.assertFalse(getattr(resolved, "_omit_primary_from_match", False))
        self.assertEqual(prof.process_names, [])
        match_names = resolved.all_process_names()
        self.assertEqual(macos_comm_aliases(full), [full[:limit] for limit in MAC_COMM_LIMITS])
        self.assertIn(full.lower(), match_names)
        for limit in MAC_COMM_LIMITS:
            self.assertIn(full[:limit].lower(), match_names)
        self.assertNotIn("_omit_primary_from_match", resolved.to_dict())

    def test_jar_name_is_not_cut_to_comm(self) -> None:
        """Имя jar сравнивается целиком: усечённый comm от него не появляется."""
        from library.scanners.macos_bundle import macos_comm_aliases

        jar = "fabric-loader-0.16.9.jar"
        meta = GameMeta(slug="game", title="Game", process_name=jar)
        prof = GameProfile(process_name=jar)
        with mock.patch("launcher.process_match.IS_MACOS", True):
            resolved = runtime_match_profile(meta, prof, fresh=True)
        self.assertEqual(resolved.all_process_names(), [jar])
        self.assertEqual(macos_comm_aliases(jar), [])
        self.assertEqual(prof.process_names, [])

    def test_comm_alias_exclusions_are_shared(self) -> None:
        """Сканер и матчинг режут comm одним списком: jar, dll и библиотеки не усекаются."""
        from library.scanners.macos_bundle import macos_comm_aliases, macos_launch_process_names

        full = "SuperLongProcessName"
        self.assertEqual(macos_comm_aliases(full), [full[:15], full[:16]])
        for skipped in (
            "fabric-loader-0.16.9.jar",
            "StardewValley.Game.dll",
            "GamePlugin.dylib",
            "libgame.so",
            "game.exe",
            "Game.app",
            "launch-script.bat",
            "launch-script.cmd",
            "launcher",
            "java",
            "dotnet",
        ):
            self.assertEqual(macos_comm_aliases(skipped), [], skipped)

        with tempfile.TemporaryDirectory() as tmp:
            ver = Path(tmp) / "super-long-version-name"
            ver.mkdir()
            (ver / "super-long-version-name.jar").write_bytes(b"PK")
            with mock.patch("library.scanners.macos_bundle.has_symlink_in_path", return_value=False), mock.patch(
                "library.scanners.store_clients.has_symlink_in_path", return_value=False
            ):
                names = macos_launch_process_names(str(ver), "", "java")
        self.assertIn("super-long-version-name.jar", names)
        self.assertNotIn("super-long-versi", names)
        self.assertNotIn("super-long-versio", names)

    def test_uri_launch_message_does_not_name_os(self) -> None:
        """Ошибка URI на неподдерживаемой ОС не называет Windows и macOS."""
        from library.game_launch import start_game_process

        meta = GameMeta(slug="game", title="Game", process_name="game", launch_uri="steam://rungameid/1")
        with mock.patch("library.game_launch.IS_WINDOWS", False), mock.patch("library.game_launch.IS_MACOS", False):
            ok, message = start_game_process(meta)
        self.assertFalse(ok)
        self.assertIn("на этой системе недоступен", message)
        self.assertNotIn("Windows", message)
        self.assertNotIn("macOS", message)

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
        from tracker.macos_probe import describe_presence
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


if __name__ == "__main__":
    unittest.main()

"""Строка меню, автозапуск, повторный запуск и буфер обмена на macOS."""

from __future__ import annotations

import ast
import asyncio
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from unittest import mock

from launcher.launched_time import advance_auto_stop, run_launched_time_loop
from library.models import GameMeta
from tests.helpers import BASE_DIR
from tracker.models import GameProfile
from tracker.platform_gate import platform_capabilities
from tracker.state import GameState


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
                    mock.patch.object(rt, "_activate_macos_application") as activated,
                ):
                    self.assertFalse(rt.acquire_single_instance("Game Time Tracker"))
                self.assertEqual(lock.read_text(encoding="utf-8").strip(), "424242")
                if sys.platform == "darwin":
                    posted.assert_called_once()
                    activated.assert_called_once_with(424242)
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

    def test_appkit_main_thread_fallback_is_explicit(self) -> None:
        """Без Foundation подъём окна считает поток главным, снятие меню — нет."""
        import types

        from launcher.macos_window import on_appkit_main_thread

        with mock.patch.dict(sys.modules, {"Foundation": None}):
            self.assertTrue(on_appkit_main_thread(fallback=True))
            self.assertFalse(on_appkit_main_thread(fallback=False))

        class _Thread:
            @staticmethod
            def isMainThread() -> bool:
                return False

        foundation = types.ModuleType("Foundation")
        foundation.NSThread = _Thread
        with mock.patch.dict(sys.modules, {"Foundation": foundation}):
            self.assertFalse(on_appkit_main_thread(fallback=True))
            self.assertFalse(on_appkit_main_thread(fallback=False))

    def test_appkit_hop_is_one_function(self) -> None:
        """Разворот окна и снятие иконки не повторяют проверку «главный поток, иначе callAfter»."""
        import inspect

        import launcher.macos_status as status
        import launcher.macos_window as window

        hop = inspect.getsource(window.run_on_appkit_main_thread)
        self.assertIn("AppHelper.callAfter", hop)
        for fn in (window.raise_own_macos_windows, status._remove_status_item):
            source = inspect.getsource(fn)
            self.assertIn("run_on_appkit_main_thread", source)
            body = source.replace("run_on_appkit_main_thread", "")
            self.assertNotIn("AppHelper", body)
            self.assertNotIn("callAfter", body)
            self.assertNotIn("on_appkit_main_thread", body)

    def test_raise_off_main_thread_schedules_restore(self) -> None:
        """С чужого потока разворот только ставится в очередь и до callAfter окна не трогает."""
        import types

        from launcher.macos_window import raise_own_macos_windows

        calls: list[str] = []
        scheduled: list[tuple] = []

        class _Thread:
            @staticmethod
            def isMainThread() -> bool:
                return False

        class _Mini:
            def isMiniaturized(self) -> bool:
                return True

            def deminiaturize_(self, _sender) -> None:
                calls.append("demini")

        class _App:
            def windows(self):
                return [_Mini()]

        foundation = types.ModuleType("Foundation")
        foundation.NSThread = _Thread
        appkit = types.ModuleType("AppKit")
        appkit.NSApp = _App()

        def _call_after(fn, *args) -> None:
            scheduled.append((fn, args))

        tools = types.ModuleType("PyObjCTools")
        tools.AppHelper = types.SimpleNamespace(callAfter=_call_after)
        with mock.patch.dict(sys.modules, {"Foundation": foundation, "AppKit": appkit, "PyObjCTools": tools}):
            self.assertTrue(raise_own_macos_windows(lambda _msg: None))
            self.assertEqual(calls, [])
            self.assertEqual(len(scheduled), 1)
            fn, args = scheduled[0]
            self.assertEqual(fn.__name__, "_raise_own_macos_windows_now")
            self.assertTrue(fn(*args))
        self.assertEqual(calls, ["demini"])

    def test_raise_schedule_import_error_shows_dialog(self) -> None:
        """Нет AppHelper на чужом потоке — разворот не идёт сразу, диалог без имени модуля."""
        import types

        from launcher import runtime as rt
        from launcher.macos_window import raise_own_macos_windows

        class _Thread:
            @staticmethod
            def isMainThread() -> bool:
                return False

        foundation = types.ModuleType("Foundation")
        foundation.NSThread = _Thread
        detail = "Свёрнутое окно не развёрнуто: вызов с главного потока недоступен."
        rt._FATAL_DIALOG_KEYS.discard(detail)
        logged: list[str] = []
        with (
            mock.patch.dict(sys.modules, {"Foundation": foundation, "PyObjCTools": types.ModuleType("PyObjCTools")}),
            mock.patch("launcher.runtime.show_fatal_box") as fatal,
        ):
            self.assertFalse(raise_own_macos_windows(logged.append))
        self.assertTrue(any("запланировать разворот" in line for line in logged))
        fatal.assert_called_once()
        text = fatal.call_args.args[1]
        self.assertIn("главного потока", text)
        self.assertNotIn("AppHelper", text)
        self.assertNotIn("PyObjC", text)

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

    def test_macos_show_does_not_maximize_or_clear_saved_zoom(self) -> None:
        """Показ на macOS — только show(). restored от deminiaturize_ при ещё развёрнутом окне не сбрасывает maximized."""
        from launcher.main import _attach_window_events, _status_callbacks

        calls: list[str] = []

        class _Win:
            def show(self) -> None:
                calls.append("show")

            def restore(self) -> None:
                calls.append("restore")

            def maximize(self) -> None:
                calls.append("maximize")

        state = {"maximized": True, "fullscreen": False, "width": 1440, "height": 900}
        on_show, _toggle, _quit, _running = _status_callbacks(
            win_title="Game Time Tracker",
            api=mock.Mock(_tracking_running=False),
            get_window=lambda: _Win(),
            force_quit_event=threading.Event(),
            cleanup_once=lambda: None,
            win_state=state,
        )
        with (
            mock.patch("launcher.main.IS_WINDOWS", False),
            mock.patch("launcher.main.IS_MACOS", True),
            mock.patch("launcher.main.focus_existing_launcher_window", return_value=True),
        ):
            on_show()
        self.assertEqual(calls, ["show"])
        self.assertTrue(state["maximized"])

        class _Handlers:
            def __init__(self) -> None:
                self._fns: list = []

            def __iadd__(self, fn):
                self._fns.append(fn)
                return self

            def fire(self, *args) -> None:
                for fn in list(self._fns):
                    fn(*args)

        class _Events:
            def __init__(self) -> None:
                self.shown = _Handlers()
                self.resized = _Handlers()
                self.moved = _Handlers()
                self.maximized = _Handlers()
                self.restored = _Handlers()
                self.closing = _Handlers()

        class _Geometry:
            def __init__(self) -> None:
                self.events = _Events()
                self.fullscreen = False
                self.width = 1440
                self.height = 900

        geometry = _Geometry()
        saved = {"maximized": True, "fullscreen": False, "width": 1440, "height": 900, "x": 10, "y": 20}
        with (
            mock.patch("launcher.main.IS_MACOS", True),
            mock.patch("launcher.main.save_window_state") as save_state,
            mock.patch("launcher.main.load_app_settings", return_value={}),
            mock.patch("launcher.main.is_win32_window_maximized", return_value=None),
            mock.patch("launcher.main.is_macos_window_maximized", return_value=True) as zoomed,
        ):
            _attach_window_events(
                window=geometry,
                win_title="Game Time Tracker",
                win_state=saved,
                tray=None,
                force_quit_event=threading.Event(),
                cleanup_once=lambda: None,
                need_manual_hide=False,
                need_manual_maximize=False,
            )
            geometry.events.restored.fire()
            self.assertTrue(saved["maximized"])
            geometry.events.maximized.fire()
            geometry.events.restored.fire()
            self.assertTrue(saved["maximized"])
            geometry.events.closing.fire()
            self.assertTrue(saved["maximized"])
            save_state.assert_called_once()
            self.assertTrue(save_state.call_args.args[0]["maximized"])
            zoomed.return_value = None
            geometry.events.maximized.fire()
            geometry.events.restored.fire()
            self.assertTrue(saved["maximized"])
            zoomed.return_value = False
            geometry.events.restored.fire()
            self.assertFalse(saved["maximized"])

    def test_macos_window_maximized_probe_uses_zoom_or_fullscreen_mask(self) -> None:
        """Полноэкранный режим и zoom читаются из Cocoa; пустой ответ и сбой AppKit не становятся False."""
        import types

        from launcher import runtime as rt

        class _Win:
            def __init__(self, zoomed: bool, mask: int, *, zoom_error: bool = False) -> None:
                self._zoomed = zoomed
                self._mask = mask
                self._zoom_error = zoom_error

            def isZoomed(self) -> bool:
                if self._zoom_error:
                    raise AttributeError("isZoomed")
                return self._zoomed

            def styleMask(self) -> int:
                return self._mask

        class _App:
            def __init__(self, windows: list) -> None:
                self._windows = windows

            def windows(self) -> list:
                return self._windows

        def _appkit(windows: list) -> types.ModuleType:
            appkit = types.ModuleType("AppKit")
            appkit.NSWindowStyleMaskFullScreen = 1 << 14
            appkit.NSApp = lambda: _App(windows)
            return appkit

        with mock.patch.object(rt, "IS_MACOS", False):
            self.assertIsNone(rt.is_macos_window_maximized())
        mask = 1 << 14
        cases = (
            (_appkit([_Win(True, 0)]), True),
            (_appkit([_Win(False, mask)]), True),
            (_appkit([_Win(False, 0, zoom_error=True), _Win(False, mask, zoom_error=True)]), True),
            (_appkit([_Win(False, 0)]), False),
            (_appkit([]), None),
        )
        for appkit, expected in cases:
            with (
                mock.patch.object(rt, "IS_MACOS", True),
                mock.patch.dict(sys.modules, {"AppKit": appkit}),
            ):
                self.assertIs(rt.is_macos_window_maximized(), expected)
        broken = types.ModuleType("AppKit")
        broken.NSApp = None
        with mock.patch.object(rt, "IS_MACOS", True), mock.patch.dict(sys.modules, {"AppKit": broken}):
            self.assertIsNone(rt.is_macos_window_maximized())
        with (
            mock.patch.object(rt, "IS_MACOS", True),
            mock.patch.dict(sys.modules, {"AppKit": None}),
            mock.patch("launcher.runtime.show_fatal_box") as fatal,
        ):
            self.assertIsNone(rt.is_macos_window_maximized())
        fatal.assert_not_called()

    def test_macos_window_maximized_probe_sees_pywebview_set_frame(self) -> None:
        """maximize() pywebview — кадр на весь экран с (0, 0), не isZoomed. Ужатый visibleFrame тоже развёрнут."""
        import types

        from launcher import runtime as rt

        class _Point:
            def __init__(self, x: float, y: float) -> None:
                self.x = x
                self.y = y

        class _Size:
            def __init__(self, width: float, height: float) -> None:
                self.width = width
                self.height = height

        class _Rect:
            def __init__(self, x: float, y: float, width: float, height: float) -> None:
                self.origin = _Point(x, y)
                self.size = _Size(width, height)

        class _Screen:
            def __init__(self, frame: _Rect, visible: _Rect | None, *, visible_error: bool = False) -> None:
                self._frame = frame
                self._visible = visible
                self._visible_error = visible_error

            def frame(self) -> _Rect:
                return self._frame

            def visibleFrame(self) -> _Rect:
                if self._visible_error:
                    raise AttributeError("visibleFrame")
                assert self._visible is not None
                return self._visible

        class _Win:
            def __init__(self, frame: _Rect, screen: _Screen | None) -> None:
                self._frame = frame
                self._screen = screen

            def isZoomed(self) -> bool:
                return False

            def styleMask(self) -> int:
                return 0

            def frame(self) -> _Rect:
                return self._frame

            def screen(self) -> _Screen | None:
                return self._screen

        screen_frame = _Rect(0, 0, 1728, 1117)
        visible = _Rect(0, 80, 1728, 1000)
        screen = _Screen(screen_frame, visible)
        secondary = _Screen(_Rect(1920, 0, 1440, 900), _Rect(1920, 70, 1440, 800))

        def _appkit(windows: list) -> types.ModuleType:
            appkit = types.ModuleType("AppKit")
            appkit.NSWindowStyleMaskFullScreen = 1 << 14
            appkit.NSApp = lambda: types.SimpleNamespace(windows=lambda: windows)
            return appkit

        cases = (
            (_appkit([_Win(_Rect(0, 0, 1728, 1117), screen)]), True),
            (_appkit([_Win(_Rect(0, 80, 1728, 1000), screen)]), True),
            (_appkit([_Win(_Rect(0, 81, 1728, 998), screen)]), True),
            (_appkit([_Win(_Rect(0, 0, 1440, 900), secondary)]), True),
            (_appkit([_Win(screen_frame, _Screen(screen_frame, None, visible_error=True))]), True),
            (_appkit([_Win(_Rect(40, 80, 1280, 800), screen)]), False),
            (_appkit([_Win(_Rect(0, 80, 1728, 700), screen)]), False),
            (_appkit([_Win(_Rect(0, 0, 1728, 1117), None)]), False),
        )
        for appkit, expected in cases:
            with (
                mock.patch.object(rt, "IS_MACOS", True),
                mock.patch.dict(sys.modules, {"AppKit": appkit}),
            ):
                self.assertIs(rt.is_macos_window_maximized(), expected)

    def test_macos_resize_move_and_close_follow_set_frame(self) -> None:
        """Пока кадр на весь экран, размер не затирается. Уменьшение мышью снимает флаг и пишет новый размер."""
        from launcher.main import _attach_window_events

        class _Handlers:
            def __init__(self) -> None:
                self._fns: list = []

            def __iadd__(self, fn):
                self._fns.append(fn)
                return self

            def fire(self, *args) -> None:
                for fn in list(self._fns):
                    fn(*args)

        class _Events:
            def __init__(self) -> None:
                self.shown = _Handlers()
                self.resized = _Handlers()
                self.moved = _Handlers()
                self.maximized = _Handlers()
                self.restored = _Handlers()
                self.closing = _Handlers()

        class _Geometry:
            def __init__(self) -> None:
                self.events = _Events()
                self.fullscreen = False
                self.width = 1728
                self.height = 1117

        geometry = _Geometry()
        saved = {"maximized": True, "fullscreen": False, "width": 1440, "height": 900, "x": 10, "y": 20}
        probe = mock.Mock(return_value=True)
        with (
            mock.patch("launcher.main.IS_MACOS", True),
            mock.patch("launcher.main.IS_WINDOWS", False),
            mock.patch("launcher.main.save_window_state") as save_state,
            mock.patch("launcher.main.load_app_settings", return_value={}),
            mock.patch("launcher.main.is_win32_window_maximized", return_value=None),
            mock.patch("launcher.main.is_macos_window_maximized", probe),
            mock.patch("launcher.main.refit_macos_content_window", return_value=False),
        ):
            _attach_window_events(
                window=geometry,
                win_title="Game Time Tracker",
                win_state=saved,
                tray=None,
                force_quit_event=threading.Event(),
                cleanup_once=lambda: None,
                need_manual_hide=False,
                need_manual_maximize=False,
            )
            geometry.events.resized.fire(1728, 1117)
            geometry.events.moved.fire(0, 0)
            self.assertTrue(saved["maximized"])
            self.assertEqual(saved["width"], 1440)
            self.assertEqual(saved["height"], 900)
            self.assertEqual((saved["x"], saved["y"]), (10, 20))

            probe.return_value = False
            geometry.events.resized.fire(1280, 800)
            geometry.events.moved.fire(40, 60)
            self.assertFalse(saved["maximized"])
            self.assertEqual(saved["width"], 1280)
            self.assertEqual(saved["height"], 800)
            self.assertEqual((saved["x"], saved["y"]), (40, 60))
            geometry.events.moved.fire(41.4, 62.6)
            self.assertEqual((saved["x"], saved["y"]), (41, 63))

            probe.return_value = None
            saved["maximized"] = True
            geometry.events.resized.fire(1100, 720)
            geometry.events.moved.fire(1, 2)
            self.assertTrue(saved["maximized"])
            self.assertEqual(saved["width"], 1280)
            self.assertEqual((saved["x"], saved["y"]), (41, 63))

            probe.return_value = False
            saved["maximized"] = True
            saved["width"] = 1440
            saved["height"] = 900
            geometry.width = 1280
            geometry.height = 800
            geometry.events.closing.fire()
            written = save_state.call_args.args[0]
            self.assertFalse(written["maximized"])
            self.assertEqual(written["width"], 1280)
            self.assertEqual(written["height"], 800)

            save_state.reset_mock()
            probe.return_value = True
            saved["maximized"] = False
            saved["width"] = 1440
            saved["height"] = 900
            geometry.width = 1728
            geometry.height = 1117
            geometry.events.closing.fire()
            written = save_state.call_args.args[0]
            self.assertTrue(written["maximized"])
            self.assertEqual(written["width"], 1440)
            self.assertEqual(written["height"], 900)

    def test_macos_move_off_main_thread_defers_appkit_and_refit_drops_stale_origin(self) -> None:
        """Смена режима экрана шлёт moved с фонового потока: AppKit только через callAfter.

        Пока окно возвращают в экран, промежуточные координаты в конфиг не пишутся.
        """
        import types

        from launcher.main import _attach_window_events

        class _Handlers:
            def __init__(self) -> None:
                self._fns: list = []

            def __iadd__(self, fn):
                self._fns.append(fn)
                return self

            def fire(self, *args) -> None:
                for fn in list(self._fns):
                    fn(*args)

        class _Events:
            def __init__(self) -> None:
                self.shown = _Handlers()
                self.resized = _Handlers()
                self.moved = _Handlers()
                self.maximized = _Handlers()
                self.restored = _Handlers()
                self.closing = _Handlers()

        def _geometry():
            return types.SimpleNamespace(events=_Events(), fullscreen=False, width=1800, height=1125)

        saved = {"maximized": False, "fullscreen": False, "width": 1800, "height": 1125, "x": 10, "y": 20}
        deferred: list = []
        helper = types.ModuleType("PyObjCTools")
        helper.AppHelper = types.SimpleNamespace(callAfter=deferred.append)
        probe = mock.Mock(return_value=False)

        def _listen(window, state):
            _attach_window_events(
                window=window,
                win_title="Game Time Tracker",
                win_state=state,
                tray=None,
                force_quit_event=threading.Event(),
                cleanup_once=lambda: None,
                need_manual_hide=False,
                need_manual_maximize=False,
            )

        geometry = _geometry()
        with (
            mock.patch("launcher.main.IS_MACOS", True),
            mock.patch("launcher.main.IS_WINDOWS", False),
            mock.patch("launcher.main.is_win32_window_maximized", return_value=None),
            mock.patch("launcher.main.is_macos_window_maximized", probe),
            mock.patch("launcher.main.refit_macos_content_window", return_value=False),
            mock.patch("launcher.macos_window.on_appkit_main_thread", return_value=False),
            mock.patch.dict(sys.modules, {"PyObjCTools": helper}),
        ):
            _listen(geometry, saved)
            geometry.events.moved.fire(49, 77)
            self.assertEqual(len(deferred), 1)
            self.assertFalse(probe.called)
            self.assertEqual((saved["x"], saved["y"]), (10, 20))
            deferred.pop()()
            probe.assert_called_once()
            self.assertEqual((saved["x"], saved["y"]), (49, 77))

        saved = {"maximized": False, "fullscreen": False, "width": 1800, "height": 1125, "x": 10, "y": 20}
        geometry = _geometry()
        with (
            mock.patch("launcher.main.IS_MACOS", True),
            mock.patch("launcher.main.IS_WINDOWS", False),
            mock.patch("launcher.main.is_win32_window_maximized", return_value=None),
            mock.patch("launcher.main.is_macos_window_maximized", probe),
            mock.patch("launcher.main.refit_macos_content_window", return_value=True) as refit,
            mock.patch("launcher.macos_window.on_appkit_main_thread", return_value=False),
            mock.patch.dict(sys.modules, {"PyObjCTools": helper}),
        ):
            _listen(geometry, saved)
            geometry.events.moved.fire(49.2, 77.4)
            self.assertEqual(len(deferred), 1)
            probe.reset_mock()
            deferred.pop()()
            refit.assert_called_once()
            self.assertEqual((saved["x"], saved["y"]), (10, 20))

    def test_macos_probe_ignores_menu_bar_and_skips_appkit_off_main_thread(self) -> None:
        """Полоса меню и кадр 500×500 не читаются. Чужой поток до AppKit не доходит."""
        import types

        from launcher.macos_window import probe_macos_window_maximized

        class _Point:
            def __init__(self, x: float, y: float) -> None:
                self.x = x
                self.y = y

        class _Size:
            def __init__(self, width: float, height: float) -> None:
                self.width = width
                self.height = height

        class _Rect:
            def __init__(self, x: float, y: float, width: float, height: float) -> None:
                self.origin = _Point(x, y)
                self.size = _Size(width, height)

        class _Screen:
            def frame(self) -> _Rect:
                return _Rect(0, 0, 1800, 1169)

            def visibleFrame(self) -> _Rect:
                return _Rect(0, 70, 1800, 1060)

        class _Aux:
            def __init__(self, width: float, height: float) -> None:
                self._frame = _Rect(0, 0, width, height)

            def title(self) -> str:
                return ""

            def frame(self) -> _Rect:
                return self._frame

            def isZoomed(self) -> bool:
                raise AssertionError("вспомогательное окно")

            def styleMask(self) -> int:
                raise AssertionError("вспомогательное окно")

            def screen(self) -> _Screen:
                raise AssertionError("вспомогательное окно")

        class _Content:
            def title(self) -> str:
                return "Game Time Tracker"

            def isZoomed(self) -> bool:
                return False

            def styleMask(self) -> int:
                return 0

            def frame(self) -> _Rect:
                return _Rect(40, 80, 1280, 800)

            def screen(self) -> _Screen:
                return _Screen()

        def _appkit(windows: list) -> types.ModuleType:
            appkit = types.ModuleType("AppKit")
            appkit.NSWindowStyleMaskFullScreen = 1 << 14
            appkit.NSApp = lambda: types.SimpleNamespace(windows=lambda: windows)
            return appkit

        content = _Content()
        menu = _Aux(1920, 24)
        ghost = _Aux(500, 500)
        logs: list[str] = []
        with mock.patch.dict(sys.modules, {"AppKit": _appkit([menu, ghost, content])}):
            self.assertIs(probe_macos_window_maximized(logs.append), False)
        with mock.patch.dict(sys.modules, {"AppKit": _appkit([menu, ghost])}):
            self.assertIsNone(probe_macos_window_maximized(logs.append))
        self.assertEqual(logs, [])

        import launcher.macos_window as window_mod

        window_mod._probe_off_main_logged = False
        with mock.patch("launcher.macos_window.on_appkit_main_thread", return_value=False):
            self.assertIsNone(probe_macos_window_maximized(logs.append))
            self.assertIsNone(probe_macos_window_maximized(logs.append))
        self.assertEqual(logs, ["Кадр окна не читается вне главного потока AppKit"])

    def test_macos_refit_pulls_content_window_back_and_leaves_menu_bar(self) -> None:
        """Окно, вынесенное чужим fullscreen за край экрана, возвращается. Полоса меню остаётся."""
        import types

        from launcher.macos_window import refit_macos_content_window

        class _Point:
            def __init__(self, x: float, y: float) -> None:
                self.x = x
                self.y = y

        class _Size:
            def __init__(self, width: float, height: float) -> None:
                self.width = width
                self.height = height

        class _Rect:
            def __init__(self, x: float, y: float, width: float, height: float) -> None:
                self.origin = _Point(x, y)
                self.size = _Size(width, height)

        class _Screen:
            def frame(self) -> _Rect:
                return _Rect(0, 0, 1800, 1169)

            def visibleFrame(self) -> _Rect:
                return _Rect(0, 70, 1800, 1060)

        class _Content:
            def __init__(self, frame: _Rect, *, zoomed: bool = False) -> None:
                self._frame = frame
                self._zoomed = zoomed
                self.moved: list = []

            def title(self) -> str:
                return "Game Time Tracker"

            def isZoomed(self) -> bool:
                return self._zoomed

            def styleMask(self) -> int:
                return 0

            def frame(self) -> _Rect:
                return self._frame

            def screen(self) -> _Screen:
                return _Screen()

            def setFrame_display_(self, rect: tuple, display: bool) -> None:
                self.moved.append((rect, display))

        class _Menu:
            def title(self) -> str:
                return ""

            def frame(self) -> _Rect:
                return _Rect(0, 1145, 1920, 24)

            def isZoomed(self) -> bool:
                raise AssertionError("полоса меню")

            def setFrame_display_(self, rect: tuple, display: bool) -> None:
                raise AssertionError("полоса меню")

        buttons = {"down": 0}
        content = _Content(_Rect(49, -33, 1800, 1125))
        menu = _Menu()

        def _appkit() -> types.ModuleType:
            appkit = types.ModuleType("AppKit")
            appkit.NSWindowStyleMaskFullScreen = 1 << 14
            appkit.NSMakeRect = lambda x, y, w, h: (x, y, w, h)
            appkit.NSEvent = types.SimpleNamespace(pressedMouseButtons=lambda: buttons["down"])
            appkit.NSApp = lambda: types.SimpleNamespace(windows=lambda: [menu, content])
            return appkit

        logs: list[str] = []
        with (
            mock.patch("launcher.macos_window.on_appkit_main_thread", return_value=True),
            mock.patch.dict(sys.modules, {"AppKit": _appkit()}),
        ):
            self.assertTrue(refit_macos_content_window(logs.append))
            self.assertEqual(content.moved, [((0.0, 0.0, 1800, 1125), True)])
            self.assertEqual(logs, ["Окно возвращено в экран после смены режима"])
            content.moved.clear()
            logs.clear()
            buttons["down"] = 1
            self.assertFalse(refit_macos_content_window(logs.append))
            self.assertEqual(content.moved, [])
            buttons["down"] = 0
            content._frame = _Rect(40, 80, 1280, 800)
            self.assertFalse(refit_macos_content_window(logs.append))
            content._zoomed = True
            content._frame = _Rect(49, -33, 1800, 1125)
            self.assertFalse(refit_macos_content_window(logs.append))
        with mock.patch("launcher.macos_window.on_appkit_main_thread", return_value=False):
            self.assertFalse(refit_macos_content_window(logs.append))


class MacosLoginAndMenuTests(unittest.TestCase):
    def test_capabilities_keep_windows_flags(self) -> None:
        caps = platform_capabilities()
        if sys.platform == "win32":
            self.assertTrue(caps["system_tray"])
            self.assertTrue(caps["autostart"])
            self.assertTrue(caps["dpapi"])
            self.assertTrue(caps["focus_polling"])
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
            self.assertTrue(caps["focus_polling"])
            self.assertFalse(caps["live_tracking"])
            self.assertEqual(caps["os"], "macos")
        else:
            self.assertFalse(caps["menu_bar"])
            self.assertFalse(caps["login_item"])
            self.assertFalse(caps["keychain"])
            self.assertFalse(caps["focus_polling"])

    def test_pick_exe_dialog_filter_follows_platform(self) -> None:
        """Подпись диалога одна — «Исполняемый файл»; маска *.app или *.exe зависит от ОС."""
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
                self.assertEqual(captured["file_types"], ("Исполняемый файл (*.app)", "Все файлы (*.*)"))
                with mock.patch("launcher.api_library.IS_MACOS", False):
                    api.pick_exe_file()
                self.assertEqual(captured["file_types"], ("Исполняемый файл (*.exe)", "Все файлы (*.*)"))
            finally:
                api._shutdown()

    def test_tracking_start_message_matches_windows_copy(self) -> None:
        """Без захвата экрана старт трекинга сообщает ту же фразу, что и на Windows."""
        from launcher.tracking_loop import TrackingController

        lib = mock.Mock()
        prof = mock.Mock(enabled=True)
        lib.list_games.return_value = [(mock.Mock(), prof)]
        ctrl = TrackingController(lib, threading.Lock(), lambda _msg: None, lambda: None)
        with (
            mock.patch("launcher.tracking_loop.threading.Thread") as thread_cls,
            mock.patch("launcher.tracking_loop.SUPPORTS_LIVE_TRACKING", False),
        ):
            thread_cls.return_value = mock.Mock()
            ok, msg = ctrl.start()
        self.assertTrue(ok)
        self.assertEqual(msg, "Трекинг запущен.")
        ctrl.running = False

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
        self.assertEqual(denied["error"], "Автозапуск при входе в систему недоступен.")
        self.assertNotIn("Windows", denied["error"])
        self.assertNotIn("macOS", denied["error"])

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

    def test_windows_autostart_errors_do_not_name_the_registry(self) -> None:
        """Сбой записи и удаления в реестре говорит «автозапуск системы», как LaunchAgent."""
        from launcher.autostart import set_autostart_enabled

        class _Reg:
            HKEY_CURRENT_USER = 1
            KEY_SET_VALUE = 2
            REG_SZ = 1

            def CreateKeyEx(self, *_args):
                raise OSError("denied")

            def OpenKey(self, *_args):
                raise OSError("denied")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            exe = root / "GameTimeTracker.exe"
            exe.write_bytes(b"")
            written = set_autostart_enabled(True, winreg_mod=_Reg(), frozen=True, executable=exe, app_dir=root)
            removed = set_autostart_enabled(False, winreg_mod=_Reg(), frozen=True, executable=exe, app_dir=root)
        for result in (written, removed):
            self.assertFalse(result["ok"])
            self.assertNotIn("реестр", result["error"])
            self.assertNotIn("Windows", result["error"])
            self.assertIn("автозапуск системы", result["error"])

    def test_status_menu_labels_and_dispatch(self) -> None:
        from launcher.macos_status import MacStatusController
        from launcher.status_controller import status_menu_labels, tracking_action_label

        self.assertEqual(tracking_action_label(False), "Запустить трекинг")
        self.assertEqual(tracking_action_label(True), "Остановить трекинг")
        self.assertEqual(tracking_action_label(True, auto_started=True), "Остановить трекинг (авто)")
        self.assertEqual(dict(status_menu_labels(False))["toggle"], tracking_action_label(False))
        self.assertEqual(dict(status_menu_labels(True))["toggle"], tracking_action_label(True))
        seen: list[str] = []
        menu = MacStatusController(on_show=lambda: seen.append("open"), on_quit=lambda: seen.append("quit"))
        self.assertTrue(menu.dispatch("open"))
        self.assertTrue(menu.dispatch("quit"))
        self.assertFalse(menu.dispatch("missing"))
        self.assertEqual(seen, ["open", "quit"])
        self.assertFalse(menu.is_active)
        if sys.platform != "darwin":
            self.assertFalse(menu.start())

    def test_status_and_tray_share_menu_labels(self) -> None:
        """Трей Windows и строка меню macOS берут подписи из status_menu_labels."""
        import inspect

        import launcher.macos_status as menu
        from launcher.status_controller import status_menu_labels
        from launcher.tray import CMD_OPEN, CMD_QUIT, CMD_TOGGLE_TRACKING, build_tray_menu_items

        self.assertFalse(hasattr(menu, "build_status_menu_labels"))
        self.assertIn("status_menu_labels", inspect.getsource(menu.MacStatusController.fill_menu))
        commands = {"open": CMD_OPEN, "toggle": CMD_TOGGLE_TRACKING, "quit": CMD_QUIT}
        for running in (False, True):
            labels = status_menu_labels(running)
            self.assertEqual(
                build_tray_menu_items(running),
                [(commands[kind], text) for kind, text in labels],
            )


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
            mock.patch("launcher.macos_status.show_fatal_box") as fatal,
        ):
            ctrl.stop()
        self.assertEqual(removed, [])
        self.assertTrue(boot.called)
        self.assertIn("иконку строки меню", boot.call_args.args[0])
        fatal.assert_called_once()
        text = fatal.call_args.args[1]
        self.assertIn("не снята", text)
        self.assertNotIn("PyObjCTools", text)
        self.assertNotIn("AppHelper", text)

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

    def test_start_without_show_observer_keeps_icon_and_returns_false(self) -> None:
        """Иконка без подписки на повторный запуск — не успех: диалог есть, второй start пробует снова."""
        import launcher.macos_status as status

        calls = {"add": 0, "removed": 0, "items": 0}
        fail_add = {"value": True}

        class _Center:
            @staticmethod
            def defaultCenter():
                return _Center

            @staticmethod
            def addObserver_selector_name_object_(*_args) -> None:
                calls["add"] += 1
                if fail_add["value"]:
                    raise OSError("center")

            @staticmethod
            def removeObserver_(_observer) -> None:
                calls["removed"] += 1

        class _NSObject:
            @classmethod
            def alloc(cls):
                return cls.__new__(cls)

        def _objc_super(_cls, obj):
            proxy = mock.Mock()
            proxy.init.return_value = obj
            return proxy

        class _CountingBar:
            @staticmethod
            def systemStatusBar():
                return _CountingBar

            @staticmethod
            def statusItemWithLength_(_length: object):
                calls["items"] += 1
                item = mock.Mock()
                item.button.return_value = None
                return item

            @staticmethod
            def removeStatusItem_(_item: object) -> None:
                return None

        objc_mod = mock.Mock()
        objc_mod.super = _objc_super
        modules, _removed, _scheduled = self._patched_status_runtime(main_thread=True)
        modules["objc"] = objc_mod
        modules["Foundation"].NSObject = _NSObject
        modules["Foundation"].NSDistributedNotificationCenter = _Center
        modules["AppKit"].NSStatusBar = _CountingBar
        saved = status._DELEGATE_CLS
        status._DELEGATE_CLS = None
        try:
            with (
                mock.patch.dict(sys.modules, modules),
                mock.patch.object(status, "IS_MACOS", True),
                mock.patch.object(status, "show_fatal_box") as fatal,
                mock.patch.object(status, "boot_log"),
            ):
                menu = status.MacStatusController()
                self.assertFalse(menu.start())
                self.assertTrue(menu.is_active)
                self.assertIsNotNone(menu._item)
                self.assertFalse(menu._watching_show)
                fatal.assert_called_once()
                self.assertEqual(fatal.call_args.kwargs["once_key"], "menu-show-observer")
                self.assertIn("повторный запуск", fatal.call_args.args[1])
                self.assertFalse(menu.start())
                self.assertEqual(calls["items"], 1)
                self.assertEqual(calls["add"], 2)
                fail_add["value"] = False
                self.assertTrue(menu.start())
                self.assertTrue(menu._watching_show)
                self.assertEqual(calls["add"], 3)
                menu.stop()
                self.assertEqual(calls["removed"], 1)
                self.assertEqual(fatal.call_count, 2)
        finally:
            status._DELEGATE_CLS = saved

    def test_start_without_appkit_shows_dialog(self) -> None:
        """Без AppKit строка меню не создаётся, и пользователь видит диалог."""
        import launcher.macos_status as status

        ctrl = status.MacStatusController()
        with (
            mock.patch.object(status, "IS_MACOS", True),
            mock.patch.dict(sys.modules, {"AppKit": None}),
            mock.patch.object(status, "show_fatal_box") as fatal,
            mock.patch.object(status, "boot_log"),
        ):
            self.assertFalse(ctrl.start())
        fatal.assert_called_once()
        text = fatal.call_args.args[1]
        self.assertIn("Строка меню не создана", text)
        self.assertNotIn("AppKit", text)
        self.assertNotIn("не импортирован", text)
        self.assertFalse(ctrl.is_active)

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


class BundleOpenTests(unittest.TestCase):
    def test_app_bundle_is_revealed_in_finder_not_launched(self) -> None:
        """«Открыть папку» для .app показывает бандл в Finder и не собирает `open <bundle>`."""
        import os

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
            dashed = root / "-Game.app"
            (dashed / "Contents").mkdir(parents=True)
            (dashed / "Contents" / "Info.plist").write_text("{}", encoding="utf-8")
            dashed_dir = root / "-Notes"
            dashed_dir.mkdir()

            def argv(target: Path, *, macos: bool = False, windows: bool = False) -> list[str]:
                with mock.patch("launcher.runtime.IS_MACOS", macos), mock.patch(
                    "launcher.runtime.IS_WINDOWS", windows
                ):
                    return open_argv_for_path(target)

            self.assertEqual(argv(bundle, macos=True), ["open", "-R", str(bundle)])
            self.assertEqual(argv(bare, macos=True), ["open", "-R", str(bare)])
            self.assertEqual(argv(dashed, macos=True), ["open", "-R", str(dashed)])
            # На Windows временный каталог — `D:\...`, на POSIX — `/...`.
            # В обоих случаях путь абсолютный и не выглядит флагом `open`.
            self.assertTrue(dashed.is_absolute())
            self.assertFalse(str(dashed).startswith("-"))
            self.assertEqual(argv(plain, macos=True), ["open", str(plain)])
            self.assertEqual(argv(log_file, macos=True), ["open", str(log_file)])
            self.assertEqual(argv(plain), ["xdg-open", str(plain)])
            self.assertEqual(argv(plain, windows=True), [])

            previous = os.getcwd()
            try:
                os.chdir(root)
                revealed = argv(Path("-Game.app"), macos=True)
                opened = argv(Path("-Notes"), macos=True)
            finally:
                os.chdir(previous)
            self.assertEqual(revealed[:2], ["open", "-R"])
            self.assertTrue(Path(revealed[2]).is_absolute())
            self.assertFalse(revealed[2].startswith("-"))
            self.assertEqual(Path(revealed[2]).name, "-Game.app")
            self.assertEqual(Path(revealed[2]).resolve(), dashed.resolve())
            self.assertEqual(opened, ["open", opened[1]])
            self.assertTrue(Path(opened[1]).is_absolute())
            self.assertFalse(opened[1].startswith("-"))
            self.assertEqual(Path(opened[1]).name, "-Notes")
            self.assertEqual(Path(opened[1]).resolve(), dashed_dir.resolve())

            with mock.patch("launcher.runtime.IS_WINDOWS", False), mock.patch(
                "launcher.runtime.IS_MACOS", True
            ), mock.patch("launcher.runtime.subprocess.Popen") as popen:
                open_path_in_os(bundle)
            popen.assert_called_once_with(["open", "-R", str(bundle)])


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
            "launcher.launched_time.frontmost_snapshot", return_value=("", set())
        ), mock.patch(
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
            "launcher.launched_time.frontmost_snapshot", return_value=("", set())
        ), mock.patch(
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
            "launcher.launched_time.frontmost_snapshot", return_value=("", set())
        ), mock.patch(
            "launcher.launched_time.time.monotonic", return_value=500.0
        ), mock.patch("launcher.launched_time.asyncio.sleep", _sleep):
            asyncio.run(run_launched_time_loop(host, stop_evt))

        self.assertEqual(sleeps["n"], 1)
        self.assertEqual(host.logs, [])
        self.assertFalse(host.auto_seen_any_game)

    def test_main_does_not_start_tracking_on_boot(self) -> None:
        """При manual_tracking_enabled=False трекинг на старте не запускается, а при True — восстанавливается в ручном режиме."""
        import importlib
        import types
        main_mod = importlib.import_module("launcher.main")

        tree = ast.parse(Path("src/launcher/main.py").read_text(encoding="utf-8"))
        main_fn = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main")
        calls = [
            node.func.attr
            for node in ast.walk(main_fn)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "start_tracking"
        ]
        self.assertEqual(calls, [])

        def _run_main_with_app_settings(app_cfg: dict) -> int:
            restored = {"count": 0}

            class _FakeEvent:
                def __iadd__(self, _cb):
                    return self

            class _FakeWindow:
                fullscreen = False
                events = types.SimpleNamespace(
                    shown=_FakeEvent(),
                    resized=_FakeEvent(),
                    moved=_FakeEvent(),
                    maximized=_FakeEvent(),
                    restored=_FakeEvent(),
                    closing=_FakeEvent(),
                    loaded=_FakeEvent(),
                )

            class _FakeApi:
                def __init__(self, *_a, **_kw):
                    self._window = None

                def _restore_manual_tracking(self):
                    restored["count"] += 1
                    return {"ok": True, "message": "Трекинг запущен."}

                def _shutdown(self):
                    pass

            fake_wv = types.SimpleNamespace(
                create_window=lambda *_a, **_kw: _FakeWindow(),
                start=lambda **_kw: None,
            )
            fake_server = types.SimpleNamespace(shutdown=lambda: None, server_close=lambda: None)

            with mock.patch.object(sys, "argv", ["launcher.pyw"]), mock.patch.dict(
                sys.modules, {"webview": fake_wv}
            ), mock.patch.object(main_mod, "IS_MACOS", False), mock.patch.object(
                main_mod, "SUPPORTS_SYSTEM_TRAY", False
            ), mock.patch.object(main_mod, "init_boot_logging"), mock.patch.object(
                main_mod, "set_win32_app_id"
            ), mock.patch.object(main_mod, "acquire_single_instance", return_value=True), mock.patch.object(
                main_mod, "start_local_asset_server", return_value=(fake_server, 12345)
            ), mock.patch.object(main_mod, "LauncherApi", _FakeApi), mock.patch.object(
                main_mod, "load_window_state", return_value={"width": 1340, "height": 840, "x": None, "y": None, "maximized": False, "fullscreen": False}
            ), mock.patch.object(main_mod, "load_app_settings", return_value=app_cfg), mock.patch.object(
                main_mod, "_create_status_controller", return_value=None
            ), mock.patch.object(main_mod, "get_webview_storage_dir", return_value=None):
                main_mod.main()
            return restored["count"]

        self.assertEqual(_run_main_with_app_settings({"manual_tracking_enabled": False}), 0)
        self.assertEqual(_run_main_with_app_settings({"manual_tracking_enabled": True}), 1)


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


class MacosFrozenRuntimeTests(unittest.TestCase):
    def _load_dmg_script(self):
        import importlib.util

        path = BASE_DIR / "packaging" / "build_macos_dmg.py"
        spec = importlib.util.spec_from_file_location("gtt_build_macos_dmg", path)
        self.assertIsNotNone(spec)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_dmg_script_uses_platform_gate_and_stops_off_macos(self) -> None:
        """Сборка DMG читает IS_MACOS и не стартует PyInstaller на другой ОС."""
        import contextlib
        import io

        from tracker.platform_gate import IS_MACOS

        module = self._load_dmg_script()
        self.assertEqual(module._host_is_macos(), IS_MACOS)
        with mock.patch.object(module, "_host_is_macos", return_value=False), contextlib.redirect_stderr(
            io.StringIO()
        ):
            self.assertEqual(module.main([]), 2)

    def test_codesign_adhoc_prints_stderr_and_stops_the_build(self) -> None:
        """Сбой codesign не должен молча оставить неподписанный .app в DMG."""
        import contextlib
        import io
        import subprocess

        module = self._load_dmg_script()
        app = Path("/tmp/GameTimeTracker.app")
        stderr = io.StringIO()

        def _fail(cmd, **_kwargs):
            self.assertEqual(cmd[:5], ["codesign", "--force", "--deep", "--sign", "-"])
            self.assertEqual(cmd[-1], str(app))
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="codesign: bundle format unrecognized\n"
            )

        with mock.patch.object(module.subprocess, "run", side_effect=_fail), contextlib.redirect_stderr(stderr):
            with self.assertRaises(RuntimeError) as ctx:
                module._codesign_adhoc(app)
        self.assertIn("codesign: bundle format unrecognized", stderr.getvalue())
        self.assertIn("код 1", str(ctx.exception))
        self.assertIn(str(app), str(ctx.exception))

        def _ok(cmd, **_kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        quiet = io.StringIO()
        with mock.patch.object(module.subprocess, "run", side_effect=_ok), contextlib.redirect_stderr(quiet):
            module._codesign_adhoc(app)
        self.assertEqual(quiet.getvalue(), "")

        def _stdout_only(cmd, **_kwargs):
            return subprocess.CompletedProcess(cmd, 1, stdout="codesign: internal error\n", stderr="")

        stdout_err = io.StringIO()
        with (
            mock.patch.object(module.subprocess, "run", side_effect=_stdout_only),
            contextlib.redirect_stderr(stdout_err),
        ):
            with self.assertRaises(RuntimeError):
                module._codesign_adhoc(app)
        self.assertIn("codesign: internal error", stdout_err.getvalue())

    def test_pyproject_declares_security_and_quartz_for_darwin(self) -> None:
        """Окно, связка ключей и простой не должны зависеть от транзитивных зависимостей pywebview."""
        text = (BASE_DIR / "pyproject.toml").read_text(encoding="utf-8")
        for name in (
            "pyobjc-core",
            "pyobjc-framework-Cocoa",
            "pyobjc-framework-WebKit",
            "pyobjc-framework-Security",
            "pyobjc-framework-Quartz",
        ):
            matched = [line.strip() for line in text.splitlines() if line.strip().startswith(f'"{name}')]
            self.assertEqual(matched, [f'"{name}>=9.0,<14; sys_platform == \'darwin\'",'])
        spec = (BASE_DIR / "packaging" / "game_time_tracker_macos.spec").read_text(encoding="utf-8")
        self.assertIn("from launcher.main import macos_runtime_module_names", spec)
        self.assertIn("_REQUIRED_COLLECT = frozenset(macos_runtime_module_names())", spec)
        self.assertIn("*macos_runtime_module_names()", spec)
        self.assertIn("if pkg_name in _REQUIRED_COLLECT:", spec)
        self.assertNotIn('"WebKit"', spec)
        self.assertNotIn('"Quartz"', spec)

    def test_opencv_is_windows_only_and_excluded_from_dmg(self) -> None:
        """На macOS нет захвата кадра: OpenCV не ставится и не пакуется в .app."""
        text = (BASE_DIR / "pyproject.toml").read_text(encoding="utf-8")
        matched = [line.strip() for line in text.splitlines() if "opencv-python" in line]
        self.assertEqual(matched, ['"opencv-python>=4.10,<6; sys_platform == \'win32\'",'])
        spec = (BASE_DIR / "packaging" / "game_time_tracker_macos.spec").read_text(encoding="utf-8")
        collect = spec.split("for pkg in (", 1)[1].split("):", 1)[0]
        self.assertNotIn("cv2", collect)
        excludes = spec.split("excludes = [", 1)[1].split("]", 1)[0]
        self.assertIn('"cv2"', excludes)

    def test_frozen_macos_self_check_fails_without_security_or_quartz(self) -> None:
        """Битый .app без Security или Quartz не проходит --self-check."""
        import importlib
        import io
        import types

        main_mod = importlib.import_module("launcher.main")
        real_import = importlib.import_module
        missing: set[str] = set()

        with mock.patch.object(main_mod, "IS_MACOS", True), mock.patch.object(main_mod, "IS_WINDOWS", False):
            required = main_mod._self_check_runtime_modules()
        self.assertEqual(
            required,
            ("objc", "PyObjCTools", "Cocoa", "AppKit", "Foundation", "WebKit", "Security", "Quartz"),
        )

        def _import(name: str, *args, **kwargs):
            if name in missing:
                raise ImportError(name)
            if name in required:
                return types.ModuleType(name)
            return real_import(name, *args, **kwargs)

        def _run() -> tuple[int, str]:
            buf = io.StringIO()
            with (
                mock.patch.object(main_mod, "IS_FROZEN", True),
                mock.patch.object(main_mod, "IS_MACOS", True),
                mock.patch.object(main_mod, "IS_WINDOWS", False),
                mock.patch.object(main_mod.importlib, "import_module", side_effect=_import),
                mock.patch("sys.stdout", buf),
                mock.patch("sys.stderr", io.StringIO()),
            ):
                return main_mod.run_self_check(), buf.getvalue()

        for missing_name in required:
            missing = {missing_name}
            code, payload = _run()
            self.assertEqual(code, 1, missing_name)
            self.assertIn(missing_name, payload)

        missing = set()
        code, payload = _run()
        self.assertEqual(code, 0)
        self.assertNotIn("Security", payload)
        self.assertNotIn("Quartz", payload)

    def test_frozen_windows_self_check_does_not_require_pyobjc(self) -> None:
        """Windows-сборка по-прежнему проверяет DXGI и OCR, а не модули macOS."""
        import importlib

        main_mod = importlib.import_module("launcher.main")
        with mock.patch.object(main_mod, "IS_MACOS", False), mock.patch.object(main_mod, "IS_WINDOWS", True):
            modules = main_mod._self_check_runtime_modules()
        self.assertIn("dxcam", modules)
        self.assertIn("winrt.windows.media.ocr", modules)
        for name in ("Security", "Quartz", "WebKit", "objc", "Cocoa", "AppKit", "Foundation", "PyObjCTools"):
            self.assertNotIn(name, modules)

    def test_abort_when_pyobjc_missing_shows_dialog_and_exits(self) -> None:
        """Без pyobjc-core и Cocoa процесс не остаётся запущенным без диалога."""
        import importlib

        main_mod = importlib.import_module("launcher.main")

        def _import(name: str, *args, **kwargs):
            raise ImportError(name)

        with (
            mock.patch.object(main_mod, "IS_MACOS", True),
            mock.patch.object(main_mod.importlib, "import_module", side_effect=_import),
            mock.patch.object(main_mod, "show_fatal_box") as fatal,
            mock.patch.object(main_mod, "boot_log") as log,
        ):
            with self.assertRaises(SystemExit) as ctx:
                main_mod._abort_if_macos_runtime_missing()
        self.assertEqual(ctx.exception.code, 1)
        fatal.assert_called_once()
        text = fatal.call_args.args[1]
        self.assertIn("строки меню", text)
        self.assertIn("AFK", text)
        self.assertNotIn("pyobjc-core", text)
        self.assertNotIn("pyobjc-framework", text)
        self.assertNotIn("macOS", text)
        self.assertNotIn("Windows", text)
        logged = "\n".join(call.args[0] for call in log.call_args_list)
        for name in main_mod.macos_runtime_module_names():
            self.assertNotIn(name, text)
            self.assertIn(name, logged)

    def test_abort_skips_dialog_when_pyobjc_imports(self) -> None:
        import importlib
        import types

        main_mod = importlib.import_module("launcher.main")
        with (
            mock.patch.object(main_mod, "IS_MACOS", True),
            mock.patch.object(main_mod.importlib, "import_module", return_value=types.ModuleType("stub")),
            mock.patch.object(main_mod, "show_fatal_box") as fatal,
        ):
            main_mod._abort_if_macos_runtime_missing()
        fatal.assert_not_called()

    def test_missing_apphelper_reveals_hidden_window_and_dialog(self) -> None:
        """Импорт AppHelper меню не создаёт. Сбой показывает диалог и открывает скрытое окно."""
        import importlib
        import types

        main_mod = importlib.import_module("launcher.main")
        shown: list[bool] = []

        class _Event:
            def __init__(self) -> None:
                self.handlers: list = []

            def __iadd__(self, fn):
                self.handlers.append(fn)
                return self

        loaded = _Event()
        window = types.SimpleNamespace(
            events=types.SimpleNamespace(loaded=loaded, shown=None),
            show=lambda: shown.append(True),
        )
        tray = mock.Mock()
        with (
            mock.patch.dict(sys.modules, {"PyObjCTools": None}),
            mock.patch.object(main_mod, "show_fatal_box") as fatal,
        ):
            main_mod.bind_mac_status_on_window_events(window, tray, start_hidden=True)
            loaded.handlers[0]()
        fatal.assert_called_once()
        text = fatal.call_args.args[1]
        self.assertIn("Строка меню не создана", text)
        self.assertNotIn("PyObjCTools", text)
        self.assertNotIn("AppHelper", text)
        self.assertEqual(shown, [True])
        tray.start.assert_not_called()

    def test_menu_install_schedules_call_after_once(self) -> None:
        """loaded и shown оба подписаны, но строка меню ставится на главный поток один раз."""
        import importlib
        import types

        main_mod = importlib.import_module("launcher.main")
        calls: list = []

        class _Event:
            def __init__(self) -> None:
                self.handlers: list = []

            def __iadd__(self, fn):
                self.handlers.append(fn)
                return self

        class _AppHelper:
            @staticmethod
            def callAfter(fn) -> None:
                calls.append(fn)

        pyobjc = types.ModuleType("PyObjCTools")
        pyobjc.AppHelper = _AppHelper
        loaded = _Event()
        shown = _Event()
        window = types.SimpleNamespace(
            events=types.SimpleNamespace(loaded=loaded, shown=shown),
            show=lambda: None,
        )
        tray = mock.Mock()
        tray.start.return_value = True
        logs: list[str] = []
        with (
            mock.patch.dict(sys.modules, {"PyObjCTools": pyobjc}),
            mock.patch.object(main_mod, "boot_log", side_effect=logs.append),
        ):
            main_mod.bind_mac_status_on_window_events(window, tray, start_hidden=False)
            loaded.handlers[0]()
            shown.handlers[0]()
            self.assertEqual(len(calls), 1)
            calls[0]()
        tray.start.assert_called_once()
        self.assertEqual(logs, ["MacStatusController started=True"])

    def test_macos_fatal_box_uses_corefoundation_alert_once(self) -> None:
        from launcher import runtime as rt

        rt._FATAL_DIALOG_KEYS.discard("unit-alert")
        with (
            mock.patch.object(rt, "IS_MACOS", True),
            mock.patch.object(rt, "IS_WINDOWS", False),
            mock.patch.object(rt, "_show_macos_alert") as alert,
            mock.patch.object(rt, "boot_log"),
        ):
            rt.show_fatal_box("t", "m", once_key="unit-alert")
            rt.show_fatal_box("t", "m2", once_key="unit-alert")
        alert.assert_called_once_with("t", "m")

    def test_macos_alert_asks_corefoundation_without_appkit(self) -> None:
        from launcher import runtime as rt

        cf = mock.Mock()
        cf.CFStringCreateWithCString.side_effect = [11, 22, 33]
        with mock.patch("ctypes.CDLL", return_value=cf):
            rt._show_macos_alert("Заголовок", "Текст")
        self.assertEqual(cf.CFStringCreateWithCString.call_count, 3)
        self.assertEqual(cf.CFStringCreateWithCString.call_args_list[0].args[2], 0x08000100)
        cf.CFUserNotificationDisplayAlert.assert_called_once()
        self.assertEqual(cf.CFRelease.call_count, 3)

    def test_import_error_while_raising_window_shows_dialog(self) -> None:
        from launcher.macos_window import post_show_window_notification, raise_own_macos_windows

        with (
            mock.patch.dict(sys.modules, {"AppKit": None, "Foundation": None}),
            mock.patch("launcher.runtime.show_fatal_box") as fatal,
            mock.patch("launcher.runtime.boot_log") as logged,
        ):
            self.assertFalse(raise_own_macos_windows(lambda _msg: None))
            self.assertFalse(post_show_window_notification("GameTimeTracker_ShowWindow", lambda _msg: None))
        self.assertEqual(fatal.call_count, 2)
        self.assertIn("не развёрнуто", fatal.call_args_list[0].args[1])
        self.assertIn("не поднято", fatal.call_args_list[1].args[1])
        logged_text = " ".join(str(call.args[0]) for call in logged.call_args_list)
        self.assertIn("AppKit", logged_text)
        self.assertIn("Foundation", logged_text)
        for call in fatal.call_args_list:
            text = call.args[1]
            self.assertNotIn("AppKit", text)
            self.assertNotIn("Foundation", text)
            self.assertNotIn("ImportError", text)

    def test_gamepad_import_hook_tells_the_user_about_afk(self) -> None:
        from launcher.macos_presence import _report_gamepad_import_failure

        with (
            mock.patch("launcher.macos_presence.show_fatal_box") as fatal,
            mock.patch("launcher.macos_presence.boot_log") as logged,
        ):
            _report_gamepad_import_failure(ImportError("objc"))
        fatal.assert_called_once()
        text = fatal.call_args.args[1]
        self.assertIn("AFK", text)
        self.assertNotIn("PyObjC", text)
        self.assertNotIn("objc", text)
        self.assertNotIn("ImportError", text)
        self.assertEqual(fatal.call_args.kwargs["once_key"], "gamepad-import")
        self.assertIn("objc", logged.call_args.args[0])


    def test_macos_analytics_uses_real_play_heatmap_color(self) -> None:
        """На macOS календарь активности использует real_play (как в Windows), а не launched."""
        import json
        from launcher.api import LauncherApi
        from tracker import platform_gate as pg_mod

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            api = LauncherApi(root, 0)
            meta, _prof = api._lib.add_game(title="Hollow Knight", process_name="hollow_knight")
            jl = api._lib.game_dir(meta.slug) / "timeline.jsonl"
            jl.write_text(
                json.dumps({
                    "type": "interval",
                    "session_id": "s1",
                    "process": "hollow_knight",
                    "state": "UNFOCUSED",
                    "start": "2026-05-01T10:00:00",
                    "end": "2026-05-01T10:30:00",
                    "duration_sec": 1800.0,
                }) + "\n",
                encoding="utf-8",
            )
            with (
                mock.patch.object(pg_mod, "SUPPORTS_LIVE_TRACKING", False),
                mock.patch.object(pg_mod, "SUPPORTS_FOCUS_POLLING", True),
            ):
                single = api.get_analytics(meta.slug, "all", True)
                overall = api.get_analytics("", "all", True)
            self.assertTrue(single["ok"], single)
            self.assertEqual(single["habits"]["heatmap_color"], "real_play")
            self.assertTrue(overall["ok"], overall)
            self.assertEqual(overall["habits"]["heatmap_color"], "real_play")

    def test_live_tracker_profile_update_preserves_macos_aliases_and_posix_defaults(self) -> None:
        """save_game_settings и import_profile_json сохраняют macOS runtime-алиасы и POSIX-параметры активного трекера."""
        import json
        import plistlib
        from launcher import process_match as pm_mod
        from launcher.api import LauncherApi
        from tracker.engine import GameTimeTracker

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            app_bundle = root / "Hollow Knight.app"
            macos_dir = app_bundle / "Contents" / "MacOS"
            macos_dir.mkdir(parents=True)
            bin_name = "HollowKnightVeryLongBinary"
            (macos_dir / bin_name).write_bytes(b"\xcf\xfa\xed\xfe")
            with (app_bundle / "Contents" / "Info.plist").open("wb") as fh:
                plistlib.dump({"CFBundleExecutable": bin_name}, fh)

            api = LauncherApi(root, 0)
            meta, prof = api._lib.add_game(
                title="Hollow Knight",
                process_name="hollow_knight.exe",
                executable_path=str(app_bundle),
                install_dir=str(root),
            )
            prof.window_title_filter = "Hollow Knight"
            api._lib.save_game(meta, prof)

            with (
                mock.patch.object(pm_mod, "IS_MACOS", True),
                mock.patch.object(pm_mod, "SUPPORTS_LIVE_TRACKING", False),
            ):
                pm_mod.clear_resolve_cache()
                initial = pm_mod.build_tracker_profile(meta, prof, fresh=True)
                tracker = GameTimeTracker(
                    initial,
                    probe=mock.MagicMock(),
                    screen=mock.MagicMock(),
                )
                api._trackers[meta.slug] = tracker

                res_save = api.save_game_settings({
                    "slug": meta.slug,
                    "meta": {"title": "Hollow Knight"},
                    "profile": {
                        "process_name": "hollow_knight.exe",
                        "window_title_filter": "Hollow Knight",
                        "idle_timeout_sec": 120.0,
                        "checkpoint_interval_sec": 45.0,
                    },
                })
                self.assertTrue(res_save["ok"], res_save)
                self.assertEqual(tracker.profile.process_name, "hollow_knight.exe")
                self.assertEqual(tracker.jsonl_logger.process_name, "hollow_knight.exe")
                self.assertEqual(tracker.profile.window_title_filter, "")
                self.assertEqual(tracker.profile.checkpoint_interval_sec, 45.0)
                self.assertEqual(tracker.profile.idle_timeout_sec, 120.0)
                names_after_save = tracker.profile.all_process_names()
                self.assertIn(bin_name.lower(), names_after_save)
                self.assertIn(bin_name.lower()[:15], names_after_save)
                self.assertNotIn("hollow_knight.exe", names_after_save)

                res_import = api.import_profile_json(
                    json.dumps({
                        "process_name": "hollow_knight.exe",
                        "window_title_filter": "Hollow Knight",
                        "idle_timeout_sec": 95.0,
                        "checkpoint_interval_sec": 30.0,
                    }),
                    target_slug=meta.slug,
                )
                self.assertTrue(res_import["ok"], res_import)
                self.assertEqual(tracker.profile.process_name, "hollow_knight.exe")
                self.assertEqual(tracker.profile.window_title_filter, "")
                self.assertEqual(tracker.profile.checkpoint_interval_sec, 30.0)
                self.assertEqual(tracker.profile.idle_timeout_sec, 95.0)
                names_after_import = tracker.profile.all_process_names()
                self.assertIn(bin_name.lower(), names_after_import)
                self.assertIn(bin_name.lower()[:15], names_after_import)
                self.assertNotIn("hollow_knight.exe", names_after_import)

if __name__ == "__main__":
    unittest.main()

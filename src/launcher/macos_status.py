"""Иконка в строке меню macOS — аналог системного трея Windows.

Создаётся в главном потоке до webview.start(). Пункты те же, что у трея Windows: открыть, трекинг, выход.
Win32-трей остаётся в tray.py и на macOS не запускается.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from launcher.macos_window import on_appkit_main_thread
from launcher.runtime import SHOW_WINDOW_SIGNAL, boot_log, show_fatal_box
from launcher.status_controller import status_menu_labels
from tracker.platform_gate import IS_MACOS

__all__ = ["MacStatusController", "build_status_menu_labels"]

# Имена классов Objective-C глобальны на процесс. Повторный `class StatusMenuDelegate`
# (второй start() после stop() или второй экземпляр) бросает
# objc.error: StatusMenuDelegate is overriding existing Objective-C class.
_DELEGATE_CLS = None
_DELEGATE_LOCK = threading.Lock()


def build_status_menu_labels(tracking_running: bool) -> List[Tuple[str, str]]:
    """Подписи меню. Тот же источник, что у трея Windows."""
    return status_menu_labels(tracking_running)


def _status_delegate_class():
    """Возвращает единственный ObjC-класс делегата меню на весь процесс."""
    global _DELEGATE_CLS
    cached = _DELEGATE_CLS
    if cached is not None:
        return cached
    with _DELEGATE_LOCK:
        cached = _DELEGATE_CLS
        if cached is not None:
            return cached
        import objc
        from Foundation import NSObject

        class StatusMenuDelegate(NSObject):
            def init(self):
                self = objc.super(StatusMenuDelegate, self).init()
                if self is None:
                    return None
                self.controller = None
                return self

            def menuWillOpen_(self, menu) -> None:
                ctrl = self.controller
                if ctrl is not None:
                    ctrl.fill_menu(menu)

            def onOpen_(self, _sender) -> None:
                ctrl = self.controller
                if ctrl is not None:
                    ctrl.dispatch("open")

            def onToggle_(self, _sender) -> None:
                ctrl = self.controller
                if ctrl is not None:
                    ctrl.dispatch("toggle")

            def onQuit_(self, _sender) -> None:
                ctrl = self.controller
                if ctrl is not None:
                    ctrl.dispatch("quit")

            def onShowRequested_(self, _notification) -> None:
                ctrl = self.controller
                if ctrl is not None:
                    ctrl.dispatch("open")

        _DELEGATE_CLS = StatusMenuDelegate
        return StatusMenuDelegate


class MacStatusController:
    """Держит NSStatusItem, пока приложение работает.

    Вместе с TrayController удовлетворяет StatusController: start, stop, is_active.
    """

    def __init__(
        self,
        *,
        on_show: Optional[Callable[[], None]] = None,
        on_toggle_tracking: Optional[Callable[[], None]] = None,
        on_quit: Optional[Callable[[], None]] = None,
        is_tracking_running: Optional[Callable[[], bool]] = None,
        icon_path: Optional[Path] = None,
    ) -> None:
        self._on_show = on_show
        self._on_toggle_tracking = on_toggle_tracking
        self._on_quit = on_quit
        self._is_tracking_running = is_tracking_running
        self._icon_path = Path(icon_path) if icon_path is not None else None
        self._item = None
        self._delegate = None
        self._active = False
        self._watching_show = False

    @property
    def is_active(self) -> bool:
        return self._active

    def dispatch(self, kind: str) -> bool:
        """Выполняет пункт меню. Ошибку колбэка пишет в boot-лог и не роняет строку меню."""
        cb: Optional[Callable[[], None]] = None
        if kind == "open":
            cb = self._on_show
        elif kind == "toggle":
            cb = self._on_toggle_tracking
        elif kind == "quit":
            cb = self._on_quit
        else:
            return False
        if cb is None:
            return True
        try:
            cb()
        except Exception as exc:
            boot_log(f"[MENU] Ошибка пункта «{kind}»: {type(exc).__name__}: {exc}")
        return True

    def fill_menu(self, menu) -> None:
        """Пересобирает пункты в момент открытия, чтобы подпись учёта была актуальной."""
        from AppKit import NSMenuItem

        while menu.numberOfItems() > 0:
            menu.removeItemAtIndex_(0)
        running = bool(self._is_tracking_running and self._is_tracking_running())
        actions = {"open": "onOpen:", "toggle": "onToggle:", "quit": "onQuit:"}
        for kind, title in build_status_menu_labels(running):
            item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, actions[kind], "")
            item.setTarget_(self._delegate)
            item.setEnabled_(True)
            menu.addItem_(item)

    def start(self) -> bool:
        """Ставит иконку в строку меню. Вне macOS и без AppKit возвращает False.

        Без AppKit диалог объясняет, что строки меню нет и повторный запуск окно не поднимет.
        Если иконка есть, а подписка на сигнал не прошла, диалог говорит об этом и метод
        возвращает False: меню остаётся, второй экземпляр окно не поднимает.
        """
        if not IS_MACOS:
            return False
        if self._active and self._item is not None:
            return self._ensure_show_observer()
        try:
            from AppKit import NSImage, NSMenu, NSStatusBar, NSVariableStatusItemLength
        except ImportError as exc:
            boot_log(f"[MENU] AppKit недоступен, строка меню не создана: {exc}")
            show_fatal_box(
                "Game Time Tracker — строка меню",
                "AppKit не импортирован, строка меню не создана. "
                "Повторный запуск не поднимет окно: слушать сигнал некому.\n\n"
                f"{exc}",
                once_key="menu-appkit",
            )
            return False
        try:
            # NSApplication уже создан pywebview. Повторный sharedApplication()
            # до этого момента роняет процесс в _RegisterApplication.
            delegate = _status_delegate_class().alloc().init()
            delegate.controller = self
            menu = NSMenu.alloc().init()
            menu.setAutoenablesItems_(False)
            menu.setDelegate_(delegate)
            item = NSStatusBar.systemStatusBar().statusItemWithLength_(NSVariableStatusItemLength)
            item.setMenu_(menu)
            self._apply_icon(item, NSImage)
            self._delegate = delegate
            self._item = item
            self._active = True
            return self._ensure_show_observer()
        except Exception as exc:
            boot_log(f"[MENU] Не удалось создать иконку в строке меню: {type(exc).__name__}: {exc}")
            self._active = False
            return False

    def _ensure_show_observer(self) -> bool:
        """Подписывает повторный запуск. Без подписки иконка остаётся, а start — неуспех."""
        if self._watching_show:
            return True
        delegate = self._delegate
        if delegate is not None and _bind_show_observer(delegate):
            self._watching_show = True
            return True
        self._watching_show = False
        show_fatal_box(
            "Game Time Tracker — строка меню",
            "Иконка в строке меню есть, но повторный запуск окно не поднимет: "
            "подписка на сигнал не прошла. Откройте окно из меню.",
            once_key="menu-show-observer",
        )
        return False

    def stop(self) -> None:
        """Убирает иконку. Повторный вызов ничего не делает.

        Снятие NSStatusItem идёт на главном потоке AppKit. Прямой вызов не с него
        нестабилен: если поток уже главный — снимаем сразу, иначе через callAfter.
        """
        item = self._item
        delegate = self._delegate
        watching = self._watching_show
        self._item = None
        self._delegate = None
        self._active = False
        self._watching_show = False
        if watching and delegate is not None:
            _unbind_show_observer(delegate)
        if item is None or not IS_MACOS:
            return
        _remove_status_item(item)

    def _apply_icon(self, item, image_cls) -> None:
        button = item.button() if hasattr(item, "button") else None
        image = None
        if self._icon_path is not None and self._icon_path.is_file():
            try:
                image = image_cls.alloc().initWithContentsOfFile_(str(self._icon_path))
            except (OSError, AttributeError, TypeError):
                image = None
        if image is not None and button is not None:
            image.setSize_((18, 18))
            button.setImage_(image)
        elif button is not None:
            button.setTitle_("GTT")
        if button is not None and hasattr(button, "setToolTip_"):
            button.setToolTip_("Game Time Tracker")


def _bind_show_observer(delegate: object) -> bool:
    """Слушает тот же сигнал, что трей Windows получает как GameTimeTracker_ShowWindow."""
    try:
        from Foundation import NSDistributedNotificationCenter

        NSDistributedNotificationCenter.defaultCenter().addObserver_selector_name_object_(
            delegate,
            "onShowRequested:",
            SHOW_WINDOW_SIGNAL,
            None,
        )
        return True
    except (ImportError, OSError, AttributeError, TypeError, ValueError) as exc:
        boot_log(f"[MENU] Не удалось слушать повторный запуск: {type(exc).__name__}")
        return False


def _unbind_show_observer(delegate: object) -> None:
    """Снимает слушатель показа. Повторный stop этим делегатом больше не пользуется."""
    try:
        from Foundation import NSDistributedNotificationCenter

        NSDistributedNotificationCenter.defaultCenter().removeObserver_(delegate)
    except (ImportError, OSError, AttributeError, TypeError, ValueError) as exc:
        boot_log(f"[MENU] Не удалось снять слушатель повторного запуска: {type(exc).__name__}")


def _remove_status_item(item: object) -> None:
    """Снимает NSStatusItem. Вне главного потока AppKit — только через callAfter."""

    def _do_remove() -> None:
        try:
            from AppKit import NSStatusBar

            NSStatusBar.systemStatusBar().removeStatusItem_(item)
        except (ImportError, OSError, AttributeError, TypeError) as exc:
            boot_log(f"[MENU] Не удалось убрать иконку строки меню: {type(exc).__name__}")

    if on_appkit_main_thread(fallback=False):
        _do_remove()
        return
    try:
        from PyObjCTools import AppHelper

        AppHelper.callAfter(_do_remove)
    except (ImportError, OSError, AttributeError, TypeError) as exc:
        boot_log(f"[MENU] Не удалось убрать иконку строки меню: {type(exc).__name__}")
        if isinstance(exc, ImportError):
            show_fatal_box(
                "Game Time Tracker — строка меню",
                "PyObjCTools не импортирован, иконка строки меню не снята.\n\n"
                f"{exc}",
                once_key="menu-remove",
            )

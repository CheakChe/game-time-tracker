"""Геометрия окна Cocoa и подъём уже запущенной копии на macOS.

Проверки `IS_MACOS` остаются в `runtime.py`: оттуда же приходят boot-лог
и решение, звать ли эти функции. Здесь только AppKit и кадр `maximize()`.
"""

from __future__ import annotations

from typing import Any, Callable, Optional

__all__ = [
    "activate_macos_application",
    "on_appkit_main_thread",
    "post_show_window_notification",
    "probe_macos_window_maximized",
    "raise_own_macos_windows",
    "set_pyobjc_import_alert",
]

# pywebview 6.2.1 maximize() ставит setFrame с (0, 0); AppKit иногда сдвигает кадр на 1 пункт.
_MACOS_FRAME_SLACK = 2.0
_Log = Callable[[str], None]


_pyobjc_import_alert: Callable[[str, BaseException], None] | None = None


def set_pyobjc_import_alert(callback: Callable[[str, BaseException], None] | None) -> None:
    """Кого звать при ImportError подъёма окна. Кадр окна этот колбэк не трогает.

    Регистрирует `runtime`, чтобы модуль не импортировал лаунчер обратно.
    """
    global _pyobjc_import_alert
    _pyobjc_import_alert = callback


def _alert_missing_pyobjc(detail: str, exc: BaseException) -> None:
    alert = _pyobjc_import_alert
    if alert is None:
        return
    alert(detail, exc)


def _cocoa_rect_parts(rect: Any) -> Optional[tuple[float, float, float, float]]:
    """(x, y, width, height) кадра Cocoa. None, если прямоугольник не прочитан."""
    try:
        return (
            float(rect.origin.x),
            float(rect.origin.y),
            float(rect.size.width),
            float(rect.size.height),
        )
    except (AttributeError, TypeError, ValueError):
        return None


def _cocoa_parts_close(
    left: tuple[float, float, float, float],
    right: tuple[float, float, float, float],
    slack: float = _MACOS_FRAME_SLACK,
) -> bool:
    """Оба кадра почти совпадают и не вырождены."""
    if left[2] <= 1 or left[3] <= 1:
        return False
    return all(abs(a - b) <= slack for a, b in zip(left, right))


def _cocoa_covers(
    outer: tuple[float, float, float, float],
    inner: tuple[float, float, float, float],
    slack: float = _MACOS_FRAME_SLACK,
) -> bool:
    """outer накрывает inner с допуском slack."""
    ox, oy, ow, oh = outer
    ix, iy, iw, ih = inner
    return (
        ox <= ix + slack
        and oy <= iy + slack
        and ox + ow >= ix + iw - slack
        and oy + oh >= iy + ih - slack
    )


def _cocoa_inside(
    inner: tuple[float, float, float, float],
    outer: tuple[float, float, float, float],
    slack: float = _MACOS_FRAME_SLACK,
) -> bool:
    """inner лежит внутри outer с допуском slack."""
    ix, iy, iw, ih = inner
    ox, oy, ow, oh = outer
    return (
        ix >= ox - slack
        and iy >= oy - slack
        and ix + iw <= ox + ow + slack
        and iy + ih <= oy + oh + slack
    )


def _macos_frame_is_launcher_maximized(window: Any) -> Optional[bool]:
    """True, если кадр — тот, что включает pywebview 6.2.1 `maximize()`.

    Это `setFrame` на весь экран с `(0, 0)`, не zoom и не fullscreen.
    AppKit часто ужимает такой кадр до `visibleFrame`: оба варианта развёрнуты.
    None — кадр или экран прочитать не удалось, False — окно меньше экрана.
    """
    try:
        frame = _cocoa_rect_parts(window.frame())
        screen = window.screen()
    except (OSError, AttributeError, TypeError, ValueError):
        return None
    if screen is None or frame is None:
        return None
    try:
        screen_frame = _cocoa_rect_parts(screen.frame())
    except (OSError, AttributeError, TypeError, ValueError):
        return None
    if screen_frame is None:
        return None
    visible: Optional[tuple[float, float, float, float]] = None
    try:
        visible = _cocoa_rect_parts(screen.visibleFrame())
    except (OSError, AttributeError, TypeError, ValueError):
        visible = None
    if _cocoa_parts_close(frame, screen_frame):
        return True
    if visible is not None and _cocoa_parts_close(frame, visible):
        return True
    # До ужатия AppKit maximize() передаёт именно (0, 0) и размер экрана.
    if _cocoa_parts_close(frame, (0.0, 0.0, screen_frame[2], screen_frame[3])):
        return True
    if visible is not None and _cocoa_covers(frame, visible) and _cocoa_inside(frame, screen_frame):
        return True
    return False


def probe_macos_window_maximized(log: _Log) -> Optional[bool]:
    """True, если окно этого процесса развёрнуто так же, как его включает лаунчер.

    Канон — zoom (`isZoomed`) или маска полноэкранного режима, плюс кадр
    `maximize()` pywebview 6.2.1: `setFrame` на весь экран с `(0, 0)`.
    Событие при этом `resized`, не `maximized`.

    None — AppKit не ответил. Вызывающий тогда не затирает сохранённый maximized.
    """
    try:
        import AppKit
    except ImportError as exc:
        log(f"AppKit недоступен, состояние окна не прочитано: {exc}")
        return None
    ns_app = AppKit.NSApp
    app = ns_app() if callable(ns_app) else ns_app
    if app is None:
        return None
    try:
        windows = list(app.windows() or [])
    except (OSError, AttributeError, TypeError) as exc:
        log(f"Не удалось прочитать окна для maximized: {type(exc).__name__}")
        return None
    fullscreen_mask = int(getattr(AppKit, "NSWindowStyleMaskFullScreen", 1 << 14) or (1 << 14))
    saw_window = False
    for window in windows:
        try:
            zoomed = bool(window.isZoomed())
        except (OSError, AttributeError, TypeError, ValueError):
            zoomed = False
        if zoomed:
            return True
        try:
            mask = int(window.styleMask())
        except (OSError, AttributeError, TypeError, ValueError):
            mask = None
        if mask is not None:
            saw_window = True
            if mask & fullscreen_mask:
                return True
        frame_max = _macos_frame_is_launcher_maximized(window)
        if frame_max is True:
            return True
        if frame_max is False:
            saw_window = True
    return False if saw_window else None


def on_appkit_main_thread(*, fallback: bool) -> bool:
    """True, если текущий поток — главный поток AppKit.

    fallback — ответ, когда Foundation недоступен. Подъём своего окна передаёт True:
    до импорта AppKit вызов идёт с потока, который окно и создаёт. Снятие иконки меню
    передаёт False и уходит в callAfter, не трогая NSStatusItem с чужого потока.
    """
    try:
        from Foundation import NSThread

        return bool(NSThread.isMainThread())
    except (ImportError, OSError, AttributeError, TypeError):
        return fallback


def _raise_own_macos_windows_now(log: _Log) -> bool:
    """Разворачивает окна этого процесса из Dock. `sharedApplication` не вызывает и на диск не пишет."""
    try:
        from AppKit import NSApp
    except ImportError as exc:
        log(f"AppKit недоступен, свёрнутое окно не развёрнуто: {exc}")
        _alert_missing_pyobjc("AppKit не импортирован, свёрнутое окно не развёрнуто.", exc)
        return False
    app = NSApp() if callable(NSApp) else NSApp
    if app is None:
        return False
    try:
        windows = list(app.windows() or [])
    except (OSError, AttributeError, TypeError) as exc:
        log(f"Не удалось получить окна уже запущенной копии: {type(exc).__name__}")
        return False
    restored = False
    for window in windows:
        try:
            if not window.isMiniaturized():
                continue
            window.deminiaturize_(None)
            restored = True
        except (OSError, AttributeError, TypeError) as exc:
            log(f"Не удалось развернуть окно из Dock: {type(exc).__name__}")
    return restored


def raise_own_macos_windows(log: _Log) -> bool:
    """Аналог ShowWindow(SW_RESTORE) для своих окон. Чужой процесс этим вызовом не поднимается."""
    if on_appkit_main_thread(fallback=True):
        return _raise_own_macos_windows_now(log)
    try:
        from PyObjCTools import AppHelper

        AppHelper.callAfter(_raise_own_macos_windows_now, log)
        return True
    except (ImportError, OSError, AttributeError, TypeError) as exc:
        log(f"Не удалось запланировать разворот окна из Dock: {type(exc).__name__}")
        if isinstance(exc, ImportError):
            _alert_missing_pyobjc("PyObjCTools не импортирован, свёрнутое окно не развёрнуто.", exc)
        return False


def post_show_window_notification(signal: str, log: _Log) -> bool:
    """Просит уже запущенную копию показать окно. На диск не пишет."""
    try:
        from Foundation import NSDistributedNotificationCenter
    except ImportError as exc:
        log(f"Foundation недоступен, окно уже запущенной копии не поднято: {exc}")
        _alert_missing_pyobjc("Foundation не импортирован, окно уже запущенной копии не поднято.", exc)
        return False
    try:
        center = NSDistributedNotificationCenter.defaultCenter()
        center.postNotificationName_object_userInfo_deliverImmediately_(
            signal,
            None,
            None,
            True,
        )
        return True
    except (OSError, AttributeError, TypeError, ValueError) as exc:
        log(f"Не удалось попросить уже запущенную копию показать окно: {type(exc).__name__}")
        return False


def activate_macos_application(pid: int, log: _Log) -> None:
    """Выводит процесс на передний план. Скрытое и свёрнутое окно поднимает сама эта копия."""
    try:
        import AppKit
    except ImportError as exc:
        log(f"AppKit недоступен, окно уже запущенной копии не поднято: {exc}")
        _alert_missing_pyobjc("AppKit не импортирован, окно уже запущенной копии не поднято.", exc)
        return
    try:
        app = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        if app is None:
            return
        ignore_others = int(AppKit.NSApplicationActivateIgnoringOtherApps)
        all_windows = int(getattr(AppKit, "NSApplicationActivateAllWindows", 0) or 0)
        app.activateWithOptions_(ignore_others | all_windows)
    except (OSError, AttributeError, TypeError, ValueError) as exc:
        log(f"Не удалось активировать уже запущенное окно: {type(exc).__name__}")

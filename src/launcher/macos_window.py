"""Геометрия окна Cocoa и подъём уже запущенной копии на macOS.

Проверки `IS_MACOS` остаются в `runtime.py`: оттуда же приходят boot-лог
и решение, звать ли эти функции. Здесь только AppKit и кадр `maximize()`.
"""

from __future__ import annotations

import sys
from typing import Any, Callable, Optional

__all__ = [
    "activate_macos_application",
    "on_appkit_main_thread",
    "post_show_window_notification",
    "probe_macos_window_maximized",
    "refit_macos_content_window",
    "raise_own_macos_windows",
    "run_on_appkit_main_thread",
    "set_pyobjc_import_alert",
]

# pywebview 6.2.1 maximize() ставит setFrame с (0, 0); AppKit иногда сдвигает кадр на 1 пункт.
_MACOS_FRAME_SLACK = 2.0
_LAUNCHER_WINDOW_TITLE = "Game Time Tracker"
# Полоса меню на этом экране 24 или 43 пункта, иконка строки меню — около 34×24.
_MENU_BAR_MAX_HEIGHT = 48.0
_MENU_BAR_MIN_WIDTH = 800.0
_STATUS_ITEM_MAX = 80.0
# Кадр 500×500 остаётся после смены режима экрана и окном лаунчера не является.
_AUXILIARY_WINDOW_MAX = 500.0
_Log = Callable[[str], None]
_probe_off_main_logged = False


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


def _window_title(window: Any) -> Optional[str]:
    """Заголовок окна. None — метода нет (так устроены тестовые двойники)."""
    title_fn = getattr(window, "title", None)
    if not callable(title_fn):
        return None
    try:
        return str(title_fn() or "")
    except (OSError, AttributeError, TypeError, ValueError):
        return ""


def _safe_window_frame(window: Any) -> Optional[tuple[float, float, float, float]]:
    frame_fn = getattr(window, "frame", None)
    if not callable(frame_fn):
        return None
    try:
        return _cocoa_rect_parts(frame_fn())
    except (OSError, AttributeError, TypeError, ValueError):
        return None


def _is_auxiliary_frame(frame: tuple[float, float, float, float]) -> bool:
    """Полоса меню, иконка строки меню, нулевой кадр и остаток 500×500 после смены режима."""
    _, _, width, height = frame
    if width < 1 or height < 1:
        return True
    if height <= _MENU_BAR_MAX_HEIGHT and width >= _MENU_BAR_MIN_WIDTH:
        return True
    if width <= _STATUS_ITEM_MAX and height <= _MENU_BAR_MAX_HEIGHT:
        return True
    return width <= _AUXILIARY_WINDOW_MAX and height <= _AUXILIARY_WINDOW_MAX


def _is_launcher_content_window(window: Any) -> bool:
    """Окно лаунчера. Полосу меню и иконку строки меню кадр maximized не читает.

    Чтение `visibleFrame` у этих окон в момент смены режима экрана сдвигает иконку.
    Окно без `title` и без `frame` остаётся окном лаунчера: так устроены тесты.
    """
    title = _window_title(window)
    frame = _safe_window_frame(window)
    if title == _LAUNCHER_WINDOW_TITLE:
        return frame is None or not _is_auxiliary_frame(frame)
    if title:
        return False
    if frame is None:
        return title is None
    return not _is_auxiliary_frame(frame)


def _log_probe_off_main(log: _Log) -> None:
    global _probe_off_main_logged
    if _probe_off_main_logged:
        return
    _probe_off_main_logged = True
    log("Кадр окна не читается вне главного потока AppKit")


def _fitted_frame(
    frame: tuple[float, float, float, float],
    screen: tuple[float, float, float, float],
) -> tuple[float, float, float, float]:
    """Ближайший кадр того же размера внутри экрана. Больше экрана — ужимается до него."""
    fx, fy, fw, fh = frame
    sx, sy, sw, sh = screen
    width = sw if sw > 1 and fw > sw else fw
    height = sh if sh > 1 and fh > sh else fh
    if width >= sw:
        origin_x = sx
    else:
        origin_x = min(max(fx, sx), sx + sw - width)
    if height >= sh:
        origin_y = sy
    else:
        origin_y = min(max(fy, sy), sy + sh - height)
    return (origin_x, origin_y, width, height)


def _window_is_launcher_maximized(window: Any, fullscreen_mask: int) -> Optional[bool]:
    """True — zoom, fullscreen или кадр maximize(). False — обычный кадр. None — не прочитан.

    Успешный styleMask без fullscreen — уже ответ False, даже если кадр не прочитался.
    Так пустой экран у тестового окна не превращается в «AppKit не ответил».
    """
    saw_style = False
    try:
        if bool(window.isZoomed()):
            return True
    except (OSError, AttributeError, TypeError, ValueError):
        pass
    try:
        mask = int(window.styleMask())
        saw_style = True
        if mask & fullscreen_mask:
            return True
    except (OSError, AttributeError, TypeError, ValueError):
        pass
    frame_state = _macos_frame_is_launcher_maximized(window)
    if frame_state is True:
        return True
    if frame_state is False or saw_style:
        return False
    return None


def probe_macos_window_maximized(log: _Log) -> Optional[bool]:
    """True, если окно этого процесса развёрнуто так же, как его включает лаунчер.

    Канон — zoom (`isZoomed`) или маска полноэкранного режима, плюс кадр
    `maximize()` pywebview 6.2.1: `setFrame` на весь экран с `(0, 0)`.
    Событие при этом `resized`, не `maximized`.

    None — AppKit не ответил или вызов пришёл не с главного потока.
    Вызывающий тогда не затирает сохранённый maximized.
    pywebview шлёт `moved` и `resized` с фонового потока: `visibleFrame` оттуда
    бросает NSInternalInconsistencyException и сдвигает иконку строки меню.
    """
    if not on_appkit_main_thread(fallback=True):
        _log_probe_off_main(log)
        return None
    try:
        import AppKit
    except ImportError as exc:
        log(f"AppKit недоступен, состояние окна не прочитано: {exc}")
        return None
    try:
        return _probe_maximized_on_main(AppKit, log)
    except Exception as exc:
        # objc.error (NSInternalInconsistencyException) не наследник OSError.
        log(f"Не удалось прочитать кадр окна: {type(exc).__name__}: {exc}")
        return None


def _probe_maximized_on_main(appkit: Any, log: _Log) -> Optional[bool]:
    ns_app = appkit.NSApp
    app = ns_app() if callable(ns_app) else ns_app
    if app is None:
        return None
    try:
        windows = list(app.windows() or [])
    except (OSError, AttributeError, TypeError) as exc:
        log(f"Не удалось прочитать окна для maximized: {type(exc).__name__}")
        return None
    fullscreen_mask = int(getattr(appkit, "NSWindowStyleMaskFullScreen", 1 << 14) or (1 << 14))
    saw_window = False
    for window in windows:
        if not _is_launcher_content_window(window):
            continue
        state = _window_is_launcher_maximized(window, fullscreen_mask)
        if state is True:
            return True
        if state is False:
            saw_window = True
    return False if saw_window else None


def run_on_appkit_main_thread(
    action: Callable[..., Any],
    log: _Log,
    *args: Any,
    fallback: bool = True,
    schedule_error: str = "Кадр окна не передан на главный поток",
    on_import_error: Callable[[BaseException], None] | None = None,
) -> Any:
    """Выполняет действие на главном потоке AppKit. Уже на нём — сразу.

    Это единственный переход «поток главный, иначе `AppHelper.callAfter`»:
    кадр окна, разворот своих окон и снятие иконки меню идут сюда.
    С чужого потока `callAfter` ставит вызов в очередь, и функция возвращает True.
    Сбой постановки пишет `schedule_error` и возвращает False.
    `fallback` — ответ, когда Foundation недоступен: подъём окна передаёт True,
    снятие иконки меню — False.
    """
    if on_appkit_main_thread(fallback=fallback):
        return action(*args)
    try:
        from PyObjCTools import AppHelper

        AppHelper.callAfter(action, *args)
    except (ImportError, OSError, AttributeError, TypeError) as exc:
        log(f"{schedule_error}: {type(exc).__name__}")
        if isinstance(exc, ImportError) and on_import_error is not None:
            on_import_error(exc)
        return False
    return True


def refit_macos_content_window(log: _Log) -> bool:
    """Возвращает окно лаунчера внутрь экрана, если смена режима вынесла его наружу.

    Кнопка мыши зажата — пользователь тащит окно, кадр не трогаем.
    Развёрнутое окно и кадр, который уже внутри экрана, не двигаются.
    Вне главного потока ничего не делает. True — кадр изменён, позицию ещё не писать:
    следующий `moved` придёт уже с новым началом координат.
    """
    if not on_appkit_main_thread(fallback=False):
        return False
    try:
        import AppKit
    except ImportError:
        return False
    try:
        if int(AppKit.NSEvent.pressedMouseButtons() or 0) != 0:
            return False
        ns_app = AppKit.NSApp
        app = ns_app() if callable(ns_app) else ns_app
        if app is None:
            return False
        windows = list(app.windows() or [])
        fullscreen_mask = int(getattr(AppKit, "NSWindowStyleMaskFullScreen", 1 << 14) or (1 << 14))
    except (OSError, AttributeError, TypeError, ValueError):
        return False
    moved = False
    for window in windows:
        if _refit_one_content_window(window, fullscreen_mask, AppKit, log):
            moved = True
    return moved


def _refit_one_content_window(window: Any, fullscreen_mask: int, appkit: Any, log: _Log) -> bool:
    if not _is_launcher_content_window(window):
        return False
    try:
        if _window_is_launcher_maximized(window, fullscreen_mask) is True:
            return False
        frame = _safe_window_frame(window)
        screen = window.screen()
        screen_frame = _cocoa_rect_parts(screen.frame()) if screen is not None else None
    except Exception as exc:
        # objc.error не наследник OSError: чужой fullscreen не должен рвать цикл окна.
        log(f"Не удалось проверить кадр окна: {type(exc).__name__}: {exc}")
        return False
    if frame is None or screen_frame is None or screen_frame[2] <= 1 or screen_frame[3] <= 1:
        return False
    if _cocoa_inside(frame, screen_frame):
        return False
    fitted = _fitted_frame(frame, screen_frame)
    if _cocoa_parts_close(fitted, frame):
        return False
    try:
        window.setFrame_display_(appkit.NSMakeRect(fitted[0], fitted[1], fitted[2], fitted[3]), True)
    except Exception as exc:
        # objc.error не наследник OSError: сбой кадра не должен рвать цикл окна.
        log(f"Не удалось вернуть окно в экран: {type(exc).__name__}: {exc}")
        return False
    log("Окно возвращено в экран после смены режима")
    return True


def on_appkit_main_thread(*, fallback: bool) -> bool:
    """True, если текущий поток — главный поток AppKit.

    fallback — ответ, когда Foundation недоступен. Подъём своего окна передаёт True:
    до импорта AppKit вызов идёт с потока, который окно и создаёт. Снятие иконки меню
    передаёт False: `run_on_appkit_main_thread` тогда не трогает NSStatusItem с чужого потока.
    """
    # Уже загруженный Foundation — в том числе двойник из теста. Повторный import
    # не нужен. Подменённый AppKit без файла ломает настоящий import PyObjC.
    foundation = sys.modules.get("Foundation")
    if foundation is not None:
        try:
            return bool(foundation.NSThread.isMainThread())
        except (AttributeError, TypeError, ValueError):
            return fallback
    appkit = sys.modules.get("AppKit")
    if appkit is not None and not getattr(appkit, "__file__", None):
        return fallback
    try:
        from Foundation import NSThread

        return bool(NSThread.isMainThread())
    except (ImportError, OSError, AttributeError, TypeError, RuntimeError):
        return fallback


def _raise_own_macos_windows_now(log: _Log) -> bool:
    """Разворачивает окна этого процесса из Dock. `sharedApplication` не вызывает и на диск не пишет."""
    try:
        from AppKit import NSApp
    except ImportError as exc:
        log(f"AppKit недоступен, свёрнутое окно не развёрнуто: {exc}")
        _alert_missing_pyobjc("Свёрнутое окно не развёрнуто.", exc)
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

    def _alert(exc: BaseException) -> None:
        _alert_missing_pyobjc(
            "Свёрнутое окно не развёрнуто: вызов с главного потока недоступен.",
            exc,
        )

    result = run_on_appkit_main_thread(
        _raise_own_macos_windows_now,
        log,
        log,
        schedule_error="Не удалось запланировать разворот окна из Dock",
        on_import_error=_alert,
    )
    return bool(result)


def post_show_window_notification(signal: str, log: _Log) -> bool:
    """Просит уже запущенную копию показать окно. На диск не пишет."""
    try:
        from Foundation import NSDistributedNotificationCenter
    except ImportError as exc:
        log(f"Foundation недоступен, окно уже запущенной копии не поднято: {exc}")
        _alert_missing_pyobjc("Окно уже запущенной копии не поднято.", exc)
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
        _alert_missing_pyobjc("Уже запущенная копия не вышла на передний план.", exc)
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

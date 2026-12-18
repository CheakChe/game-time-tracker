"""
Основной цикл запуска GUI-лаунчера (`main`) и headless самопроверка (`run_self_check`).

Вынесено в `src/launcher/main.py`, чтобы корневой `launcher.pyw` и точка входа
PyInstaller (`packaging/pyinstaller_entry.py`) использовали единую реализацию
без дублирования и без коллизии имени модуля `launcher.pyw` с пакетом `src/launcher`.
"""

from __future__ import annotations

import importlib
import json
import sys
import threading
import time
import traceback
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

from launcher.api import LauncherApi
from launcher.autostart import AUTOSTART_CLI_FLAG
from launcher.config import load_app_settings, load_window_state, save_window_state
from launcher.http_server import start_local_asset_server
from launcher.macos_window import refit_macos_content_window, run_on_appkit_main_thread
from launcher.runtime import (
    APP_DIR,
    APP_ICON_ICO_PATH,
    APP_ICON_PNG_PATH,
    APP_VERSION,
    BASE_DIR,
    BOOT_LOG_PATH,
    BUNDLE_DIR,
    IS_FROZEN,
    UI_DIR,
    UI_HTML_PATH,
    acquire_single_instance,
    apply_win32_window_icon,
    boot_log,
    focus_existing_launcher_window,
    get_webview_storage_dir,
    init_boot_logging,
    is_macos_window_maximized,
    is_win32_window_maximized,
    set_win32_app_id,
    show_fatal_box,
)
from launcher.status_controller import StatusController
from launcher.tray import TrayController
from library.secrets import enable_keychain_backend
from tracker.platform_gate import IS_MACOS, IS_WINDOWS, SUPPORTS_SYSTEM_TRAY, platform_capabilities

__all__ = ["bind_mac_status_on_window_events", "macos_runtime_module_names", "main", "run_self_check", "should_minimize_to_tray"]


def should_minimize_to_tray(
    app_settings: Dict[str, Any],
    *,
    force_quit: bool,
    tray_active: bool,
) -> bool:
    """Определяет, нужно ли свернуть окно в системный трей вместо завершения процесса."""
    if force_quit or not tray_active:
        return False
    return bool(isinstance(app_settings, dict) and app_settings.get("close_to_tray", False))


def macos_runtime_module_names() -> Tuple[str, ...]:
    """Модули PyObjC, без которых macOS молча теряет окно, меню, подъём окна и геймпад.

    `objc` и `PyObjCTools` — пакет pyobjc-core. `Cocoa`, `AppKit` и `Foundation` —
    pyobjc-framework-Cocoa. `WebKit` — pyobjc-framework-WebKit: pywebview импортирует
    его при старте окна, и без него окно не поднимается. Security и Quartz — свои пакеты.
    Список один и для `--self-check`, и для спецификации DMG: сбой `collect_all`
    по любому имени прерывает сборку.
    """
    return ("objc", "PyObjCTools", "Cocoa", "AppKit", "Foundation", "WebKit", "Security", "Quartz")


def _self_check_runtime_modules() -> Tuple[str, ...]:
    """Модули, без которых frozen-сборка не выполняет обещание своей ОС.

    На macOS PyObjC импортируется лениво. Если пакета нет в `.app`, main вызывает
    `_abort_if_macos_runtime_missing` и выходит до учёта. Без модуля Quartz
    `idle_seconds()` вернул бы 0.0, но сессия с этим нулём не пишется. Сбой уже
    загруженного Quartz — бесконечный простой, передний план без геймпада пишется
    как AFK. Без Security связка ключей писала бы секрет открытым текстом, без меню
    повторный запуск не поднимает окно.
    """
    if IS_MACOS:
        return macos_runtime_module_names()
    if IS_WINDOWS:
        return (
            "webview",
            "psutil",
            "numpy",
            "cv2",
            "dxcam",
            "winrt.windows.media.ocr",
            "winrt.windows.graphics.imaging",
            "winrt.windows.storage.streams",
        )
    return ()


def run_self_check(*, check_runtime_deps: Optional[bool] = None) -> int:
    """
    Headless самопроверка собранного приложения (`--self-check`):
    проверяет пути APP_DIR/BUNDLE_DIR, наличие UI, локальный HTTP-сервер с CSP
    и, в frozen-сборке, импорт ключевых runtime-зависимостей без открытия окна.
    На macOS это pyobjc-core, pyobjc-framework-Cocoa, WebKit, Security и Quartz.
    """
    errors: List[str] = []
    report: Dict[str, Any] = {
        "ok": False,
        "version": APP_VERSION,
        "frozen": IS_FROZEN,
        "app_dir": str(APP_DIR),
        "bundle_dir": str(BUNDLE_DIR),
        "ui_dir": str(UI_DIR),
    }

    if not UI_HTML_PATH.is_file():
        errors.append(f"Отсутствует UI_HTML_PATH: {UI_HTML_PATH}")
    if not (UI_DIR / "js" / "app.js").is_file():
        errors.append(f"Отсутствует UI entrypoint: {UI_DIR / 'js' / 'app.js'}")

    should_check_deps = (
        (IS_FROZEN and (IS_WINDOWS or IS_MACOS))
        if check_runtime_deps is None
        else bool(check_runtime_deps)
    )
    if should_check_deps:
        required_modules = _self_check_runtime_modules()
        for mod_name in required_modules:
            try:
                importlib.import_module(mod_name)
            except Exception as exc:
                errors.append(f"Не удалось импортировать {mod_name}: {type(exc).__name__}: {exc}")

    server = None
    try:
        server, port = start_local_asset_server(
            BASE_DIR,
            BASE_DIR / "games",
            ui_dir=UI_DIR,
            bundle_dir=BUNDLE_DIR,
        )
        for path, expected_ct in (
            ("/index.html", "text/html"),
            ("/ui/js/app.js", "text/javascript"),
            ("/ui/css/tokens.css", "text/css"),
            ("/ui/css/base.css", "text/css"),
            ("/ui/css/components.css", "text/css"),
            ("/ui/css/views.css", "text/css"),
            ("/ui/css/modals.css", "text/css"),
            ("/ui/css/utilities.css", "text/css"),
        ):
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as resp:
                resp.read()
                if resp.status != 200:
                    errors.append(f"HTTP {path} вернул статус {resp.status}")
                ct = (resp.headers.get("Content-Type") or "").lower()
                if expected_ct not in ct:
                    errors.append(f"HTTP {path} вернул неожиданный Content-Type: {ct!r}")
                if path == "/index.html" and not resp.headers.get("Content-Security-Policy"):
                    errors.append("HTTP /index.html не содержит заголовок Content-Security-Policy")
    except Exception as exc:
        errors.append(f"Сбой проверки локального HTTP-сервера: {type(exc).__name__}: {exc}")
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()

    report["ok"] = not errors
    report["errors"] = errors
    payload = json.dumps(report, ensure_ascii=False)
    if sys.stdout is not None:
        try:
            print(payload, flush=True)
        except OSError:
            pass
    if errors and sys.stderr is not None:
        try:
            print(payload, file=sys.stderr, flush=True)
        except OSError:
            pass
    return 0 if report["ok"] else 1


def _status_callbacks(
    *,
    win_title: str,
    api: LauncherApi,
    get_window: Callable[[], Any],
    force_quit_event: threading.Event,
    cleanup_once: Callable[[], None],
    win_state: Optional[Dict[str, Any]] = None,
) -> Tuple[Callable[[], None], Callable[[], None], Callable[[], None], Callable[[], bool]]:
    """Колбэки окна и трекинга. Их получает тот контроллер, который реально показывается."""

    def _show_window() -> None:
        win = get_window()
        if win is not None:
            try:
                win.show()
            except Exception as exc:
                boot_log(f"[TRAY] window.show() failed: {exc}")
            # На macOS show() уже делает makeKeyAndOrderFront_ и activateIgnoringOtherApps_.
            # Свёрнутое окно поднимает deminiaturize_ ниже. Cocoa maximize() — это setFrame
            # на весь экран с (0, 0): повторный вызов сдвигает окно и потом пишется в конфиг.
            if IS_WINDOWS:
                want_max = bool(
                    win_state
                    and win_state.get("maximized")
                    and not win_state.get("fullscreen")
                )
                if want_max and hasattr(win, "maximize"):
                    try:
                        win.maximize()
                    except Exception as exc:
                        boot_log(f"[TRAY] window.maximize() failed: {exc}")
        focus_existing_launcher_window(win_title, via_tray=False)

    def _toggle_tracking() -> None:
        if api._tracking_running:
            api.stop_tracking()
        else:
            api.start_tracking()

    def _quit_app() -> None:
        force_quit_event.set()
        win = get_window()
        if win is not None:
            try:
                win.destroy()
                return
            except Exception as exc:
                boot_log(f"[TRAY] window.destroy() failed: {exc}")
        cleanup_once()

    return _show_window, _toggle_tracking, _quit_app, lambda: bool(api._tracking_running)


def _build_tray_controller(
    *,
    win_title: str,
    api: LauncherApi,
    get_window: Callable[[], Any],
    force_quit_event: threading.Event,
    cleanup_once: Callable[[], None],
    win_state: Optional[Dict[str, Any]] = None,
) -> TrayController:
    """Windows-трей с теми же колбэками, что и строка меню macOS."""
    on_show, on_toggle, on_quit, is_running = _status_callbacks(
        win_title=win_title,
        api=api,
        get_window=get_window,
        force_quit_event=force_quit_event,
        cleanup_once=cleanup_once,
        win_state=win_state,
    )
    return TrayController(
        tooltip=win_title,
        ico_path=APP_ICON_ICO_PATH,
        on_show=on_show,
        on_toggle_tracking=on_toggle,
        on_quit=on_quit,
        on_system_shutdown=cleanup_once,
        is_tracking_running=is_running,
    )


def _create_status_controller(
    *,
    win_title: str,
    api: LauncherApi,
    get_window: Callable[[], Any],
    force_quit_event: threading.Event,
    cleanup_once: Callable[[], None],
    win_state: Optional[Dict[str, Any]] = None,
) -> Optional[StatusController]:
    """Один контроллер строки состояния для текущей ОС. Чужие поля не читаются."""
    kwargs = dict(
        win_title=win_title,
        api=api,
        get_window=get_window,
        force_quit_event=force_quit_event,
        cleanup_once=cleanup_once,
        win_state=win_state,
    )
    if SUPPORTS_SYSTEM_TRAY:
        return _build_tray_controller(**kwargs)
    if IS_MACOS:
        from launcher.macos_status import MacStatusController

        on_show, on_toggle, on_quit, is_running = _status_callbacks(**kwargs)
        return MacStatusController(
            on_show=on_show,
            on_toggle_tracking=on_toggle,
            on_quit=on_quit,
            is_tracking_running=is_running,
            icon_path=APP_ICON_PNG_PATH,
        )
    return None


def _window_coord(value: object) -> Optional[int]:
    """Целая координата окна. Cocoa присылает float; bool и мусор не записываются."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = int(round(float(value)))
    if number <= -10000 or number >= 10000:
        return None
    return number


def _attach_window_events(
    *,
    window: Any,
    win_title: str,
    win_state: Dict[str, Any],
    tray: Any,
    force_quit_event: threading.Event,
    cleanup_once: Callable[[], None],
    need_manual_hide: bool,
    need_manual_maximize: bool,
) -> None:
    """Подключает обработчики жизненного цикла и геометрии окна pywebview."""
    pending_hide = bool(need_manual_hide)

    def _on_shown() -> None:
        nonlocal pending_hide
        if not apply_win32_window_icon(win_title):
            def _retry_icon() -> None:
                for _ in range(5):
                    time.sleep(0.25)
                    if apply_win32_window_icon(win_title):
                        break
            threading.Thread(target=_retry_icon, daemon=True).start()
        if pending_hide:
            pending_hide = False
            try:
                window.hide()
            except Exception as exc:
                boot_log(f"window.hide() on autostart failed: {exc}")
            return
        if need_manual_maximize:
            try:
                window.maximize()
            except Exception as exc:
                boot_log(f"window.maximize() failed: {exc}")
            return
        if IS_MACOS:
            _run_geometry(_refit_plain_window)

    def _run_geometry(action: Callable[[], None]) -> None:
        """На macOS кадр читается только с главного потока AppKit.

        pywebview вызывает moved, resized и restored с фонового потока.
        """
        if not IS_MACOS:
            action()
            return
        run_on_appkit_main_thread(action, boot_log)

    def _observed_maximized() -> Optional[bool]:
        """IsZoomed на Windows. На macOS — zoom, fullscreen или кадр setFrame с (0, 0).

        None не затирает сохранённый флаг: так стартовый setFrame не стирает maximized.
        """
        observed = is_win32_window_maximized(win_title)
        if observed is None and IS_MACOS:
            return is_macos_window_maximized()
        return observed

    def _refit_plain_window() -> None:
        if win_state.get("maximized") or bool(getattr(window, "fullscreen", False)):
            return
        refit_macos_content_window(boot_log)

    def _apply_resized(w: object, h: object) -> None:
        is_max = _observed_maximized()
        if is_max is not None:
            win_state["maximized"] = is_max
        win_state["fullscreen"] = bool(getattr(window, "fullscreen", False))
        if win_state["maximized"] or win_state["fullscreen"]:
            return
        if IS_MACOS and refit_macos_content_window(boot_log):
            return
        width = _window_coord(w)
        height = _window_coord(h)
        if width is not None and width >= 1024:
            win_state["width"] = width
        if height is not None and height >= 680:
            win_state["height"] = height

    def _apply_moved(x: object, y: object) -> None:
        is_max = _observed_maximized()
        if is_max is not None:
            win_state["maximized"] = is_max
        if win_state["maximized"] or bool(getattr(window, "fullscreen", False)):
            return
        if IS_MACOS and refit_macos_content_window(boot_log):
            return
        origin_x = _window_coord(x)
        origin_y = _window_coord(y)
        if origin_x is not None and origin_y is not None:
            win_state["x"] = origin_x
            win_state["y"] = origin_y

    def _on_resized(w: int, h: int) -> None:
        _run_geometry(lambda: _apply_resized(w, h))

    def _on_moved(x: int, y: int) -> None:
        _run_geometry(lambda: _apply_moved(x, y))

    # Cocoa шлёт restored и на deminiaturize_, и на выход из полноэкранного режима.
    # Сброс maximized — только когда окно уже вышло из полноэкранного режима или zoom.
    # Пока оно развёрнуто, deminiaturize_ это состояние не меняет.
    # Уменьшение мышью приходит как resized: там же читается кадр setFrame.
    left_fullscreen = False

    def _on_maximized() -> None:
        nonlocal left_fullscreen
        win_state["maximized"] = True
        if IS_MACOS:
            left_fullscreen = True

    def _apply_restored() -> None:
        nonlocal left_fullscreen
        if IS_MACOS:
            if not left_fullscreen:
                return
            # True — окно всё ещё развёрнуто. None — AppKit не ответил, сохранённое не затираем.
            if is_macos_window_maximized() is not False:
                return
            left_fullscreen = False
        win_state["maximized"] = False

    def _on_restored() -> None:
        _run_geometry(_apply_restored)

    def _on_closing() -> bool:
        boot_log("Window closing event fired")
        is_max = _observed_maximized()
        if is_max is not None:
            win_state["maximized"] = is_max
        win_state["fullscreen"] = bool(getattr(window, "fullscreen", False))
        if not win_state["maximized"] and not win_state["fullscreen"]:
            try:
                if getattr(window, "width", 0) >= 1024:
                    win_state["width"] = int(window.width)
                if getattr(window, "height", 0) >= 680:
                    win_state["height"] = int(window.height)
            except (TypeError, ValueError, AttributeError):
                pass
        save_window_state(win_state)

        cur_app = load_app_settings()
        if should_minimize_to_tray(
            cur_app,
            force_quit=force_quit_event.is_set(),
            tray_active=bool(tray is not None and tray.is_active),
        ):
            boot_log("Minimizing window to system tray instead of closing")
            try:
                window.hide()
                return False
            except Exception as exc:
                boot_log(f"window.hide() failed, proceeding with close: {exc}")

        cleanup_once()
        return True

    window.events.shown += _on_shown
    window.events.resized += _on_resized
    window.events.moved += _on_moved
    if hasattr(window.events, "maximized"):
        window.events.maximized += _on_maximized
    if hasattr(window.events, "restored"):
        window.events.restored += _on_restored
    window.events.closing += _on_closing


def _reveal_window_after_menu_failure(window: Any, *, start_hidden: bool) -> None:
    """Скрытый автовход без строки меню иначе нечем открыть."""
    if not start_hidden:
        return
    try:
        window.show()
    except Exception as exc:
        boot_log(f"window.show() после сбоя строки меню: {exc}")


def bind_mac_status_on_window_events(window: Any, tray: Any, *, start_hidden: bool) -> None:
    """Подписывает loaded/shown на создание строки меню.

    Импорт PyObjCTools меню не создаёт: его создаёт `tray.start()` на главном потоке.
    События loaded и shown оба зовут один обработчик, но постановка на главный поток
    выполняется один раз. Если AppHelper не импортировался, пользователь видит диалог,
    а скрытое окно открывается.
    """
    scheduled = False

    def _install() -> None:
        nonlocal scheduled
        if scheduled:
            return
        scheduled = True
        try:
            from PyObjCTools import AppHelper
        except ImportError as exc:
            boot_log(f"PyObjCTools не импортирован, строка меню не создана: {exc}")
            show_fatal_box(
                "Game Time Tracker — строка меню",
                "Строка меню не создана. "
                "Повторный запуск не поднимет окно.\n\n"
                f"Лог: {BOOT_LOG_PATH}",
                once_key="menu-apphelper",
            )
            _reveal_window_after_menu_failure(window, start_hidden=start_hidden)
            return

        def _on_main() -> None:
            ok = tray.start()
            boot_log(f"MacStatusController started={ok}")
            if not ok:
                _reveal_window_after_menu_failure(window, start_hidden=start_hidden)

        try:
            AppHelper.callAfter(_on_main)
        except (OSError, AttributeError, TypeError) as exc:
            boot_log(f"Не удалось поставить строку меню на главный поток: {type(exc).__name__}: {exc}")
            show_fatal_box(
                "Game Time Tracker — строка меню",
                "Строка меню не создана: не удалось передать создание на главный поток.\n\n"
                f"Лог: {BOOT_LOG_PATH}",
                once_key="menu-callafter",
            )
            _reveal_window_after_menu_failure(window, start_hidden=start_hidden)

    events = getattr(window, "events", None)
    for name in ("loaded", "shown"):
        event = getattr(events, name, None)
        if event is not None:
            event += _install


def _abort_if_macos_runtime_missing() -> None:
    """Без прямых модулей PyObjC приложение не стартует молча урезанным."""
    if not IS_MACOS:
        return
    errors: List[str] = []
    for mod_name in macos_runtime_module_names():
        try:
            importlib.import_module(mod_name)
        except Exception as exc:
            errors.append(f"{mod_name}: {type(exc).__name__}: {exc}")
    if not errors:
        return
    for line in errors:
        boot_log(f"Нет компонента запуска: {line}")
    show_fatal_box(
        "Game Time Tracker — не хватает компонентов",
        "Не хватает компонентов для запуска. "
        "Нет строки меню, повторный запуск не поднимает окно, само окно не "
        "поднимается. Игра только с контроллера пишется как AFK.\n\n"
        f"Лог: {BOOT_LOG_PATH}",
        once_key="macos-runtime",
    )
    sys.exit(1)


def main() -> None:
    if IS_MACOS:
        enable_keychain_backend()
    argv = sys.argv[1:]
    if "--self-check" in argv:
        sys.exit(run_self_check())
    launched_from_autostart = AUTOSTART_CLI_FLAG in argv

    init_boot_logging()
    boot_log(f"Entered main() (autostart={launched_from_autostart})")
    _abort_if_macos_runtime_missing()
    boot_log(f"Platform capabilities: {platform_capabilities()}")
    set_win32_app_id("GameTimeTracker.Launcher.1")
    if not acquire_single_instance("Game Time Tracker"):
        boot_log("Another instance is already running — focused existing window and exiting.")
        sys.exit(0)

    webview = None
    webview_err: Optional[str] = None
    try:
        boot_log("Importing webview (pywebview)...")
        import webview as _wv
        webview = _wv
        boot_log(f"Imported webview OK: {getattr(webview, '__file__', '?')}")
    except Exception:
        webview_err = traceback.format_exc()
        boot_log(f"Failed to import webview:\n{webview_err}")

    if webview is None:
        details = webview_err or "Пакет pywebview не установлен (pip install pywebview)."
        show_fatal_box(
            "Game Time Tracker — ошибка pywebview",
            f"Не удалось загрузить pywebview.\n\n{details}\n\nЛог: {BOOT_LOG_PATH}",
        )
        sys.exit(1)

    if not UI_HTML_PATH.is_file():
        show_fatal_box(
            "Game Time Tracker — не найден файл интерфейса",
            f"Файл не найден:\n{UI_HTML_PATH}\n\nПроверьте целостность папки приложения (src/ui/ или _internal/src/ui/).",
        )
        sys.exit(1)

    server = None
    api = None
    tray: Any = None
    window = None
    force_quit_event = threading.Event()
    cleanup_lock = threading.Lock()
    cleaned_up = False

    def _cleanup_once() -> None:
        nonlocal cleaned_up
        with cleanup_lock:
            if cleaned_up:
                return
            cleaned_up = True
        if tray is not None:
            tray.stop()
        if api is not None:
            api._shutdown()
        if server is not None:
            server.shutdown()
            server.server_close()

    try:
        boot_log("Starting local HTTP asset server...")
        server, port = start_local_asset_server(
            BASE_DIR,
            BASE_DIR / "games",
            ui_dir=UI_DIR,
            bundle_dir=BUNDLE_DIR,
        )
        boot_log(f"Asset server listening on http://127.0.0.1:{port}/index.html")

        boot_log("Initializing LauncherApi...")
        api = LauncherApi(BASE_DIR, port, webview_mod=webview)
        boot_log("LauncherApi initialized OK")
        # По умолчанию трекинг не стартует сам; если пользователь ранее включил его вручную,
        # восстанавливаем ручной режим после перезапуска приложения / ОС.
        win_state = load_window_state()
        app_settings = load_app_settings()
        boot_log(f"Loaded window state: {win_state}; app settings: {app_settings}")
        if app_settings.get("manual_tracking_enabled", False):
            restore_res = api._restore_manual_tracking()
            boot_log(
                f"Restored manual tracking on boot: ok={restore_res.get('ok')} "
                f"msg={restore_res.get('message') or restore_res.get('error') or ''}"
            )

        win_title = "Game Time Tracker"
        tray = _create_status_controller(
            win_title=win_title,
            api=api,
            get_window=lambda: window,
            force_quit_event=force_quit_event,
            cleanup_once=_cleanup_once,
            win_state=win_state,
        )
        tray_started = False
        if tray is not None and SUPPORTS_SYSTEM_TRAY:
            tray_started = tray.start()
            boot_log(f"TrayController started={tray_started}")
        elif tray is not None:
            tray_started = True
            boot_log("MacStatusController будет создан после окна Cocoa")
        else:
            boot_log("Строка состояния пропущена: на этой ОС нет трея Windows и меню macOS")

        start_hidden = bool(
            launched_from_autostart
            and app_settings.get("start_minimized_to_tray", False)
            and tray_started
        )
        create_kwargs: Dict[str, Any] = {
            "url": f"http://127.0.0.1:{port}/index.html",
            "js_api": api,
            "width": win_state["width"],
            "height": win_state["height"],
            "min_size": (1024, 680),
            "background_color": "#0f0f13",
            "fullscreen": bool(win_state["fullscreen"]),
        }
        if win_state["x"] is not None and win_state["y"] is not None:
            create_kwargs["x"] = win_state["x"]
            create_kwargs["y"] = win_state["y"]

        need_manual_hide = False
        boot_log(f"Calling webview.create_window (start_hidden={start_hidden})...")
        try:
            window = webview.create_window(
                win_title,
                maximized=bool(win_state["maximized"]) and not bool(win_state["fullscreen"]),
                hidden=start_hidden,
                **create_kwargs,
            )
            need_manual_maximize = False
        except TypeError:
            try:
                window = webview.create_window(
                    win_title,
                    maximized=bool(win_state["maximized"]) and not bool(win_state["fullscreen"]),
                    **create_kwargs,
                )
                need_manual_maximize = False
                need_manual_hide = start_hidden
            except TypeError:
                window = webview.create_window(win_title, **create_kwargs)
                need_manual_maximize = bool(win_state["maximized"]) and not bool(win_state["fullscreen"])
                need_manual_hide = start_hidden
        api._window = window
        boot_log("webview.create_window OK")

        _attach_window_events(
            window=window,
            win_title=win_title,
            win_state=win_state,
            tray=tray,
            force_quit_event=force_quit_event,
            cleanup_once=_cleanup_once,
            need_manual_hide=need_manual_hide,
            need_manual_maximize=need_manual_maximize,
        )
        if IS_MACOS and tray is not None and not SUPPORTS_SYSTEM_TRAY:
            # Скрытый автовход не шлёт shown, пока окно не откроют, а открыть его
            # можно только из строки меню. loaded приходит после загрузки страницы
            # и у скрытого окна тоже.
            bind_mac_status_on_window_events(window, tray, start_hidden=start_hidden)

        boot_log("Calling webview.start(debug=False)...")
        start_kwargs: Dict[str, Any] = {"debug": False}
        if IS_MACOS:
            start_kwargs["gui"] = "cocoa"
        storage_dir = get_webview_storage_dir()
        if storage_dir is not None:
            start_kwargs["storage_path"] = str(storage_dir)
        elif not IS_WINDOWS and APP_ICON_PNG_PATH.exists():
            start_kwargs["icon"] = str(APP_ICON_PNG_PATH)
        try:
            webview.start(**start_kwargs)
        except TypeError:
            webview.start(debug=False)
        boot_log("webview.start() returned normally")
        _cleanup_once()
    except Exception:
        show_fatal_box(
            "Game Time Tracker — ошибка запуска",
            traceback.format_exc() + f"\nПолный лог сохранён в:\n{BOOT_LOG_PATH}",
        )
        _cleanup_once()
        sys.exit(1)

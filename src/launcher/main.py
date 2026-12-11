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
from typing import Any, Dict, List, Optional

from launcher.api import LauncherApi
from launcher.config import load_window_state, save_window_state
from launcher.http_server import start_local_asset_server
from launcher.runtime import (
    APP_DIR,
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
    get_webview_storage_dir,
    init_boot_logging,
    is_win32_window_maximized,
    set_win32_app_id,
    show_fatal_box,
)

__all__ = ["main", "run_self_check"]


def run_self_check(*, check_runtime_deps: Optional[bool] = None) -> int:
    """
    Headless самопроверка собранного приложения (`--self-check`):
    проверяет пути APP_DIR/BUNDLE_DIR, наличие UI, локальный HTTP-сервер с CSP
    и (на Windows) доступность ключевых runtime-зависимостей без открытия окна.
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
        (IS_FROZEN and sys.platform == "win32")
        if check_runtime_deps is None
        else bool(check_runtime_deps)
    )
    if should_check_deps:
        required_modules = (
            "webview",
            "psutil",
            "numpy",
            "cv2",
            "dxcam",
            "winrt.windows.media.ocr",
            "winrt.windows.graphics.imaging",
            "winrt.windows.storage.streams",
        )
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
            ("/ui/styles.css", "text/css"),
        ):
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as resp:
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


def main() -> None:
    if "--self-check" in sys.argv[1:]:
        sys.exit(run_self_check())

    init_boot_logging()
    boot_log("Entered main()")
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

        win_state = load_window_state()
        boot_log(f"Loaded window state: {win_state}")

        win_title = "Game Time Tracker"
        create_kwargs = {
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

        boot_log("Calling webview.create_window...")
        try:
            window = webview.create_window(
                win_title,
                maximized=bool(win_state["maximized"]) and not bool(win_state["fullscreen"]),
                **create_kwargs,
            )
            need_manual_maximize = False
        except TypeError:
            window = webview.create_window(win_title, **create_kwargs)
            need_manual_maximize = bool(win_state["maximized"]) and not bool(win_state["fullscreen"])
        api._window = window
        boot_log("webview.create_window OK")

        def _on_shown():
            if not apply_win32_window_icon(win_title):
                def _retry_icon():
                    for _ in range(5):
                        time.sleep(0.25)
                        if apply_win32_window_icon(win_title):
                            break
                threading.Thread(target=_retry_icon, daemon=True).start()
            if need_manual_maximize:
                try:
                    window.maximize()
                except Exception as e:
                    boot_log(f"window.maximize() failed: {e}")

        def _on_resized(w, h):
            is_max = is_win32_window_maximized(win_title)
            if is_max is not None:
                win_state["maximized"] = is_max
            win_state["fullscreen"] = bool(getattr(window, "fullscreen", False))
            if not win_state["maximized"] and not win_state["fullscreen"]:
                if w and w >= 1024:
                    win_state["width"] = int(w)
                if h and h >= 680:
                    win_state["height"] = int(h)

        def _on_moved(x, y):
            is_max = is_win32_window_maximized(win_title)
            if is_max is not None:
                win_state["maximized"] = is_max
            if not win_state["maximized"] and not bool(getattr(window, "fullscreen", False)):
                if isinstance(x, int) and isinstance(y, int) and x > -10000 and y > -10000:
                    win_state["x"] = x
                    win_state["y"] = y

        def _on_maximized():
            win_state["maximized"] = True

        def _on_restored():
            win_state["maximized"] = False

        def _on_closing():
            boot_log("Window closing event fired")
            is_max = is_win32_window_maximized(win_title)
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
            if api is not None:
                api._shutdown()
            if server is not None:
                server.shutdown()

        window.events.shown += _on_shown
        window.events.resized += _on_resized
        window.events.moved += _on_moved
        if hasattr(window.events, "maximized"):
            window.events.maximized += _on_maximized
        if hasattr(window.events, "restored"):
            window.events.restored += _on_restored
        window.events.closing += _on_closing

        boot_log("Calling webview.start(debug=False)...")
        start_kwargs: Dict[str, Any] = {"debug": False}
        storage_dir = get_webview_storage_dir()
        if storage_dir is not None:
            start_kwargs["storage_path"] = str(storage_dir)
        elif sys.platform != "win32" and APP_ICON_PNG_PATH.exists():
            start_kwargs["icon"] = str(APP_ICON_PNG_PATH)
        try:
            webview.start(**start_kwargs)
        except TypeError:
            webview.start(debug=False)
        boot_log("webview.start() returned normally")
    except Exception:
        show_fatal_box(
            "Game Time Tracker — ошибка запуска",
            traceback.format_exc() + f"\nПолный лог сохранён в:\n{BOOT_LOG_PATH}",
        )
        if api is not None:
            api._shutdown()
        if server is not None:
            server.shutdown()
        sys.exit(1)

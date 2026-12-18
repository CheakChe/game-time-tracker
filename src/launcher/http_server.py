"""
Локальный HTTP-сервер (127.0.0.1:<port>) для отдачи офлайн-UI и кэшированных ассетов.

Безопасность:
- Проверка заголовка Host (только 127.0.0.1:<port> и localhost:<port>).
- Строгий белый список путей:
  - `/`, `/index.html` → `ui/index.html` (Cache-Control: no-cache + Content-Security-Policy);
  - `/ui/*` — статика модульного фронтенда (`.html`, `.css`, `.js`, `.mjs`, `.svg`, `.png`, `.ico`, Cache-Control: no-cache);
  - `/app_icon.png`, `/app_icon.ico` (Cache-Control: public, max-age=86400);
  - `/games/<slug>/assets/*` и `/games/<slug>/assets/achievements/*` (только изображения, Cache-Control: immutable).
- Запрещена отдача `.json`, `.jsonl` и любых файлов вне allowlist; защита от Path Traversal через resolve().relative_to().
- Явная карта Content-Type для .js/.css/.html (на Windows реестр может возвращать text/plain для .js и ломать ES-модули).
"""

from __future__ import annotations

import http.server
import mimetypes
import os
import threading
import urllib.parse
from pathlib import Path
from typing import Dict, Optional, Set, Tuple

from launcher.runtime import (
    APP_ICON_ICO_PATH,
    APP_ICON_PNG_PATH,
    BUNDLE_DIR,
    UI_DIR,
    UI_HTML_PATH,
    boot_log,
)
from library.models import validate_slug
from library.network import INTEGRATION_HEALTH
from tracker.io_utils import has_symlink_in_path
from tracker.platform_gate import IS_MACOS

__all__ = [
    "MAX_STATIC_FILE_BYTES",
    "ALLOWED_GAME_ASSET_EXTS",
    "ALLOWED_UI_ASSET_EXTS",
    "STATIC_MIME_TYPES",
    "UI_CONTENT_SECURITY_POLICY",
    "build_content_security_policy",
    "_start_local_asset_server",
    "start_local_asset_server",
]

MAX_STATIC_FILE_BYTES: int = 32 * 1024 * 1024  # 32 МБ лимит на размер отдаваемого файла
ALLOWED_GAME_ASSET_EXTS: Set[str] = {".jpg", ".jpeg", ".png", ".webp", ".ico"}
ALLOWED_UI_ASSET_EXTS: Set[str] = {".html", ".css", ".js", ".mjs", ".svg", ".png", ".ico"}

STATIC_MIME_TYPES: Dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
}


def build_content_security_policy(*, macos: bool) -> str:
    """CSP для `index.html`.

    `'unsafe-eval'` только на macOS: WKWebView применяет заголовок и к скрипту,
    который pywebview собирает через `new Function`. WebView2 на Windows этот
    заголовок к вставленному мосту не применяет, поэтому там CSP остаётся строгим.
    """
    script_src = "script-src 'self' 'unsafe-eval'" if macos else "script-src 'self'"
    return (
        f"default-src 'self'; {script_src}; img-src 'self' data:; "
        "style-src 'self'; object-src 'none'; "
        "base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
    )


UI_CONTENT_SECURITY_POLICY: str = build_content_security_policy(macos=IS_MACOS)


def _guess_content_type(target: Path) -> str:
    ext = target.suffix.lower()
    if ext in STATIC_MIME_TYPES:
        return STATIC_MIME_TYPES[ext]
    ctype, _ = mimetypes.guess_type(str(target))
    return ctype or "application/octet-stream"


def _resolve_ui_root(base_root: Path, bundle_root: Path, ui_dir: Optional[Path]) -> Path:
    """Определяет каталог статики UI с поддержкой source- и frozen-режима (PyInstaller)."""
    if ui_dir is not None:
        return ui_dir.resolve()
    for cand in (
        base_root / "src" / "ui",
        base_root / "ui",
        bundle_root / "src" / "ui",
        bundle_root / "ui",
        UI_DIR,
    ):
        if cand.is_dir():
            return cand.resolve()
    return (base_root / "src" / "ui").resolve()


def _app_bundle_root(bundle_root: Path) -> Path:
    """Корень `.app`, если каталог бандла лежит внутри него. Иначе сам этот каталог."""
    try:
        current = bundle_root.resolve()
    except OSError:
        return bundle_root
    for candidate in (current, *current.parents):
        if candidate.name.endswith(".app"):
            return candidate
    return current


def _relative_inside(child: Path, parent: Path) -> Optional[Path]:
    """Путь `child` внутри `parent` после resolve. None, если цель снаружи.

    Сравнение без учёта регистра: на Windows `Path.relative_to` различает `D:` и `d:`.
    """
    try:
        child_r = child.resolve()
        parent_r = parent.resolve()
    except OSError:
        return None
    child_key = os.path.normcase(str(child_r))
    parent_key = os.path.normcase(str(parent_r))
    if child_key == parent_key:
        return Path(".")
    try:
        rel = os.path.relpath(child_key, parent_key)
    except ValueError:
        return None
    rel_path = Path(rel)
    if not rel_path.parts or rel_path.parts[0] == ".." or os.path.isabs(rel):
        return None
    try:
        return child_r.relative_to(parent_r)
    except ValueError:
        return Path(rel)


def _follow_bundle_icon_symlink(path: Path, bundle_root: Path) -> Optional[Path]:
    """
    Разворачивает симлинк иконки внутри бандла.

    PyInstaller кладёт файл в `Contents/Resources`, а в `Contents/Frameworks` оставляет
    ссылку `app_icon.png -> ../Resources/app_icon.png`. Ссылка принимается только если
    она сама лежит в каталоге бандла, а цель — обычный файл внутри того же `.app`.
    Цель читается от каталога ссылки, а не через `Path.resolve()` самой ссылки:
    на Windows относительная цель с `/` иначе не находится, и сервер отдаёт запасную иконку.
    """
    try:
        if not path.is_symlink():
            return None
        link_target = path.readlink()
    except OSError:
        return None
    if _relative_inside(path.parent, bundle_root) is None:
        return None
    located = link_target if link_target.is_absolute() else path.parent / link_target
    try:
        resolved = located.resolve(strict=True)
    except OSError:
        return None
    container = _app_bundle_root(bundle_root)
    rel = _relative_inside(resolved, container)
    if rel is None or rel == Path("."):
        return None
    if resolved.is_symlink() or not resolved.is_file():
        return None
    if has_symlink_in_path(rel, stop_at=container):
        return None
    return resolved


def _resolve_icon_asset(
    filename: str,
    base_root: Path,
    bundle_root: Path,
    fallback: Path,
) -> Tuple[Optional[Path], bool]:
    """Ищет иконку. Второй флаг — встретился симлинк, который отдавать нельзя."""
    rejected = False
    candidates = (
        base_root / filename,
        base_root / "assets" / filename,
        bundle_root / filename,
        bundle_root / "assets" / filename,
        fallback,
    )
    seen: Set[Path] = set()
    for cand in candidates:
        try:
            key = cand.absolute()
        except OSError:
            continue
        if key in seen:
            continue
        seen.add(key)
        try:
            is_link = cand.is_symlink()
        except OSError:
            continue
        if is_link:
            followed = _follow_bundle_icon_symlink(cand, bundle_root)
            if followed is not None:
                return followed, False
            rejected = True
            continue
        try:
            if cand.is_file():
                return cand, False
        except OSError:
            continue
    return None, rejected


def start_local_asset_server(
    base_dir: Path,
    games_dir: Path,
    *,
    ui_dir: Optional[Path] = None,
    bundle_dir: Optional[Path] = None,
) -> Tuple[http.server.ThreadingHTTPServer, int]:
    """Поднимает фоновый локальный HTTP-сервер на 127.0.0.1:0 и возвращает (server, port)."""
    base_root = base_dir.resolve()
    games_root = games_dir.resolve()
    bundle_root = (bundle_dir if bundle_dir is not None else BUNDLE_DIR).resolve()
    ui_root = _resolve_ui_root(base_root, bundle_root, ui_dir)

    class LocalHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return  # без лишнего шума в консоли

        def _send_method_not_allowed(self):
            self.send_response(405)
            self.send_header("Allow", "GET, HEAD")
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_POST = _send_method_not_allowed
        do_PUT = _send_method_not_allowed
        do_DELETE = _send_method_not_allowed
        do_PATCH = _send_method_not_allowed
        do_OPTIONS = _send_method_not_allowed

        def do_HEAD(self):
            try:
                self._handle_get(head_only=True)
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                return
            except Exception as e:
                INTEGRATION_HEALTH.record_error(
                    "local_http",
                    "runtime",
                    f"Ошибка локального HTTP-сервера (HEAD): {type(e).__name__}: {e}",
                    context=str(getattr(self, "path", "")),
                )
                boot_log(f"[LocalHandler] HEAD error on {getattr(self, 'path', '')}: {e}")
                try:
                    self.send_error(500)
                except OSError:
                    pass

        def do_GET(self):
            try:
                self._handle_get(head_only=False)
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                return
            except Exception as e:
                INTEGRATION_HEALTH.record_error(
                    "local_http",
                    "runtime",
                    f"Ошибка локального HTTP-сервера: {type(e).__name__}: {e}",
                    context=str(getattr(self, "path", "")),
                )
                boot_log(f"[LocalHandler] GET error on {getattr(self, 'path', '')}: {e}")
                try:
                    self.send_error(500)
                except OSError:
                    pass

        def _handle_get(self, *, head_only: bool = False):
            host = (self.headers.get("Host") or "").strip().lower()
            port = self.server.server_address[1]
            allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
            if not host or host not in allowed_hosts:
                self.send_error(403)
                return

            parsed = urllib.parse.urlparse(self.path)
            rel = urllib.parse.unquote(parsed.path).lstrip("/")
            cache_control = "no-cache"

            def _has_symlink_component(root_dir: Path, raw_rel: str) -> bool:
                return has_symlink_in_path(Path(raw_rel), stop_at=root_dir)

            def _icon_has_symlink(target_path: Path) -> bool:
                for root in (base_root, bundle_root):
                    try:
                        rel_icon = target_path.relative_to(root)
                    except ValueError:
                        continue
                    return has_symlink_in_path(rel_icon, stop_at=root)
                return target_path.is_symlink()

            if rel in ("", "index.html"):
                cand_ui_index = ui_root / "index.html"
                target = cand_ui_index if cand_ui_index.is_file() else UI_HTML_PATH
                if target.is_symlink() or _icon_has_symlink(target):
                    self.send_error(403)
                    return
            elif rel in ("app_icon.png", "app_icon.ico"):
                icon_name = "app_icon.png" if rel == "app_icon.png" else "app_icon.ico"
                icon_fallback = APP_ICON_PNG_PATH if rel == "app_icon.png" else APP_ICON_ICO_PATH
                target, rejected_link = _resolve_icon_asset(
                    icon_name, base_root, bundle_root, icon_fallback
                )
                if target is None:
                    self.send_error(403 if rejected_link else 404)
                    return
                if _icon_has_symlink(target):
                    self.send_error(403)
                    return
                cache_control = "public, max-age=86400"
            elif rel.startswith("ui/"):
                raw_sub = rel[3:]
                if _has_symlink_component(ui_root, raw_sub):
                    self.send_error(403)
                    return
                cand = (ui_root / raw_sub).resolve()
                try:
                    cand.relative_to(ui_root)
                except ValueError:
                    self.send_error(403)
                    return
                if cand.suffix.lower() not in ALLOWED_UI_ASSET_EXTS:
                    self.send_error(403)
                    return
                target = cand
                cache_control = "no-cache"
            elif rel.startswith("games/"):
                raw_sub = rel[6:]
                if _has_symlink_component(games_root, raw_sub):
                    self.send_error(403)
                    return
                cand = (games_root / raw_sub).resolve()
                try:
                    rel_parts = cand.relative_to(games_root).parts
                except ValueError:
                    self.send_error(403)
                    return
                if not rel_parts:
                    self.send_error(403)
                    return
                try:
                    validate_slug(rel_parts[0])
                except ValueError:
                    self.send_error(403)
                    return
                is_game_asset = len(rel_parts) == 3 and rel_parts[1] == "assets"
                is_ach_icon = len(rel_parts) == 4 and rel_parts[1] == "assets" and rel_parts[2] == "achievements"
                if not (is_game_asset or is_ach_icon) or cand.suffix.lower() not in ALLOWED_GAME_ASSET_EXTS:
                    self.send_error(403)
                    return
                target = cand
                cache_control = "public, max-age=31536000, immutable"
            else:
                self.send_error(404)
                return

            if target.is_symlink():
                self.send_error(403)
                return
            if not target.exists() or not target.is_file():
                self.send_error(404)
                return

            try:
                file_size = target.stat().st_size
            except OSError:
                self.send_error(404)
                return
            if file_size > MAX_STATIC_FILE_BYTES:
                self.send_error(413)
                return

            self.send_response(200)
            self.send_header("Content-Type", _guess_content_type(target))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            if target.suffix.lower() == ".html":
                self.send_header("Content-Security-Policy", UI_CONTENT_SECURITY_POLICY)
            self.send_header("Cache-Control", cache_control)
            self.send_header("Content-Length", str(file_size))
            self.end_headers()
            if not head_only:
                sent = 0
                with target.open("rb") as fh:
                    while sent < file_size:
                        chunk = fh.read(min(65536, file_size - sent))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        sent += len(chunk)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), LocalHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server, port


_start_local_asset_server = start_local_asset_server

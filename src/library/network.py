"""Сетевой транспорт, политика сети, мониторинг HTTP и здоровье интеграций (слой library)."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from tracker.capture import set_health_reporter
from tracker.io_utils import atomic_write_bytes

__all__ = [
    "sanitize_url_for_log",
    "sanitize_headers_for_log",
    "_classify_net_source",
    "NetworkMonitor",
    "NET_MONITOR",
    "INTEGRATION_SPECS",
    "_infer_integration_from_url",
    "IntegrationHealthTracker",
    "INTEGRATION_HEALTH",
    "_dxgi_ocr_health_bridge",
    "ALL_ONLINE_SOURCES",
    "_NETWORK_POLICY_LOCK",
    "_NETWORK_POLICY",
    "get_network_policy",
    "set_network_policy",
    "get_ra_api_key",
    "is_offline_mode",
    "is_source_enabled",
    "_HTTP_HEADERS",
    "_APP_USER_AGENT",
    "looks_like_cloudflare_html",
    "is_safe_remote_image_url",
    "_policy_source_for_url",
    "_monitored_urlopen",
    "_http_get_json",
    "_http_post_json",
    "_http_download_bytes",
    "_get_image_dimensions",
    "_detect_image_ext",
    "_http_download_file",
    "_download_best_image",
]

_SENSITIVE_QUERY_KEYS = frozenset({
    "y",
    "key",
    "api_key",
    "apikey",
    "token",
    "access_token",
    "refresh_token",
    "secret",
    "auth",
    "password",
    "passwd",
})

_SENSITIVE_HEADER_KEYS = frozenset({
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    "x-api-key",
    "x-auth-token",
})

_SENSITIVE_QUERY_RE = re.compile(
    r"([?&](?:y|key|api_key|apikey|token|access_token|refresh_token|secret|auth|password|passwd)=)[^&#]*",
    re.IGNORECASE,
)


def sanitize_url_for_log(url: str) -> str:
    """Маскирует секретные query-параметры (например, ra_api_key в ?y=...) перед логированием."""
    raw = str(url or "")
    if not raw or ("?" not in raw and "&" not in raw):
        return raw
    try:
        parts = urllib.parse.urlsplit(raw)
        if not parts.query:
            return raw
        pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        changed = False
        cleaned: List[Tuple[str, str]] = []
        for k, v in pairs:
            if k.strip().lower() in _SENSITIVE_QUERY_KEYS and v:
                cleaned.append((k, "***"))
                changed = True
            else:
                cleaned.append((k, v))
        if not changed:
            return raw
        new_query = urllib.parse.urlencode(cleaned, safe="*")
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))
    except ValueError:
        return _SENSITIVE_QUERY_RE.sub(r"\1***", raw)


def sanitize_headers_for_log(headers: Optional[Dict[str, str]]) -> Dict[str, str]:
    """Маскирует чувствительные HTTP-заголовки перед записью в NetworkMonitor."""
    if not headers:
        return {}
    out: Dict[str, str] = {}
    for k, v in headers.items():
        ks = str(k)
        if ks.strip().lower() in _SENSITIVE_HEADER_KEYS:
            out[ks] = "***"
        else:
            out[ks] = str(v)
    return out


def _classify_net_source(url: str, content_type: str = "") -> str:
    low = (url or "").lower()
    if "steamstatic.com" in low or any(low.split("?")[0].endswith(ext) for ext in (".jpg", ".jpeg", ".png", ".webp")):
        if "steam" in low:
            return "Steam (img)"
        if "epic" in low:
            return "Epic (img)"
        if "gog" in low:
            return "GOG (img)"
        return "Image"
    if "steampowered.com" in low or "steamcommunity.com" in low:
        return "Steam"
    if "epicgames.com" in low:
        return "Epic"
    if "gog.com" in low:
        return "GOG"
    if "wikipedia.org" in low:
        return "Wikipedia"
    if "howlongtobeat.com" in low:
        return "HLTB"
    if "retroachievements.org" in low:
        return "RetroAchievements"
    if "image/" in (content_type or "").lower():
        return "Image"
    return "Other"


class NetworkMonitor:
    """
    In-memory монитор исходящих HTTP-запросов (выключен по умолчанию).
    Включается пользователем через Dev-раздел (Alt+F9) и живёт до перезапуска или отключения тоггла.
    """

    def __init__(self, maxlen: int = 500):
        self._lock = threading.Lock()
        self._enabled: bool = False
        self._seq: int = 0
        self._entries: deque = deque(maxlen=maxlen)

    @property
    def enabled(self) -> bool:
        return self._enabled

    def set_enabled(self, flag: bool) -> bool:
        with self._lock:
            self._enabled = bool(flag)
            return self._enabled

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def record(
        self,
        *,
        method: str,
        url: str,
        status: int,
        duration_ms: float,
        resp_bytes: int,
        content_type: str = "",
        error: str = "",
        req_headers: Optional[Dict[str, str]] = None,
        req_body_preview: str = "",
        resp_preview: str = "",
    ) -> None:
        if not self._enabled:
            return
        safe_url = sanitize_url_for_log(url)
        safe_headers = sanitize_headers_for_log(req_headers)
        parsed = urllib.parse.urlparse(safe_url)
        host = parsed.netloc or ""
        source = _classify_net_source(safe_url, content_type)
        with self._lock:
            if not self._enabled:
                return
            self._seq += 1
            self._entries.append({
                "id": self._seq,
                "ts": datetime.now().strftime("%H:%M:%S.%f")[:-3],
                "method": method.upper(),
                "url": safe_url,
                "host": host,
                "source": source,
                "status": int(status),
                "ok": 200 <= int(status) < 400 and not error,
                "duration_ms": round(duration_ms, 1),
                "bytes": int(resp_bytes),
                "content_type": (content_type or "").split(";")[0].strip(),
                "error": error,
                "req_headers": safe_headers,
                "req_body_preview": req_body_preview[:500],
                "resp_preview": resp_preview[:800],
            })

    def snapshot(self) -> Dict:
        with self._lock:
            enabled = self._enabled
            entries = list(self._entries)
        entries.reverse()  # новые сверху
        return {"enabled": enabled, "entries": entries}


NET_MONITOR = NetworkMonitor(maxlen=500)


INTEGRATION_SPECS: Dict[str, Tuple[str, str]] = {
    "steam_store": ("Steam Store & CDN", "network"),
    "steam_ach_web": ("Steam Community (ачивки)", "network"),
    "steam_ach_cdn": ("Steam CDN (иконки ачивок)", "network"),
    "epic_graphql": ("Epic Games GraphQL", "network"),
    "epic_ach_web": ("Epic Games (страницы ачивок)", "network"),
    "gog_api": ("GOG Catalog / Store API", "network"),
    "hltb": ("HowLongToBeat", "network"),
    "pcgamingwiki": ("PCGamingWiki", "network"),
    "wikidata_wiki": ("Wikidata / Wikipedia", "network"),
    "retroachievements": ("RetroAchievements", "network"),
    "steam_local": ("Steam локально (VDF / ACF / .bin)", "local"),
    "epic_local": ("Epic локально (Manifests / catcache)", "local"),
    "gog_local": ("GOG Galaxy БД (SQLite)", "local"),
    "win_registry": ("Реестр Windows / PE-версия", "local"),
    "dxgi_ocr": ("Захват экрана (DXGI) и WinRT OCR", "local"),
    "local_http": ("Локальный HTTP-сервер UI", "local"),
}


def _infer_integration_from_url(url: str) -> str:
    low = (url or "").lower()
    if "store.steampowered.com" in low or "library_hero" in low or "library_600x900" in low or "/store_item_assets/" in low:
        return "steam_store"
    if "steamcommunity.com" in low or "is_teamuserstats" in low or "isteamuserstats" in low:
        return "steam_ach_web"
    if "community_assets/images/apps" in low or "steamcommunity/public/images/apps" in low:
        return "steam_ach_cdn"
    if "steamstatic.com" in low or "akamaihd.net" in low:
        return "steam_store"
    if "epicgames.com" in low:
        return "epic_ach_web" if "/achievements/" in low else "epic_graphql"
    if "gog.com" in low or "gog-statics.com" in low:
        return "gog_api"
    if "howlongtobeat.com" in low:
        return "hltb"
    if "pcgamingwiki.com" in low:
        return "pcgamingwiki"
    if "wikidata.org" in low or "wikipedia.org" in low:
        return "wikidata_wiki"
    if "retroachievements.org" in low:
        return "retroachievements"
    return "steam_store"


class IntegrationHealthTracker:
    """
    Постоянный диагностический трекер сбоев внешних интеграций (сетевых и локальных).
    Пишет подробные ошибки в integration_errors.log (с ротацией) и держит кольцевой буфер для UI.
    """

    def __init__(self, maxlen: int = 150):
        self._lock = threading.Lock()
        self._file_lock = threading.Lock()
        self._seq: int = 0
        self._recent_errors: deque = deque(maxlen=maxlen)
        default_root = (
            Path(sys.executable).resolve().parent
            if getattr(sys, "frozen", False)
            else Path(__file__).resolve().parent.parent.parent
        )
        self._log_path: Path = default_root / "logs" / "integration_errors.log"
        self._stats: Dict[str, Dict] = {
            k: {
                "ok_count": 0,
                "error_count": 0,
                "consecutive_errors": 0,
                "last_ok_ts": "",
                "last_error_ts": "",
                "last_error": "",
                "last_category": "",
                "last_context": "",
            }
            for k in INTEGRATION_SPECS
        }

    def set_log_path(self, path: Path) -> None:
        with self._lock:
            self._log_path = Path(path)

    @property
    def log_path(self) -> Path:
        with self._lock:
            return self._log_path

    def _append_file_log(self, line: str) -> None:
        with self._file_lock:
            try:
                lp = self.log_path
                lp.parent.mkdir(parents=True, exist_ok=True)
                if lp.exists() and lp.stat().st_size > 1_048_576:
                    bak = lp.with_suffix(".log.1")
                    try:
                        os.replace(lp, bak)
                    except OSError:
                        pass
                with lp.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            except OSError:
                pass

    def _ensure_key(self, key: str) -> str:
        return key if key in self._stats else "steam_store"

    def record_ok(self, integration: str, context: str = "") -> None:
        key = self._ensure_key(integration)
        ts = datetime.now().strftime("%H:%M:%S")
        with self._lock:
            st = self._stats[key]
            st["ok_count"] += 1
            st["consecutive_errors"] = 0
            st["last_ok_ts"] = ts

    def record_error(
        self,
        integration: str,
        category: str,
        message: str,
        *,
        context: str = "",
        detail: str = "",
    ) -> None:
        key = self._ensure_key(integration)
        label = INTEGRATION_SPECS[key][0]
        now_dt = datetime.now()
        ts_short = now_dt.strftime("%H:%M:%S.%f")[:-3]
        ts_full = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        msg_clean = sanitize_url_for_log(str(message or "Неизвестная ошибка")).strip()[:300]
        ctx_clean = sanitize_url_for_log(str(context or "")).strip()[:260]
        det_clean = str(detail or "").strip()[:500]
        cat_clean = str(category or "error").strip()

        with self._lock:
            self._seq += 1
            st = self._stats[key]
            st["error_count"] += 1
            st["consecutive_errors"] += 1
            st["last_error_ts"] = ts_short
            st["last_error"] = msg_clean
            st["last_category"] = cat_clean
            st["last_context"] = ctx_clean
            self._recent_errors.append({
                "id": self._seq,
                "ts": ts_short,
                "integration": key,
                "label": label,
                "group": INTEGRATION_SPECS[key][1],
                "category": cat_clean,
                "message": msg_clean,
                "context": ctx_clean,
                "detail": det_clean,
            })

        log_line = f"[{ts_full}] [{key}] [{cat_clean}] {msg_clean}"
        if ctx_clean:
            log_line += f" | ctx={ctx_clean}"
        if det_clean:
            log_line += f" | detail={det_clean.replace(chr(10), ' ')}"
        self._append_file_log(log_line)

    def clear(self) -> None:
        with self._lock:
            self._recent_errors.clear()
            for st in self._stats.values():
                st["error_count"] = 0
                st["consecutive_errors"] = 0
                st["last_error_ts"] = ""
                st["last_error"] = ""
                st["last_category"] = ""
                st["last_context"] = ""

    def quick_counts(self) -> Tuple[int, str]:
        with self._lock:
            tot_err = sum(int(st["error_count"]) for st in self._stats.values())
            has_active = any(int(st["consecutive_errors"]) > 0 for st in self._stats.values())
            if has_active:
                overall = "error"
            elif tot_err > 0:
                overall = "degraded"
            else:
                overall = "ok"
            return tot_err, overall

    def get_summary(self) -> Dict:
        with self._lock:
            items: List[Dict] = []
            tot_err = 0
            has_active = False
            for key, (label, group) in INTEGRATION_SPECS.items():
                st = self._stats[key]
                err_c = int(st["error_count"])
                ok_c = int(st["ok_count"])
                cons = int(st["consecutive_errors"])
                tot_err += err_c
                if cons > 0:
                    status = "error"
                    has_active = True
                elif err_c > 0:
                    status = "warning"
                elif ok_c > 0:
                    status = "ok"
                else:
                    status = "idle"
                items.append({
                    "key": key,
                    "label": label,
                    "group": group,
                    "status": status,
                    "ok_count": ok_c,
                    "error_count": err_c,
                    "consecutive_errors": cons,
                    "last_ok_ts": st["last_ok_ts"],
                    "last_error_ts": st["last_error_ts"],
                    "last_error": st["last_error"],
                    "last_category": st["last_category"],
                    "last_context": st["last_context"],
                })
            recent = list(self._recent_errors)
            recent.reverse()
            overall = "error" if has_active else ("degraded" if tot_err > 0 else "ok")
            return {
                "overall": overall,
                "total_errors": tot_err,
                "log_path": str(self._log_path),
                "integrations": items,
                "recent_errors": recent[:60],
            }


INTEGRATION_HEALTH = IntegrationHealthTracker(maxlen=150)


def _dxgi_ocr_health_bridge(ok: bool, message: str = "", context: str = "") -> None:
    if ok:
        INTEGRATION_HEALTH.record_ok("dxgi_ocr", context)
    else:
        INTEGRATION_HEALTH.record_error("dxgi_ocr", "runtime", message, context=context)


set_health_reporter(_dxgi_ocr_health_bridge)


ALL_ONLINE_SOURCES = ("steam", "epic", "gog", "wikipedia", "wikidata", "pcgamingwiki", "hltb")
_NETWORK_POLICY_LOCK = threading.Lock()
_NETWORK_POLICY: Dict = {
    "offline_mode": False,
    "enabled_sources": {k: True for k in ALL_ONLINE_SOURCES},
    "ra_api_key": "",
}


def _snapshot_network_policy_unlocked() -> Dict:
    return {
        "offline_mode": bool(_NETWORK_POLICY.get("offline_mode", False)),
        "enabled_sources": {
            k: bool((_NETWORK_POLICY.get("enabled_sources") or {}).get(k, True))
            for k in ALL_ONLINE_SOURCES
        },
        "ra_api_key": str(_NETWORK_POLICY.get("ra_api_key") or ""),
    }


def get_network_policy() -> Dict:
    with _NETWORK_POLICY_LOCK:
        return _snapshot_network_policy_unlocked()


def set_network_policy(
    offline_mode: Optional[bool] = None,
    enabled_sources: Optional[Dict[str, bool]] = None,
    ra_api_key: Optional[str] = None,
) -> Dict:
    with _NETWORK_POLICY_LOCK:
        if offline_mode is not None:
            _NETWORK_POLICY["offline_mode"] = bool(offline_mode)
        if isinstance(enabled_sources, dict):
            cur = dict(_NETWORK_POLICY.get("enabled_sources") or {})
            for k in ALL_ONLINE_SOURCES:
                if k in enabled_sources:
                    cur[k] = bool(enabled_sources[k])
            _NETWORK_POLICY["enabled_sources"] = cur
        if ra_api_key is not None:
            _NETWORK_POLICY["ra_api_key"] = str(ra_api_key).strip()
        return _snapshot_network_policy_unlocked()


def get_ra_api_key() -> str:
    with _NETWORK_POLICY_LOCK:
        return str(_NETWORK_POLICY.get("ra_api_key") or "").strip()


def is_offline_mode() -> bool:
    with _NETWORK_POLICY_LOCK:
        return bool(_NETWORK_POLICY.get("offline_mode", False))


def is_source_enabled(source_key: str) -> bool:
    key = str(source_key or "").strip().lower()
    with _NETWORK_POLICY_LOCK:
        if _NETWORK_POLICY.get("offline_mode", False):
            return False
        if key not in ALL_ONLINE_SOURCES:
            return True
        return bool((_NETWORK_POLICY.get("enabled_sources") or {}).get(key, True))


_HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    ),
}

_APP_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) GameTimeTracker/1.0"


def _monitored_urlopen(
    req: urllib.request.Request,
    timeout: float = 8.0,
    req_body_preview: str = "",
    integration: str = "",
    suppress_health_error: bool = False,
) -> Tuple[Optional[bytes], int, str, str]:
    """
    Выполняет HTTP-запрос и (если включён NET_MONITOR) записывает телеметрию с маскированием секретов.
    Возвращает (raw_bytes_or_None, status_code, content_type, error_str).
    """
    raw_url = req.full_url
    safe_url = sanitize_url_for_log(raw_url)
    method = req.get_method()
    hdrs = sanitize_headers_for_log(dict(req.header_items())) if NET_MONITOR.enabled else {}
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            ctype = str(resp.headers.get("Content-Type") or "") if getattr(resp, "headers", None) else ""
            raw = resp.read()
            dur_ms = (time.monotonic() - t0) * 1000.0
            if NET_MONITOR.enabled:
                if "image/" in ctype.lower():
                    w, h = _get_image_dimensions(raw)
                    preview = f"[image {w}x{h}, {len(raw)} bytes]" if w else f"[binary image, {len(raw)} bytes]"
                else:
                    preview = raw[:800].decode("utf-8", errors="replace")
                NET_MONITOR.record(
                    method=method,
                    url=safe_url,
                    status=status,
                    duration_ms=dur_ms,
                    resp_bytes=len(raw),
                    content_type=ctype,
                    req_headers=hdrs,
                    req_body_preview=req_body_preview,
                    resp_preview=preview,
                )
            if not suppress_health_error:
                INTEGRATION_HEALTH.record_ok(integration or _infer_integration_from_url(safe_url), safe_url)
            return raw, status, ctype, ""
    except urllib.error.HTTPError as e:
        dur_ms = (time.monotonic() - t0) * 1000.0
        err_body = ""
        try:
            err_body = e.read()[:500].decode("utf-8", errors="replace")
        except (OSError, ValueError):
            pass
        err_msg = f"HTTP {e.code}: {e.reason}"
        if NET_MONITOR.enabled:
            NET_MONITOR.record(
                method=method,
                url=safe_url,
                status=int(e.code or 0),
                duration_ms=dur_ms,
                resp_bytes=len(err_body.encode("utf-8", errors="ignore")),
                error=err_msg,
                req_headers=hdrs,
                req_body_preview=req_body_preview,
                resp_preview=err_body,
            )
        if not suppress_health_error:
            INTEGRATION_HEALTH.record_error(
                integration or _infer_integration_from_url(safe_url),
                "http_error",
                err_msg,
                context=safe_url,
                detail=err_body[:300],
            )
        return None, int(e.code or 0), "", err_msg
    except Exception as e:
        dur_ms = (time.monotonic() - t0) * 1000.0
        err_msg = sanitize_url_for_log(f"{type(e).__name__}: {e}")
        if NET_MONITOR.enabled:
            NET_MONITOR.record(
                method=method,
                url=safe_url,
                status=0,
                duration_ms=dur_ms,
                resp_bytes=0,
                error=err_msg,
                req_headers=hdrs,
                req_body_preview=req_body_preview,
            )
        if not suppress_health_error:
            cat = "timeout" if ("timed out" in str(e).lower() or isinstance(e, TimeoutError)) else "network"
            INTEGRATION_HEALTH.record_error(
                integration or _infer_integration_from_url(safe_url),
                cat,
                err_msg,
                context=safe_url,
            )
        return None, 0, "", err_msg


def _http_request_json(
    url: str,
    *,
    method: str = "GET",
    payload: Optional[Dict] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 8.0,
    suppress_health_error: bool = False,
) -> Optional[Dict]:
    """Единый JSON-клиент поверх _monitored_urlopen с диагностикой parse_error."""
    if method.upper() == "POST":
        hdrs = {
            "User-Agent": _HTTP_HEADERS["User-Agent"],
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if headers:
            hdrs.update(headers)
        body_str = json.dumps(payload if payload is not None else {}, ensure_ascii=False)
        req = urllib.request.Request(url, data=body_str.encode("utf-8"), headers=hdrs, method="POST")
        req_preview = body_str[:500]
        err_prefix = "Невалидный JSON в POST-ответе"
    else:
        hdrs = {"User-Agent": _APP_USER_AGENT}
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(url, headers=hdrs)
        req_preview = ""
        err_prefix = "Невалидный JSON в ответе"

    raw, status, _, _ = _monitored_urlopen(
        req,
        timeout=timeout,
        req_body_preview=req_preview,
        suppress_health_error=suppress_health_error,
    )
    if not raw or status >= 400:
        return None
    try:
        return json.loads(raw.decode("utf-8", errors="ignore"))
    except (json.JSONDecodeError, ValueError) as e:
        safe_url = sanitize_url_for_log(url)
        INTEGRATION_HEALTH.record_error(
            _infer_integration_from_url(safe_url),
            "parse_error",
            f"{err_prefix}: {e}",
            context=safe_url,
            detail=raw[:220].decode("utf-8", errors="replace"),
        )
        return None


def _http_get_json(url: str, timeout: float = 8.0) -> Optional[Dict]:
    return _http_request_json(url, method="GET", timeout=timeout)


def _http_post_json(
    url: str,
    payload: Dict,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 8.0,
    suppress_health_error: bool = False,
) -> Optional[Dict]:
    return _http_request_json(
        url,
        method="POST",
        payload=payload,
        headers=headers,
        timeout=timeout,
        suppress_health_error=suppress_health_error,
    )


def _http_download_bytes(url: str, timeout: float = 10.0, suppress_health_error: bool = False) -> Optional[bytes]:
    req = urllib.request.Request(url, headers={"User-Agent": _APP_USER_AGENT})
    data, status, _, _ = _monitored_urlopen(req, timeout=timeout, suppress_health_error=suppress_health_error)
    if not data or status != 200 or len(data) < 1024:
        return None
    return data


def _get_image_dimensions(data: bytes) -> Tuple[int, int]:
    """Определяет (width, height) изображения (PNG / JPEG / WebP) без сторонних зависимостей."""
    if not data or len(data) < 24:
        return 0, 0
    # PNG
    if data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        w = int.from_bytes(data[16:20], "big")
        h = int.from_bytes(data[20:24], "big")
        return w, h
    # WebP
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        chunk = data[12:16]
        if chunk == b"VP8X" and len(data) >= 30:
            w = 1 + int.from_bytes(data[24:27], "little")
            h = 1 + int.from_bytes(data[27:30], "little")
            return w, h
        if chunk == b"VP8 " and len(data) >= 30:
            w = int.from_bytes(data[26:28], "little") & 0x3FFF
            h = int.from_bytes(data[28:30], "little") & 0x3FFF
            return w, h
        if chunk == b"VP8L" and len(data) >= 25:
            bits = int.from_bytes(data[21:25], "little")
            w = (bits & 0x3FFF) + 1
            h = ((bits >> 14) & 0x3FFF) + 1
            return w, h
    # JPEG
    if data[:2] == b"\xff\xd8":
        i = 2
        n = len(data)
        while i + 4 < n:
            if data[i] != 0xFF:
                i += 1
                continue
            while i < n and data[i] == 0xFF:
                i += 1
            if i >= n:
                break
            marker = data[i]
            i += 1
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                continue
            if i + 2 > n:
                break
            seg_len = int.from_bytes(data[i:i + 2], "big")
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                if i + 7 <= n:
                    h = int.from_bytes(data[i + 3:i + 5], "big")
                    w = int.from_bytes(data[i + 5:i + 7], "big")
                    return w, h
                break
            if seg_len < 2:
                break
            i += seg_len
    return 0, 0


def _detect_image_ext(data: bytes, strict: bool = False) -> Optional[str]:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    return None if strict else ".jpg"


def looks_like_cloudflare_html(raw_text: str) -> bool:
    """Распознаёт HTML-страницу заглушки/защиты Cloudflare вместо реального контента."""
    low = (raw_text or "").lower()
    if "cf-browser-verification" in low or "challenge-platform" in low or "attention required! | cloudflare" in low:
        return True
    if ("just a moment" in low or "cf-chl" in low) and ("cloudflare" in low or "cf-ray" in low or "cf-chl" in low or "_cf_chl" in low):
        return True
    return False


def is_safe_remote_image_url(url: str) -> bool:
    """Проверяет, что URL изображения ведёт на публичный HTTP(S)-хост (защита от SSRF на localhost/private IP)."""
    raw = str(url or "").strip()
    if not raw or any(ch in raw for ch in ("\r", "\n", "\x00")):
        return False
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        return False
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            return False
    except ValueError:
        if "." not in host:
            return False
    return True


def _policy_source_for_url(url: str) -> str:
    """Определяет ключ источника политики сети (ALL_ONLINE_SOURCES) по URL, либо пустую строку."""
    low = (url or "").lower()
    if "steampowered.com" in low or "steamcommunity.com" in low or "steamstatic.com" in low or "steamcdn-a.akamaihd.net" in low:
        return "steam"
    if "epicgames.com" in low:
        return "epic"
    if "gog.com" in low or "gog-statics.com" in low:
        return "gog"
    if "howlongtobeat.com" in low:
        return "hltb"
    if "pcgamingwiki.com" in low:
        return "pcgamingwiki"
    if "wikidata.org" in low:
        return "wikidata"
    if "wikipedia.org" in low:
        return "wikipedia"
    return ""


def _http_download_file(url: str, dest: Path, timeout: float = 10.0) -> bool:
    data = _http_download_bytes(url, timeout=timeout)
    if not data:
        return False
    atomic_write_bytes(dest, data)
    return True


def _download_best_image(urls: List[str], dest_stem: Path, min_width: int = 800) -> Optional[Path]:
    """
    Перебирает кандидатов URL и выбирает первую картинку шириной >= min_width.
    Если ни одна не достигает min_width, сохраняет самую широкую из скачанных.
    Промежуточные 404 не логируются как ошибки, если один из следующих кандидатов скачался.
    """
    if is_offline_mode():
        return None
    seen: List[str] = []
    seen_set = set()
    best_data: Optional[bytes] = None
    best_url = ""
    best_w = -1

    for raw_url in urls:
        url = (raw_url or "").strip()
        if not url or url in seen_set:
            continue
        seen_set.add(url)
        seen.append(url)
        data = _http_download_bytes(url, suppress_health_error=True)
        if not data:
            continue
        w, _h = _get_image_dimensions(data)
        if w >= min_width:
            ext = _detect_image_ext(data)
            out_path = dest_stem.with_suffix(ext)
            atomic_write_bytes(out_path, data)
            INTEGRATION_HEALTH.record_ok(_infer_integration_from_url(url), sanitize_url_for_log(url))
            return out_path
        if w > best_w or best_data is None:
            best_w = w
            best_data = data
            best_url = url

    if best_data is not None:
        ext = _detect_image_ext(best_data)
        out_path = dest_stem.with_suffix(ext)
        atomic_write_bytes(out_path, best_data)
        INTEGRATION_HEALTH.record_ok(_infer_integration_from_url(best_url), sanitize_url_for_log(best_url))
        return out_path

    if seen:
        safe_first = sanitize_url_for_log(seen[0])
        INTEGRATION_HEALTH.record_error(
            _infer_integration_from_url(safe_first),
            "http_error",
            f"Не удалось скачать ни один из {len(seen)} вариантов изображения",
            context=safe_first,
        )
    return None

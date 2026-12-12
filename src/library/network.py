"""Сетевой транспорт, политика сети и единые HTTP-клиенты (слой library)."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from tracker.io_utils import atomic_write_bytes, loads_json_bounded
from .health import (
    INTEGRATION_HEALTH,
    INTEGRATION_SPECS,
    NET_MONITOR,
    IntegrationHealthTracker,
    NetworkMonitor,
    _classify_net_source,
    _dxgi_ocr_health_bridge,
    _infer_integration_from_url,
    sanitize_headers_for_log,
    sanitize_url_for_log,
)
from .media import (
    _detect_image_ext,
    _get_image_dimensions,
    is_safe_public_http_url,
    is_safe_remote_image_url,
    looks_like_cloudflare_html,
)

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
    "build_http_headers",
    "_http_get_text",
    "looks_like_cloudflare_html",
    "HTTP_MAX_RESPONSE_BYTES",
    "HTTP_MAX_IMAGE_BYTES",
    "MAX_HTTP_REDIRECTS",
    "_SafeRedirectHandler",
    "is_safe_public_http_url",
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


ALL_ONLINE_SOURCES = ("steam", "epic", "gog", "wikipedia", "wikidata", "pcgamingwiki", "hltb", "retroachievements")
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

_RETRYABLE_HTTP_STATUSES = frozenset({429, 502, 503, 504})


def build_http_headers(
    profile: str = "browser",
    *,
    referer: str = "",
    origin: str = "",
    accept: str = "",
    accept_language: str = "",
    extra: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    """Единая фабрика HTTP-заголовков для всех провайдеров (browser / app / json)."""
    prof = (profile or "browser").strip().lower()
    if prof == "app":
        hdrs: Dict[str, str] = {"User-Agent": _APP_USER_AGENT}
    elif prof == "json":
        hdrs = {
            "User-Agent": _HTTP_HEADERS["User-Agent"],
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
    else:
        hdrs = {"User-Agent": _HTTP_HEADERS["User-Agent"]}
    if accept:
        hdrs["Accept"] = accept
    if accept_language:
        hdrs["Accept-Language"] = accept_language
    if referer:
        hdrs["Referer"] = referer
    if origin:
        hdrs["Origin"] = origin
    if extra:
        hdrs.update(extra)
    return hdrs


HTTP_MAX_RESPONSE_BYTES: int = 10 * 1024 * 1024  # 10 МБ лимит для JSON/HTML ответов
HTTP_MAX_IMAGE_BYTES: int = 25 * 1024 * 1024     # 25 МБ лимит для обложек/иконок
MAX_HTTP_REDIRECTS: int = 5


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Ограничивает число редиректов и блокирует SSRF-переходы на localhost/приватные IP/file://."""

    max_redirections = MAX_HTTP_REDIRECTS

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, str(newurl or ""))
        if not is_safe_public_http_url(target):
            raise urllib.error.URLError(f"Заблокирован небезопасный HTTP-редирект: {sanitize_url_for_log(target)}")
        return super().redirect_request(req, fp, code, msg, headers, target)


_ORIGINAL_URLOPEN = urllib.request.urlopen
_SAFE_URL_OPENER = urllib.request.build_opener(_SafeRedirectHandler())


def _monitored_urlopen(
    req: urllib.request.Request,
    timeout: float = 8.0,
    req_body_preview: str = "",
    integration: str = "",
    suppress_health_error: bool = False,
    max_bytes: int = HTTP_MAX_RESPONSE_BYTES,
) -> Tuple[Optional[bytes], int, str, str]:
    """
    Выполняет HTTP-запрос с защитой от SSRF-редиректов и лимитом размера ответа `max_bytes`.
    При включённом NET_MONITOR записывает телеметрию с маскированием секретов.
    Возвращает (raw_bytes_or_None, status_code, content_type, error_str).
    """
    raw_url = req.full_url
    safe_url = sanitize_url_for_log(raw_url)
    if is_offline_mode():
        return None, 0, "", "Запрос заблокирован: включён офлайн-режим."
    policy_src = _policy_source_for_url(raw_url)
    if policy_src and not is_source_enabled(policy_src):
        return None, 0, "", f"Запрос заблокирован: источник {policy_src} отключён в настройках сети."
    method = req.get_method()
    hdrs = sanitize_headers_for_log(dict(req.header_items())) if NET_MONITOR.enabled else {}
    limit_b = max(1024, int(max_bytes or HTTP_MAX_RESPONSE_BYTES))
    t0 = time.monotonic()
    try:
        # Если urllib.request.urlopen не подменён моком в тестах — проверяем исходный URL и используем безопасный opener
        if urllib.request.urlopen is _ORIGINAL_URLOPEN:
            if not is_safe_public_http_url(raw_url):
                raise urllib.error.URLError(f"Заблокирован небезопасный HTTP-URL: {safe_url}")
            ctx = _SAFE_URL_OPENER.open(req, timeout=timeout)
        else:
            ctx = urllib.request.urlopen(req, timeout=timeout)
        with ctx as resp:
            status = int(getattr(resp, "status", 200) or 200)
            ctype = str(resp.headers.get("Content-Type") or "") if getattr(resp, "headers", None) else ""
            try:
                raw = resp.read(limit_b + 1)
            except TypeError:
                raw = resp.read()
            if len(raw) > limit_b:
                err_msg = f"Размер HTTP-ответа превышает допустимый лимит ({limit_b} байт)"
                if not suppress_health_error:
                    INTEGRATION_HEALTH.record_error(
                        integration or _infer_integration_from_url(safe_url),
                        "response_too_large",
                        err_msg,
                        context=safe_url,
                    )
                return None, 413, ctype, err_msg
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
            err_body = e.read(500).decode("utf-8", errors="replace")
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
        hdrs = build_http_headers("json", extra=headers)
        body_str = json.dumps(payload if payload is not None else {}, ensure_ascii=False)
        req = urllib.request.Request(url, data=body_str.encode("utf-8"), headers=hdrs, method="POST")
        req_preview = body_str[:500]
        err_prefix = "Невалидный JSON в POST-ответе"
    else:
        hdrs = build_http_headers("app", extra=headers)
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
        return loads_json_bounded(raw.decode("utf-8", errors="ignore"), max_bytes=HTTP_MAX_RESPONSE_BYTES, max_depth=32)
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


def _http_get_text(
    url: str,
    *,
    profile: str = "browser",
    referer: str = "",
    accept: str = "",
    accept_language: str = "",
    extra_headers: Optional[Dict[str, str]] = None,
    timeout: float = 10.0,
    integration: str = "",
    suppress_health_error: bool = False,
    retries: int = 1,
    backoff: float = 0.35,
) -> Tuple[Optional[str], int, str, str]:
    """Единый GET-клиент текста/HTML поверх _monitored_urlopen с опциональным retry/backoff."""
    hdrs = build_http_headers(
        profile,
        referer=referer,
        accept=accept,
        accept_language=accept_language,
        extra=extra_headers,
    )
    if is_offline_mode():
        return None, 0, "", "Запрос заблокирован: включён офлайн-режим."
    policy_src = _policy_source_for_url(url)
    if policy_src and not is_source_enabled(policy_src):
        return None, 0, "", f"Запрос заблокирован: источник {policy_src} отключён в настройках сети."

    attempts = max(1, int(retries))
    raw: Optional[bytes] = None
    status = 0
    ctype = ""
    err = ""
    for attempt in range(attempts):
        req = urllib.request.Request(url, headers=hdrs)
        is_last = attempt == attempts - 1
        raw, status, ctype, err = _monitored_urlopen(
            req,
            timeout=timeout,
            integration=integration,
            suppress_health_error=(suppress_health_error or not is_last),
        )
        if raw is not None and status < 400:
            if not suppress_health_error and not is_last:
                safe_url = sanitize_url_for_log(url)
                INTEGRATION_HEALTH.record_ok(integration or _infer_integration_from_url(safe_url), safe_url)
            return raw.decode("utf-8", errors="ignore"), status, ctype, ""
        if not is_last and (status in _RETRYABLE_HTTP_STATUSES or status == 0):
            if status == 0 and str(err or "").startswith("Запрос заблокирован:"):
                break
            time.sleep(max(0.0, backoff * (attempt + 1)))
            continue
        if not suppress_health_error and not is_last and status >= 400:
            safe_url = sanitize_url_for_log(url)
            cat = "response_too_large" if status == 413 else "http_error"
            INTEGRATION_HEALTH.record_error(
                integration or _infer_integration_from_url(safe_url),
                cat,
                err or f"HTTP {status}",
                context=safe_url,
            )
        break
    text = raw.decode("utf-8", errors="ignore") if raw else None
    return text, status, ctype, err


def _http_download_bytes(
    url: str,
    timeout: float = 10.0,
    suppress_health_error: bool = False,
    min_bytes: int = 1024,
    max_bytes: int = HTTP_MAX_IMAGE_BYTES,
) -> Optional[bytes]:
    req = urllib.request.Request(url, headers=build_http_headers("app"))
    limit_b = max(1024, int(max_bytes or HTTP_MAX_IMAGE_BYTES))
    data, status, _, _ = _monitored_urlopen(
        req,
        timeout=timeout,
        suppress_health_error=suppress_health_error,
        max_bytes=limit_b,
    )
    if not data or status != 200 or len(data) < max(1, int(min_bytes)):
        return None
    return data


def _host_matches_domains(host: str, domains: Tuple[str, ...]) -> bool:
    return any(host == d or host.endswith(f".{d}") for d in domains)


def _policy_source_for_url(url: str) -> str:
    """Определяет ключ источника политики сети (ALL_ONLINE_SOURCES) по домену URL, либо пустую строку."""
    try:
        host = (urllib.parse.urlparse(str(url or "").strip()).hostname or "").lower().rstrip(".")
    except ValueError:
        host = ""
    if not host:
        return ""
    if _host_matches_domains(host, ("steampowered.com", "steamcommunity.com", "steamstatic.com", "steamcdn-a.akamaihd.net")):
        return "steam"
    if _host_matches_domains(host, ("epicgames.com",)):
        return "epic"
    if _host_matches_domains(host, ("gog.com", "gog-statics.com")):
        return "gog"
    if _host_matches_domains(host, ("howlongtobeat.com",)):
        return "hltb"
    if _host_matches_domains(host, ("pcgamingwiki.com",)):
        return "pcgamingwiki"
    if _host_matches_domains(host, ("wikidata.org",)):
        return "wikidata"
    if _host_matches_domains(host, ("wikipedia.org",)):
        return "wikipedia"
    if _host_matches_domains(host, ("retroachievements.org",)):
        return "retroachievements"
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
        if not is_safe_remote_image_url(url):
            continue
        policy_src = _policy_source_for_url(url)
        if policy_src and not is_source_enabled(policy_src):
            continue
        seen_set.add(url)
        seen.append(url)
        data = _http_download_bytes(url, suppress_health_error=True)
        if not data:
            continue
        ext = _detect_image_ext(data, strict=True)
        if not ext:
            continue
        w, _h = _get_image_dimensions(data)
        if w >= min_width:
            out_path = dest_stem.with_suffix(ext)
            atomic_write_bytes(out_path, data)
            INTEGRATION_HEALTH.record_ok(_infer_integration_from_url(url), sanitize_url_for_log(url))
            return out_path
        if w > best_w or best_data is None:
            best_w = w
            best_data = data
            best_url = url

    if best_data is not None:
        ext = _detect_image_ext(best_data, strict=True) or ".jpg"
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

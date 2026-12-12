"""Потокобезопасный CSP-безопасный сервис превью изображений (слой library)."""

from __future__ import annotations

import base64
import io
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Sequence, Tuple

from tracker.io_utils import BoundedStatCache

from .media import (
    _detect_image_ext,
    _get_image_dimensions,
    is_safe_remote_image_url,
)
from .network import (
    _http_download_bytes,
    _policy_source_for_url,
    is_offline_mode,
    is_source_enabled,
)

__all__ = [
    "PREVIEW_MAX_BYTES",
    "MEDIA_PREVIEW_MAX_BYTES",
    "PREVIEW_CACHE_MAXSIZE",
    "PREVIEW_DEFAULT_TIMEOUT",
    "clear_preview_cache",
    "fetch_image_preview_info",
    "fetch_image_preview_data_uri",
    "fetch_image_previews_batch",
]

PREVIEW_MAX_BYTES: int = 512 * 1024  # 512 КБ лимит на одну миниатюру превью
MEDIA_PREVIEW_MAX_BYTES: int = 4 * 1024 * 1024  # 4 МБ лимит на загрузку HD-кандидатов обложек/иконок
PREVIEW_CACHE_MAXSIZE: int = 128
PREVIEW_DEFAULT_TIMEOUT: float = 4.0

_EXT_TO_MIME: Dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".webp": "image/webp",
}

_PREVIEW_CACHE: BoundedStatCache[str, Tuple[str, int, int]] = BoundedStatCache(
    maxsize=PREVIEW_CACHE_MAXSIZE,
)


def clear_preview_cache() -> None:
    """Очищает RAM-кэш миниатюр превью."""
    _PREVIEW_CACHE.clear()


def fetch_image_preview_info(
    url: str,
    *,
    max_bytes: int = PREVIEW_MAX_BYTES,
    timeout: float = PREVIEW_DEFAULT_TIMEOUT,
) -> Tuple[str, int, int]:
    """
    Загружает внешнюю миниатюру через `_http_download_bytes()` с защитой от SSRF,
    проверкой политики сети и жёстким лимитом размера, возвращая `(data_uri, width, height)`.
    При офлайне, отключённом источнике, невалидной сигнатуре или ошибке возвращает `("", 0, 0)`.
    """
    clean_url = str(url or "").strip()
    if not clean_url or is_offline_mode():
        return "", 0, 0
    if not is_safe_remote_image_url(clean_url):
        return "", 0, 0
    policy_src = _policy_source_for_url(clean_url)
    if policy_src and not is_source_enabled(policy_src):
        return "", 0, 0

    limit_b = max(1024, int(max_bytes or PREVIEW_MAX_BYTES))
    sig = (limit_b,)
    hit, cached = _PREVIEW_CACHE.get(clean_url, sig, copy_result=False)
    if hit and cached is not None:
        return cached

    raw = _http_download_bytes(
        clean_url,
        timeout=timeout,
        suppress_health_error=True,
        min_bytes=64,
        max_bytes=limit_b,
    )
    if not raw or len(raw) > limit_b:
        return "", 0, 0

    ext = _detect_image_ext(raw, strict=True)
    mime = _EXT_TO_MIME.get(ext or "")
    if not mime:
        return "", 0, 0

    w, h = _get_image_dimensions(raw)
    out_raw, out_mime = raw, mime
    if len(raw) > PREVIEW_MAX_BYTES:
        try:
            from PIL import Image

            with Image.open(io.BytesIO(raw)) as img:
                img.thumbnail((480, 480))
                if img.mode not in ("RGB", "L"):
                    img = img.convert("RGB")
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=82, optimize=True)
                shrunk = buf.getvalue()
                if shrunk and len(shrunk) < len(raw):
                    out_raw, out_mime = shrunk, "image/jpeg"
        except (ImportError, OSError, ValueError):
            pass
    b64 = base64.b64encode(out_raw).decode("ascii")
    result = (f"data:{out_mime};base64,{b64}", int(w), int(h))
    _PREVIEW_CACHE.set(clean_url, sig, result, copy_result=False)
    return result


def fetch_image_preview_data_uri(
    url: str,
    *,
    max_bytes: int = PREVIEW_MAX_BYTES,
    timeout: float = PREVIEW_DEFAULT_TIMEOUT,
) -> str:
    """Возвращает CSP-безопасный `data:image/...;base64,...` URI или пустую строку."""
    data_uri, _, _ = fetch_image_preview_info(url, max_bytes=max_bytes, timeout=timeout)
    return data_uri


def fetch_image_previews_batch(
    urls: Sequence[str],
    *,
    max_bytes: int = PREVIEW_MAX_BYTES,
    timeout: float = PREVIEW_DEFAULT_TIMEOUT,
    max_workers: int = 4,
) -> Dict[str, Tuple[str, int, int]]:
    """
    Параллельно загружает пачку миниатюр с дедупликацией URL и RAM-кэшем.
    Возвращает словарь `{clean_url: (data_uri, width, height)}`.
    """
    if is_offline_mode():
        return {}
    unique_urls: List[str] = []
    seen: set[str] = set()
    for raw_u in urls:
        u = str(raw_u or "").strip()
        if u and u not in seen:
            seen.add(u)
            unique_urls.append(u)
    if not unique_urls:
        return {}

    if len(unique_urls) == 1 or max_workers <= 1:
        return {
            u: fetch_image_preview_info(u, max_bytes=max_bytes, timeout=timeout)
            for u in unique_urls
        }

    workers = max(1, min(int(max_workers), len(unique_urls), 6))
    out: Dict[str, Tuple[str, int, int]] = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [
            (u, pool.submit(fetch_image_preview_info, u, max_bytes=max_bytes, timeout=timeout))
            for u in unique_urls
        ]
        for u, fut in futs:
            try:
                out[u] = fut.result()
            except (OSError, ValueError, RuntimeError, TimeoutError):
                out[u] = ("", 0, 0)
    return out

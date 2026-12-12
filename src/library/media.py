"""Утилиты валидации публичных URL, сигнатур и размеров изображений (слой library)."""

from __future__ import annotations

import ipaddress
import socket
import urllib.parse
from typing import Optional, Tuple

__all__ = [
    "_get_image_dimensions",
    "_detect_image_ext",
    "looks_like_cloudflare_html",
    "is_safe_public_http_url",
    "is_safe_remote_image_url",
]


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


def _is_global_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if not ip.is_global:
        return False
    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
        return False
    return True


def is_safe_public_http_url(url: str) -> bool:
    """Проверяет, что URL ведёт на публичный HTTP(S)-хост (защита от SSRF на localhost/private/CGNAT/нестандартные IP/DNS)."""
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
        return _is_global_public_ip(ip)
    except ValueError:
        # Отклоняем нестандартные числовые IPv4-записи (127.1, 0x7f.0.0.1, 0177.0.0.1, 2130706433)
        try:
            socket.inet_aton(host)
            return False
        except OSError:
            pass
        if "." not in host:
            return False
        # Если DNS доступен и имя резолвится — все IP должны быть публичными (защита от localtest.me / *.nip.io)
        try:
            infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
        except OSError:
            return True
        for info in infos:
            addr = info[4][0]
            try:
                resolved_ip = ipaddress.ip_address(addr.split("%", 1)[0])
            except ValueError:
                return False
            if not _is_global_public_ip(resolved_ip):
                return False
    return True


def is_safe_remote_image_url(url: str) -> bool:
    """Алиас is_safe_public_http_url для валидации URL обложек и иконок ачивок."""
    return is_safe_public_http_url(url)

"""Мониторинг исходящей сети, санитизация секретов в логах и здоровье интеграций (слой library)."""

from __future__ import annotations

import re
import sys
import threading
import urllib.parse
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from tracker.capture import set_health_reporter
from tracker.io_utils import LOG_MAX_BYTES, append_rotating_log_line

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
    if "wikidata.org" in low:
        return "Wikidata"
    if "wikipedia.org" in low:
        return "Wikipedia"
    if "pcgamingwiki.com" in low:
        return "PCGamingWiki"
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
    "xbox_local": ("Xbox / PC Game Pass локально", "local"),
    "ubisoft_local": ("Ubisoft Connect локально", "local"),
    "ea_local": ("EA App / Origin локально", "local"),
    "itch_local": ("Itch.io (butler.db) локально", "local"),
    "minecraft_local": ("Minecraft Launcher локально", "local"),
    "horizon_local": ("Horizon локально", "local"),
    "emulators_local": ("Эмуляторы (RetroArch / RPCS3 / PCSX2)", "local"),
    "local_scan": ("Автоподхват управления (конфиги игр)", "local"),
    "secrets_dpapi": ("Хранилище секретов (DPAPI / Связка ключей)", "local"),
    "storage_maintenance": ("Обслуживание хранилища библиотеки", "local"),
    "win_registry": ("Реестр Windows / PE-версия", "local"),
    "dxgi_ocr": ("Захват экрана (DXGI) и WinRT OCR", "local"),
    "tier1_input": ("Ввод Tier 1 (клавиатура / UIPI)", "local"),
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
        append_rotating_log_line(
            self.log_path,
            line,
            max_bytes=LOG_MAX_BYTES,
            lock=self._file_lock,
        )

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
        det_clean = sanitize_url_for_log(str(detail or "")).strip()[:500]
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
    target = "tier1_input" if str(context or "").startswith("uipi:") else "dxgi_ocr"
    if ok:
        INTEGRATION_HEALTH.record_ok(target, context)
    else:
        INTEGRATION_HEALTH.record_error(target, "runtime", message, context=context)


set_health_reporter(_dxgi_ocr_health_bridge)


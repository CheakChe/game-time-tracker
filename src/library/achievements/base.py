"""Общий протокол источников достижений и офлайн-кэш иконок (слой library)."""

from __future__ import annotations

import hashlib
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Dict, List, Protocol, Tuple, runtime_checkable

from tracker.io_utils import atomic_write_bytes

from ..network import (
    INTEGRATION_HEALTH,
    _detect_image_ext,
    _http_download_bytes,
    _infer_integration_from_url,
    _policy_source_for_url,
    is_offline_mode,
    is_safe_remote_image_url,
    is_source_enabled,
)

__all__ = [
    "AchievementSourceProtocol",
    "_STEAM_ACH_CDN",
    "_STEAM_ACH_CDN_MIRRORS",
    "_STEAM_ACH_URL_RE",
    "cache_achievement_icons",
]


@runtime_checkable
class AchievementSourceProtocol(Protocol):
    """Единый протокол источника каталога/прогресса достижений."""

    source_id: str

    def search(self, query: str) -> List[Dict]:
        """Ищет игры-кандидаты в источнике по названию."""
        ...

    def fetch(self, source_ref: str) -> Tuple[List[Dict], str]:
        """Загружает каталог/прогресс достижений по идентификатору источника."""
        ...


_STEAM_ACH_CDN = "https://shared.fastly.steamstatic.com/community_assets/images/apps"
_STEAM_ACH_CDN_MIRRORS = (
    "https://shared.fastly.steamstatic.com/community_assets/images/apps",
    "https://cdn.cloudflare.steamstatic.com/steamcommunity/public/images/apps",
    "https://steamcdn-a.akamaihd.net/steamcommunity/public/images/apps",
)
_STEAM_ACH_URL_RE = re.compile(
    r"^https?://[^/]+/(?:steamcommunity/public/images/apps|community_assets/images/apps)/(\d+)/([^/?#]+)",
    re.IGNORECASE,
)


def cache_achievement_icons(game_dir: Path, items: List[Dict]) -> int:
    """
    Скачивает и кэширует иконки ачивок локально в games/<slug>/assets/achievements/,
    чтобы они работали полностью офлайн. Возвращает число скачанных файлов.
    Проверяет политику сети, безопасность URL (защита от SSRF) и границы пути icon_local.
    """
    if is_offline_mode() or not items:
        return 0

    gdir_resolved = Path(game_dir).resolve()
    ach_dir = gdir_resolved / "assets" / "achievements"
    ach_dir_resolved = ach_dir.resolve()
    grouped_tasks: Dict[str, Tuple[List[Dict], str, Path]] = {}

    for it in items:
        if not isinstance(it, dict):
            continue
        loc = str(it.get("icon_local") or "").strip()
        if loc:
            try:
                cand_loc = (gdir_resolved / loc).resolve()
                cand_loc.relative_to(ach_dir_resolved)
                if cand_loc.is_file():
                    continue
            except (ValueError, OSError):
                it["icon_local"] = ""
        url = str(it.get("icon") or it.get("icon_gray") or "").strip()
        if not is_safe_remote_image_url(url):
            continue
        policy_src = _policy_source_for_url(url)
        if policy_src and not is_source_enabled(policy_src):
            continue
        h = hashlib.md5(url.encode("utf-8", errors="ignore")).hexdigest()[:12]
        existing = None
        if ach_dir.is_dir():
            for ext in (".png", ".jpg", ".webp"):
                cand = ach_dir / f"{h}{ext}"
                if cand.is_file() and cand.stat().st_size > 64:
                    existing = cand
                    break
        if existing:
            it["icon_local"] = f"assets/achievements/{existing.name}"
            continue
        if h in grouped_tasks:
            grouped_tasks[h][0].append(it)
        else:
            grouped_tasks[h] = ([it], url, ach_dir / h)

    tasks: List[Tuple[List[Dict], str, Path]] = list(grouped_tasks.values())

    if not tasks:
        return 0
    ach_dir.mkdir(parents=True, exist_ok=True)

    preferred_mirror_lock = threading.Lock()
    preferred_mirror = [0]

    def _candidate_urls(url: str) -> List[str]:
        m = _STEAM_ACH_URL_RE.match(url)
        if not m:
            return [url]
        aid, fname = m.group(1), m.group(2)
        with preferred_mirror_lock:
            start_idx = preferred_mirror[0]
        ordered = list(_STEAM_ACH_CDN_MIRRORS[start_idx:]) + list(_STEAM_ACH_CDN_MIRRORS[:start_idx])
        return [f"{base}/{aid}/{fname}" for base in ordered]

    failed_icons: List[Tuple[str, str]] = []
    failed_lock = threading.Lock()

    def _dl(task: Tuple[List[Dict], str, Path]) -> int:
        group_items, url, stem_path = task
        last_err = ""
        try:
            cands = _candidate_urls(url)
            for c_url in cands:
                if not is_safe_remote_image_url(c_url):
                    continue
                policy_src = _policy_source_for_url(c_url)
                if policy_src and not is_source_enabled(policy_src):
                    continue
                raw = _http_download_bytes(c_url, timeout=8.0, suppress_health_error=True, min_bytes=64)
                if not raw:
                    last_err = "не удалось скачать"
                    continue
                ext = _detect_image_ext(raw, strict=True)
                if not ext:
                    last_err = "невалидный формат изображения"
                    continue
                dest = stem_path.with_suffix(ext)
                atomic_write_bytes(dest, raw)
                rel_local = f"assets/achievements/{dest.name}"
                for it in group_items:
                    it["icon_local"] = rel_local
                    if c_url != url:
                        it["icon"] = c_url
                if c_url != url:
                    for idx_m, base_m in enumerate(_STEAM_ACH_CDN_MIRRORS):
                        if c_url.startswith(base_m):
                            with preferred_mirror_lock:
                                preferred_mirror[0] = idx_m
                            break
                INTEGRATION_HEALTH.record_ok(_infer_integration_from_url(c_url), c_url)
                return 1
            with failed_lock:
                failed_icons.append((url, last_err or "не удалось скачать"))
            return 0
        except OSError as e:
            with failed_lock:
                failed_icons.append((url, f"{type(e).__name__}: {e}"))
            return 0

    downloaded = 0
    with ThreadPoolExecutor(max_workers=6) as pool:
        for res in pool.map(_dl, tasks):
            downloaded += res
    if failed_icons:
        sample_url, sample_err = failed_icons[0]
        INTEGRATION_HEALTH.record_error(
            _infer_integration_from_url(sample_url),
            "http_error",
            f"Не удалось скачать {len(failed_icons)} из {len(tasks)} иконок ачивок ({sample_err})",
            context=sample_url,
        )
    return downloaded

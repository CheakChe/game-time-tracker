"""Пользовательские обложка и иконка игры в games/<slug>/assets (слой library)."""

from __future__ import annotations

from pathlib import Path
from typing import Optional, Tuple

from tracker.io_utils import (
    atomic_write_bytes,
    has_symlink_in_path,
    is_unc_or_control_path,
    read_bytes_bounded,
)

from .models import GameMeta
from .network import (
    HTTP_MAX_IMAGE_BYTES,
    _detect_image_ext,
    _http_download_bytes,
    _policy_source_for_url,
    is_offline_mode,
    is_safe_remote_image_url,
    is_source_enabled,
)

__all__ = [
    "CUSTOM_COVER_MAX_BYTES",
    "CustomMediaMixin",
]

CUSTOM_COVER_MAX_BYTES = 32 * 1024 * 1024  # 32 MiB


class CustomMediaMixin:
    """Запись, сброс и загрузка custom_cover / custom_icon. Хост даёт get_game, save_game и game_dir."""

    @staticmethod
    def _media_kind_spec(kind: str) -> Optional[Tuple[str, str, str]]:
        k = str(kind or "").strip().lower()
        if k == "cover":
            return ("hero", "hero_image", "custom_cover")
        if k == "icon":
            return ("icon", "icon_image", "custom_icon")
        return None

    def _write_custom_media_bytes(self, slug: str, kind: str, raw: bytes) -> Optional[GameMeta]:
        spec = self._media_kind_spec(kind)
        if spec is None or not raw:
            return None
        pair = self.get_game(slug)
        if not pair:
            return None
        ext = _detect_image_ext(raw, strict=True)
        if not ext:
            return None
        meta, prof = pair
        stem, field_name, flag_name = spec
        assets_dir = self.game_dir(slug) / "assets"
        dest = assets_dir / f"{stem}{ext}"
        atomic_write_bytes(dest, raw)
        for old_ext in (".jpg", ".jpeg", ".png", ".webp", ".ico"):
            if old_ext != ext:
                old_file = assets_dir / f"{stem}{old_ext}"
                if old_file.is_file() and not old_file.is_symlink():
                    try:
                        old_file.unlink()
                    except OSError:
                        pass
        setattr(meta, field_name, f"assets/{stem}{ext}")
        setattr(meta, flag_name, True)
        self.save_game(meta, prof)
        return meta

    def _set_custom_media(self, slug: str, kind: str, image_path: str) -> Optional[GameMeta]:
        if self._media_kind_spec(kind) is None:
            return None
        raw_path = str(image_path or "").strip()
        if is_unc_or_control_path(raw_path):
            return None
        src = Path(raw_path)
        if has_symlink_in_path(src) or not src.is_file():
            return None
        try:
            raw = read_bytes_bounded(src, CUSTOM_COVER_MAX_BYTES)
        except (OSError, ValueError):
            return None
        return self._write_custom_media_bytes(slug, kind, raw)

    def set_custom_cover(self, slug: str, image_path: str) -> Optional[GameMeta]:
        return self._set_custom_media(slug, "cover", image_path)

    def set_custom_icon(self, slug: str, image_path: str) -> Optional[GameMeta]:
        return self._set_custom_media(slug, "icon", image_path)

    def set_custom_media_from_url(self, slug: str, kind: str, url: str) -> Tuple[Optional[GameMeta], str]:
        if self._media_kind_spec(kind) is None:
            return None, "Недопустимый тип медиа (ожидается cover или icon)."
        if is_offline_mode():
            return None, "Офлайн-режим: загрузка изображений из сети отключена."
        clean_url = str(url or "").strip()
        if not is_safe_remote_image_url(clean_url):
            return None, "Недопустимый URL изображения."
        policy_src = _policy_source_for_url(clean_url)
        if policy_src and not is_source_enabled(policy_src):
            return None, f"Источник «{policy_src.upper()}» отключён в настройках сети."
        raw = _http_download_bytes(clean_url, timeout=10.0, min_bytes=64, max_bytes=HTTP_MAX_IMAGE_BYTES)
        if not raw:
            return None, "Не удалось скачать выбранное изображение."
        updated = self._write_custom_media_bytes(slug, kind, raw)
        if not updated:
            return None, "Файл не является поддерживаемым изображением (PNG/JPEG/WebP)."
        return updated, ""

    def reset_custom_media(self, slug: str, kind: str = "cover") -> Optional[GameMeta]:
        spec = self._media_kind_spec(kind)
        if spec is None:
            return None
        pair = self.get_game(slug)
        if not pair:
            return None
        meta, prof = pair
        _, _, flag_name = spec
        setattr(meta, flag_name, False)
        self.save_game(meta, prof)
        return meta

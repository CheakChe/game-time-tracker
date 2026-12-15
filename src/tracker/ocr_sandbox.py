"""Песочница OCR-профиля для диагностики и калибровки ключевых слов (слой tracker)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Dict, Optional

from .capture import ScreenAnalyzer, WindowsSystemProbe, cv2
from .platform_gate import IS_WINDOWS
from .classifier import TextStateClassifier
from .io_utils import has_symlink_in_path, read_bytes_bounded
from .models import GameProfile, _is_safe_template_path
from .state import state_str

__all__ = [
    "OCR_SANDBOX_MAX_IMAGE_BYTES",
    "OCR_SANDBOX_MAX_TEXT_LEN",
    "run_ocr_sandbox",
]

OCR_SANDBOX_MAX_IMAGE_BYTES: int = 20 * 1024 * 1024  # 20 МиБ
OCR_SANDBOX_MAX_TEXT_LEN: int = 32_768


def _decode_image_file(image_path: str):
    """Безопасно читает и декодирует локальное изображение (без symlink/UNC, с лимитом размера)."""
    raw = str(image_path or "").strip()
    if not raw or not _is_safe_template_path(raw):
        return None, "Недопустимый путь или неподдерживаемое расширение изображения."
    p = Path(raw)
    if not p.exists() or not p.is_file():
        return None, "Файл изображения не найден."
    if has_symlink_in_path(p):
        return None, "Символические ссылки не поддерживаются в песочнице OCR."
    try:
        data = read_bytes_bounded(p, max_bytes=OCR_SANDBOX_MAX_IMAGE_BYTES)
    except ValueError:
        return None, "Размер изображения превышает допустимый лимит (20 МБ)."
    except OSError as exc:
        return None, f"Не удалось прочитать файл изображения: {exc}"
    if cv2 is None:
        return None, "OpenCV (cv2) недоступен в текущей среде."
    import numpy as np

    arr = np.frombuffer(data, dtype=np.uint8)
    frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if frame is None:
        return None, "Не удалось декодировать изображение."
    return frame, ""


def _run_async_ocr(screen: ScreenAnalyzer, frame, profile: GameProfile) -> str:
    """Запускает асинхронный WinRT OCR из синхронного контекста API."""
    async def _coro() -> str:
        return await screen.recognize_text(frame, profile, enhance_dark=False)

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is not None and loop.is_running():
        new_loop = asyncio.new_event_loop()
        try:
            return new_loop.run_until_complete(_coro())
        finally:
            new_loop.close()
    return asyncio.run(_coro())


def run_ocr_sandbox(
    profile: GameProfile,
    *,
    mode: str = "text",
    sample_text: str = "",
    image_path: str = "",
    screen_analyzer: Optional[ScreenAnalyzer] = None,
    probe: Optional[WindowsSystemProbe] = None,
) -> Dict[str, object]:
    """
    Выполняет диагностику OCR-профиля:
    - mode="text": проверяет переданный текст напрямую классификатором профиля;
    - mode="image": читает локальный скриншот, прогоняет WinRT OCR и классификатор;
    - mode="window": захватывает текущее активное окно (или экран), прогоняет WinRT OCR и классификатор.
    """
    norm_mode = str(mode or "text").strip().lower()
    if norm_mode not in ("text", "image", "window"):
        return {"ok": False, "error": f"Неизвестный режим песочницы: {norm_mode}"}
    if norm_mode == "window" and probe is None and not IS_WINDOWS:
        return {"ok": False, "error": "Захват активного окна доступен только в Windows."}

    classifier = TextStateClassifier(profile.keywords, death_enabled=profile.death_tracking_enabled, custom_states=profile.custom_states)
    ocr_text = ""
    template_state: Optional[str] = None
    captured_process = ""
    captured_title = ""

    if norm_mode == "text":
        ocr_text = str(sample_text or "")[:OCR_SANDBOX_MAX_TEXT_LEN]
    else:
        screen = (
            screen_analyzer
            if screen_analyzer is not None
            else ScreenAnalyzer(init_camera=(norm_mode == "window"))
        )
        frame = None
        if norm_mode == "image":
            frame, err = _decode_image_file(image_path)
            if err:
                return {"ok": False, "error": err}
        else:
            sys_probe = probe if probe is not None else WindowsSystemProbe()
            fg_proc, bounds = sys_probe.get_foreground_info()
            captured_process = str(fg_proc or "")
            if hasattr(sys_probe, "get_foreground_window_meta"):
                meta = sys_probe.get_foreground_window_meta()
                if isinstance(meta, dict):
                    captured_title = str(meta.get("title") or "")
            monitors_named = (
                sys_probe.get_monitors_with_names()
                if hasattr(sys_probe, "get_monitors_with_names")
                else None
            )
            frame = screen.capture(bounds, monitors_named=monitors_named)
            if frame is None:
                return {
                    "ok": False,
                    "error": "Не удалось захватить кадр экрана (проверьте, что окно активно и доступен DXGI/dxcam).",
                }

        tpl = screen.match_templates(frame, profile)
        if tpl is not None:
            template_state = state_str(tpl)
        if not getattr(screen, "ocr_available", True) and template_state is None:
            reason = getattr(screen, "_ocr_error", "") or "не найдены языковые пакеты OCR Windows"
            return {"ok": False, "error": f"WinRT OCR недоступен: {reason}"}
        try:
            ocr_text = _run_async_ocr(screen, frame, profile) or ""
        except Exception as exc:
            return {"ok": False, "error": f"Ошибка WinRT OCR: {exc}"}

    diag = classifier.classify_text_diagnostic(ocr_text)
    final_state = template_state or diag["state"]
    return {
        "ok": True,
        "mode": norm_mode,
        "ocr_text": ocr_text,
        "normalized_text": diag["normalized_text"],
        "state": final_state,
        "ocr_state": diag["state"],
        "template_state": template_state,
        "score": diag["score"],
        "matched_strong": diag["matched_strong"],
        "matched_weak": diag["matched_weak"],
        "candidates": diag["candidates"],
        "ocr_enabled": bool(profile.ocr_enabled),
        "captured_process": captured_process,
        "captured_title": captured_title,
    }

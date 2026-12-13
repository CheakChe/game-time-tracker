"""Захват экрана DXGI и WinRT OCR + ре-экспорт системных адаптеров (слой tracker)."""

from __future__ import annotations

import time
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Dict, List, Optional, Tuple

import numpy as np

try:
    import cv2
except ImportError:
    cv2 = None

from .platform_gate import IS_WINDOWS, import_windows_module
from .models import _is_safe_template_path
from .signals import (
    compute_frame_phash,
    compute_laplacian_sharpness,
    detect_loading_spinner,
    hamming_distance_64,
)
from .state import GameState, _BUILTIN_STATE_VALUES
from .system_probe import (
    WindowsSystemProbe,
    clamp_region,
    extract_gamepad_roles,
    find_monitor_for_bounds,
    is_gamepad_active_sample,
    psutil,
)

if TYPE_CHECKING:
    from .classifier import TextStateClassifier
    from .models import GameProfile

dxcam = import_windows_module("dxcam")

__all__ = [
    "IS_WINDOWS",
    "psutil",
    "cv2",
    "dxcam",
    "clamp_region",
    "find_monitor_for_bounds",
    "is_gamepad_active_sample",
    "extract_gamepad_roles",
    "WindowsSystemProbe",
    "set_health_reporter",
    "get_health_reporter",
    "_report_dxgi_ocr_health",
    "ScreenAnalyzer",
]


_HEALTH_REPORTER: Optional[Callable[[bool, str, str], None]] = None


def set_health_reporter(reporter: Optional[Callable[[bool, str, str], None]]) -> None:
    """Регистрирует внешний обработчик статусов DXGI/OCR (инъекция из верхних слоёв без обратного импорта)."""
    global _HEALTH_REPORTER
    _HEALTH_REPORTER = reporter


def get_health_reporter() -> Optional[Callable[[bool, str, str], None]]:
    """Возвращает текущий зарегистрированный обработчик статусов DXGI/OCR."""
    return _HEALTH_REPORTER


def _report_dxgi_ocr_health(ok: bool, message: str = "", context: str = "") -> None:
    reporter = _HEALTH_REPORTER
    if reporter is None:
        return
    try:
        reporter(ok, message, context)
    except Exception:
        # Внешний health-колбэк не должен ронять цикл захвата/OCR
        pass


class ScreenAnalyzer:
    """Общий захватчик экрана DXGI (с поддержкой нескольких мониторов) + пул WinRT OCR."""

    def __init__(
        self,
        debug: bool = False,
        log_callback: Optional[Callable[[str], None]] = None,
        init_camera: bool = True,
    ):
        self.debug = debug
        self._log_cb = log_callback
        self._cameras: Dict[Tuple[int, int], object] = {}
        self._device_name_map: Dict[str, Tuple[int, int]] = {}
        self._camera_error: Optional[str] = None
        self._camera_ever_ok: bool = False
        self._none_streak: Dict[Tuple[int, int], int] = {}
        self._last_recreate_ts: Dict[Tuple[int, int], float] = {}
        self._last_frame: Optional[np.ndarray] = None
        self._prev_thumb: Optional[np.ndarray] = None
        self._prev_mean_luma: Optional[float] = None
        self._prev_red_tint: bool = False
        self._last_letterbox: bool = False
        self._last_phash: Optional[int] = None
        self._last_phash_changed: bool = True
        self._last_loading_spinner: bool = False
        self._prev_sharpness: Optional[float] = None
        self._last_blur_drop: bool = False
        self._ocr_pool: Dict[str, object] = {}
        self._ocr_error: Optional[str] = None
        self._templates_cache: Dict[str, np.ndarray] = {}

        if init_camera:
            self._discover_dxgi_outputs()
            self._get_camera(0, 0)
        self._init_winrt_ocr_pool()

    def _log(self, msg: str) -> None:
        if self._log_cb:
            try:
                self._log_cb(msg)
                return
            except Exception:
                # Фолбэк на print, чтобы сбой пользовательского логгера не ломал захват
                pass
        print(msg)

    @property
    def camera_available(self) -> bool:
        return len(self._cameras) > 0 or self._camera_ever_ok

    def _discover_dxgi_outputs(self) -> None:
        r"""Строит карту DeviceName (\.\DISPLAY1) -> (device_idx, output_idx) из DXGI."""
        if not IS_WINDOWS or dxcam is None:
            return
        try:
            factory = getattr(dxcam, "__factory", None)
            outputs_by_dev = getattr(factory, "outputs", None)
            if isinstance(outputs_by_dev, list):
                for dev_idx, dev_outputs in enumerate(outputs_by_dev):
                    for out_idx, out in enumerate(dev_outputs):
                        desc = getattr(out, "desc", None)
                        dev_name = getattr(desc, "DeviceName", "") or getattr(out, "name", "")
                        if dev_name:
                            self._device_name_map[str(dev_name).rstrip("\x00").lower()] = (dev_idx, out_idx)
        except Exception as e:
            if self.debug:
                self._log(f"[{time.strftime('%H:%M:%S')}] [DEBUG] Ошибка перечисления DXGI-выходов: {e}")

    def _get_camera(self, device_idx: int, output_idx: int):
        if not IS_WINDOWS:
            return None
        key = (device_idx, output_idx)
        if key in self._cameras:
            return self._cameras[key]
        if dxcam is None:
            self._camera_error = "пакет dxcam не установлен (pip install dxcam)"
            return None
        try:
            cam = dxcam.create(device_idx=device_idx, output_idx=output_idx, output_color="BGR")
            if cam is not None:
                self._cameras[key] = cam
                self._camera_ever_ok = True
                _report_dxgi_ocr_health(True, context=f"dxcam[{device_idx}:{output_idx}]")
            return cam
        except Exception as e:
            if key == (0, 0):
                self._camera_error = str(e)
            _report_dxgi_ocr_health(False, f"dxcam.create ошибка: {e}", context=f"device={device_idx},output={output_idx}")
            return self._cameras.get((0, 0))

    def _init_winrt_ocr_pool(self) -> None:
        if not IS_WINDOWS:
            return
        try:
            from winrt.windows.media.ocr import OcrEngine

            available = list(OcrEngine.available_recognizer_languages)
            for lang in available:
                tag = lang.language_tag
                eng = OcrEngine.try_create_from_language(lang)
                if eng is not None:
                    self._ocr_pool[tag] = eng

            if not self._ocr_pool:
                eng = OcrEngine.try_create_from_user_profile_languages()
                if eng is not None:
                    self._ocr_pool["user-profile"] = eng
        except Exception as e:
            self._ocr_error = str(e)
            _report_dxgi_ocr_health(False, f"WinRT OCR инициализация: {e}", context="OcrEngine")

    @property
    def ocr_available(self) -> bool:
        return len(self._ocr_pool) > 0

    @property
    def available_ocr_tags(self) -> List[str]:
        return list(self._ocr_pool.keys())

    def _select_engines(self, requested_langs: Optional[List[str]]) -> List[Tuple[str, object]]:
        if not self._ocr_pool:
            return []
        if requested_langs:
            selected = []
            for req in requested_langs:
                req_low = req.lower()
                for tag, eng in self._ocr_pool.items():
                    if tag.lower() == req_low or tag.lower().startswith(req_low):
                        selected.append((tag, eng))
                        break
            if selected:
                return selected

        selected = []
        added = set()
        for prefix in ("ru", "en"):
            for tag, eng in self._ocr_pool.items():
                if tag.lower().startswith(prefix) and prefix not in added:
                    selected.append((tag, eng))
                    added.add(prefix)
                    break
        return selected or list(self._ocr_pool.items())[:2]

    def capture(
        self,
        bounds: Optional[Tuple[int, int, int, int]],
        monitors: Optional[List[Tuple[int, int, int, int]]] = None,
        monitors_named: Optional[List[Tuple[str, Tuple[int, int, int, int]]]] = None,
    ) -> Optional[np.ndarray]:
        if not self.camera_available:
            return None

        dev_idx, out_idx = 0, 0
        if monitors_named:
            rects = [r for _, r in monitors_named]
            mon_idx, mon_rect = find_monitor_for_bounds(bounds, rects)
            dev_name = monitors_named[mon_idx][0].lower()
            if dev_name and dev_name in self._device_name_map:
                dev_idx, out_idx = self._device_name_map[dev_name]
            else:
                dev_idx, out_idx = 0, mon_idx
        elif monitors:
            mon_idx, mon_rect = find_monitor_for_bounds(bounds, monitors)
            dev_idx, out_idx = 0, mon_idx
        else:
            cam0 = self._cameras.get((0, 0))
            mon_rect = (0, 0, getattr(cam0, "width", 0), getattr(cam0, "height", 0))

        cam_key = (dev_idx, out_idx)
        cam = self._get_camera(dev_idx, out_idx)
        if cam is None:
            return self._last_frame

        region = clamp_region(bounds, mon_rect)
        frame = None
        grab_failed = False
        try:
            frame = cam.grab(region=region)
        except Exception as e:
            grab_failed = True
            if self.debug:
                self._log(f"[{time.strftime('%H:%M:%S')}] [DEBUG] dxcam[{dev_idx}:{out_idx}].grab(region={region}) ошибка: {e}, пробую полный экран")
            try:
                frame = cam.grab()
                grab_failed = False
            except Exception:
                frame = None

        if grab_failed:
            recreated = self._recreate_camera(dev_idx, out_idx, min_cooldown_sec=3.0)
            if recreated is not None:
                try:
                    frame = recreated.grab(region=region)
                except Exception:
                    try:
                        frame = recreated.grab()
                    except Exception:
                        return None
            else:
                return None

        if frame is not None:
            self._none_streak[cam_key] = 0
            self._last_frame = frame
            return frame

        # Серия пустых кадров (None): может быть статичный экран или сброс DXGI после FSE/смены разрешения
        streak = self._none_streak.get(cam_key, 0) + 1
        self._none_streak[cam_key] = streak
        if streak >= 5:
            recreated = self._recreate_camera(dev_idx, out_idx, min_cooldown_sec=15.0)
            if recreated is not None:
                self._none_streak[cam_key] = 0
                try:
                    retry_frame = recreated.grab(region=region)
                    if retry_frame is not None:
                        self._last_frame = retry_frame
                        return retry_frame
                except Exception as e:
                    if self.debug:
                        self._log(f"[{time.strftime('%H:%M:%S')}] [DEBUG] Повторный dxcam.grab после пересоздания не удался: {e}")
        return self._last_frame

    def _recreate_camera(self, device_idx: int, output_idx: int, min_cooldown_sec: float = 5.0):
        """Пересоздаёт DXGI-камеру после потери поверхности (Exclusive Fullscreen, смена разрешения, Alt-Tab)."""
        key = (device_idx, output_idx)
        now = time.monotonic()
        if (now - self._last_recreate_ts.get(key, -1e9)) < min_cooldown_sec:
            return None
        self._last_recreate_ts[key] = now
        old_cam = self._cameras.pop(key, None)
        if old_cam is not None:
            try:
                if hasattr(old_cam, "release"):
                    old_cam.release()
            except Exception as e:
                if self.debug:
                    self._log(f"[{time.strftime('%H:%M:%S')}] [DEBUG] Ошибка release() старой камеры dxcam[{device_idx}:{output_idx}]: {e}")
        if self.debug:
            self._log(f"[{time.strftime('%H:%M:%S')}] [DEBUG] Пересоздаю dxcam[{device_idx}:{output_idx}]...")
        self._discover_dxgi_outputs()
        return self._get_camera(device_idx, output_idx)

    def compute_frame_metrics(self, frame_bgr: np.ndarray) -> Tuple[float, float, bool]:
        """
        Возвращает (motion_mad, frame_std, death_visual_edge) на миниатюре 64x36.
        death_visual_edge срабатывает только по ФРОНТУ (резкое затемнение или вход в красный оттенок),
        чтобы в тёмных локациях хорроров не гонять OCR на каждом тике.
        """
        if cv2 is not None:
            small = cv2.resize(frame_bgr, (64, 36), interpolation=cv2.INTER_AREA)
            gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY).astype(np.float32)
        else:
            small = frame_bgr[::30, ::30]
            gray = small.mean(axis=2).astype(np.float32)

        frame_std = float(np.std(gray))
        mean_luma = float(np.mean(gray))
        if self._prev_thumb is None or self._prev_thumb.shape != gray.shape:
            motion_mad = 0.0
        else:
            motion_mad = float(np.mean(np.abs(gray - self._prev_thumb)))

        sudden_darken = self._prev_mean_luma is not None and (self._prev_mean_luma - mean_luma) > 20.0 and mean_luma < 40.0
        b_mean, g_mean, r_mean = small[:, :, 0].mean(), small[:, :, 1].mean(), small[:, :, 2].mean()
        red_tint_now = bool((r_mean > 65.0) and (r_mean > g_mean * 1.45) and (r_mean > b_mean * 1.45))
        entered_red_tint = red_tint_now and not self._prev_red_tint

        death_visual_edge = bool(sudden_darken or entered_red_tint)

        # Детекция кинематографических чёрных полос (letterbox 21:9 внутри 16:9)
        is_letterbox = False
        if gray.shape[0] >= 24:
            bar_h = max(2, gray.shape[0] // 10)  # ~8-10% сверху и снизу
            top_bar = gray[:bar_h, :]
            bot_bar = gray[-bar_h:, :]
            center = gray[bar_h * 2 : -bar_h * 2, :]
            if center.size > 0:
                is_letterbox = bool(
                    float(np.mean(top_bar)) < 10.0
                    and float(np.std(top_bar)) < 4.5
                    and float(np.mean(bot_bar)) < 10.0
                    and float(np.std(bot_bar)) < 4.5
                    and float(np.std(center)) > 12.0
                    and float(np.mean(center)) > 16.0
                )
        self._last_letterbox = is_letterbox

        # Tier 2: быстрый 64-битный dHash (пропуск лишнего OCR), спиннер загрузки и детектор blur-паузы
        cur_phash = compute_frame_phash(gray)
        prev_phash = getattr(self, "_last_phash", None)
        self._last_phash_changed = hamming_distance_64(cur_phash, prev_phash) > 2
        self._last_phash = cur_phash
        self._last_loading_spinner = detect_loading_spinner(gray, getattr(self, "_prev_thumb", None))
        sharpness = compute_laplacian_sharpness(gray)
        prev_sharpness = getattr(self, "_prev_sharpness", None)
        self._last_blur_drop = bool(
            prev_sharpness is not None
            and prev_sharpness >= 35.0
            and sharpness < (prev_sharpness * 0.45)
        )
        self._prev_sharpness = sharpness

        self._prev_thumb = gray
        self._prev_mean_luma = mean_luma
        self._prev_red_tint = red_tint_now
        return motion_mad, frame_std, death_visual_edge

    @staticmethod
    def _resolve_template_state(state_name: str, profile: GameProfile) -> Optional[GameState | str]:
        name = str(state_name or "").strip()
        if not name:
            return None
        upper = name.upper()
        if upper in _BUILTIN_STATE_VALUES:
            return GameState(upper)
        for cs in getattr(profile, "custom_states", []) or []:
            cname = str(cs.get("name") or "").strip()
            if cname and cname.lower() == name.lower():
                return cname
        return None

    def match_templates(self, frame_bgr: np.ndarray, profile: GameProfile) -> Optional[GameState | str]:
        if cv2 is None or not profile.template_paths:
            return None
        gray = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY)
        for state_name, path_str in profile.template_paths.items():
            resolved_state = self._resolve_template_state(state_name, profile)
            if resolved_state is None or not _is_safe_template_path(path_str):
                continue
            tpl = self._templates_cache.get(path_str)
            if tpl is None:
                p = Path(path_str)
                if not p.is_file():
                    continue
                tpl = cv2.imread(str(p), cv2.IMREAD_GRAYSCALE)
                if tpl is None:
                    continue
                self._templates_cache[path_str] = tpl

            if gray.shape[0] < tpl.shape[0] or gray.shape[1] < tpl.shape[1]:
                continue
            res = cv2.matchTemplate(gray, tpl, cv2.TM_CCOEFF_NORMED)
            _, max_val, _, _ = cv2.minMaxLoc(res)
            if max_val >= profile.template_threshold:
                return resolved_state
        return None

    def _prepare_ocr_bitmap(
        self,
        frame_bgr: np.ndarray,
        profile: GameProfile,
        enhance_dark: bool = False,
    ):
        """Готовит SoftwareBitmap (BGRA8) из BGR-кадра для WinRT OcrEngine."""
        if not IS_WINDOWS:
            raise RuntimeError("WinRT OCR доступен только в Windows.")
        from winrt.windows.graphics.imaging import BitmapPixelFormat, SoftwareBitmap
        from winrt.windows.storage.streams import DataWriter

        h, w = frame_bgr.shape[:2]
        target_w = profile.ocr_resize_width
        if cv2 is not None and w > target_w:
            scale = target_w / float(w)
            resized = cv2.resize(frame_bgr, (target_w, max(1, int(h * scale))), interpolation=cv2.INTER_AREA)
        else:
            resized = frame_bgr

        # На тёмном экране (например, fade-in "Вы погибли" / "You Died") растягиваем яркость 0..255
        if enhance_dark and cv2 is not None and resized.max() > resized.min():
            resized = cv2.normalize(resized, None, 0, 255, cv2.NORM_MINMAX)

        if cv2 is not None:
            bgra = cv2.cvtColor(resized, cv2.COLOR_BGR2BGRA)
        else:
            alpha = np.full((*resized.shape[:2], 1), 255, dtype=np.uint8)
            bgra = np.concatenate([resized, alpha], axis=2)

        rh, rw = bgra.shape[:2]
        writer = DataWriter()
        writer.write_bytes(bgra.tobytes())
        ibuffer = writer.detach_buffer()
        return SoftwareBitmap.create_copy_from_buffer(ibuffer, BitmapPixelFormat.BGRA8, rw, rh)

    async def recognize_text(
        self,
        frame_bgr: np.ndarray,
        profile: GameProfile,
        enhance_dark: bool = False,
    ) -> str:
        """Распознаёт текст на кадре через выбранные WinRT OcrEngine (без классификации)."""
        engines = self._select_engines(profile.ocr_languages)
        if not engines:
            return ""

        bitmap = self._prepare_ocr_bitmap(frame_bgr, profile, enhance_dark=enhance_dark)

        texts: List[str] = []
        seen: set[str] = set()
        for tag, engine in engines:
            try:
                result = await engine.recognize_async(bitmap)
                text = (result.text or "").strip() if result else ""
                if text and text not in seen:
                    seen.add(text)
                    texts.append(text)
            except Exception as e:
                if self.debug:
                    self._log(f"[{time.strftime('%H:%M:%S')}] [DEBUG] OCR ({tag}) ошибка: {e}")

        return "\n".join(texts)

    async def recognize_and_classify(
        self,
        frame_bgr: np.ndarray,
        profile: GameProfile,
        classifier: TextStateClassifier,
        enhance_dark: bool = False,
    ) -> Tuple[Optional[GameState], Optional[str], str]:
        engines = self._select_engines(profile.ocr_languages)
        if not engines:
            return None, None, ""

        bitmap = self._prepare_ocr_bitmap(frame_bgr, profile, enhance_dark=enhance_dark)

        texts: List[str] = []
        for tag, engine in engines:
            try:
                result = await engine.recognize_async(bitmap)
                text = (result.text or "").strip() if result else ""
                if text:
                    texts.append(f"[{tag}] {text}")
                    matched_state, matched_phrase = classifier.classify_with_match(text)
                    if matched_state is not None:
                        return matched_state, matched_phrase, " | ".join(texts)
            except Exception as e:
                if self.debug:
                    self._log(f"[{time.strftime('%H:%M:%S')}] [DEBUG] OCR ({tag}) ошибка: {e}")

        return None, None, " | ".join(texts)

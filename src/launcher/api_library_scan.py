"""Доменный миксин LauncherApi: сканирование установленных игр и фоновый импорт из магазинов."""

from __future__ import annotations

import threading
import traceback
from typing import Any, Dict, List, Optional

from launcher.api_helpers import (
    annotate_scanned_games,
    api_err,
    api_ok,
    apply_scanned_games,
)
from launcher.runtime import boot_log
from library.scanners import list_store_scanners, scan_all_stores

__all__ = ["LibraryScanApiMixin"]


class LibraryScanApiMixin:
    def _set_scan_progress(
        self,
        *,
        active: bool,
        phase: str,
        current: int = 0,
        total: int = 0,
        percent: Optional[int] = None,
        message: str = "",
        detail: str = "",
        result: Optional[Dict[str, Any]] = None,
    ) -> None:
        if percent is None:
            pct = int(round((current / total) * 100)) if total > 0 else 0
        else:
            pct = int(percent)
        with self._lock:
            self._scan_job = {
                "active": bool(active),
                "phase": phase,
                "current": int(current),
                "total": int(total),
                "percent": max(0, min(100, pct)),
                "message": message,
                "detail": detail,
                "result": result,
            }

    def _try_acquire_scan_job(
        self,
        *,
        phase: str,
        total: int,
        percent: int,
        message: str,
        detail: str = "",
        reject_if_maintenance: bool = False,
    ) -> bool:
        with self._lock:
            if reject_if_maintenance and self._maintenance_active:
                return False
            if self._scan_job.get("active"):
                return False
            self._scan_job = {
                "active": True,
                "phase": phase,
                "current": 0,
                "total": int(total),
                "percent": max(0, min(100, int(percent))),
                "message": message,
                "detail": detail,
                "result": None,
            }
            return True

    def scan_installed_games(self) -> Dict[str, Any]:
        diag: List[str] = []
        scanned = scan_all_stores(debug_log=diag)
        for line in diag:
            boot_log(f"[SCAN] {line}")
        return api_ok(games=annotate_scanned_games(self._lib, scanned))

    def add_scanned_games(self, selected: List[Dict[str, Any]], fetch_covers: bool = True) -> Dict[str, Any]:
        if (maint_err := self._reject_if_maintenance()):
            return maint_err
        _added, _updated, msg = apply_scanned_games(
            self._lib,
            list(selected or []),
            fetch_covers=fetch_covers,
            get_launched_sec=lambda sl: float(self._combined_totals(sl).get("launched_sec", 0.0)),
        )
        self._games_dirty = True
        self._invalidate_game_caches()
        self._reload_history_totals()
        return api_ok(message=msg)

    def get_scan_progress(self) -> Dict[str, Any]:
        with self._lock:
            return api_ok(**dict(self._scan_job))

    def start_scan_installed_games(self) -> Dict[str, Any]:
        scanners = list_store_scanners()
        total_steps = len(scanners) + 1
        first_label = scanners[0].store_id if scanners else "магазины"
        if not self._try_acquire_scan_job(
            phase="scanning",
            total=total_steps,
            percent=5,
            message=f"Сканирую {first_label}...",
            detail="Поиск установленных игр по зарегистрированным сканерам",
        ):
            return api_err("Сканирование или импорт уже выполняется.")

        def _worker() -> None:
            try:
                counts_summary: List[str] = []
                diag: List[str] = []

                def _on_start(idx: int, _tot: int, store_id: str) -> None:
                    pct = max(8, min(85, int((idx - 1) / max(1, total_steps) * 85) + 8))
                    self._set_scan_progress(
                        active=True,
                        phase="scanning",
                        current=idx - 1,
                        total=total_steps,
                        percent=pct,
                        message=f"Сканирую {store_id}...",
                        detail=", ".join(counts_summary[-4:]) if counts_summary else "Поиск локальных манифестов...",
                    )

                def _on_done(_idx: int, _tot: int, store_id: str, count: int) -> None:
                    if count:
                        counts_summary.append(f"{store_id}: {count}")

                scanned = scan_all_stores(
                    debug_log=diag,
                    on_scanner_start=_on_start,
                    on_scanner_done=_on_done,
                )
                for line in diag:
                    boot_log(f"[SCAN] {line}")

                self._set_scan_progress(
                    active=True,
                    phase="scanning",
                    current=len(scanners),
                    total=total_steps,
                    percent=90,
                    message="Сопоставляю с библиотекой...",
                    detail=f"Найдено игр: {len(scanned)}",
                )
                out = annotate_scanned_games(self._lib, scanned)
                self._set_scan_progress(
                    active=False,
                    phase="scan_done",
                    current=total_steps,
                    total=total_steps,
                    percent=100,
                    message=f"Сканирование завершено: найдено {len(out)}",
                    detail="",
                    result={"games": out},
                )
            except Exception as e:
                boot_log(f"[SCAN] ERROR: {traceback.format_exc()}")
                self._set_scan_progress(
                    active=False,
                    phase="error",
                    percent=0,
                    message=f"Ошибка сканирования: {e}",
                )

        threading.Thread(target=_worker, daemon=True).start()
        return api_ok()

    def start_add_scanned_games(self, selected: List[Dict[str, Any]], fetch_covers: bool = True) -> Dict[str, Any]:
        if (maint_err := self._reject_if_maintenance()):
            return maint_err
        items = list(selected or [])
        if not items:
            return api_ok(message="Ничего не выбрано.")
        total = len(items)
        if not self._try_acquire_scan_job(
            phase="importing",
            total=total,
            percent=2,
            message=f"Подготовка ({total} игр)...",
            detail="",
            reject_if_maintenance=True,
        ):
            if (maint_err := self._reject_if_maintenance()):
                return maint_err
            return api_err("Сканирование или импорт уже выполняется.")

        def _worker() -> None:
            try:
                def _on_item(idx: int, tot: int, title_lbl: str) -> None:
                    base_pct = int(((idx - 1) / tot) * 100)
                    self._set_scan_progress(
                        active=True,
                        phase="importing",
                        current=idx,
                        total=tot,
                        percent=max(3, base_pct),
                        message=f"Обработка ({idx}/{tot}): {title_lbl}",
                        detail="Сохраняю профиль и привязку к магазину...",
                    )

                def _on_cover(idx: int, tot: int, title_lbl: str) -> None:
                    mid_pct = int(((idx - 0.5) / tot) * 100)
                    self._set_scan_progress(
                        active=True,
                        phase="importing",
                        current=idx,
                        total=tot,
                        percent=max(5, mid_pct),
                        message=f"Загружаю метаданные ({idx}/{tot}): {title_lbl}",
                        detail="Запросы: Steam, Epic, GOG, Wikipedia, HLTB и HD-обложки...",
                    )

                _added, _updated, msg = apply_scanned_games(
                    self._lib,
                    items,
                    fetch_covers=fetch_covers,
                    on_item_start=_on_item,
                    on_cover_start=_on_cover,
                    get_launched_sec=lambda sl: float(self._combined_totals(sl).get("launched_sec", 0.0)),
                )
                self._games_dirty = True
                self._invalidate_game_caches()
                self._reload_history_totals()
                self._set_scan_progress(
                    active=False,
                    phase="import_done",
                    current=total,
                    total=total,
                    percent=100,
                    message=msg,
                    detail="",
                    result=api_ok(message=msg),
                )
            except Exception as e:
                boot_log(f"[IMPORT] ERROR: {traceback.format_exc()}")
                self._set_scan_progress(
                    active=False,
                    phase="error",
                    percent=0,
                    message=f"Ошибка импорта: {e}",
                )

        threading.Thread(target=_worker, daemon=True).start()
        return api_ok()

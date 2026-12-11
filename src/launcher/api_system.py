"""Доменный миксин LauncherApi: UI-настройки, debug, сеть, здоровье интеграций, бэкапы и управление трекингом."""

from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from launcher.api_helpers import api_err, api_ok, open_file_dialog, save_file_dialog
from launcher.config import (
    load_network_policy,
    load_ui_prefs,
    sanitize_ui_pref,
    save_network_policy,
    save_ui_prefs,
)
from launcher.runtime import boot_log, open_path_in_os
from library.network import (
    ALL_ONLINE_SOURCES,
    INTEGRATION_HEALTH,
    NET_MONITOR,
    get_network_policy,
)
from tracker.io_utils import atomic_write_text
from tracker.state import state_str

__all__ = ["SystemApiMixin"]


class SystemApiMixin:
    def set_ui_pref(self, key: str, value: Any) -> Dict[str, Any]:
        k = str(key or "").strip()
        ok, cleaned = sanitize_ui_pref(k, value)
        if not ok:
            return api_err()
        save_ui_prefs({k: cleaned})
        return api_ok(value=cleaned)

    def set_ui_prefs(self, prefs: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(prefs, dict):
            return api_err()
        updates: Dict[str, Any] = {}
        for k, v in prefs.items():
            ok, cleaned = sanitize_ui_pref(str(k or "").strip(), v)
            if ok:
                updates[str(k).strip()] = cleaned
        if not updates:
            return api_err()
        save_ui_prefs(updates)
        return api_ok(saved=list(updates.keys()))

    def set_debug(self, enabled: bool) -> Dict[str, Any]:
        self._debug_enabled = bool(enabled)
        active_info: List[str] = []
        with self._lock:
            for tr in self._trackers.values():
                tr.debug = self._debug_enabled
                if self._debug_enabled:
                    tr._last_debug_skip_ts = -1e9
                    tr._last_debug_skip_reason = ""
                active_info.append(f"{tr.profile.process_name}={state_str(tr.current_state)}")
        ts = time.strftime("%H:%M:%S")
        if self._debug_enabled:
            if active_info:
                self._push_log(f"[{ts}] [DEBUG] Подробный Debug-лог OCR включён (активные трекеры: {', '.join(active_info)}).")
            elif self._tracking_running:
                self._push_log(f"[{ts}] [DEBUG] Подробный Debug-лог OCR включён (трекинг активен, ожидание процесса игры).")
            else:
                self._push_log(f"[{ts}] [DEBUG] Подробный Debug-лог OCR включён (трекинг сейчас остановлен — запустите игру или нажмите «Запустить трекинг»).")
        else:
            self._push_log(f"[{ts}] [DEBUG] Подробный Debug-лог OCR выключен.")
        return api_ok()

    def get_net_log(self) -> Dict[str, Any]:
        return api_ok(**NET_MONITOR.snapshot())

    def set_net_log_enabled(self, enabled: bool) -> Dict[str, Any]:
        return api_ok(enabled=NET_MONITOR.set_enabled(bool(enabled)))

    def clear_net_log(self) -> Dict[str, Any]:
        NET_MONITOR.clear()
        return api_ok()

    def get_integration_health(self) -> Dict[str, Any]:
        return api_ok(**INTEGRATION_HEALTH.get_summary())

    def clear_integration_health(self) -> Dict[str, Any]:
        INTEGRATION_HEALTH.clear()
        return api_ok()

    def open_integration_log(self) -> Dict[str, Any]:
        lp = INTEGRATION_HEALTH.log_path
        try:
            if not lp.exists():
                atomic_write_text(lp, "")
            open_path_in_os(lp)
            return api_ok(path=str(lp))
        except OSError as e:
            return api_err(f"Не удалось открыть лог: {e}", path=str(lp))

    def get_network_policy(self) -> Dict[str, Any]:
        return api_ok(policy=get_network_policy())

    def set_network_policy(self, policy: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(policy, dict):
            return api_err("Некорректные настройки сети.")
        updated = save_network_policy(policy)
        if updated.get("offline_mode"):
            msg = "Включён офлайн-режим: внешние запросы отключены."
        else:
            en = sum(1 for v in (updated.get("enabled_sources") or {}).values() if v)
            tot = len(ALL_ONLINE_SOURCES)
            msg = f"Настройки сети сохранены (активно источников: {en}/{tot})."
        return api_ok(policy=updated, message=msg)

    def get_backup_stats(self, include_all_covers: bool = False) -> Dict[str, Any]:
        try:
            stats = self._lib.get_backup_stats(include_all_covers=bool(include_all_covers))
            return api_ok(**stats)
        except Exception as e:
            return api_err(f"Ошибка подсчёта данных: {e}")

    def export_backup_zip(self, include_all_covers: bool = False) -> Dict[str, Any]:
        if not self._window or self._webview is None:
            return api_err("Окно лаунчера недоступно.")
        today = datetime.now().strftime("%Y-%m-%d")
        out_path = save_file_dialog(
            self._window,
            self._webview,
            f"game-time-tracker-backup-{today}.zip",
            ("ZIP архивы (*.zip)", "Все файлы (*.*)"),
        )
        if out_path is None:
            return api_err(cancelled=True)
        if out_path.suffix.lower() != ".zip":
            out_path = out_path.with_suffix(".zip")
        try:
            res = self._lib.export_backup_zip(out_path, include_all_covers=bool(include_all_covers))
        except Exception as e:
            return api_err(f"Не удалось создать бэкап: {e}")
        arch_kb = max(1, round(res.get("archive_bytes", 0) / 1024))
        raw_kb = max(1, round(res.get("raw_bytes", 0) / 1024))
        size_str = f"{arch_kb / 1024:.2f} МБ" if arch_kb >= 1024 else f"{arch_kb} КБ"
        res["message"] = (
            f"Бэкап сохранён в {out_path.name} "
            f"(игр: {res.get('games_count', 0)}, файлов: {res.get('files_count', 0)}, "
            f"размер: {size_str} из {raw_kb} КБ)."
        )
        return res

    def pick_backup_zip(self) -> Dict[str, Any]:
        if not self._window or self._webview is None:
            return api_err("Окно лаунчера недоступно.")
        src_path = open_file_dialog(
            self._window,
            self._webview,
            ("ZIP архивы (*.zip)", "Все файлы (*.*)"),
        )
        if src_path is None:
            return api_err(cancelled=True)
        return self._lib.inspect_backup_zip(src_path)

    def restore_backup_zip(self, zip_path: str, mode: str = "merge") -> Dict[str, Any]:
        if self._tracking_running:
            return api_err("Остановите трекинг перед восстановлением из бэкапа.")
        if not zip_path:
            return api_err("Не выбран файл бэкапа.")
        try:
            res = self._lib.import_backup_zip(Path(zip_path), mode=str(mode or "merge"))
        except Exception as e:
            return api_err(f"Ошибка восстановления: {e}")
        if not res.get("ok"):
            return res

        self._games_dirty = True
        self._annotations_cache.clear()
        with self._lock:
            self._analytics_cache.clear()
        self._reload_history_totals()
        try:
            load_network_policy()
        except Exception as e:
            boot_log(f"[RESTORE] Failed to reload network policy: {e}")

        if res.get("mode") == "replace":
            msg = f"Библиотека полностью восстановлена (игр: {res.get('games_replaced', 0)})."
            if res.get("safety_backup"):
                msg += f" Предыдущая копия сохранена в {res['safety_backup']}."
        else:
            parts = []
            if res.get("games_added"):
                parts.append(f"добавлено игр: {res['games_added']}")
            if res.get("games_merged"):
                parts.append(f"объединено игр: {res['games_merged']}")
            if res.get("timeline_lines_added"):
                parts.append(f"новых записей лога: {res['timeline_lines_added']}")
            if res.get("annotations_added"):
                parts.append(f"новых меток: {res['annotations_added']}")
            if res.get("achievements_added"):
                parts.append(f"новых ачивок: {res['achievements_added']}")
            detail = ", ".join(parts) if parts else "новых данных не обнаружено (всё уже актуально)"
            msg = f"Восстановление завершено ({detail})."
        res["message"] = msg
        return res

    def log_ui_event(self, message: str) -> Dict[str, Any]:
        boot_log(f"[UI] {str(message or '')[:1000]}")
        return api_ok()

    def start_tracking(self) -> Dict[str, Any]:
        return self._start_tracking_internal(auto_started=False)

    def stop_tracking(self) -> Dict[str, Any]:
        ok, msg = self._tracker_ctrl.stop()
        return {"ok": ok, "message": msg}


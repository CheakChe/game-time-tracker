"""Доменный миксин LauncherApi: UI-настройки, debug, сеть, здоровье интеграций, бэкапы и управление трекингом."""

from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

from launcher.api_helpers import (
    api_err,
    api_from_result,
    api_ok,
    normalize_api_result,
    open_file_dialog,
    open_folder_dialog,
    save_file_dialog,
    validate_dialog_path,
)
from launcher.autostart import get_autostart_status, set_autostart_enabled
from tracker.platform_gate import SUPPORTS_MENU_BAR, SUPPORTS_SYSTEM_TRAY
from launcher.config import (
    CONFIG_MAX_BYTES,
    apply_portable_app_settings,
    build_portable_app_settings,
    get_public_network_policy,
    load_app_settings,
    load_auto_backup_config,
    load_network_policy,
    sanitize_ui_pref,
    save_app_settings,
    save_auto_backup_config,
    save_network_policy,
    save_ui_prefs,
)
from launcher.runtime import IS_FROZEN, boot_log, open_path_in_os
from launcher.status_controller import tracking_action_label
from library.auto_backup import run_auto_backup, should_run_auto_backup
from library.models import format_size_bytes
from library.network import (
    ALL_ONLINE_SOURCES,
    INTEGRATION_HEALTH,
    NET_MONITOR,
)
from library.secrets import SecretProtectError
from tracker.io_utils import (
    atomic_write_json,
    atomic_write_text,
    loads_json_bounded,
    read_text_bounded,
)
from tracker.state import state_str

__all__ = ["SystemApiMixin"]


class SystemApiMixin:
    def set_ui_pref(self, key: str, value: Any) -> Dict[str, Any]:
        if (maint_err := self._reject_if_maintenance()):
            return maint_err
        k = str(key or "").strip()
        ok, cleaned = sanitize_ui_pref(k, value)
        if not ok:
            return api_err()
        save_ui_prefs({k: cleaned}, config_path=self._config_path)
        return api_ok(value=cleaned)

    def set_ui_prefs(self, prefs: Dict[str, Any]) -> Dict[str, Any]:
        if (maint_err := self._reject_if_maintenance()):
            return maint_err
        if not isinstance(prefs, dict):
            return api_err()
        updates: Dict[str, Any] = {}
        for k, v in prefs.items():
            ok, cleaned = sanitize_ui_pref(str(k or "").strip(), v)
            if ok:
                updates[str(k).strip()] = cleaned
        if not updates:
            return api_err()
        save_ui_prefs(updates, config_path=self._config_path)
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
                    tr._last_debug_trace_sig = None
                    tr._last_debug_trace_ts = -1e9
                active_info.append(f"{tr.profile.process_name}={state_str(tr.current_state)}")
        ts = time.strftime("%H:%M:%S")
        if self._debug_enabled:
            if active_info:
                self._push_log(f"[{ts}] [DEBUG] Подробный лог трекера (Tier 0–3) включён (активные трекеры: {', '.join(active_info)}).")
            elif self._tracking_running:
                self._push_log(f"[{ts}] [DEBUG] Подробный лог трекера (Tier 0–3) включён (трекинг активен, ожидание процесса игры).")
            else:
                self._push_log(
                    f"[{ts}] [DEBUG] Подробный лог трекера (Tier 0–3) включён "
                    f"(трекинг сейчас остановлен — запустите игру или нажмите «{tracking_action_label(False)}»)."
                )
        else:
            self._push_log(f"[{ts}] [DEBUG] Подробный лог трекера (Tier 0–3) выключен.")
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
        return api_ok(policy=get_public_network_policy())

    def set_network_policy(self, policy: Dict[str, Any]) -> Dict[str, Any]:
        if (maint_err := self._reject_if_maintenance()):
            return maint_err
        if not isinstance(policy, dict):
            return api_err("Некорректные настройки сети.")
        try:
            save_network_policy(policy, config_path=self._config_path)
        except SecretProtectError:
            return api_err(
                "Не удалось защитить ключ. Файл настроек не изменён.",
                code="secret_protect_failed",
            )
        except (OSError, TypeError, ValueError):
            return api_err(
                "Не удалось записать настройки сети. Файл не изменён.",
                code="config_write_failed",
            )
        public_pol = get_public_network_policy()
        if public_pol.get("offline_mode"):
            msg = "Включён офлайн-режим: внешние запросы отключены."
        else:
            en = sum(1 for v in (public_pol.get("enabled_sources") or {}).values() if v)
            tot = len(ALL_ONLINE_SOURCES)
            msg = f"Настройки сети сохранены (активно источников: {en}/{tot})."
        return api_ok(policy=public_pol, message=msg)

    def get_backup_stats(self, include_all_covers: bool = False) -> Dict[str, Any]:
        try:
            stats = self._lib.get_backup_stats(include_all_covers=bool(include_all_covers))
            return api_ok(**stats)
        except Exception as e:
            return api_err(f"Ошибка подсчёта данных: {e}")

    def export_backup_zip(self, include_all_covers: bool = False) -> Dict[str, Any]:
        win_err = self._require_window()
        if win_err:
            return win_err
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
        if (path_err := validate_dialog_path(
            out_path,
            message="Недопустимый путь сохранения бэкапа (UNC-пути и символические ссылки запрещены).",
        )):
            return path_err
        with self._maintenance_guard() as (acquired, guard_err, _):
            if not acquired:
                return guard_err
            try:
                res = self._lib.export_backup_zip(out_path, include_all_covers=bool(include_all_covers))
            except Exception as e:
                return api_err(f"Не удалось создать бэкап: {e}")
        if not res.get("ok"):
            return normalize_api_result(res)
        size_str = format_size_bytes(int(res.get("archive_bytes") or 0))
        raw_str = format_size_bytes(int(res.get("raw_bytes") or 0))
        res["message"] = (
            f"Бэкап сохранён в {out_path.name} "
            f"(игр: {res.get('games_count', 0)}, файлов: {res.get('files_count', 0)}, "
            f"размер: {size_str} из {raw_str})."
        )
        return normalize_api_result(res)

    def pick_backup_zip(self) -> Dict[str, Any]:
        win_err = self._require_window()
        if win_err:
            return win_err
        src_path = open_file_dialog(
            self._window,
            self._webview,
            ("ZIP архивы (*.zip)", "Все файлы (*.*)"),
        )
        if src_path is None:
            return api_err(cancelled=True)
        if (path_err := validate_dialog_path(
            src_path,
            message="Недопустимый путь к файлу бэкапа (UNC-пути и символические ссылки запрещены).",
        )):
            return path_err
        return normalize_api_result(self._lib.inspect_backup_zip(src_path))

    def restore_backup_zip(
        self,
        zip_path: str,
        mode: str = "merge",
        apply_app_config: bool = False,
    ) -> Dict[str, Any]:
        if not zip_path:
            return api_err("Не выбран файл бэкапа.")
        with self._maintenance_guard(
            reject_if_tracking=True,
            tracking_msg="Остановите трекинг перед восстановлением из бэкапа.",
        ) as (acquired, guard_err, _):
            if not acquired:
                return guard_err
            try:
                res = self._lib.import_backup_zip(
                    Path(zip_path),
                    mode=str(mode or "merge"),
                    apply_app_config=bool(apply_app_config),
                )
            except Exception as e:
                return api_err(f"Ошибка восстановления: {e}")
        res = normalize_api_result(res)
        # Обычная ошибка не меняет диск. restore_rollback_incomplete — нет:
        # games/ уже заменён архивом, откат не записался, карточки и трекинг
        # нельзя оставлять на прежнем списке и прежних суммах.
        if not res.get("ok") and res.get("code") != "restore_rollback_incomplete":
            return res

        self._games_dirty = True
        self._invalidate_game_caches()
        self._reload_history_totals()
        try:
            load_network_policy(config_path=self._config_path)
        except Exception as e:
            boot_log(f"[RESTORE] Failed to reload network policy: {e}")

        if not res.get("ok"):
            return res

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
            if res.get("config_restored"):
                parts.append("настройки приложения обновлены")
            detail = ", ".join(parts) if parts else "новых данных не обнаружено (всё уже актуально)"
            msg = f"Восстановление завершено ({detail})."
        res["message"] = msg
        return res

    def get_storage_stats(self) -> Dict[str, Any]:
        try:
            with self._lock:
                live_sids = (
                    {tr.jsonl_logger.session_id for tr in self._trackers.values()}
                    if self._tracking_running
                    else set()
                )
            stats = self._lib.inspect_storage(exclude_session_ids=live_sids or None)
            return api_ok(**stats)
        except OSError as e:
            return api_err(f"Ошибка подсчёта хранилища: {e}")

    def optimize_storage(
        self,
        clean_orphaned_icons: bool = True,
        clean_unused_covers: bool = True,
        clean_temp_files: bool = True,
        compact_timelines: bool = False,
    ) -> Dict[str, Any]:
        do_compact = bool(compact_timelines)
        with self._maintenance_guard(
            reject_if_tracking=do_compact,
            tracking_msg="Остановите трекинг перед сжатием журналов timeline.jsonl.",
            on_acquire=lambda: (
                {tr.jsonl_logger.session_id for tr in self._trackers.values()}
                if self._tracking_running
                else set()
            ),
        ) as (acquired, guard_err, live_sids):
            if not acquired:
                return guard_err
            try:
                res = self._lib.optimize_storage(
                    clean_orphaned_icons=bool(clean_orphaned_icons),
                    clean_unused_covers=bool(clean_unused_covers),
                    clean_temp_files=bool(clean_temp_files),
                    compact_timelines=do_compact,
                    exclude_session_ids=live_sids or None,
                )
            except OSError as e:
                return api_err(f"Ошибка оптимизации хранилища: {e}")

        res = normalize_api_result(res)
        if not res.get("ok"):
            return res

        self._invalidate_game_caches()
        if res.get("compacted_games"):
            self._reload_history_totals()

        parts: List[str] = []
        if res.get("removed_icons"):
            parts.append(f"иконок ачивок: {res['removed_icons']}")
        if res.get("removed_covers"):
            parts.append(f"обложек: {res['removed_covers']}")
        if res.get("removed_temp_files"):
            parts.append(f"временных/кэш-файлов: {res['removed_temp_files']}")
        if res.get("merged_intervals"):
            parts.append(f"склеено интервалов: {res['merged_intervals']}")

        freed = int(res.get("freed_bytes") or 0)
        freed_str = format_size_bytes(freed)

        if parts:
            res["message"] = f"Хранилище оптимизировано ({', '.join(parts)}; освобождено {freed_str})."
        else:
            res["message"] = "Хранилище уже оптимально — удалять или сжимать нечего."
        return res

    def log_ui_event(self, message: str) -> Dict[str, Any]:
        boot_log(f"[UI] {str(message or '')[:1000]}")
        return api_ok()

    def start_tracking(self) -> Dict[str, Any]:
        res = self._start_tracking_internal(auto_started=False)
        if res.get("ok"):
            save_app_settings({"manual_tracking_enabled": True}, config_path=self._config_path)
        return res

    def stop_tracking(self) -> Dict[str, Any]:
        ok, msg = self._tracker_ctrl.stop()
        if ok:
            save_app_settings({"manual_tracking_enabled": False}, config_path=self._config_path)
        return api_from_result(ok, msg)


    def get_auto_backup_config(self) -> Dict[str, Any]:
        return api_ok(config=load_auto_backup_config(config_path=self._config_path))

    def set_auto_backup_config(self, cfg: Dict[str, Any]) -> Dict[str, Any]:
        if (maint_err := self._reject_if_maintenance()):
            return maint_err
        if not isinstance(cfg, dict):
            return api_err("Некорректные настройки авто-бэкапа.")
        cur = load_auto_backup_config(config_path=self._config_path)
        merged = dict(cur)
        for k in ("enabled", "target_dir", "interval_hours", "keep_count", "include_all_covers"):
            if k in cfg:
                merged[k] = cfg[k]
        saved = save_auto_backup_config(merged, config_path=self._config_path)
        return api_ok(config=saved, message="Настройки авто-бэкапа сохранены.")

    def pick_auto_backup_dir(self) -> Dict[str, Any]:
        win_err = self._require_window()
        if win_err:
            return win_err
        chosen = open_folder_dialog(self._window, self._webview)
        if chosen is None:
            return api_err(cancelled=True)
        if (path_err := validate_dialog_path(
            chosen,
            message="Недопустимый путь папки авто-бэкапа (UNC-пути и символические ссылки запрещены).",
        )):
            return path_err
        return api_ok(path=str(chosen))

    def _maybe_run_auto_backup_bg(self) -> None:
        try:
            cfg = load_auto_backup_config(config_path=self._config_path)
            if not should_run_auto_backup(cfg):
                return
            with self._maintenance_guard() as (acquired, _, _):
                if not acquired:
                    return
                res = run_auto_backup(self._lib, cfg)
            if res.get("ok"):
                self._record_auto_backup_result(res)
                boot_log(f"[AUTO-BACKUP] Создан архив {res['filename']}")
            else:
                boot_log(f"[AUTO-BACKUP] Ошибка: {res.get('error')}")
        except Exception as exc:
            boot_log(f"[AUTO-BACKUP] Исключение: {exc}")

    def _record_auto_backup_result(self, res: Dict[str, Any]) -> Dict[str, Any]:
        """Обновляет метаданные последнего авто-бэкапа поверх актуального конфига без перезаписи новых настроек."""
        fresh_cfg = load_auto_backup_config(config_path=self._config_path)
        fresh_cfg["last_run_ts"] = res["created_ts"]
        fresh_cfg["last_run_at"] = res["created_at"]
        fresh_cfg["last_archive_path"] = res["path"]
        return save_auto_backup_config(fresh_cfg, config_path=self._config_path)

    def run_auto_backup_now(self) -> Dict[str, Any]:
        with self._maintenance_guard() as (acquired, guard_err, _):
            if not acquired:
                return guard_err
            cfg = load_auto_backup_config(config_path=self._config_path)
            res = run_auto_backup(self._lib, cfg)
        if not res.get("ok"):
            return api_err(str(res.get("error") or "Ошибка создания авто-бэкапа."))
        saved_cfg = self._record_auto_backup_result(res)
        return api_ok(
            config=saved_cfg,
            path=res["path"],
            filename=res["filename"],
            rotated_count=res["rotated_count"],
            message=f"Авто-бэкап создан: {res['filename']}",
        )


    def export_app_settings_json(self) -> Dict[str, Any]:
        win_err = self._require_window()
        if win_err:
            return win_err
        today = datetime.now().strftime("%Y-%m-%d")
        out_path = save_file_dialog(
            self._window,
            self._webview,
            f"game-time-tracker-settings-{today}.json",
            ("JSON файлы (*.json)", "Все файлы (*.*)"),
        )
        if out_path is None:
            return api_err(cancelled=True)
        if out_path.suffix.lower() != ".json":
            out_path = out_path.with_suffix(".json")
        if (path_err := validate_dialog_path(
            out_path,
            message="Недопустимый путь сохранения (UNC-пути и символические ссылки запрещены).",
        )):
            return path_err
        payload = build_portable_app_settings(config_path=self._config_path)
        try:
            atomic_write_json(out_path, payload, indent=2)
        except OSError as e:
            return api_err(f"Не удалось сохранить настройки: {e}")
        return api_ok(
            path=str(out_path),
            filename=out_path.name,
            message=f"Настройки приложения экспортированы в {out_path.name} (без секретов и локальных путей).",
        )

    def import_app_settings_json(self) -> Dict[str, Any]:
        if (maint_err := self._reject_if_maintenance()):
            return maint_err
        win_err = self._require_window()
        if win_err:
            return win_err
        src_path = open_file_dialog(
            self._window,
            self._webview,
            ("JSON файлы (*.json)", "Все файлы (*.*)"),
        )
        if src_path is None:
            return api_err(cancelled=True)
        if (maint_err := self._reject_if_maintenance()):
            return maint_err
        if (path_err := validate_dialog_path(
            src_path,
            message="Недопустимый путь к файлу настроек (UNC-пути и символические ссылки запрещены).",
        )):
            return path_err
        try:
            raw_text = read_text_bounded(src_path, CONFIG_MAX_BYTES, encodings=("utf-8-sig", "utf-8"))
            parsed = loads_json_bounded(raw_text, max_bytes=CONFIG_MAX_BYTES, max_depth=16)
            applied_sections, warnings = apply_portable_app_settings(parsed, config_path=self._config_path)
        except (OSError, ValueError) as e:
            return api_err(f"Не удалось импортировать настройки: {e}")

        msg = f"Настройки приложения импортированы ({', '.join(applied_sections)})."
        if warnings:
            msg += " Замечания: " + "; ".join(warnings[:2])
        return api_ok(
            applied_sections=applied_sections,
            warnings=warnings,
            policy=get_public_network_policy(),
            app_settings=load_app_settings(config_path=self._config_path),
            message=msg,
        )

    def get_app_settings(self) -> Dict[str, Any]:
        settings = load_app_settings(config_path=self._config_path)
        auto_status = get_autostart_status()
        if auto_status.get("supported"):
            settings["autostart"] = bool(auto_status.get("enabled", False))
        return api_ok(
            settings=settings,
            autostart_supported=bool(auto_status.get("supported", False)),
            autostart_registered=bool(auto_status.get("enabled", False)),
            autostart_path_matches=bool(auto_status.get("path_matches", False)),
            tray_supported=bool(SUPPORTS_SYSTEM_TRAY or SUPPORTS_MENU_BAR),
            app_dir=str(self._base_dir),
            is_frozen=bool(IS_FROZEN),
        )

    def set_app_settings(self, settings: Dict[str, Any]) -> Dict[str, Any]:
        if (maint_err := self._reject_if_maintenance()):
            return maint_err
        if not isinstance(settings, dict):
            return api_err("Некорректные настройки приложения.")

        updates: Dict[str, Any] = {}
        for key in ("close_to_tray", "start_minimized_to_tray"):
            if key in settings:
                updates[key] = bool(settings[key])

        if "autostart" in settings:
            want_auto = bool(settings["autostart"])
            auto_res = set_autostart_enabled(want_auto)
            if not auto_res.get("ok"):
                if want_auto or auto_res.get("supported", False):
                    return api_err(str(auto_res.get("error") or "Не удалось изменить автозапуск."))
                updates["autostart"] = False
            else:
                updates["autostart"] = bool(auto_res.get("enabled", want_auto))

        saved = save_app_settings(updates, config_path=self._config_path)
        auto_status = get_autostart_status()
        if auto_status.get("supported"):
            saved["autostart"] = bool(auto_status.get("enabled", False))
        return api_ok(
            settings=saved,
            autostart_supported=bool(auto_status.get("supported", False)),
            autostart_registered=bool(auto_status.get("enabled", False)),
            autostart_path_matches=bool(auto_status.get("path_matches", False)),
            tray_supported=bool(SUPPORTS_SYSTEM_TRAY or SUPPORTS_MENU_BAR),
            message="Настройки приложения сохранены.",
        )

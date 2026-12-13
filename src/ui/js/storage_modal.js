/**
 * Слой 3 (Feature Module — Бэкап и обслуживание хранилища):
 * - резервное копирование и восстановление библиотеки (.zip);
 * - диагностика и безопасная оптимизация хранилища (осиротевшие иконки ачивок,
 *   неиспользуемые обложки, устаревшие временные/кэш-файлы, сжатие timeline.jsonl).
 */

import { callApi, isApiReady } from "./api.js";
import { esc, fmtBytes } from "./utils.js";
import { APP_HOOKS, STATE } from "./state.js";
import { appConfirm, closeModal, openModal, setHidden, showToast, withBusyButton } from "./ui_primitives.js";

let _pendingBackupInspect = null;
let _lastStorageStats = null;
let _backupStatsReqId = 0;
let _storageStatsReqId = 0;

function cancelBackupRestorePreview() {
  _pendingBackupInspect = null;
  const box = document.getElementById("backupInspectBox");
  const cancelBtn = document.getElementById("backupConfirmCancelBtn");
  const confirmBtn = document.getElementById("backupConfirmRestoreBtn");
  if (box) {
    setHidden(box, true);
    box.innerHTML = "";
  }
  setHidden(cancelBtn, true);
  setHidden(confirmBtn, true);
}

async function openBackupModal() {
  cancelBackupRestorePreview();
  const cb = document.getElementById("backupAllCoversCb");
  if (cb) cb.checked = false;
  const mergeRadio = document.querySelector('input[name="backupRestoreMode"][value="merge"]');
  if (mergeRadio) mergeRadio.checked = true;
  const applyCfgCb = document.getElementById("backupMergeApplyConfigCb");
  if (applyCfgCb) applyCfgCb.checked = false;
  syncBackupMergeConfigVisibility();
  const iconsCb = document.getElementById("storageCleanIconsCb");
  const coversCb = document.getElementById("storageCleanCoversCb");
  const compactCb = document.getElementById("storageCompactTimelinesCb");
  if (iconsCb) iconsCb.checked = true;
  if (coversCb) coversCb.checked = true;
  if (compactCb) compactCb.checked = false;
  openModal("backupModal");
  await Promise.all([refreshBackupStats(), refreshStorageStats(), refreshAutoBackupConfig()]);
}

async function refreshBackupStats() {
  const el = document.getElementById("backupStatsText");
  const cb = document.getElementById("backupAllCoversCb");
  if (!el || !isApiReady()) return;
  const reqId = ++_backupStatsReqId;
  el.textContent = "Подсчёт данных…";
  try {
    const res = await callApi("get_backup_stats", [!!(cb && cb.checked)]);
    if (reqId !== _backupStatsReqId) return;
    if (res && res.ok) {
      el.textContent = `Игр: ${res.games_count} · Файлов: ${res.files_count} · ~${fmtBytes(res.raw_bytes)} до сжатия`;
    } else {
      el.textContent = (res && res.error) || "Не удалось подсчитать данные";
    }
  } catch (_) {
    if (reqId !== _backupStatsReqId) return;
    el.textContent = "Ошибка подсчёта данных";
  }
}

async function runExportBackupZip() {
  if (!isApiReady()) return;
  const cb = document.getElementById("backupAllCoversCb");
  await withBusyButton("backupExportBtn", "Сохранение…", async () => {
    try {
      const res = await callApi("export_backup_zip", [!!(cb && cb.checked)], {
        onError: showToast,
        fallbackError: "Не удалось создать бэкап",
      });
      if (res.cancelled || !res.ok) return;
      showToast(res.message || "Бэкап сохранён");
    } catch (e) {
      showToast("Ошибка создания бэкапа: " + (e && e.message ? e.message : String(e)));
    }
  });
}

async function pickBackupZipForRestore() {
  if (!isApiReady()) return;
  await withBusyButton("backupPickBtn", "Проверка…", async () => {
    try {
      const res = await callApi("pick_backup_zip", [], {
        onError: showToast,
        fallbackError: "Некорректный файл бэкапа",
      });
      if (res.cancelled) return;
      if (!res.ok) {
        cancelBackupRestorePreview();
        return;
      }
      _pendingBackupInspect = res;
      const box = document.getElementById("backupInspectBox");
      const cancelBtn = document.getElementById("backupConfirmCancelBtn");
      const confirmBtn = document.getElementById("backupConfirmRestoreBtn");
      const dt = res.created_at ? res.created_at.replace("T", " ").replace("Z", " UTC") : "неизвестно";
      if (box) {
        box.innerHTML =
          `<div class="u-fw-700 u-c-text-strong">${esc(res.filename)}</div>`
          + `<div class="u-c-text-dim">Создан: ${esc(dt)} · Игр: <strong class="u-c-text-strong">${res.games_count}</strong> · Файлов: ${res.files_count} · ${fmtBytes(res.archive_bytes)}</div>`
          + `<div class="u-c-green u-mt-2px">✓ Целостность архива и SHA-256 подтверждены</div>`;
        setHidden(box, false);
      }
      setHidden(cancelBtn, false);
      setHidden(confirmBtn, false);
    } catch (e) {
      showToast("Ошибка чтения архива: " + (e && e.message ? e.message : String(e)));
    }
  });
}

function syncBackupMergeConfigVisibility() {
  const modeEl = document.querySelector('input[name="backupRestoreMode"]:checked');
  const isMerge = !modeEl || modeEl.value === "merge";
  setHidden("backupMergeApplyConfigWrap", !isMerge);
}

async function confirmRestoreBackupZip() {
  if (!isApiReady() || !_pendingBackupInspect || !_pendingBackupInspect.path) return;
  const modeEl = document.querySelector('input[name="backupRestoreMode"]:checked');
  const mode = modeEl ? modeEl.value : "merge";
  const applyAppConfig = mode === "merge" && !!document.getElementById("backupMergeApplyConfigCb")?.checked;
  await withBusyButton("backupConfirmRestoreBtn", "Восстановление…", async () => {
    try {
      const res = await callApi("restore_backup_zip", [_pendingBackupInspect.path, mode, applyAppConfig], {
        onError: showToast,
        fallbackError: "Не удалось восстановить бэкап",
      });
      if (!res.ok) return;
      closeModal("backupModal");
      cancelBackupRestorePreview();
      if (res.config_restored || mode === "replace") {
        STATE._uiPrefsLoaded = false;
      }
      await APP_HOOKS.bootstrap();
      showToast(res.message || "Бэкап восстановлен");
    } catch (e) {
      showToast("Ошибка восстановления: " + (e && e.message ? e.message : String(e)));
    }
  });
}

async function runExportAppSettingsJson(btnEl = null) {
  if (!isApiReady()) return;
  await withBusyButton(btnEl || "appSettingsExportBtn", "Экспорт…", async () => {
    const res = await callApi("export_app_settings_json", [], {
      onError: showToast,
      fallbackError: "Не удалось экспортировать настройки",
    });
    if (!res.ok || res.cancelled) return;
    showToast(res.message || "Настройки экспортированы");
  });
}

async function runImportAppSettingsJson(btnEl = null) {
  if (!isApiReady()) return;
  await withBusyButton(btnEl || "appSettingsImportBtn", "Импорт…", async () => {
    const res = await callApi("import_app_settings_json", [], {
      onError: showToast,
      fallbackError: "Не удалось импортировать настройки",
    });
    if (!res.ok || res.cancelled) return;
    STATE._uiPrefsLoaded = false;
    await APP_HOOKS.bootstrap();
    await refreshAutoBackupConfig();
    const appModal = document.getElementById("appSettingsModal");
    if (appModal && appModal.classList.contains("open")) {
      await refreshAppSettingsModal();
    }
    showToast(res.message || "Настройки импортированы");
  });
}

function _applyPlatformSettingsCopy() {
  const mac = !!(STATE.platform && STATE.platform.os === "macos");
  const title = document.getElementById("appSettingsPlatformTitle");
  const closeText = document.getElementById("appSettingCloseToTrayText");
  const startText = document.getElementById("appSettingStartMinText");
  const autoText = document.getElementById("appSettingAutostartText");
  if (title) {
    title.textContent = mac ? "Строка меню и вход в macOS" : "Системный трей и запуск Windows";
  }
  if (closeText) {
    closeText.textContent = mac
      ? "При закрытии окна оставлять приложение в строке меню"
      : "Сворачивать в системный трей при закрытии окна (трекер продолжит работу в фоне)";
  }
  if (startText) {
    startText.textContent = mac
      ? "При автовходе открывать свёрнутым в строку меню"
      : "Запускать свёрнутым в трей при автозапуске Windows";
  }
  if (autoText) {
    autoText.textContent = mac
      ? "Запускать автоматически при входе в macOS"
      : "Запускать автоматически при входе в Windows (HKCU Run)";
  }
}

async function refreshAppSettingsModal() {
  _applyPlatformSettingsCopy();
  if (!isApiReady()) return;
  const res = await callApi("get_app_settings", [], { silent: true });
  if (!res || !res.ok || !res.settings) return;
  const cfg = res.settings;
  const closeCb = document.getElementById("appSettingCloseToTrayCb");
  const startMinCb = document.getElementById("appSettingStartMinCb");
  const autoCb = document.getElementById("appSettingAutostartCb");
  const hintEl = document.getElementById("appSettingsAutostartHint");
  const mac = !!(STATE.platform && STATE.platform.os === "macos");

  const trayOk = res.tray_supported !== false;
  if (closeCb) {
    closeCb.checked = !!cfg.close_to_tray;
    closeCb.disabled = !trayOk;
  }
  if (startMinCb) {
    startMinCb.checked = !!cfg.start_minimized_to_tray;
    startMinCb.disabled = !trayOk;
  }
  if (autoCb) {
    autoCb.checked = !!cfg.autostart;
    autoCb.disabled = !res.autostart_supported;
  }
  if (hintEl) {
    if (!res.autostart_supported) {
      hintEl.textContent = "Автозапуск и системный трей Windows недоступны в текущей ОС.";
    } else if (res.autostart_registered && !res.autostart_path_matches) {
      hintEl.textContent = mac
        ? "Автозапуск указывает на другой путь — нажмите «Сохранить», чтобы обновить команду."
        : "Автозапуск включён в реестре, но указывает на другой путь — нажмите «Сохранить», чтобы обновить команду.";
    } else if (res.autostart_registered) {
      hintEl.textContent = mac
        ? "Автозапуск активен и сработает при следующем входе в систему."
        : "Автозапуск активен (HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run).";
    } else {
      hintEl.textContent = mac
        ? "Закрытое окно остаётся в строке меню. Автозапуск сработает при следующем входе."
        : "При сворачивании в трей открыть окно или выйти можно через иконку в области уведомлений.";
    }
  }
}

async function openAppSettingsModal() {
  openModal("appSettingsModal");
  await refreshAppSettingsModal();
}

async function saveAppSettingsModal(btnEl = null) {
  if (!isApiReady()) return;
  const autoCb = document.getElementById("appSettingAutostartCb");
  const payload = {
    close_to_tray: !!document.getElementById("appSettingCloseToTrayCb")?.checked,
    start_minimized_to_tray: !!document.getElementById("appSettingStartMinCb")?.checked,
  };
  if (autoCb && !autoCb.disabled) {
    payload.autostart = !!autoCb.checked;
  }
  await withBusyButton(btnEl || "appSettingsSaveBtn", "Сохранение…", async () => {
    const res = await callApi("set_app_settings", [payload], {
      onError: showToast,
      fallbackError: "Не удалось сохранить настройки приложения",
    });
    if (!res.ok) return;
    await refreshAppSettingsModal();
    showToast(res.message || "Настройки приложения сохранены");
  });
}

async function refreshStorageStats() {
  const el = document.getElementById("storageStatsText");
  if (!el || !isApiReady()) return;
  const reqId = ++_storageStatsReqId;
  el.textContent = "Анализ хранилища…";
  try {
    const res = await callApi("get_storage_stats", []);
    if (reqId !== _storageStatsReqId) return;
    if (res && res.ok) {
      _lastStorageStats = res;
      const parts = [
        `Всего: ${fmtBytes(res.total_bytes || 0)}`,
        `иконок: ${res.orphaned_icons_count || 0}`,
        `обложек: ${res.unused_covers_count || 0}`,
      ];
      if ((res.stale_temp_count || 0) > 0) {
        parts.push(`кэш/tmp: ${res.stale_temp_count}`);
      }
      if ((res.compactable_intervals || 0) > 0) {
        parts.push(`интервалов: ${res.compactable_intervals}`);
      }
      if ((res.reclaimable_bytes || 0) > 0) {
        parts.push(`можно освободить ~${fmtBytes(res.reclaimable_bytes)}`);
      } else {
        parts.push("лишних файлов не найдено");
      }
      el.textContent = parts.join(" · ");
    } else {
      el.textContent = (res && res.error) || "Не удалось проанализировать хранилище";
    }
  } catch (_) {
    if (reqId !== _storageStatsReqId) return;
    el.textContent = "Ошибка анализа хранилища";
  }
}

async function runOptimizeStorage() {
  if (!isApiReady()) return;
  const cleanIcons = !!(document.getElementById("storageCleanIconsCb")?.checked);
  const cleanCovers = !!(document.getElementById("storageCleanCoversCb")?.checked);
  const compactTimelines = !!(document.getElementById("storageCompactTimelinesCb")?.checked);

  if (!cleanIcons && !cleanCovers && !compactTimelines) {
    showToast("Выберите хотя бы один пункт оптимизации");
    return;
  }

  if (compactTimelines) {
    const intervalsHint = _lastStorageStats && _lastStorageStats.compactable_intervals
      ? ` Будет склеено смежных интервалов: ${_lastStorageStats.compactable_intervals}.`
      : "";
    const confirmed = await appConfirm({
      title: "Оптимизация и сжатие журналов",
      message: "Выполнить очистку хранилища и сжатие архивных сессий timeline.jsonl?",
      detail: `Подряд идущие одинаковые микро-интервалы в завершённых сессиях будут склеены атомарно без изменения итогового времени и событий смертей.${intervalsHint}`,
      confirmText: "Оптимизировать",
      danger: false,
    });
    if (!confirmed) return;
  }

  await withBusyButton("storageOptimizeBtn", "Оптимизация…", async () => {
    try {
      const res = await callApi("optimize_storage", [cleanIcons, cleanCovers, true, compactTimelines], {
        onError: showToast,
        fallbackError: "Не удалось оптимизировать хранилище",
      });
      if (!res.ok) return;
      showToast(res.message || "Хранилище оптимизировано");
      await Promise.all([refreshStorageStats(), refreshBackupStats()]);
      if (res.compacted_games > 0) {
        await APP_HOOKS.bootstrap();
      }
    } catch (e) {
      showToast("Ошибка оптимизации: " + (e && e.message ? e.message : String(e)));
    }
  });
}


async function refreshAutoBackupConfig() {
  if (!isApiReady()) return;
  const res = await callApi("get_auto_backup_config", [], { silent: true });
  if (!res || !res.ok || !res.config) return;
  const cfg = res.config;
  const cb = document.getElementById("autoBackupEnabledCb");
  const dirInp = document.getElementById("autoBackupDirInput");
  const intInp = document.getElementById("autoBackupIntervalInput");
  const keepInp = document.getElementById("autoBackupKeepInput");
  const coversCb = document.getElementById("autoBackupAllCoversCb");
  const stEl = document.getElementById("autoBackupStatusText");
  if (cb) cb.checked = !!cfg.enabled;
  if (dirInp) dirInp.value = cfg.target_dir || "";
  if (intInp) intInp.value = String(cfg.interval_hours || 24);
  if (keepInp) keepInp.value = String(cfg.keep_count || 5);
  if (coversCb) coversCb.checked = !!cfg.include_all_covers;
  if (stEl) {
    if (!cfg.enabled) {
      stEl.textContent = "Авто-бэкап отключён";
    } else if (cfg.last_run_at) {
      stEl.textContent = `Включён · Последний: ${cfg.last_run_at}`;
    } else {
      stEl.textContent = "Включён · Ещё не запускался";
    }
  }
}

async function pickAutoBackupDir() {
  const res = await callApi("pick_auto_backup_dir", []);
  if (res && res.ok && res.path) {
    const dirInp = document.getElementById("autoBackupDirInput");
    if (dirInp) dirInp.value = res.path;
  }
}

async function saveAutoBackupConfig() {
  const cfg = {
    enabled: !!document.getElementById("autoBackupEnabledCb")?.checked,
    target_dir: (document.getElementById("autoBackupDirInput")?.value || "").trim(),
    interval_hours: Number(document.getElementById("autoBackupIntervalInput")?.value || 24),
    keep_count: Number(document.getElementById("autoBackupKeepInput")?.value || 5),
    include_all_covers: !!document.getElementById("autoBackupAllCoversCb")?.checked,
  };
  await withBusyButton("autoBackupSaveBtn", "Сохраняю…", async () => {
    const res = await callApi("set_auto_backup_config", [cfg], { onError: showToast });
    if (res && res.ok) {
      showToast(res.message || "Настройки авто-бэкапа сохранены");
      await refreshAutoBackupConfig();
    }
  });
}

async function runAutoBackupNow() {
  await withBusyButton("autoBackupRunBtn", "Создаю…", async () => {
    const res = await callApi("run_auto_backup_now", [], { onError: showToast });
    if (res && res.ok) {
      showToast(res.message || "Авто-бэкап создан");
      await refreshAutoBackupConfig();
    }
  });
}

function registerStorageModalActions(reg) {
  reg.onClick("backup-open", () => openBackupModal());
  reg.onChange("backup-stats-refresh", () => refreshBackupStats());
  reg.onClick("backup-export", () => runExportBackupZip());
  reg.onClick("backup-pick-zip", () => pickBackupZipForRestore());
  reg.onClick("backup-restore-cancel", () => cancelBackupRestorePreview());
  reg.onChange("backup-restore-mode-change", () => syncBackupMergeConfigVisibility());
  reg.onClick("backup-restore-confirm", () => confirmRestoreBackupZip());
  reg.onClick("app-settings-open", () => openAppSettingsModal());
  reg.onClick("app-settings-save", (el) => saveAppSettingsModal(el));
  reg.onClick("app-settings-export", (el) => runExportAppSettingsJson(el));
  reg.onClick("app-settings-import", (el) => runImportAppSettingsJson(el));
  reg.onClick("storage-optimize", () => runOptimizeStorage());
  reg.onClick("auto-backup-pick-dir", () => pickAutoBackupDir());
  reg.onClick("auto-backup-save", () => saveAutoBackupConfig());
  reg.onClick("auto-backup-run", () => runAutoBackupNow());
}

export {
  openAppSettingsModal,
  openBackupModal,
  registerStorageModalActions,
};

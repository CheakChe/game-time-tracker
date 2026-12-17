/**
 * Слой 3 (Feature — Модалка сканирования ПК):
 * сканирование установленных игр Steam/Epic/GOG/Xbox/Ubisoft/EA/Itch/Minecraft/Horizon/эмуляторов
 * и фоновый импорт выбранных игр с прогресс-баром.
 */

import { callApi, hasApiMethod, isApiReady } from "./api.js";
import { esc, fmtDur, storeLabel } from "./utils.js";
import { APP_HOOKS, STATE } from "./state.js";
import {
  closeModal,
  hideBgJob,
  openModal,
  renderEmptyState,
  renderErrorBanner,
  renderLoadingState,
  setElStyle,
  setHidden,
  showBgJob,
  showToast,
} from "./ui_primitives.js";

let _scanModalPollTimer = null;
let _scanModalPollSeq = 0;
let _scanModalOpening = false;
let _importBgPollTimer = null;
let _importBgPollSeq = 0;

/* Scan Modal & Live Progress */
function updateScanSelectionSummary() {
  const chks = [...document.querySelectorAll(".scan-chk")];
  let totalSel = 0;
  let newSel = 0;
  let updSel = 0;
  let forceSel = 0;
  for (const el of chks) {
    if (!el.checked) continue;
    totalSel += 1;
    const g = STATE.scanned[Number(el.dataset.idx)];
    if (!g || !g.already_added) newSel += 1;
    else if (g.needs_relink) updSel += 1;
    else forceSel += 1;
  }
  const cntEl = document.getElementById("scanSelectedCount");
  if (cntEl) {
    const parts = [];
    if (newSel) parts.push(`новых: ${newSel}`);
    if (updSel) parts.push(`обновлений: ${updSel}`);
    if (forceSel) parts.push(`перескан: ${forceSel}`);
    cntEl.innerHTML = parts.length
      ? `Выбрано: <b>${totalSel}</b> <span class="u-c-text-muted">(${parts.join(", ")})</span>`
      : `Выбрано: <b>${totalSel}</b>`;
  }
  const btn = document.getElementById("scanConfirmBtn");
  if (btn) {
    btn.disabled = totalSel === 0;
    if (totalSel === 0) btn.textContent = "Выберите игры";
    else if (newSel > 0 && (updSel > 0 || forceSel > 0)) btn.textContent = `Применить выбранные (${totalSel})`;
    else if (newSel > 0) btn.textContent = `Добавить выбранные (${totalSel})`;
    else btn.textContent = `Обновить выбранные (${totalSel})`;
  }
}

function renderScannedList(games) {
  STATE.scanned = games || [];
  const progBox = document.getElementById("scanProgBox");
  setHidden(progBox, true);
  const stEl = document.getElementById("scanStatus");
  if (stEl) {
    if (STATE.scanned.length) {
      const updatesCount = STATE.scanned.filter((g) => !g.already_added || g.needs_relink).length;
      stEl.innerHTML = `<div class="u-d-flex u-justify-space-between u-items-center u-gap-8px u-flex-wrap">
        <div class="u-d-flex u-items-center u-gap-10px u-flex-wrap">
          <span>Найдено: <b>${STATE.scanned.length}</b></span>
          <span id="scanSelectedCount">Выбрано: <b>0</b></span>
        </div>
        <div class="u-d-flex u-gap-6px u-flex-wrap">
          <button type="button" class="btn u-h-26px u-p-0-9px u-fs-11d5px" data-action="scan-select" data-mode="updates" title="Выбрать новые игры и те, у которых есть обновления">С обновлениями (${updatesCount})</button>
          <button type="button" class="btn u-h-26px u-p-0-9px u-fs-11d5px" data-action="scan-select" data-mode="new">Только новые</button>
          <button type="button" class="btn u-h-26px u-p-0-9px u-fs-11d5px" data-action="scan-select" data-mode="all">Выбрать все</button>
          <button type="button" class="btn u-h-26px u-p-0-9px u-fs-11d5px" data-action="scan-select" data-mode="none">Снять все</button>
        </div>
      </div>`;
    } else {
      stEl.textContent = "Установленные игры в Steam, Epic, GOG, Minecraft и Horizon не найдены.";
    }
  }
  const listEl = document.getElementById("scanList");
  if (!listEl) return;
  listEl.innerHTML = STATE.scanned.map((g, i) => {
    const reasons = Array.isArray(g.update_reasons) ? g.update_reasons : [];
    const hasUpdates = !!g.needs_relink || reasons.length > 0;
    const checked = !g.already_added || hasUpdates;
    const reasonsText = reasons.length ? reasons.join(", ") : "привязка и метаданные";
    const badge = !g.already_added
      ? `<span class="u-fs-11d5px u-c-accent u-ws-nowrap">Новая</span>`
      : (hasUpdates
        ? `<span class="u-fs-11d5px u-c-amber u-ws-nowrap" title="Будет обновлено: ${esc(reasonsText)}">Обновится: ${esc(reasons.slice(0, 2).join(", "))}${reasons.length > 2 ? ` +${reasons.length - 2}` : ""}</span>`
        : `<span class="u-fs-11d5px u-c-text-muted u-ws-nowrap" title="Все поля и метаданные уже заполнены">Актуальна · обновлять нечего</span>`);
    return `
      <label class="check-row u-p-7px-10px u-bg-bg-input u-br-8px u-justify-space-between">
        <div class="u-d-flex u-items-center u-gap-9px u-minw-0">
          <input type="checkbox" class="scan-chk" data-idx="${i}" data-change="scan-chk-change" ${checked ? "checked" : ""} />
          <div class="u-minw-0">
            <div class="u-fw-600 u-ov-hidden u-to-ellipsis u-ws-nowrap">${esc(g.title)}</div>
            <div class="u-fs-11d5px u-c-text-dim">${esc(storeLabel(g.store))} · ${esc(g.process_name)}${g.store_playtime_sec > 0 ? ` · ${fmtDur(g.store_playtime_sec)}` : ""}</div>
          </div>
        </div>
        ${badge}
      </label>`;
  }).join("");
  updateScanSelectionSummary();
}

function _stopScanModalPolling() {
  _scanModalPollSeq += 1;
  if (_scanModalPollTimer !== null) {
    clearTimeout(_scanModalPollTimer);
    _scanModalPollTimer = null;
  }
}

function _stopImportBgPolling() {
  _importBgPollSeq += 1;
  if (_importBgPollTimer !== null) {
    clearTimeout(_importBgPollTimer);
    _importBgPollTimer = null;
  }
}

function _showScanModalError(msg, progBox) {
  setHidden(progBox, true);
  const stEl = document.getElementById("scanStatus");
  const listEl = document.getElementById("scanList");
  const btn = document.getElementById("scanConfirmBtn");
  const text = msg || "Ошибка сканирования";
  if (stEl) stEl.textContent = text;
  if (listEl) listEl.innerHTML = renderErrorBanner(text);
  if (btn) {
    btn.disabled = true;
    btn.textContent = "Выберите игры";
  }
}

function _startScanModalPolling(progBox) {
  _stopScanModalPolling();
  const seq = _scanModalPollSeq;
  let consecutiveErrs = 0;

  const tick = async () => {
    if (seq !== _scanModalPollSeq) return;
    const modal = document.getElementById("scanModal");
    if (!modal || !modal.classList.contains("open")) {
      _stopScanModalPolling();
      return;
    }
    const p = await callApi("get_scan_progress", [], { silent: true });
    if (seq !== _scanModalPollSeq) return;
    if (!p || !p.ok) {
      consecutiveErrs += 1;
      if (consecutiveErrs >= 5) {
        _stopScanModalPolling();
        _showScanModalError((p && p.error) || "Потеряна связь со сканером. Попробуйте повторить.", progBox);
        return;
      }
      _scanModalPollTimer = setTimeout(tick, 350);
      return;
    }
    consecutiveErrs = 0;
    if (p.phase === "importing" || p.phase === "import_done") {
      _stopScanModalPolling();
      _showScanModalError("Дождитесь завершения импорта игр из сканера.", progBox);
      return;
    }
    const stEl = document.getElementById("scanStatus");
    const detEl = document.getElementById("scanProgDetail");
    const pctEl = document.getElementById("scanProgPct");
    if (stEl) stEl.textContent = p.message || "Сканирование...";
    if (detEl) detEl.textContent = p.detail || "";
    if (pctEl) pctEl.textContent = `${p.percent || 0}%`;
    setElStyle("scanProgFill", "width", `${Math.max(4, p.percent || 0)}%`);
    if (!p.active) {
      _stopScanModalPolling();
      if (p.phase === "scan_done" && p.result) {
        renderScannedList(p.result.games || []);
        await APP_HOOKS.checkNewIntegrationErrors("Сканирование ПК");
      } else {
        _showScanModalError(p.message || "Сканирование не завершено. Попробуйте повторить.", progBox);
      }
      return;
    }
    _scanModalPollTimer = setTimeout(tick, 220);
  };
  _scanModalPollTimer = setTimeout(tick, 220);
}

async function openScanModal() {
  if (_scanModalOpening) return;
  _scanModalOpening = true;
  try {
    _stopScanModalPolling();
    STATE.scanned = [];
    openModal("scanModal");
    const stEl = document.getElementById("scanStatus");
    const listEl = document.getElementById("scanList");
    const btn = document.getElementById("scanConfirmBtn");
    if (stEl) stEl.textContent = "Сканирую Steam, Epic, GOG, Minecraft и Horizon...";
    if (listEl) listEl.innerHTML = "";
    if (btn) {
      btn.disabled = true;
      btn.textContent = "Сканирование...";
    }
    const progBox = document.getElementById("scanProgBox");
    if (progBox) {
      setHidden(progBox, false);
      document.getElementById("scanProgDetail").textContent = "Подготовка сканера...";
      document.getElementById("scanProgPct").textContent = "5%";
      setElStyle("scanProgFill", "width", "5%");
    }

    if (hasApiMethod("start_scan_installed_games")) {
      const st = await callApi("start_scan_installed_games", [], {
        silent: true,
        fallbackError: "Не удалось запустить сканирование",
      });
      if (!st.ok) {
        if (st.code === "scan_in_progress") {
          _startScanModalPolling(progBox);
          return;
        }
        const errMsg = st.error || "Сканирование или импорт уже выполняется.";
        _showScanModalError(errMsg, progBox);
        showToast(errMsg);
        return;
      }
      _startScanModalPolling(progBox);
    } else {
      const res = await callApi("scan_installed_games", [], { onError: showToast });
      if (res && res.ok) {
        renderScannedList(res.games || []);
        await APP_HOOKS.checkNewIntegrationErrors("Сканирование ПК");
      } else {
        _showScanModalError((res && res.error) || "Ошибка сканирования", progBox);
      }
    }
  } finally {
    _scanModalOpening = false;
  }
}

function setScanSelection(mode) {
  document.querySelectorAll(".scan-chk").forEach((el) => {
    const g = STATE.scanned[Number(el.dataset.idx)];
    if (mode === "all") el.checked = true;
    else if (mode === "none") el.checked = false;
    else if (mode === "updates") el.checked = !g.already_added || !!g.needs_relink;
    else el.checked = !g.already_added;
  });
  updateScanSelectionSummary();
}

async function confirmAddScanned() {
  const indices = [...document.querySelectorAll(".scan-chk:checked")].map((el) => Number(el.dataset.idx));
  const chosen = indices.map((i) => STATE.scanned[i]);
  if (!chosen.length) { closeModal("scanModal"); return; }
  const fetchCovers = !!document.getElementById("scanFetchCovers")?.checked;
  _stopScanModalPolling();
  closeModal("scanModal");

  if (hasApiMethod("start_add_scanned_games")) {
    showBgJob(`Добавление игр (0/${chosen.length})...`, "Запуск фоновой загрузки...", 4, false);
    const st = await callApi("start_add_scanned_games", [chosen, fetchCovers], {
      onError: showToast,
      fallbackError: "Не удалось запустить импорт",
    });
    if (!st.ok) {
      hideBgJob();
      return;
    }
    _stopImportBgPolling();
    const seq = _importBgPollSeq;
    let consecutiveErrs = 0;
    const tickImport = async () => {
      if (seq !== _importBgPollSeq) return;
      const p = await callApi("get_scan_progress", [], { silent: true });
      if (seq !== _importBgPollSeq) return;
      if (!p || !p.ok) {
        consecutiveErrs += 1;
        if (consecutiveErrs >= 6) {
          _stopImportBgPolling();
          hideBgJob();
          showToast((p && p.error) || "Потеряна связь с фоновым импортом");
          return;
        }
        _importBgPollTimer = setTimeout(tickImport, 400);
        return;
      }
      consecutiveErrs = 0;
      showBgJob(p.message || "Обработка...", p.detail || "", p.percent || 0, false);
      if (!p.active) {
        _stopImportBgPolling();
        setTimeout(hideBgJob, 900);
        showToast(p.message || "Готово");
        await APP_HOOKS.bootstrap();
        return;
      }
      _importBgPollTimer = setTimeout(tickImport, 250);
    };
    _importBgPollTimer = setTimeout(tickImport, 250);
  } else {
    showBgJob(`Добавляю ${chosen.length} игр...`, "Загружаю обложки и описания...", 50, true);
    const res = await callApi("add_scanned_games", [chosen, fetchCovers], { onError: showToast });
    hideBgJob();
    if (res.ok) showToast(res.message || "Игры добавлены");
    await APP_HOOKS.bootstrap();
  }
}


function registerLibraryScanModalActions(reg) {
  reg.onClick("scan-open", () => openScanModal());
  reg.onClick("scan-select", (el) => setScanSelection(el.dataset.mode));
  reg.onChange("scan-chk-change", () => updateScanSelectionSummary());
  reg.onClick("scan-confirm", () => confirmAddScanned());
}

export {
  registerLibraryScanModalActions,
};

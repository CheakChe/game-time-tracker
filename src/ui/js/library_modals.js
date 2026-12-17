/**
 * Слой 3 (Feature — Модалки библиотеки):
 * сканер Steam/Epic/GOG, политика сети, ручное добавление игры,
 * выбор источника метаданных / HLTB и импорт профиля JSON.
 */

import { callApi, hasApiMethod, isApiReady } from "./api.js";
import { esc, fmtDur, isSafeUiUrl, storeLabel } from "./utils.js";
import { APP_HOOKS, NET_SOURCE_META, STATE, gameBySlug } from "./state.js";
import {
  appConfirm,
  closeModal,
  hideBgJob,
  openModal,
  renderCandidateList,
  renderEmptyState,
  renderErrorBanner,
  renderLoadingState,
  setElStyle,
  setHidden,
  showBgJob,
  showToast,
  withBusyButton,
} from "./ui_primitives.js";

let _manSearchReqId = 0;
let _refSearchReqId = 0;
let _mediaSearchReqId = 0;
let _mediaTargetSlug = "";
let _mediaKind = "cover";
let _mediaCandidates = [];
const _mediaSearchCache = new Map();
const _refSearchCache = new Map();
const _MODAL_SEARCH_CACHE_MAX = 24;

function _putModalSearchCache(map, key, value) {
  if (map.has(key)) map.delete(key);
  map.set(key, value);
  while (map.size > _MODAL_SEARCH_CACHE_MAX) {
    const oldest = map.keys().next().value;
    if (oldest === undefined) break;
    map.delete(oldest);
  }
}

let _scanModalPollTimer = null;
let _scanModalPollSeq = 0;
let _scanModalOpening = false;
let _importBgPollTimer = null;
let _importBgPollSeq = 0;
let _manCandidates = [];
let _manSelectedCandIdx = -1;
let _refCandidates = [];
let _refSelectedCandIdx = -1;
let _refCandMode = "main";
let _refTargetSlug = "";
let _importTargetSlug = "";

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

/* Network Policy Modal */
function updateNetPolicyButton() {
  const btn = document.getElementById("netPolicyBtn");
  if (!btn) return;
  const pol = STATE.networkPolicy || {};
  if (pol.offline_mode) {
    btn.textContent = "Офлайн";
    btn.classList.add("btn-net-warn");
    btn.title = "Офлайн-режим: все внешние запросы отключены";
  } else {
    const srcs = pol.enabled_sources || {};
    const total = NET_SOURCE_META.length;
    const active = NET_SOURCE_META.filter((s) => srcs[s.key] !== false).length;
    btn.textContent = active < total ? `Сеть (${active}/${total})` : "Сеть";
    btn.classList.remove("btn-net-warn");
    btn.title = `Приватность и сетевые источники (активно ${active} из ${total})`;
  }
}

let _netRaKeyClearPending = false;

function _renderNetRaKeyStatus(pol) {
  const raInp = document.getElementById("netRaApiKeyInput");
  const stEl = document.getElementById("netRaKeyStatus");
  const clrBtn = document.getElementById("netRaKeyClearBtn");
  if (raInp) raInp.value = "";
  const hasKey = !!pol.has_ra_api_key;
  const unreadable = !!pol.ra_api_key_unreadable;
  const protectedKey = !!pol.ra_api_key_protected;
  const dpapiAvail = !!pol.dpapi_available;

  if (hasKey) {
    if (raInp) raInp.placeholder = "Ключ сохранён — оставьте пустым, чтобы не менять";
    if (stEl) {
      stEl.textContent = protectedKey
        ? "✓ Ключ сохранён в системном хранилище ключей. Оставьте поле пустым, чтобы не менять."
        : "✓ Ключ сохранён. Оставьте поле пустым, чтобы не менять.";
    }
    setHidden(clrBtn, false);
  } else if (unreadable) {
    if (raInp) raInp.placeholder = "Введите новый ключ с retroachievements.org/settings";
    if (stEl) {
      stEl.textContent = "⚠ Сохранённый ключ не удалось прочитать из системного хранилища (возможно, профиль перенесён с другого ПК). Введите ключ заново или очистите его.";
    }
    setHidden(clrBtn, false);
  } else {
    if (raInp) raInp.placeholder = "Вставьте ключ с retroachievements.org/settings";
    if (stEl) {
      stEl.textContent = dpapiAvail
        ? "Ключ не задан. При сохранении он будет записан в системное хранилище ключей."
        : "Ключ не задан.";
    }
    setHidden(clrBtn, true);
  }
}

function markClearNetRaApiKey() {
  _netRaKeyClearPending = true;
  const raInp = document.getElementById("netRaApiKeyInput");
  const stEl = document.getElementById("netRaKeyStatus");
  const clrBtn = document.getElementById("netRaKeyClearBtn");
  if (raInp) {
    raInp.value = "";
    raInp.placeholder = "Ключ будет удалён после сохранения";
  }
  if (stEl) stEl.textContent = "Ключ помечен к удалению — нажмите «Сохранить» для подтверждения.";
  setHidden(clrBtn, true);
}

function openNetPolicyModal() {
  _netRaKeyClearPending = false;
  const pol = STATE.networkPolicy || { offline_mode: false, enabled_sources: {} };
  const srcs = pol.enabled_sources || {};
  const offCb = document.getElementById("netOfflineCb");
  if (offCb) offCb.checked = !!pol.offline_mode;
  _renderNetRaKeyStatus(pol);
  const list = document.getElementById("netSourcesList");
  if (list) {
    list.innerHTML = NET_SOURCE_META.map((s) => `
      <label class="check-row u-fs-12d5px">
        <input type="checkbox" class="net-src-cb" data-src="${s.key}" ${srcs[s.key] !== false ? "checked" : ""} />
        <span>${esc(s.label)}</span>
      </label>`).join("");
  }
  onNetOfflineToggle();
  openModal("netPolicyModal");
}

function onNetOfflineToggle() {
  const off = !!document.getElementById("netOfflineCb")?.checked;
  const wrap = document.getElementById("netSourcesWrap");
  if (wrap) {
    wrap.classList.toggle("is-disabled-block", !!off);
  }
}

function toggleAllNetSources(val) {
  document.querySelectorAll(".net-src-cb").forEach((cb) => { cb.checked = !!val; });
}

async function saveNetPolicyModal() {
  const offline = !!document.getElementById("netOfflineCb")?.checked;
  const enabled_sources = {};
  document.querySelectorAll(".net-src-cb").forEach((cb) => {
    enabled_sources[cb.getAttribute("data-src")] = !!cb.checked;
  });
  const raInp = document.getElementById("netRaApiKeyInput");
  const raVal = raInp ? raInp.value.trim() : "";
  const payload = { offline_mode: offline, enabled_sources };
  if (raVal) {
    payload.ra_api_key = raVal;
  } else if (_netRaKeyClearPending) {
    payload.clear_ra_api_key = true;
  }
  const res = await callApi("set_network_policy", [payload], {
    onError: showToast,
  });
  if (!res.ok) return;
  _netRaKeyClearPending = false;
  if (raInp) raInp.value = "";
  closeModal("netPolicyModal");
  if (res.policy) {
    STATE.networkPolicy = res.policy;
    updateNetPolicyButton();
  }
  showToast(res.message || "Настройки сети сохранены");
}

/* Manual Add Game Modal */
function openAddManualModal() {
  const exePath = document.getElementById("manExePath");
  const proc = document.getElementById("manProc");
  document.getElementById("manTitle").value = "";
  if (exePath) exePath.value = "";
  if (proc) proc.value = "";
  document.getElementById("manArgs").value = "";
  document.getElementById("manFetchCover").checked = !(STATE.networkPolicy && STATE.networkPolicy.offline_mode);
  _manCandidates = [];
  _manSelectedCandIdx = -1;
  const box = document.getElementById("manCandidatesBox");
  if (box) { setHidden(box, true); box.innerHTML = ""; }
  const btn = document.getElementById("manSearchCandsBtn");
  setHidden(btn, false);
  openModal("manualModal");
}

function onManFetchToggle(checked) {
  const btn = document.getElementById("manSearchCandsBtn");
  const box = document.getElementById("manCandidatesBox");
  setHidden(btn, !checked);
  if (!checked) setHidden(box, true);
}

function renderManualCandidates() {
  const box = document.getElementById("manCandidatesBox");
  if (!box) return;
  setHidden(box, false);
  renderCandidateList(box, {
    items: _manCandidates,
    selectedIdx: _manSelectedCandIdx,
    radioName: "manCand",
    changeAction: "manual-cand-select",
    autoTitle: "Автовыбор (по умолчанию)",
    autoSub: "Автоматически подобрать лучший источник",
    emptyText: "Ничего не найдено — попробуйте уточнить название (например, добавить год выхода).",
    showAutoWhenEmpty: false,
  });
}

async function searchManualCandidates(btnEl = null) {
  const title = (document.getElementById("manTitle")?.value || "").trim();
  if (!title) { showToast("Сначала введите название игры"); return; }
  const reqId = ++_manSearchReqId;
  const box = document.getElementById("manCandidatesBox");
  if (box) {
    setHidden(box, false);
    box.innerHTML = renderLoadingState("Поиск вариантов в Steam, GOG, HLTB и Wikipedia...", { compact: true });
  }
  const res = await withBusyButton(btnEl, "Поиск...", () =>
    callApi("search_game_candidates", [title]),
  );
  if (reqId !== _manSearchReqId) return;
  _manCandidates = (res && Array.isArray(res.candidates)) ? res.candidates : [];
  _manSelectedCandIdx = _manCandidates.length ? 0 : -1;
  renderManualCandidates();
}

async function pickManualExe() {
  const res = await callApi("pick_exe_file");
  if (res && res.path) {
    document.getElementById("manExePath").value = res.path;
    document.getElementById("manProc").value = res.process_name;
    if (!document.getElementById("manTitle").value.trim()) {
      document.getElementById("manTitle").value = res.stem;
    }
  }
}

async function confirmAddManual() {
  const title = document.getElementById("manTitle").value.trim();
  const exePath = document.getElementById("manExePath").value.trim();
  const proc = document.getElementById("manProc").value.trim();
  const args = document.getElementById("manArgs").value.trim();
  const fetchCover = document.getElementById("manFetchCover").checked;
  if (!title && !proc) { showToast("Укажите название или исполняемый файл"); return; }
  closeModal("manualModal");
  const chosen = (fetchCover && _manSelectedCandIdx >= 0 && _manCandidates[_manSelectedCandIdx])
    ? _manCandidates[_manSelectedCandIdx]
    : null;
  showBgJob(
    `Добавление «${title || proc}»...`,
    fetchCover ? "Загружаю метаданные, обложку, HLTB и данные с диска..." : "Сканирую локальные данные с диска...",
    0,
    true,
  );
  try {
    const res = await callApi("add_manual_game", [title, exePath, proc, args, fetchCover, chosen], {
      onError: showToast,
    });
    if (res.ok) showToast(res.message || "Добавлено");
    await APP_HOOKS.checkNewIntegrationErrors("Добавление игры");
    if (res && res.slug) STATE.selectedSlug = res.slug;
    await APP_HOOKS.bootstrap();
  } catch (_) {
    showToast("Ошибка при добавлении игры");
  } finally {
    hideBgJob();
  }
}

/* Refresh Source / HLTB Candidate Modal */
function updateRefreshCandHeader(m) {
  const bMain = document.getElementById("refModeMainBtn");
  const bHltb = document.getElementById("refModeHltbBtn");
  if (bMain) bMain.classList.toggle("btn-primary", _refCandMode === "main");
  if (bHltb) bHltb.classList.toggle("btn-primary", _refCandMode === "hltb");
  const hint = document.getElementById("refCandHint");
  if (hint) {
    if (_refCandMode === "hltb") {
      const href = m && m.hltb_source_ref;
      if (href && href.id) {
        hint.textContent = `Сейчас закреплён HLTB: «${href.title || m.title}»${href.year ? " (" + href.year + ")" : ""}. Обновятся только часы прохождения — обложка и описание не изменятся.`;
      } else if (m && (m.hltb_main_hours > 0 || m.hltb_extra_hours > 0 || m.hltb_completionist_hours > 0)) {
        const hMain = m.hltb_main_hours > 0 ? `${m.hltb_main_hours} ч` : "—";
        hint.textContent = `Сейчас: Автоподбор HLTB (основная: ${hMain}). Выберите конкретную запись, чтобы закрепить её — обложка и описание не изменятся.`;
      } else {
        hint.textContent = "Сейчас: HLTB не привязан. Выберите конкретную запись на HowLongToBeat — обновятся только часы прохождения, не затрагивая обложку и основной источник.";
      }
    } else {
      const ref = m && m.metadata_source_ref;
      const actualSrcs = Array.isArray(m && m.metadata_sources) ? m.metadata_sources.filter(Boolean) : [];
      if (ref && ref.source) {
        hint.textContent = `Сейчас закреплён источник: ${ref.source.toUpperCase()} — «${ref.title || m.title}»${ref.year ? " (" + ref.year + ")" : ""}. Выберите другой вариант или «Автовыбор».`;
      } else if (actualSrcs.length) {
        hint.textContent = `Сейчас: Авто (${actualSrcs.join(", ")}). Выберите нужную версию, чтобы закрепить источник для будущих нажатий «Обновить данные».`;
      } else if (m && m.store && m.store !== "manual") {
        hint.textContent = `Сейчас: Авто (магазин ${String(m.store).toUpperCase()}). Выберите нужную версию, чтобы закрепить источник для будущих нажатий «Обновить данные».`;
      } else {
        hint.textContent = "Сейчас: Авто (источник ещё не обновлялся). Выберите нужную версию — выбор сохранится для будущих нажатий «Обновить данные».";
      }
    }
  }
  const fcWrap = document.getElementById("refForceCoverWrap");
  const fcCb = document.getElementById("refForceCover");
  if (fcWrap && fcCb) {
    const showFc = (_refCandMode === "main") && !!(m && m.custom_cover);
    setHidden(fcWrap, !showFc);
    if (!showFc) fcCb.checked = false;
  }
}

async function openRefreshCandidateModal(slug = "") {
  const g = gameBySlug(slug);
  if (!g) return;
  _refTargetSlug = g.meta.slug;
  const m = g.meta || {};
  const qInp = document.getElementById("refCandQuery");
  if (qInp) qInp.value = m.title || "";
  _refCandMode = "main";
  _refCandidates = [];
  _refSelectedCandIdx = -1;
  updateRefreshCandHeader(m);
  openModal("refreshCandModal");
  await searchRefreshCandidates();
}

async function setRefreshCandMode(mode) {
  if (_refCandMode === mode) return;
  _refCandMode = mode;
  const g = gameBySlug(_refTargetSlug);
  updateRefreshCandHeader(g ? (g.meta || {}) : {});
  await searchRefreshCandidates(null, { force: false });
}

function renderRefreshCandidates() {
  const box = document.getElementById("refCandBox");
  renderCandidateList(box, {
    items: _refCandidates,
    selectedIdx: _refSelectedCandIdx,
    radioName: "refCand",
    changeAction: "refresh-cand-select",
    autoTitle: _refCandMode === "hltb" ? "Автоподбор HLTB (сбросить закрепление)" : "Автовыбор (сбросить закрепление)",
    autoSub: _refCandMode === "hltb" ? "Искать время прохождения автоматически по названию и году" : "Искать автоматически по всем источникам",
    emptyText: "Ничего не найдено — попробуйте уточнить запрос (например, убрать лишние слова или добавить год).",
    showAutoWhenEmpty: true,
  });
}

async function searchRefreshCandidates(btnEl = null, { force = false } = {}) {
  const q = (document.getElementById("refCandQuery")?.value || "").trim();
  if (!q) { showToast("Введите название для поиска"); return; }
  const mode = _refCandMode;
  const cacheKey = `${mode}|${q.toLowerCase()}`;
  if (!force && _refSearchCache.has(cacheKey)) {
    ++_refSearchReqId;
    _refCandidates = _refSearchCache.get(cacheKey) || [];
    _refSelectedCandIdx = _refCandidates.length ? 0 : -1;
    renderRefreshCandidates();
    return;
  }
  const reqId = ++_refSearchReqId;
  const box = document.getElementById("refCandBox");
  if (box) {
    box.innerHTML = renderLoadingState(mode === "hltb" ? "Поиск вариантов на HowLongToBeat..." : "Поиск вариантов в Steam, Epic, GOG, HLTB и Wikipedia...", { compact: true });
  }
  const res = await withBusyButton(btnEl, "Поиск...", () =>
    mode === "hltb"
      ? callApi("search_hltb_candidates", [q])
      : callApi("search_game_candidates", [q]),
  );
  if (reqId !== _refSearchReqId || _refCandMode !== mode) return;
  _refCandidates = (res && Array.isArray(res.candidates)) ? res.candidates : [];
  if (res && res.ok) _putModalSearchCache(_refSearchCache, cacheKey, _refCandidates);
  _refSelectedCandIdx = _refCandidates.length ? 0 : -1;
  renderRefreshCandidates();
}

async function confirmRefreshCandidate() {
  const g = gameBySlug(_refTargetSlug);
  if (!g) return;
  const chosen = (_refSelectedCandIdx >= 0 && _refCandidates[_refSelectedCandIdx])
    ? Object.assign({}, _refCandidates[_refSelectedCandIdx])
    : { source: "__auto__" };
  if (_refCandMode === "hltb") {
    chosen.mode = "hltb_only";
  } else {
    const fcCb = document.getElementById("refForceCover");
    if (fcCb && fcCb.checked) chosen.force_cover = true;
  }
  closeModal("refreshCandModal");
  showBgJob(
    _refCandMode === "hltb" ? `Обновление HLTB: ${g.meta.title}` : `Обновление данных: ${g.meta.title}`,
    _refCandMode === "hltb" ? "Загружаю время прохождения с HowLongToBeat..." : "Загружаю метаданные, обложку и локальные данные...",
    0,
    true,
  );
  try {
    const res = await callApi("fetch_game_metadata", [g.meta.slug, chosen], { onError: showToast });
    if (res.ok) showToast(res.message || "Готово");
    await APP_HOOKS.checkNewIntegrationErrors("Обновление данных");
    await APP_HOOKS.bootstrap();
  } catch (_) {
    showToast("Ошибка при обновлении данных");
  } finally {
    hideBgJob();
  }
}

/* Import / Export & Game More-Menu Actions */
function openImportModal(slug = "") {
  _importTargetSlug = slug || STATE.selectedSlug || "";
  const txt = document.getElementById("importJsonText");
  if (txt) txt.value = "";
  openModal("importModal");
}

async function loadImportFile() {
  const res = await callApi("read_json_file_dialog", [], { onError: showToast });
  if (res && res.content) document.getElementById("importJsonText").value = res.content;
}

async function confirmImportJson() {
  const raw = (document.getElementById("importJsonText")?.value || "").trim();
  if (!raw) { showToast("Вставьте JSON перед импортом"); return; }
  const g = gameBySlug(_importTargetSlug);
  const applySel = !!document.getElementById("importApplySelected")?.checked;
  const mergeDef = !!document.getElementById("importMergeDefaults")?.checked;
  const res = await callApi("import_profile_json", [raw, applySel && g ? g.meta.slug : "", mergeDef], {
    onError: (msg) => showToast("Ошибка: " + msg),
    fallbackError: "импорт не удался",
  });
  if (!res.ok) return;
  closeModal("importModal");
  if (res.slug) STATE.selectedSlug = res.slug;
  showToast(res.message);
  await APP_HOOKS.bootstrap();
}



/* Game Cover & Icon Modal */
function _renderGameMediaCurrent() {
  const g = gameBySlug(_mediaTargetSlug);
  const box = document.getElementById("gameMediaCurrentBox");
  const tabCover = document.getElementById("gameMediaTabCover");
  const tabIcon = document.getElementById("gameMediaTabIcon");
  if (tabCover) tabCover.classList.toggle("active", _mediaKind === "cover");
  if (tabIcon) tabIcon.classList.toggle("active", _mediaKind === "icon");
  if (!box || !g || !g.meta) return;

  const isIcon = _mediaKind === "icon";
  const imgUrl = isIcon ? (g.icon_url || "") : (g.hero_url || "");
  const safeImg = isSafeUiUrl(imgUrl) ? imgUrl : "";
  const isCustom = isIcon ? !!g.meta.custom_icon : !!g.meta.custom_cover;
  const label = isIcon ? "Текущая иконка" : "Текущая обложка";
  const statusTxt = isCustom
    ? "Установлена вручную (защищена от перезаписи при обновлении данных)"
    : "Автоматически из метаданных";

  box.innerHTML = `
    <div class="media-current-preview ${isIcon ? "is-icon" : ""}">
      ${safeImg ? `<img src="${esc(safeImg)}" alt="" />` : `<span>Нет</span>`}
    </div>
    <div class="u-flex-1 u-minw-0">
      <div class="u-fs-13px u-fw-700 u-c-text-strong">${label}</div>
      <div class="u-fs-12px u-c-text-muted u-mb-8px">${statusTxt}</div>
      <div class="u-d-flex u-gap-8px u-flex-wrap">
        <button type="button" class="btn u-h-30px u-fs-12px" data-action="game-media-pick-file">Выбрать с ПК...</button>
        <button type="button" class="btn u-h-30px u-fs-12px ${isCustom ? "" : "is-hidden"}" data-action="game-media-reset">Сбросить</button>
      </div>
    </div>`;
}

function _renderGameMediaCandidates() {
  const box = document.getElementById("gameMediaCandidatesBox");
  if (!box) return;
  if (!_mediaCandidates.length) {
    box.innerHTML = renderEmptyState({ title: "Ничего не найдено — попробуйте уточнить название или проверьте подключение к сети.", compact: true });
    return;
  }
  const isIcon = _mediaKind === "icon";
  box.innerHTML = `
    <div class="media-cand-grid ${isIcon ? "is-icon" : ""}">
      ${_mediaCandidates.map((c, idx) => {
        const safePrev = isSafeUiUrl(c.preview_data_uri) ? c.preview_data_uri : "";
        const dims = (c.width > 0 && c.height > 0) ? `${c.width}×${c.height}` : "";
        return `
          <button type="button" class="media-cand-card" data-action="game-media-apply" data-idx="${idx}" title="${esc(c.title || "")}">
            ${safePrev ? `<img class="media-cand-img" src="${esc(safePrev)}" alt="" />` : `<div class="media-cand-img"></div>`}
            <div class="media-cand-title">${esc(c.title || "")}</div>
            <div class="media-cand-meta">
              <span>${esc(c.source_label || c.source || "")}</span>
              <span>${esc(dims)}</span>
            </div>
          </button>`;
      }).join("")}
    </div>`;
}

async function searchGameMediaCandidates(btnEl = null, { force = false } = {}) {
  const g = gameBySlug(_mediaTargetSlug);
  if (!g) return;
  const q = (document.getElementById("gameMediaSearchInput")?.value || "").trim() || g.meta.title || "";
  const kind = _mediaKind;
  const cacheKey = `${g.meta.slug}|${kind}|${q.toLowerCase()}`;
  if (!force && _mediaSearchCache.has(cacheKey)) {
    ++_mediaSearchReqId;
    _mediaCandidates = _mediaSearchCache.get(cacheKey) || [];
    _renderGameMediaCandidates();
    return;
  }
  const reqId = ++_mediaSearchReqId;
  const box = document.getElementById("gameMediaCandidatesBox");
  if (box) {
    box.innerHTML = renderLoadingState("Загрузка превью из Steam, Epic, GOG, HLTB и Wikipedia...", { compact: true });
  }
  const res = await withBusyButton(btnEl, "Поиск...", () =>
    callApi("search_game_media_candidates", [g.meta.slug, q, kind, 12], { silent: true }),
  );
  if (reqId !== _mediaSearchReqId || _mediaKind !== kind) return;
  if (!res.ok) {
    if (box) box.innerHTML = renderErrorBanner(res.error || "Ошибка поиска изображений");
    return;
  }
  _mediaCandidates = Array.isArray(res.candidates) ? res.candidates : [];
  _putModalSearchCache(_mediaSearchCache, cacheKey, _mediaCandidates);
  _renderGameMediaCandidates();
}

async function openGameMediaModal(slug = "", kind = "cover") {
  const g = gameBySlug(slug);
  if (!g) return;
  _mediaTargetSlug = g.meta.slug;
  _mediaKind = kind === "icon" ? "icon" : "cover";
  _mediaCandidates = [];
  const titleEl = document.getElementById("gameMediaModalTitle");
  if (titleEl) titleEl.textContent = `Обложка и иконка — ${g.meta.title || g.meta.slug}`;
  const inp = document.getElementById("gameMediaSearchInput");
  if (inp) inp.value = g.meta.title || "";
  _renderGameMediaCurrent();
  openModal("gameMediaModal");
  await searchGameMediaCandidates(null, { force: false });
}

async function setGameMediaKind(kind) {
  const nextKind = kind === "icon" ? "icon" : "cover";
  if (_mediaKind === nextKind) return;
  _mediaKind = nextKind;
  _mediaCandidates = [];
  _renderGameMediaCurrent();
  await searchGameMediaCandidates(null, { force: false });
}

async function pickGameMediaFile(btnEl = null) {
  const g = gameBySlug(_mediaTargetSlug);
  if (!g) return;
  const method = _mediaKind === "icon" ? "pick_icon_image" : "pick_cover_image";
  const res = await withBusyButton(btnEl, "Выбор...", () =>
    callApi(method, [g.meta.slug], { onError: showToast }),
  );
  if (!res.ok) return;
  showToast(res.message || "Сохранено");
  await APP_HOOKS.bootstrap();
  _renderGameMediaCurrent();
}

async function applyGameMediaCandidate(idx, btnEl = null) {
  const g = gameBySlug(_mediaTargetSlug);
  const cand = _mediaCandidates[Number(idx)];
  if (!g || !cand || !cand.url) return;
  const res = await withBusyButton(btnEl, "", () =>
    callApi("apply_game_media_candidate", [g.meta.slug, _mediaKind, cand.url], { onError: showToast }),
  );
  if (!res.ok) return;
  showToast(res.message || "Изображение применено");
  await APP_HOOKS.bootstrap();
  _renderGameMediaCurrent();
}

async function resetGameMedia(btnEl = null) {
  const g = gameBySlug(_mediaTargetSlug);
  if (!g) return;
  const res = await withBusyButton(btnEl, "Сброс...", () =>
    callApi("reset_custom_media", [g.meta.slug, _mediaKind], { onError: showToast }),
  );
  if (!res.ok) return;
  showToast(res.message || "Сброшено");
  await APP_HOOKS.bootstrap();
  _renderGameMediaCurrent();
}


let _mergeSourceSlug = "";
const _DEMO_SUFFIX_RE = /(?:[\s:\-–—]+(?:demo|playtest|free\s+trial|trial\s+version|prologue)|\s*[\(\[](?:demo|playtest|free\s+trial|trial\s+version|prologue)[\)\]])\s*$/i;

function _stripDemoSuffix(title) {
  let cur = String(title || "").trim();
  for (let i = 0; i < 3 && cur; i += 1) {
    const nxt = cur.replace(_DEMO_SUFFIX_RE, "").replace(/[\s:\-–—]+$/g, "").trim();
    if (!nxt || nxt === cur) break;
    cur = nxt;
  }
  return cur;
}

function _normTitleKey(title) {
  return String(title || "").toLowerCase().replace(/[^a-zа-яё0-9]+/gi, "");
}

function openMergeGameModal(slug) {
  const src = gameBySlug(slug || STATE.selectedSlug);
  if (!src || !src.meta) return;
  const others = (STATE.games || []).filter((g) => g && g.meta && g.meta.slug !== src.meta.slug);
  if (!others.length) {
    showToast("В библиотеке нет другой игры для объединения.");
    return;
  }
  _mergeSourceSlug = src.meta.slug;
  const sumEl = document.getElementById("mergeSourceSummary");
  if (sumEl) {
    const t = src.totals || {};
    const parts = [storeLabel(src.meta.store)];
    if ((t.real_play_sec || 0) > 0) parts.push(`трекер: ${fmtDur(t.real_play_sec)}`);
    if ((t.deaths || 0) > 0) parts.push(`смертей: ${t.deaths}`);
    const stSec = t.store_playtime_sec || src.meta.store_playtime_sec || 0;
    if (stSec > 0) parts.push(`магазин: ${fmtDur(stSec)}`);
    sumEl.innerHTML = `<div class="u-c-text-dim u-fs-11d5px">Исходная игра (будет удалена после переноса)</div>
      <div class="u-fw-600 u-c-text-strong">${esc(src.meta.title)}</div>
      <div class="u-c-text-dim u-fs-11d5px">${esc(parts.join(" · "))}</div>`;
  }

  const baseTitle = _stripDemoSuffix(src.meta.title);
  const baseKey = _normTitleKey(baseTitle);
  const isLikelyDemo = baseKey && baseKey !== _normTitleKey(src.meta.title);

  const ranked = others.map((g) => {
    const gKey = _normTitleKey(g.meta.title);
    const exactMatch = !!(isLikelyDemo && gKey === baseKey);
    const softMatch = !!(isLikelyDemo && !exactMatch && baseKey.length >= 4 && gKey && (gKey.includes(baseKey) || baseKey.includes(gKey)));
    return { g, score: exactMatch ? 2 : (softMatch ? 1 : 0) };
  });
  ranked.sort((a, b) => (b.score - a.score) || String(a.g.meta.title || "").localeCompare(String(b.g.meta.title || ""), "ru", { sensitivity: "base" }));

  const sel = document.getElementById("mergeTargetSelect");
  if (sel) {
    sel.innerHTML = ranked.map(({ g, score }) => {
      const hint = score === 2 ? " (вероятная полная версия)" : "";
      return `<option value="${esc(g.meta.slug)}">${esc(g.meta.title)} — ${esc(storeLabel(g.meta.store))}${hint}</option>`;
    }).join("");
    if (ranked.length) sel.value = ranked[0].g.meta.slug;
  }

  const achChk = document.getElementById("mergeIncludeAch");
  const spChk = document.getElementById("mergeAddStoreTime");
  const annChk = document.getElementById("mergeCreateAnn");
  const annLbl = document.getElementById("mergeCreateAnnLabel");
  if (achChk) achChk.checked = false;
  if (spChk) spChk.checked = false;
  if (annChk) annChk.checked = false;
  if (annLbl) annLbl.textContent = `Пометить перенесённый период меткой «${src.meta.title}»`;
  openModal("mergeGameModal");
}

async function confirmMergeGame(btnEl) {
  const src = gameBySlug(_mergeSourceSlug);
  const sel = document.getElementById("mergeTargetSelect");
  const targetSlug = sel ? String(sel.value || "").trim() : "";
  const dst = gameBySlug(targetSlug);
  if (!src || !dst || src.meta.slug === dst.meta.slug) {
    showToast("Выберите целевую игру.");
    return;
  }
  const ok = await appConfirm({
    title: "Объединить игры?",
    message: `Вся история сессий и метки из «${src.meta.title}» будут перенесены в «${dst.meta.title}», после чего карточка «${src.meta.title}» будет удалена. Действие необратимо.`,
    okText: "Объединить",
    danger: true,
  });
  if (!ok) return;

  const opts = {
    merge_achievements: !!document.getElementById("mergeIncludeAch")?.checked,
    add_store_playtime: !!document.getElementById("mergeAddStoreTime")?.checked,
    create_demo_annotation: !!document.getElementById("mergeCreateAnn")?.checked,
    annotation_label: src.meta.title,
  };
  const res = await withBusyButton(btnEl, "Перенос...", () =>
    callApi("merge_games", [src.meta.slug, dst.meta.slug, opts], { onError: showToast }),
  );
  if (!res.ok) return;
  closeModal("mergeGameModal");
  showToast(res.message || "Игры объединены");
  await APP_HOOKS.bootstrap();
  APP_HOOKS.selectGame(dst.meta.slug);
}

function registerLibraryModalActions(reg) {
  reg.onClick("scan-open", () => openScanModal());
  reg.onClick("scan-select", (el) => setScanSelection(el.dataset.mode));
  reg.onChange("scan-chk-change", () => updateScanSelectionSummary());
  reg.onClick("scan-confirm", () => confirmAddScanned());

  reg.onClick("net-policy-open", () => openNetPolicyModal());
  reg.onChange("net-offline-toggle", () => onNetOfflineToggle());
  reg.onClick("net-sources-all", (el) => toggleAllNetSources((el.dataset.enabled ?? el.dataset.val) === "1"));
  reg.onClick("net-ra-key-clear", () => markClearNetRaApiKey());
  reg.onClick("net-policy-save", () => saveNetPolicyModal());
  reg.onClick("net-open-dev", () => {
    closeModal("netPolicyModal");
    APP_HOOKS.toggleDevSection();
  });

  reg.onClick("manual-open", () => openAddManualModal());
  reg.onChange("manual-fetch-toggle", (el) => onManFetchToggle(el.checked));
  reg.onClick("manual-search-cand", (el) => searchManualCandidates(el));
  reg.onChange("manual-cand-select", (el) => {
    _manSelectedCandIdx = Number(el.dataset.idx);
    renderManualCandidates();
  });
  reg.onClick("manual-pick-exe", () => pickManualExe());
  reg.onClick("manual-confirm", () => confirmAddManual());

  reg.onClick("refresh-cand-open", (el) => openRefreshCandidateModal(el.dataset.slug || ""));
  reg.onClick("refresh-cand-mode", (el) => setRefreshCandMode(el.dataset.mode));
  reg.onClick("refresh-cand-search", (el) => searchRefreshCandidates(el, { force: true }));
  reg.onKeydown("refresh-cand-search", () => searchRefreshCandidates(null, { force: true }));
  reg.onChange("refresh-cand-select", (el) => {
    _refSelectedCandIdx = Number(el.dataset.idx);
    renderRefreshCandidates();
  });
  reg.onClick("refresh-cand-confirm", () => confirmRefreshCandidate());

  reg.onClick("import-open", (el) => openImportModal(el.dataset.slug || ""));
  reg.onClick("import-load-file", () => loadImportFile());
  reg.onClick("import-clear-text", () => {
    const el = document.getElementById("importJsonText");
    if (el) el.value = "";
  });
  reg.onClick("import-confirm", () => confirmImportJson());

  reg.onClick("game-media-open", (el) => openGameMediaModal(el.dataset.slug || "", el.dataset.kind || "cover"));
  reg.onClick("game-media-kind", (el) => setGameMediaKind(el.dataset.kind || "cover"));
  reg.onClick("game-media-search", (el) => searchGameMediaCandidates(el, { force: true }));
  reg.onKeydown("game-media-search", () => searchGameMediaCandidates(null, { force: true }));
  reg.onClick("game-media-pick-file", (el) => pickGameMediaFile(el));
  reg.onClick("game-media-apply", (el) => applyGameMediaCandidate(el.dataset.idx, el));
  reg.onClick("game-media-reset", (el) => resetGameMedia(el));

  reg.onClick("game-merge-open", (el) => openMergeGameModal(el.dataset.slug || ""));
  reg.onClick("merge-game-confirm", (el) => confirmMergeGame(el));
}

export {
  registerLibraryModalActions,
  updateNetPolicyButton,
};

/**
 * Слой 2 (UI Primitives): общие UI-компоненты и единое делегирование событий.
 *
 * Содержит:
 * - тосты (showToast) и индикатор фоновой задачи (showBgJob / hideBgJob);
 * - единый диалог подтверждения (appConfirm / resolveAppConfirm);
 * - единое управление модалками (openModal / closeModal / closeTopModal);
 * - сохранение позиции скролла (withPreservedScroll / getLastUserScrollTs);
 * - общий компонент списка кандидатов (renderCandidateList);
 * - скелетон загрузки аналитики (renderAnalyticsSkeleton);
 * - единый делегатор событий (createActionRegistry / initEventDelegation).
 */

import { esc, fmtDur } from "./utils.js";
import { gameTitleForProcess, getStateColor, getStateLabel } from "./state.js";

let _appConfirmResolver = null;
let _toastTimer = null;
let _lastUserScrollTs = 0;

["wheel", "scroll", "touchmove"].forEach((ev) => {
  window.addEventListener(ev, () => {
    _lastUserScrollTs = Date.now();
  }, { passive: true, capture: true });
});

function getLastUserScrollTs() {
  return _lastUserScrollTs;
}

function hasPendingAppConfirm() {
  return _appConfirmResolver !== null;
}

function resolveAppConfirm(val) {
  const modal = document.getElementById("appConfirmModal");
  if (modal) modal.classList.remove("open");
  if (_appConfirmResolver) {
    const fn = _appConfirmResolver;
    _appConfirmResolver = null;
    fn(!!val);
  }
}

function appConfirm({
  title = "Подтверждение",
  message = "",
  detail = "",
  confirmText = "Подтвердить",
  cancelText = "Отмена",
  danger = true,
} = {}) {
  return new Promise((resolve) => {
    if (_appConfirmResolver) resolveAppConfirm(false);
    _appConfirmResolver = resolve;
    const modal = document.getElementById("appConfirmModal");
    const iconEl = document.getElementById("appConfirmIcon");
    const titleEl = document.getElementById("appConfirmTitle");
    const msgEl = document.getElementById("appConfirmMessage");
    const detEl = document.getElementById("appConfirmDetail");
    const okBtn = document.getElementById("appConfirmOkBtn");
    const cancelBtn = document.getElementById("appConfirmCancelBtn");

    if (titleEl) titleEl.textContent = title;
    if (msgEl) msgEl.textContent = message;
    if (detEl) {
      detEl.textContent = detail || "";
      detEl.style.display = detail ? "block" : "none";
    }
    if (okBtn) {
      okBtn.textContent = confirmText;
      okBtn.className = danger ? "btn btn-danger" : "btn btn-primary";
    }
    if (cancelBtn) cancelBtn.textContent = cancelText;
    if (iconEl) {
      if (danger) {
        iconEl.style.background = "rgba(242, 95, 92, 0.16)";
        iconEl.style.color = "var(--red)";
        iconEl.innerHTML = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>`;
      } else {
        iconEl.style.background = "rgba(38, 187, 255, 0.16)";
        iconEl.style.color = "var(--accent)";
        iconEl.innerHTML = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>`;
      }
    }
    if (modal) modal.classList.add("open");
  });
}

function showToast(msg) {
  const el = document.getElementById("toast");
  if (!el) return;
  el.textContent = String(msg == null ? "" : msg);
  el.classList.add("show");
  clearTimeout(_toastTimer);
  _toastTimer = setTimeout(() => el.classList.remove("show"), 3200);
}

function openModal(id) {
  const el = document.getElementById(id);
  if (el) el.classList.add("open");
}

function closeModal(id) {
  const el = document.getElementById(id);
  if (el) el.classList.remove("open");
}

function closeTopModal() {
  if (_appConfirmResolver) {
    resolveAppConfirm(false);
    return true;
  }
  const openModals = [...document.querySelectorAll(".modal-backdrop.open")];
  if (!openModals.length) return false;
  openModals.sort(
    (a, b) => (parseInt(getComputedStyle(a).zIndex, 10) || 100) - (parseInt(getComputedStyle(b).zIndex, 10) || 100)
  );
  openModals[openModals.length - 1].classList.remove("open");
  return true;
}

function showBgJob(title, detail, pct, indeterminate = false) {
  const box = document.getElementById("bgJobToast");
  if (!box) return;
  box.classList.add("show");
  const titleEl = document.getElementById("bgJobTitle");
  const detailEl = document.getElementById("bgJobDetail");
  const pctEl = document.getElementById("bgJobPct");
  const fill = document.getElementById("bgJobFill");
  if (titleEl) titleEl.textContent = title || "Обработка...";
  if (detailEl) detailEl.textContent = detail || "";
  if (pctEl) pctEl.textContent = indeterminate ? "..." : `${Math.round(pct || 0)}%`;
  if (fill) {
    fill.classList.toggle("indeterminate", !!indeterminate);
    if (!indeterminate) fill.style.width = `${Math.max(3, Math.min(100, pct || 0))}%`;
  }
}

function hideBgJob() {
  const box = document.getElementById("bgJobToast");
  if (box) box.classList.remove("show");
}

async function withPreservedScroll(fn) {
  const main = document.getElementById("mainContent");
  const sb = document.getElementById("sidebarList");
  const mainTop = main ? main.scrollTop : 0;
  const sbTop = sb ? sb.scrollTop : 0;
  const innerScrolls = [];
  if (main) {
    main.querySelectorAll("div").forEach((el, idx) => {
      if (el.scrollTop > 0) innerScrolls.push([idx, el.scrollTop]);
    });
  }
  await fn();
  if (main) {
    main.scrollTop = mainTop;
    if (innerScrolls.length) {
      const divs = main.querySelectorAll("div");
      for (const [idx, top] of innerScrolls) {
        if (divs[idx]) divs[idx].scrollTop = top;
      }
    }
  }
  if (sb) sb.scrollTop = sbTop;
}

function renderAnalyticsSkeleton(container, title = "") {
  if (!container) return;
  container.innerHTML = `
    ${title ? `<div class="csp-u319">${esc(title)}</div>` : ""}
    <div class="kpi-grid-6 csp-u179">
      ${Array.from({ length: 6 }).map(() => `
        <div class="skel-card">
          <div class="skel-box csp-u320"></div>
          <div class="skel-box csp-u321"></div>
          <div class="skel-box csp-u322"></div>
        </div>`).join("")}
    </div>
    <div class="analytics-grid-2">
      <div class="skel-card">
        <div class="skel-box csp-u323"></div>
        <div class="skel-box csp-u324"></div>
      </div>
      <div class="skel-card">
        <div class="skel-box csp-u325"></div>
        <div class="skel-box csp-u324"></div>
      </div>
    </div>`;
}

/**
 * Единый рендер списка кандидатов (ручное добавление игры / обновление метаданных / HLTB).
 */
function renderCandidateList(box, {
  items = [],
  selectedIdx = -1,
  radioName = "cand",
  changeAction = "",
  autoTitle = "Автовыбор (по умолчанию)",
  autoSub = "Автоматически подобрать лучший источник",
  emptyText = "Ничего не найдено — попробуйте уточнить запрос.",
  showAutoWhenEmpty = false,
} = {}) {
  if (!box) return;
  const autoRow = `
    <label class="lfp-check cand-row ${selectedIdx === -1 ? "selected" : ""}">
      <input type="radio" name="${esc(radioName)}" ${selectedIdx === -1 ? "checked" : ""} data-change="${esc(changeAction)}" data-idx="-1" />
      <div class="cand-row-body">
        <div class="cand-row-title">${esc(autoTitle)}</div>
        <div class="cand-row-sub">${esc(autoSub)}</div>
      </div>
    </label>`;

  if (!items.length) {
    box.innerHTML = (showAutoWhenEmpty ? autoRow : "") + `<div class="cand-empty">${esc(emptyText)}</div>`;
    return;
  }

  const rows = items.map((c, idx) => `
    <label class="lfp-check cand-row ${selectedIdx === idx ? "selected" : ""}">
      <input type="radio" class="cand-row-radio" name="${esc(radioName)}" ${selectedIdx === idx ? "checked" : ""} data-change="${esc(changeAction)}" data-idx="${idx}" />
      <div class="cand-row-body">
        <div class="cand-row-title">${esc(c.title)}</div>
        <div class="cand-row-sub" title="${esc(c.subtitle || "")}">${esc(c.subtitle || c.source_label || "")}</div>
      </div>
    </label>`).join("");

  box.innerHTML = autoRow + rows;
}

/**
 * Реестр делегированных действий (`data-action`, `data-change`, `data-input`, `data-keydown`).
 */
function createActionRegistry() {
  const click = new Map();
  const change = new Map();
  const input = new Map();
  const keydown = new Map();
  return {
    click,
    change,
    input,
    keydown,
    onClick(name, fn) { click.set(name, fn); },
    onChange(name, fn) { change.set(name, fn); },
    onInput(name, fn) { input.set(name, fn); },
    onKeydown(name, fn) { keydown.set(name, fn); },
  };
}

function initEventDelegation(registry, { onAchImgError = null } = {}) {
  document.addEventListener("click", (e) => {
    // 1. Закрытие модалки по клику на backdrop (единообразно для всех модалок)
    if (
      e.target instanceof HTMLElement
      && e.target.classList.contains("modal-backdrop")
      && e.target.classList.contains("open")
      && e.target.dataset.staticBackdrop !== "1"
    ) {
      if (e.target.id === "appConfirmModal") {
        resolveAppConfirm(false);
      } else if (e.target.id) {
        closeModal(e.target.id);
      }
      return;
    }

    // 2. Делегирование data-action
    const el = e.target instanceof Element ? e.target.closest("[data-action]") : null;
    if (!el) return;
    if (el.dataset.stopProp === "1") e.stopPropagation();
    const action = el.dataset.action;
    const handler = registry.click.get(action);
    if (handler) handler(el, e);
  });

  document.addEventListener("change", (e) => {
    const el = e.target instanceof Element ? e.target.closest("[data-change]") : null;
    if (!el) return;
    const handler = registry.change.get(el.dataset.change);
    if (handler) handler(el, e);
  });

  document.addEventListener("input", (e) => {
    const el = e.target instanceof Element ? e.target.closest("[data-input]") : null;
    if (!el) return;
    const handler = registry.input.get(el.dataset.input);
    if (handler) handler(el, e);
  });

  document.addEventListener("keydown", (e) => {
    const el = e.target instanceof Element ? e.target.closest("[data-keydown]") : null;
    if (!el) return;
    if (el.dataset.key && e.key !== el.dataset.key) return;
    const handler = registry.keydown.get(el.dataset.keydown);
    if (handler) handler(el, e);
  });

  // Единый обработчик ошибок загрузки изображений (вместо inline onerror=)
  document.addEventListener("error", (e) => {
    const img = e.target;
    if (!(img instanceof HTMLImageElement)) return;
    const mode = img.dataset.imgFallback;
    if (mode === "hide") {
      img.style.display = "none";
    } else if (mode === "ach" && typeof onAchImgError === "function") {
      onAchImgError(img);
    }
  }, true);
}


function renderSessionStripHtml(s, showProc = false, customStatesList = null, clickOpts = null) {
  const segList = s.segments || [];
  const segs = segList.map((seg) => {
    const flexVal = Math.max(0.1, Number(seg.duration_sec || seg.pct || 0.1));
    const col = getStateColor(seg.state, customStatesList);
    const lbl = getStateLabel(seg.state, customStatesList);
    const pctTxt = seg.pct != null ? ` (${seg.pct}%)` : "";
    return `<div class="sess-seg" data-dyn-flex="${flexVal}" data-dyn-bg="${esc(col)}" title="${esc(lbl)}: ${fmtDur(seg.duration_sec)}${pctTxt}"></div>`;
  }).join("");
  const pins = (s.death_offsets_pct || []).map((p) => (
    `<div class="sess-death-pin" data-dyn-left="${p}%" title="Смерть"></div>`
  )).join("");
  const stTime = (s.start || "").slice(11, 16);
  const enTime = (s.end || "").slice(11, 16);
  const eff = s.launched_sec > 0 ? Math.round((s.real_play_sec / s.launched_sec) * 100) : 0;
  const canClick = !!(clickOpts && s.session_id);
  const clickAttr = canClick
    ? ` class="sess-row clickable" title="Нажмите для детального просмотра сессии" data-action="sess-detail-open" data-session-id="${esc(s.session_id)}" data-process="${esc(s.process || "")}" data-slug="${esc(clickOpts.slug || "")}"`
    : ` class="sess-row"`;
  return `
    <div${clickAttr}>
      <div class="sess-head">
        <span><b>${esc(s.day || "")}</b> ${esc(stTime)}${enTime ? "–" + esc(enTime) : ""}${showProc ? ` · ${esc(gameTitleForProcess(s.process))}` : ""}</span>
        <span>Чистая: <b class="csp-u160">${fmtDur(s.real_play_sec)}</b> / ${fmtDur(s.launched_sec)} (${eff}%)${s.deaths ? ` · <span class="csp-u162">Смерти: ${s.deaths}</span>` : ""}${canClick ? ` <span class="csp-u326">↗</span>` : ""}</span>
      </div>
      <div class="sess-strip">${segs}${pins}</div>
    </div>`;
}

const _DYN_STYLE_SELECTOR = "[data-dyn-display],[data-dyn-w],[data-dyn-h],[data-dyn-bg],[data-dyn-color],[data-dyn-border],[data-dyn-left],[data-dyn-bottom-pct],[data-dyn-flex]";

function _applyDynToElement(el) {
  if (!(el instanceof HTMLElement)) return;
  const ds = el.dataset;
  if (ds.dynDisplay !== undefined) el.style.display = ds.dynDisplay;
  if (ds.dynW !== undefined) el.style.width = ds.dynW;
  if (ds.dynH !== undefined) el.style.height = ds.dynH;
  if (ds.dynBg !== undefined) el.style.background = ds.dynBg;
  if (ds.dynColor !== undefined) el.style.color = ds.dynColor;
  if (ds.dynBorder !== undefined) el.style.borderColor = ds.dynBorder;
  if (ds.dynLeft !== undefined) el.style.left = ds.dynLeft;
  if (ds.dynBottomPct !== undefined) el.style.bottom = `calc(${ds.dynBottomPct}% + 5px)`;
  if (ds.dynFlex !== undefined) el.style.flex = `${ds.dynFlex} 0 0`;
}

function applyDynamicStyles(root = document) {
  if (!root) return;
  if (root instanceof HTMLElement && root.matches(_DYN_STYLE_SELECTOR)) {
    _applyDynToElement(root);
  }
  if (typeof root.querySelectorAll === "function") {
    root.querySelectorAll(_DYN_STYLE_SELECTOR).forEach(_applyDynToElement);
  }
}

let _dynStyleObserver = null;
function initDynamicStylesObserver() {
  if (_dynStyleObserver || typeof MutationObserver === "undefined" || !document.body) return;
  applyDynamicStyles(document.body);
  _dynStyleObserver = new MutationObserver((mutations) => {
    for (const m of mutations) {
      for (const node of m.addedNodes) {
        if (node.nodeType === 1) applyDynamicStyles(node);
      }
    }
  });
  _dynStyleObserver.observe(document.body, { childList: true, subtree: true });
}

export {
  applyDynamicStyles,
  initDynamicStylesObserver,
  renderSessionStripHtml,
  appConfirm,
  closeModal,
  closeTopModal,
  createActionRegistry,
  getLastUserScrollTs,
  hasPendingAppConfirm,
  hideBgJob,
  initEventDelegation,
  openModal,
  renderAnalyticsSkeleton,
  renderCandidateList,
  resolveAppConfirm,
  showBgJob,
  showToast,
  withPreservedScroll,
};

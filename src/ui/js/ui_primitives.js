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
const _modalFocusStack = [];

const _FOCUSABLE_SEL = [
  "a[href]",
  "button:not([disabled])",
  "input:not([type='hidden']):not([disabled])",
  "select:not([disabled]):not(.gtt-select-native)",
  "textarea:not([disabled])",
  "[tabindex]:not([tabindex='-1'])",
].join(",");

function setHidden(elOrId, hidden) {
  const el = typeof elOrId === "string" ? document.getElementById(elOrId) : elOrId;
  if (!el || !el.classList) return;
  el.classList.toggle("is-hidden", !!hidden);
}

function setElStyle(elOrId, prop, value) {
  const el = typeof elOrId === "string" ? document.getElementById(elOrId) : elOrId;
  if (!el || !el.style) return;
  el.style[prop] = value;
}

async function withBusyButton(btnOrId, busyText, asyncFn) {
  const btn = typeof btnOrId === "string" ? document.getElementById(btnOrId) : btnOrId;
  const origText = btn ? btn.textContent : "";
  if (btn) {
    btn.disabled = true;
    if (busyText) btn.textContent = busyText;
  }
  try {
    return await asyncFn(btn);
  } finally {
    if (btn) {
      btn.disabled = false;
      if (busyText) btn.textContent = origText;
    }
  }
}

function renderEmptyState({ icon = "", title = "Нет данных", subtitle = "", actionHtml = "", compact = false } = {}) {
  return `
    <div class="empty-state${compact ? " empty-state--compact" : ""}">
      ${icon ? `<div class="empty-state__icon">${esc(icon)}</div>` : ""}
      <div class="empty-state__title">${esc(title)}</div>
      ${subtitle ? `<div class="empty-state__sub">${esc(subtitle)}</div>` : ""}
      ${actionHtml ? `<div class="empty-state__actions">${actionHtml}</div>` : ""}
    </div>`;
}

function renderErrorBanner(message, { detail = "", retryAction = "", retryLabel = "Повторить" } = {}) {
  return `
    <div class="error-banner" role="alert">
      <div class="error-banner__body">
        <div class="error-banner__msg">${esc(message || "Произошла ошибка")}</div>
        ${detail ? `<div class="error-banner__detail">${esc(detail)}</div>` : ""}
      </div>
      ${retryAction ? `<button class="btn btn-sm" data-action="${esc(retryAction)}">${esc(retryLabel)}</button>` : ""}
    </div>`;
}

function renderLoadingState(text = "Загрузка...", { compact = false } = {}) {
  return `<div class="loading-state${compact ? " loading-state--compact" : ""}" role="status" aria-live="polite">${esc(text || "Загрузка...")}</div>`;
}

function _getTopOpenModal() {
  if (typeof document === "undefined") return null;
  const openModals = [...document.querySelectorAll(".modal-backdrop.open")];
  if (!openModals.length) return null;
  openModals.sort(
    (a, b) => (parseInt(getComputedStyle(a).zIndex, 10) || 100) - (parseInt(getComputedStyle(b).zIndex, 10) || 100)
  );
  return openModals[openModals.length - 1];
}

function _focusFirstInModal(modalBackdrop) {
  if (!modalBackdrop || typeof document === "undefined") return;
  const dialog = modalBackdrop.querySelector(".modal") || modalBackdrop;
  const focusables = [...dialog.querySelectorAll(_FOCUSABLE_SEL)].filter(
    (el) => !el.classList.contains("is-hidden") && el.offsetParent !== null
  );
  const target = focusables.find((el) => el.matches("input, textarea, select")) || focusables[0] || dialog;
  if (target && typeof target.focus === "function") {
    if (target === dialog && !dialog.hasAttribute("tabindex")) dialog.setAttribute("tabindex", "-1");
    setTimeout(() => {
      try { target.focus({ preventScroll: true }); } catch (_) { /* ignore */ }
    }, 0);
  }
}

function _pushModalFocus(id) {
  const prev = (typeof document !== "undefined" && document.activeElement instanceof HTMLElement)
    ? document.activeElement
    : null;
  const idx = _modalFocusStack.findIndex((item) => item.id === id);
  if (idx >= 0) _modalFocusStack.splice(idx, 1);
  _modalFocusStack.push({ id, prevFocus: prev });
}

function _popModalFocus(id) {
  const idx = _modalFocusStack.findIndex((item) => item.id === id);
  if (idx < 0) return;
  const [entry] = _modalFocusStack.splice(idx, 1);
  if (entry && entry.prevFocus && typeof entry.prevFocus.focus === "function" && entry.prevFocus.isConnected) {
    try { entry.prevFocus.focus({ preventScroll: true }); } catch (_) { /* ignore */ }
  }
}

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
  _popModalFocus("appConfirmModal");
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
      setHidden(detEl, !detail);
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
    if (modal) {
      _pushModalFocus("appConfirmModal");
      modal.classList.add("open");
      _focusFirstInModal(modal);
    }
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
  if (!el) return;
  _pushModalFocus(id);
  el.classList.add("open");
  _focusFirstInModal(el);
}

function closeModal(id) {
  const el = document.getElementById(id);
  if (el) el.classList.remove("open");
  _popModalFocus(id);
}

function closeTopModal() {
  if (_appConfirmResolver) {
    resolveAppConfirm(false);
    return true;
  }
  const top = _getTopOpenModal();
  if (!top) return false;
  top.classList.remove("open");
  if (top.id) _popModalFocus(top.id);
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

const _INNER_SCROLL_SELECTOR = ".timeline-table-wrap, .log-box, .heatmap-scroll, .sessions-feed-list, .multi-dd-list, .health-log-list, .u-ovy-auto, [data-preserve-scroll]";

async function withPreservedScroll(fn) {
  const main = document.getElementById("mainContent");
  const sb = document.getElementById("sidebarList");
  const mainTop = main ? main.scrollTop : 0;
  const sbTop = sb ? sb.scrollTop : 0;
  const innerScrolls = [];
  if (main) {
    main.querySelectorAll(_INNER_SCROLL_SELECTOR).forEach((el, idx) => {
      if (el.scrollTop > 0 || el.scrollLeft > 0) {
        innerScrolls.push([idx, el.scrollTop, el.scrollLeft]);
      }
    });
  }
  await fn();
  if (main) {
    main.scrollTop = mainTop;
    if (innerScrolls.length) {
      const boxes = main.querySelectorAll(_INNER_SCROLL_SELECTOR);
      for (const [idx, top, left] of innerScrolls) {
        if (boxes[idx]) {
          if (top > 0) boxes[idx].scrollTop = top;
          if (left > 0) boxes[idx].scrollLeft = left;
        }
      }
    }
  }
  if (sb) sb.scrollTop = sbTop;
}

function renderAnalyticsSkeleton(container, title = "") {
  if (!container) return;
  container.innerHTML = `
    ${title ? `<div class="u-fs-20px u-fw-700 u-c-text-strong u-mb-14px">${esc(title)}</div>` : ""}
    <div class="kpi-grid-6 u-mb-16px">
      ${Array.from({ length: 6 }).map(() => `
        <div class="skel-card">
          <div class="skel-box u-h-12px u-w-62pct u-mb-10px"></div>
          <div class="skel-box u-h-26px u-w-54pct u-mb-8px"></div>
          <div class="skel-box u-h-11px u-w-78pct"></div>
        </div>`).join("")}
    </div>
    <div class="analytics-grid-2">
      <div class="skel-card">
        <div class="skel-box u-h-16px u-w-44pct u-mb-14px"></div>
        <div class="skel-box u-h-140px u-w-100pct"></div>
      </div>
      <div class="skel-card">
        <div class="skel-box u-h-16px u-w-48pct u-mb-14px"></div>
        <div class="skel-box u-h-140px u-w-100pct"></div>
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

let _ctxMenuSlug = "";
let _ctxMenuAnchor = null;

function buildGameContextMenuHtml(game) {
  if (!game || !game.meta) return "";
  const m = game.meta;
  const sl = esc(m.slug);
  const favLabel = m.favorite ? "Убрать из избранного" : "В избранное";
  const hideLabel = m.hidden ? "Показать в списке" : "Скрыть из списка";
  return `
    <button type="button" class="dd-item" role="menuitem" data-action="game-favorite" data-slug="${sl}">${favLabel}</button>
    <button type="button" class="dd-item" role="menuitem" data-action="game-toggle-hidden" data-slug="${sl}">${hideLabel}</button>
    <div class="dd-sep"></div>
    <button type="button" class="dd-item" role="menuitem" data-action="game-copy-llm-prompt" data-slug="${sl}">Скопировать промпт для LLM</button>
    <button type="button" class="dd-item" role="menuitem" data-action="import-open" data-slug="${sl}">Импорт профиля JSON</button>
    <button type="button" class="dd-item" role="menuitem" data-action="game-export-profile" data-slug="${sl}">Экспорт профиля JSON</button>
    <div class="dd-sep"></div>
    <button type="button" class="dd-item" role="menuitem" data-action="game-refresh-meta" data-slug="${sl}">Обновить данные</button>
    <button type="button" class="dd-item" role="menuitem" data-action="refresh-cand-open" data-slug="${sl}">Выбрать источник / версию...</button>
    <button type="button" class="dd-item" role="menuitem" data-action="game-media-open" data-slug="${sl}">Обложка и иконка...</button>
    <button type="button" class="dd-item" role="menuitem" data-action="game-open-folder" data-slug="${sl}">Открыть папку профиля</button>
    <button type="button" class="dd-item" role="menuitem" data-action="game-open-install" data-slug="${sl}">Открыть папку игры</button>
    <div class="dd-sep"></div>
    <button type="button" class="dd-item" role="menuitem" data-action="game-merge-open" data-slug="${sl}">Объединить с другой игрой…</button>
    <button type="button" class="dd-item danger" role="menuitem" data-action="game-delete" data-slug="${sl}">Удалить игру</button>`;
}

function closeGameContextMenu() {
  const menu = typeof document !== "undefined" ? document.getElementById("gameContextMenu") : null;
  if (menu) menu.classList.remove("open");
  _ctxMenuSlug = "";
  _ctxMenuAnchor = null;
}

function isGameContextMenuOpen() {
  const menu = typeof document !== "undefined" ? document.getElementById("gameContextMenu") : null;
  return !!(menu && menu.classList.contains("open"));
}

function openGameContextMenu(game, { x = null, y = null, anchorEl = null } = {}) {
  const menu = typeof document !== "undefined" ? document.getElementById("gameContextMenu") : null;
  if (!menu || !game || !game.meta) return;
  if (anchorEl && menu.classList.contains("open") && _ctxMenuAnchor === anchorEl && _ctxMenuSlug === game.meta.slug) {
    closeGameContextMenu();
    return;
  }
  menu.innerHTML = buildGameContextMenuHtml(game);
  _ctxMenuSlug = game.meta.slug;
  _ctxMenuAnchor = anchorEl || null;
  menu.classList.add("open");

  const pad = 8;
  const vw = window.innerWidth || 1280;
  const vh = window.innerHeight || 800;
  const rect = menu.getBoundingClientRect();
  const mw = rect.width || 230;
  const mh = rect.height || 260;

  let left = x != null ? x : pad;
  let top = y != null ? y : pad;
  if (anchorEl && typeof anchorEl.getBoundingClientRect === "function") {
    const ar = anchorEl.getBoundingClientRect();
    left = ar.left;
    top = ar.bottom + 6;
    if (top + mh > vh - pad && ar.top - mh - 6 >= pad) {
      top = ar.top - mh - 6;
    }
  }
  left = Math.max(pad, Math.min(Math.round(left), Math.max(pad, vw - mw - pad)));
  top = Math.max(pad, Math.min(Math.round(top), Math.max(pad, vh - mh - pad)));
  setElStyle(menu, "left", `${left}px`);
  setElStyle(menu, "top", `${top}px`);
}

/**
 * Реестр делегированных действий (`data-action`, `data-change`, `data-input`, `data-keydown`, `data-contextmenu`).
 */
function createActionRegistry() {
  const click = new Map();
  const change = new Map();
  const input = new Map();
  const keydown = new Map();
  const contextmenu = new Map();
  return {
    click,
    change,
    input,
    keydown,
    contextmenu,
    onClick(name, fn) { click.set(name, fn); },
    onChange(name, fn) { change.set(name, fn); },
    onInput(name, fn) { input.set(name, fn); },
    onKeydown(name, fn) { keydown.set(name, fn); },
    onContextMenu(name, fn) { contextmenu.set(name, fn); },
  };
}

function initEventDelegation(registry, { onAchImgError = null } = {}) {
  // 1. Закрытие модалки по нажатию ЛКМ (mousedown) на backdrop — выделение текста с отпусканием за пределами не закрывает окно
  document.addEventListener("mousedown", (e) => {
    if (e.button !== 0) return;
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
    }
  });

  // 2. Делегирование data-action
  document.addEventListener("click", (e) => {
    const el = e.target instanceof Element ? e.target.closest("[data-action]") : null;
    if (!el) return;
    if (el.closest("#gameContextMenu")) closeGameContextMenu();
    if (el.dataset.stopProp === "1") e.stopPropagation();
    const action = el.dataset.action;
    const handler = registry.click.get(action);
    if (handler) handler(el, e);
  });

  // 3. Делегирование data-contextmenu (ПКМ)
  document.addEventListener("contextmenu", (e) => {
    const el = e.target instanceof Element ? e.target.closest("[data-contextmenu]") : null;
    if (!el) return;
    const handler = registry.contextmenu.get(el.dataset.contextmenu);
    if (!handler) return;
    e.preventDefault();
    e.stopPropagation();
    handler(el, e);
  });

  // Автозакрытие плавающего контекстного меню игры при прокрутке и ресайзе
  window.addEventListener("scroll", (e) => {
    if (!isGameContextMenuOpen()) return;
    const menu = document.getElementById("gameContextMenu");
    if (menu && e.target instanceof Node && menu.contains(e.target)) return;
    closeGameContextMenu();
  }, { passive: true, capture: true });
  window.addEventListener("resize", () => {
    if (isGameContextMenuOpen()) closeGameContextMenu();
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

  // Focus-trap по Tab / Shift+Tab внутри верхней открытой модалки (a11y)
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Tab") return;
    const top = _getTopOpenModal();
    if (!top) return;
    const dialog = top.querySelector(".modal") || top;
    const focusables = [...dialog.querySelectorAll(_FOCUSABLE_SEL)].filter(
      (el) => !el.classList.contains("is-hidden") && el.offsetParent !== null
    );
    if (!focusables.length) return;
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    if (e.shiftKey) {
      if (document.activeElement === first || !dialog.contains(document.activeElement)) {
        e.preventDefault();
        last.focus();
      }
    } else if (document.activeElement === last || !dialog.contains(document.activeElement)) {
      e.preventDefault();
      first.focus();
    }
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
  const mergeChk = (clickOpts && clickOpts.selectableMerge && s.session_id)
    ? `<label class="is-hidden sess-merge-chk-wrap u-d-inline-flex u-items-center u-cur-pointer" data-action="sessions-merge-stop" data-stop-prop="1"><input type="checkbox" class="sess-merge-chk" data-change="sessions-merge-check" data-scope="${esc(clickOpts.scope || "game")}" value="${esc(s.session_id)}" /></label> `
    : "";
  return `
    <div${clickAttr}>
      <div class="sess-head">
        <span class="u-d-inline-flex u-items-center u-gap-6px">${mergeChk}<span><b>${esc(s.day || "")}</b> ${esc(stTime)}${enTime ? "–" + esc(enTime) : ""}${showProc ? ` · ${esc(gameTitleForProcess(s.process))}` : ""}</span></span>
        <span>Чистая: <b class="u-c-green">${fmtDur(s.real_play_sec)}</b> / ${fmtDur(s.launched_sec)} (${eff}%)${s.deaths ? ` · <span class="u-c-red">Смерти: ${s.deaths}</span>` : ""}${canClick ? ` <span class="u-c-accent u-fs-11px u-ml-4px">↗</span>` : ""}</span>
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
        if (node.nodeType === 1) {
          applyDynamicStyles(node);
        }
      }
    }
  });
  _dynStyleObserver.observe(document.body, { childList: true, subtree: true });
}

function renderSessionsFeedCard({
  sessions = [],
  scope = "global",
  initialLimit = 8,
  showProcess = false,
  customStates = [],
  slug = "",
} = {}) {
  const list = Array.isArray(sessions) ? sessions : [];
  if (!list.length) return "";
  const safeScope = esc(scope);
  const total = list.length;
  const hasMore = total > initialLimit;
  const canMerge = scope === "game" && !!slug && total >= 2;
  const stripOpts = { slug, scope, selectableMerge: canMerge };
  const visibleHtml = list
    .slice(0, initialLimit)
    .map((s) => renderSessionStripHtml(s, showProcess, customStates, stripOpts))
    .join("");
  const extraHtml = hasMore
    ? `<div id="moreSessions_${safeScope}" class="is-hidden">${list
        .slice(initialLimit)
        .map((s) => renderSessionStripHtml(s, showProcess, customStates, stripOpts))
        .join("")}</div>`
    : "";
  const mergeBtnHtml = canMerge
    ? `<button type="button" id="sessionsMergeToggle_${safeScope}" class="btn u-h-26px u-p-0-10px u-fs-11d5px" data-action="sessions-merge-toggle" data-scope="${safeScope}" data-slug="${esc(slug)}">Объединить</button>`
    : "";
  const mergeBarHtml = canMerge
    ? `<div id="sessionsMergeBar_${safeScope}" class="is-hidden u-d-flex u-items-center u-justify-space-between u-gap-8px u-flex-wrap u-p-6px-10px u-mb-10px u-br-7px u-bg-bg-input u-bd-1px-solid-border">
        <span id="sessionsMergeCount_${safeScope}" class="u-fs-12px u-c-text-dim">Выберите 2+ сессии для объединения</span>
        <div class="u-d-flex u-items-center u-gap-6px u-flex-wrap">
          <select id="sessionsMergeGap_${safeScope}" class="u-bg-bg u-c-text u-bd-1px-solid-border u-br-7px u-p-6px-10px u-fs-11d5px u-ff-inherit">
            <option value="">Не заполнять паузу</option>
            <option value="UNFOCUSED">Пауза как «Не в фокусе»</option>
            <option value="AFK">Пауза как «AFK»</option>
          </select>
          <button type="button" id="sessionsMergeConfirm_${safeScope}" class="btn btn-primary u-h-26px u-p-0-10px u-fs-11d5px" data-action="sessions-merge-confirm" data-scope="${safeScope}" data-slug="${esc(slug)}">Объединить</button>
          <button type="button" class="btn u-h-26px u-p-0-10px u-fs-11d5px" data-action="sessions-merge-cancel" data-scope="${safeScope}">Отмена</button>
        </div>
      </div>`
    : "";
  return `
    <div class="card u-mb-16px">
      <div class="u-d-flex u-justify-space-between u-items-center u-gap-8px u-mb-10px u-flex-wrap">
        <div class="card-title u-m-0">Ленты сессий <span class="u-fs-11d5px u-c-text-muted u-fw-500">(нажмите на сессию для деталей)</span></div>
        <div class="u-d-flex u-items-center u-gap-6px">
          ${mergeBtnHtml}
          ${hasMore ? `<button type="button" class="btn u-h-26px u-p-0-10px u-fs-11d5px" data-action="sessions-toggle-all" data-scope="${safeScope}" data-total="${total}">Показать все (${total})</button>` : ""}
        </div>
      </div>
      ${mergeBarHtml}
      <div id="sessionsFeedList_${safeScope}" class="sessions-feed-list">
        ${visibleHtml}
        ${extraHtml}
      </div>
    </div>`;
}


async function copyTextToClipboard(text) {
  const str = String(text == null ? "" : text);
  if (typeof navigator !== "undefined" && navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
    try {
      await navigator.clipboard.writeText(str);
      return true;
    } catch (_) { /* fallback below */ }
  }
  if (typeof document === "undefined" || !document.body) return false;
  const ta = document.createElement("textarea");
  ta.value = str;
  ta.setAttribute("readonly", "");
  setElStyle(ta, "position", "fixed");
  setElStyle(ta, "left", "-9999px");
  setElStyle(ta, "top", "0");
  document.body.appendChild(ta);
  ta.select();
  let ok = false;
  try {
    ok = document.execCommand("copy");
  } catch (_) {
    ok = false;
  }
  document.body.removeChild(ta);
  return ok;
}

export {
  copyTextToClipboard,
  applyDynamicStyles,
  renderEmptyState,
  renderErrorBanner,
  renderLoadingState,
  setElStyle,
  setHidden,
  withBusyButton,
  initDynamicStylesObserver,
  renderSessionStripHtml,
  renderSessionsFeedCard,
  appConfirm,
  buildGameContextMenuHtml,
  closeGameContextMenu,
  closeModal,
  isGameContextMenuOpen,
  openGameContextMenu,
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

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
  return `
    <div${clickAttr}>
      <div class="sess-head">
        <span><b>${esc(s.day || "")}</b> ${esc(stTime)}${enTime ? "–" + esc(enTime) : ""}${showProc ? ` · ${esc(gameTitleForProcess(s.process))}` : ""}</span>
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


/* ===== Единый кастомный компонент Select (.gtt-select) ===== */
const _CUSTOM_SELECT_MAP = new WeakMap();
const _NATIVE_SELECT_VALUE_DESC = (typeof HTMLSelectElement !== "undefined")
  ? Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")
  : null;
const _SELECT_CHEVRON_SVG = `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="6 9 12 15 18 9"/></svg>`;
const _SELECT_CHECK_SVG = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="20 6 9 17 4 12"/></svg>`;
let _textMeasureCtx = null;

function _measureTextPx(text, isCompact) {
  const s = String(text || "");
  if (!s) return 0;
  try {
    if (!_textMeasureCtx && typeof document !== "undefined") {
      const c = document.createElement("canvas");
      _textMeasureCtx = c.getContext ? c.getContext("2d") : null;
    }
    if (_textMeasureCtx) {
      _textMeasureCtx.font = isCompact
        ? '500 12.5px "Segoe UI", system-ui, -apple-system, sans-serif'
        : '500 13px "Segoe UI", system-ui, -apple-system, sans-serif';
      return Math.ceil(_textMeasureCtx.measureText(s).width);
    }
  } catch (_) { /* fallback below */ }
  return Math.ceil(s.length * (isCompact ? 7.2 : 7.6));
}

function _shouldAutoSizeSelect(selectEl, wrap) {
  if (!wrap) return false;
  if (selectEl.classList.contains("sb-sort-select")) return false;
  if (wrap.classList.contains("u-flex-1") || wrap.classList.contains("u-w-100pct")) return false;
  if (wrap.closest && wrap.closest(".field, .sb-sort-row")) return false;
  return true;
}

function _computeSelectIdealWidth(selectEl, wrap) {
  const opts = Array.from(selectEl.options || []);
  if (!opts.length) return 0;
  const isCompact = wrap.classList.contains("gtt-select--compact");
  let maxTextW = 0;
  for (const o of opts) {
    const w = _measureTextPx((o.textContent || "").trim(), isCompact);
    if (w > maxTextW) maxTextW = w;
  }
  const extra = isCompact ? 50 : 56;
  return Math.max(96, Math.min(300, maxTextW + extra));
}

let _openSelectState = null;
let _customSelectGlobalsBound = false;

function isCustomSelectOpen() {
  return !!(_openSelectState && _openSelectState.menu && _openSelectState.menu.isConnected);
}

function closeCustomSelect({ returnFocus = false } = {}) {
  if (!_openSelectState) return false;
  const st = _openSelectState;
  _openSelectState = null;
  if (st.menu && st.menu.parentNode) st.menu.parentNode.removeChild(st.menu);
  if (st.wrap) st.wrap.classList.remove("is-open");
  if (st.trigger) {
    st.trigger.setAttribute("aria-expanded", "false");
    if (returnFocus && st.trigger.isConnected) {
      try { st.trigger.focus({ preventScroll: true }); } catch (_) { /* ignore */ }
    }
  }
  return true;
}

function syncCustomSelect(selectEl) {
  if (!(selectEl instanceof HTMLSelectElement)) return;
  const entry = _CUSTOM_SELECT_MAP.get(selectEl);
  if (!entry) return;
  const { wrap, trigger, labelEl } = entry;
  const opts = Array.from(selectEl.options || []);
  const selectedOpt = opts[selectEl.selectedIndex] || opts.find((o) => o.value === selectEl.value) || opts[0];
  labelEl.textContent = selectedOpt ? (selectedOpt.textContent || "").trim() : "";
  trigger.disabled = !!selectEl.disabled;
  if (selectEl.title) trigger.title = selectEl.title;
  wrap.classList.toggle("is-hidden", selectEl.classList.contains("is-hidden"));
  if (_shouldAutoSizeSelect(selectEl, wrap)) {
    const idealW = _computeSelectIdealWidth(selectEl, wrap);
    if (idealW > 0) setElStyle(wrap, "minWidth", `${idealW}px`);
  }
  if (_openSelectState && _openSelectState.selectEl === selectEl) {
    _renderCustomSelectOptions(selectEl, _openSelectState.menu);
  }
}

function _positionCustomSelectMenu(trigger, menu) {
  const rect = trigger.getBoundingClientRect();
  const trigW = Math.round(rect.width);
  const minW = Math.max(trigW, 96);
  const maxW = Math.min(window.innerWidth - 16, Math.max(minW, 340));
  setElStyle(menu, "minWidth", `${minW}px`);
  setElStyle(menu, "maxWidth", `${maxW}px`);
  const menuRect = menu.getBoundingClientRect();
  const menuH = Math.min(menuRect.height || 220, 280);
  const spaceBelow = window.innerHeight - rect.bottom - 10;
  const spaceAbove = rect.top - 10;
  const openUp = spaceBelow < menuH && spaceAbove > spaceBelow;
  const top = openUp
    ? Math.max(8, Math.round(rect.top - menuH - 4))
    : Math.min(window.innerHeight - menuH - 8, Math.round(rect.bottom + 4));
  const left = Math.max(8, Math.min(Math.round(rect.left), Math.round(window.innerWidth - Math.max(menuRect.width, minW) - 8)));
  setElStyle(menu, "top", `${top}px`);
  setElStyle(menu, "left", `${left}px`);
}

function _applyCustomSelectValue(selectEl, value) {
  const prev = selectEl.value;
  if (_NATIVE_SELECT_VALUE_DESC && _NATIVE_SELECT_VALUE_DESC.set) {
    _NATIVE_SELECT_VALUE_DESC.set.call(selectEl, value);
  } else {
    selectEl.value = value;
  }
  syncCustomSelect(selectEl);
  closeCustomSelect({ returnFocus: true });
  if (prev !== selectEl.value) {
    selectEl.dispatchEvent(new Event("change", { bubbles: true }));
  }
}

function _renderCustomSelectOptions(selectEl, menu) {
  const opts = Array.from(selectEl.options || []);
  menu.innerHTML = "";
  let selectedBtn = null;
  opts.forEach((opt, idx) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "gtt-select-option";
    btn.setAttribute("role", "option");
    const isSel = idx === selectEl.selectedIndex || (selectEl.selectedIndex < 0 && opt.value === selectEl.value);
    btn.setAttribute("aria-selected", isSel ? "true" : "false");
    if (isSel) {
      btn.classList.add("is-selected");
      selectedBtn = btn;
    }
    btn.disabled = !!opt.disabled;
    btn.dataset.optIdx = String(idx);
    btn.dataset.optVal = opt.value;
    btn.innerHTML = `<span class="gtt-select-label">${esc((opt.textContent || "").trim())}</span>${isSel ? `<span class="gtt-select-check" aria-hidden="true">${_SELECT_CHECK_SVG}</span>` : ""}`;
    btn.addEventListener("mousedown", (e) => {
      e.preventDefault();
      e.stopPropagation();
      if (!btn.disabled) _applyCustomSelectValue(selectEl, opt.value);
    });
    menu.appendChild(btn);
  });
  return selectedBtn;
}

function _openCustomSelect(selectEl) {
  const entry = _CUSTOM_SELECT_MAP.get(selectEl);
  if (!entry || selectEl.disabled) return;
  if (_openSelectState && _openSelectState.selectEl === selectEl) {
    closeCustomSelect({ returnFocus: true });
    return;
  }
  closeCustomSelect();

  const { wrap, trigger } = entry;
  const menu = document.createElement("div");
  menu.className = "gtt-select-menu";
  menu.setAttribute("role", "listbox");
  menu.setAttribute("data-stop-prop", "1");
  const selectedBtn = _renderCustomSelectOptions(selectEl, menu);
  document.body.appendChild(menu);
  _positionCustomSelectMenu(trigger, menu);

  wrap.classList.add("is-open");
  trigger.setAttribute("aria-expanded", "true");
  _openSelectState = { selectEl, wrap, trigger, menu, focusIdx: Math.max(0, selectEl.selectedIndex) };

  if (selectedBtn && typeof selectedBtn.scrollIntoView === "function") {
    selectedBtn.scrollIntoView({ block: "nearest" });
  }
}

function _moveCustomSelectFocus(delta) {
  if (!_openSelectState) return;
  const buttons = [..._openSelectState.menu.querySelectorAll(".gtt-select-option:not(:disabled)")];
  if (!buttons.length) return;
  const curIdx = buttons.findIndex((b) => b.classList.contains("is-focused"));
  const baseIdx = curIdx >= 0 ? curIdx : buttons.findIndex((b) => b.classList.contains("is-selected"));
  const nextIdx = (baseIdx + delta + buttons.length) % buttons.length;
  buttons.forEach((b) => b.classList.remove("is-focused"));
  const target = buttons[nextIdx];
  target.classList.add("is-focused");
  target.scrollIntoView({ block: "nearest" });
}

function _initCustomSelectGlobalListeners() {
  if (_customSelectGlobalsBound || typeof document === "undefined") return;
  _customSelectGlobalsBound = true;

  document.addEventListener("mousedown", (e) => {
    if (!_openSelectState) return;
    const t = e.target;
    if (t instanceof Node && (_openSelectState.wrap.contains(t) || _openSelectState.menu.contains(t))) {
      return;
    }
    closeCustomSelect();
  }, true);

  document.addEventListener("click", (e) => {
    const lbl = e.target instanceof Element ? e.target.closest("label[for]") : null;
    if (!lbl) return;
    const targetId = lbl.getAttribute("for");
    if (!targetId) return;
    const target = document.getElementById(targetId);
    if (target instanceof HTMLSelectElement && _CUSTOM_SELECT_MAP.has(target)) {
      e.preventDefault();
      const entry = _CUSTOM_SELECT_MAP.get(target);
      if (entry && entry.trigger && !entry.trigger.disabled) {
        entry.trigger.focus({ preventScroll: true });
      }
    }
  }, true);

  window.addEventListener("resize", () => {
    if (_openSelectState) closeCustomSelect();
  }, { passive: true });

  window.addEventListener("scroll", (e) => {
    if (!_openSelectState) return;
    if (e.target instanceof Node && _openSelectState.menu.contains(e.target)) return;
    closeCustomSelect();
  }, { passive: true, capture: true });
}

function _enhanceOneSelect(selectEl) {
  if (!(selectEl instanceof HTMLSelectElement) || selectEl.multiple) return;
  if (_CUSTOM_SELECT_MAP.has(selectEl)) {
    syncCustomSelect(selectEl);
    return;
  }
  const parent = selectEl.parentNode;
  if (!parent) return;

  _initCustomSelectGlobalListeners();

  const wrap = document.createElement("div");
  wrap.className = "gtt-select";
  wrap.setAttribute("data-stop-prop", "1");

  const clsList = Array.from(selectEl.classList || []);
  const isCompact = clsList.some((c) => c === "sb-sort-select" || c === "ach-filter-sel" || c === "u-h-30px");
  if (isCompact) wrap.classList.add("gtt-select--compact");
  clsList.forEach((c) => {
    if (/^u-(?:minw|w|flex)-/.test(c) || c === "is-hidden") {
      wrap.classList.add(c);
    }
  });

  const trigger = document.createElement("button");
  trigger.type = "button";
  trigger.className = "gtt-select-trigger";
  trigger.setAttribute("role", "combobox");
  trigger.setAttribute("aria-haspopup", "listbox");
  trigger.setAttribute("aria-expanded", "false");

  const labelEl = document.createElement("span");
  labelEl.className = "gtt-select-label";
  const arrowEl = document.createElement("span");
  arrowEl.className = "gtt-select-arrow";
  arrowEl.innerHTML = _SELECT_CHEVRON_SVG;

  trigger.appendChild(labelEl);
  trigger.appendChild(arrowEl);

  parent.insertBefore(wrap, selectEl);
  wrap.appendChild(selectEl);
  wrap.appendChild(trigger);

  selectEl.classList.add("gtt-select-native");
  selectEl.tabIndex = -1;
  selectEl.setAttribute("aria-hidden", "true");

  const entry = { wrap, trigger, labelEl };
  _CUSTOM_SELECT_MAP.set(selectEl, entry);

  if (_NATIVE_SELECT_VALUE_DESC && _NATIVE_SELECT_VALUE_DESC.get && _NATIVE_SELECT_VALUE_DESC.set) {
    Object.defineProperty(selectEl, "value", {
      configurable: true,
      get() {
        return _NATIVE_SELECT_VALUE_DESC.get.call(this);
      },
      set(val) {
        _NATIVE_SELECT_VALUE_DESC.set.call(this, val);
        syncCustomSelect(this);
      },
    });
  }

  selectEl.addEventListener("change", () => syncCustomSelect(selectEl));

  trigger.addEventListener("click", (e) => {
    e.preventDefault();
    e.stopPropagation();
    _openCustomSelect(selectEl);
  });

  trigger.addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      if (!isCustomSelectOpen() || _openSelectState.selectEl !== selectEl) {
        _openCustomSelect(selectEl);
      } else {
        _moveCustomSelectFocus(e.key === "ArrowDown" ? 1 : -1);
      }
      return;
    }
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      if (isCustomSelectOpen() && _openSelectState.selectEl === selectEl) {
        const focused = _openSelectState.menu.querySelector(".gtt-select-option.is-focused")
          || _openSelectState.menu.querySelector(".gtt-select-option.is-selected");
        if (focused && !focused.disabled) {
          _applyCustomSelectValue(selectEl, focused.dataset.optVal || "");
        } else {
          closeCustomSelect({ returnFocus: true });
        }
      } else {
        _openCustomSelect(selectEl);
      }
      return;
    }
    if (e.key === "Escape" && isCustomSelectOpen() && _openSelectState.selectEl === selectEl) {
      e.preventDefault();
      e.stopPropagation();
      closeCustomSelect({ returnFocus: true });
      return;
    }
    if (e.key === "Tab" && isCustomSelectOpen() && _openSelectState.selectEl === selectEl) {
      closeCustomSelect();
    }
  });

  syncCustomSelect(selectEl);
}

function enhanceCustomSelects(root = document) {
  if (!root || typeof HTMLSelectElement === "undefined") return;
  if (root instanceof HTMLSelectElement) {
    _enhanceOneSelect(root);
    return;
  }
  if (typeof root.querySelectorAll === "function") {
    root.querySelectorAll("select").forEach(_enhanceOneSelect);
  }
}



/* ===== Единый кастомный DatePicker (.gtt-date) ===== */
const _CUSTOM_DATE_MAP = new WeakMap();
const _NATIVE_INPUT_VALUE_DESC = (typeof HTMLInputElement !== "undefined")
  ? Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")
  : null;
const _DATE_MONTHS_RU = [
  "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
  "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь",
];
const _DATE_WEEKDAYS_RU = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"];
const _DATE_CAL_SVG = `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="4" width="18" height="18" rx="2"/><line x1="16" y1="2" x2="16" y2="6"/><line x1="8" y1="2" x2="8" y2="6"/><line x1="3" y1="10" x2="21" y2="10"/></svg>`;
const _DATE_PREV_SVG = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="15 18 9 12 15 6"/></svg>`;
const _DATE_NEXT_SVG = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="9 18 15 12 9 6"/></svg>`;
const _DATE_PREV_YR_SVG = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="11 17 6 12 11 7"/><polyline points="18 17 13 12 18 7"/></svg>`;
const _DATE_NEXT_YR_SVG = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="13 17 18 12 13 7"/><polyline points="6 17 11 12 6 7"/></svg>`;

let _openDateState = null;
let _customDateGlobalsBound = false;

function _parseYmd(val) {
  const m = String(val || "").trim().match(/^(\d{4})-(\d{2})-(\d{2})$/);
  if (!m) return null;
  const y = Number(m[1]);
  const mo = Number(m[2]) - 1;
  const d = Number(m[3]);
  const dt = new Date(y, mo, d);
  if (dt.getFullYear() !== y || dt.getMonth() !== mo || dt.getDate() !== d) return null;
  return { y, mo, d };
}

function _formatYmdParts(y, mo, d) {
  return `${y}-${String(mo + 1).padStart(2, "0")}-${String(d).padStart(2, "0")}`;
}

function _formatRuDate(val) {
  const p = _parseYmd(val);
  if (!p) return "";
  return `${String(p.d).padStart(2, "0")}.${String(p.mo + 1).padStart(2, "0")}.${p.y}`;
}

function isCustomDatePickerOpen() {
  return !!(_openDateState && _openDateState.pop && _openDateState.pop.isConnected);
}

function closeCustomDatePicker({ returnFocus = false } = {}) {
  if (!_openDateState) return false;
  const st = _openDateState;
  _openDateState = null;
  if (st.pop && st.pop.parentNode) st.pop.parentNode.removeChild(st.pop);
  if (st.wrap) st.wrap.classList.remove("is-open");
  if (st.trigger) {
    st.trigger.setAttribute("aria-expanded", "false");
    if (returnFocus && st.trigger.isConnected) {
      try { st.trigger.focus({ preventScroll: true }); } catch (_) { /* ignore */ }
    }
  }
  return true;
}

function syncCustomDateInput(inputEl) {
  if (!(inputEl instanceof HTMLInputElement)) return;
  const entry = _CUSTOM_DATE_MAP.get(inputEl);
  if (!entry) return;
  const { wrap, trigger, labelEl } = entry;
  const formatted = _formatRuDate(inputEl.value);
  labelEl.textContent = formatted || "ДД.ММ.ГГГГ";
  labelEl.classList.toggle("is-placeholder", !formatted);
  trigger.disabled = !!inputEl.disabled;
  wrap.classList.toggle("is-hidden", inputEl.classList.contains("is-hidden"));
}

function _applyCustomDateValue(inputEl, ymd) {
  const prev = inputEl.value;
  if (_NATIVE_INPUT_VALUE_DESC && _NATIVE_INPUT_VALUE_DESC.set) {
    _NATIVE_INPUT_VALUE_DESC.set.call(inputEl, ymd);
  } else {
    inputEl.value = ymd;
  }
  syncCustomDateInput(inputEl);
  closeCustomDatePicker({ returnFocus: true });
  if (prev !== inputEl.value) {
    inputEl.dispatchEvent(new Event("change", { bubbles: true }));
  }
}

function _positionDatePop(trigger, pop) {
  const rect = trigger.getBoundingClientRect();
  const popW = 264;
  const popRect = pop.getBoundingClientRect();
  const popH = popRect.height || 300;
  const spaceBelow = window.innerHeight - rect.bottom - 10;
  const spaceAbove = rect.top - 10;
  const openUp = spaceBelow < popH && spaceAbove > spaceBelow;
  const top = openUp
    ? Math.max(8, Math.round(rect.top - popH - 6))
    : Math.min(window.innerHeight - popH - 8, Math.round(rect.bottom + 6));
  const left = Math.max(8, Math.min(Math.round(rect.left), Math.round(window.innerWidth - popW - 8)));
  setElStyle(pop, "top", `${top}px`);
  setElStyle(pop, "left", `${left}px`);
}

function _renderDatePopContents(st) {
  const { inputEl, pop, viewYear, viewMonth } = st;
  const sel = _parseYmd(inputEl.value);
  const now = new Date();
  const todayY = now.getFullYear();
  const todayMo = now.getMonth();
  const todayD = now.getDate();

  const firstDay = new Date(viewYear, viewMonth, 1);
  const startOffset = (firstDay.getDay() + 6) % 7; // Monday = 0
  const daysInMonth = new Date(viewYear, viewMonth + 1, 0).getDate();
  const daysInPrev = new Date(viewYear, viewMonth, 0).getDate();

  const cells = [];
  for (let i = startOffset - 1; i >= 0; i--) {
    const d = daysInPrev - i;
    const prevDt = new Date(viewYear, viewMonth - 1, d);
    cells.push({ y: prevDt.getFullYear(), mo: prevDt.getMonth(), d, muted: true });
  }
  for (let d = 1; d <= daysInMonth; d++) {
    cells.push({ y: viewYear, mo: viewMonth, d, muted: false });
  }
  const rem = (7 - (cells.length % 7)) % 7;
  for (let d = 1; d <= rem; d++) {
    const nextDt = new Date(viewYear, viewMonth + 1, d);
    cells.push({ y: nextDt.getFullYear(), mo: nextDt.getMonth(), d, muted: true });
  }

  const weekdaysHtml = _DATE_WEEKDAYS_RU.map((w) => `<span class="gtt-date-wd">${w}</span>`).join("");
  const daysHtml = cells.map((c) => {
    const ymd = _formatYmdParts(c.y, c.mo, c.d);
    const isSel = sel && sel.y === c.y && sel.mo === c.mo && sel.d === c.d;
    const isToday = c.y === todayY && c.mo === todayMo && c.d === todayD;
    const cls = [
      "gtt-date-day",
      c.muted ? "is-muted" : "",
      isToday ? "is-today" : "",
      isSel ? "is-selected" : "",
    ].filter(Boolean).join(" ");
    return `<button type="button" class="${cls}" data-ymd="${ymd}">${c.d}</button>`;
  }).join("");

  pop.innerHTML = `
    <div class="gtt-date-head">
      <div class="gtt-date-nav-grp">
        <button type="button" class="gtt-date-nav" data-nav="prev-year" title="Предыдущий год" aria-label="Предыдущий год">${_DATE_PREV_YR_SVG}</button>
        <button type="button" class="gtt-date-nav" data-nav="prev-month" title="Предыдущий месяц" aria-label="Предыдущий месяц">${_DATE_PREV_SVG}</button>
      </div>
      <div class="gtt-date-title">${_DATE_MONTHS_RU[viewMonth]} ${viewYear}</div>
      <div class="gtt-date-nav-grp">
        <button type="button" class="gtt-date-nav" data-nav="next-month" title="Следующий месяц" aria-label="Следующий месяц">${_DATE_NEXT_SVG}</button>
        <button type="button" class="gtt-date-nav" data-nav="next-year" title="Следующий год" aria-label="Следующий год">${_DATE_NEXT_YR_SVG}</button>
      </div>
    </div>
    <div class="gtt-date-weekdays">${weekdaysHtml}</div>
    <div class="gtt-date-grid">${daysHtml}</div>
    <div class="gtt-date-foot">
      <button type="button" class="gtt-date-foot-btn" data-nav="clear">Очистить</button>
      <button type="button" class="gtt-date-foot-btn is-accent" data-nav="today">Сегодня</button>
    </div>
  `;

  pop.querySelectorAll("[data-nav]").forEach((btn) => {
    btn.addEventListener("mousedown", (e) => {
      e.preventDefault();
      e.stopPropagation();
      const nav = btn.dataset.nav;
      if (nav === "prev-month") {
        const dt = new Date(st.viewYear, st.viewMonth - 1, 1);
        st.viewYear = dt.getFullYear();
        st.viewMonth = dt.getMonth();
        _renderDatePopContents(st);
      } else if (nav === "next-month") {
        const dt = new Date(st.viewYear, st.viewMonth + 1, 1);
        st.viewYear = dt.getFullYear();
        st.viewMonth = dt.getMonth();
        _renderDatePopContents(st);
      } else if (nav === "prev-year") {
        st.viewYear -= 1;
        _renderDatePopContents(st);
      } else if (nav === "next-year") {
        st.viewYear += 1;
        _renderDatePopContents(st);
      } else if (nav === "today") {
        _applyCustomDateValue(inputEl, _formatYmdParts(todayY, todayMo, todayD));
      } else if (nav === "clear") {
        _applyCustomDateValue(inputEl, "");
      }
    });
  });

  pop.querySelectorAll(".gtt-date-day").forEach((btn) => {
    btn.addEventListener("mousedown", (e) => {
      e.preventDefault();
      e.stopPropagation();
      _applyCustomDateValue(inputEl, btn.dataset.ymd || "");
    });
  });
}

function _initCustomDateGlobalListeners() {
  if (_customDateGlobalsBound || typeof document === "undefined") return;
  _customDateGlobalsBound = true;

  document.addEventListener("mousedown", (e) => {
    if (!_openDateState) return;
    const t = e.target;
    if (t instanceof Node && (_openDateState.wrap.contains(t) || _openDateState.pop.contains(t))) {
      return;
    }
    closeCustomDatePicker();
  }, true);

  document.addEventListener("click", (e) => {
    const lbl = e.target instanceof Element ? e.target.closest("label[for]") : null;
    if (!lbl) return;
    const targetId = lbl.getAttribute("for");
    if (!targetId) return;
    const target = document.getElementById(targetId);
    if (target instanceof HTMLInputElement && _CUSTOM_DATE_MAP.has(target)) {
      e.preventDefault();
      const entry = _CUSTOM_DATE_MAP.get(target);
      if (entry && entry.trigger && !entry.trigger.disabled) {
        entry.trigger.focus({ preventScroll: true });
      }
    }
  }, true);

  window.addEventListener("resize", () => {
    if (_openDateState) closeCustomDatePicker();
  }, { passive: true });

  window.addEventListener("scroll", (e) => {
    if (!_openDateState) return;
    if (e.target instanceof Node && _openDateState.pop.contains(e.target)) return;
    closeCustomDatePicker();
  }, { passive: true, capture: true });
}

function _openCustomDatePicker(inputEl) {
  const entry = _CUSTOM_DATE_MAP.get(inputEl);
  if (!entry || inputEl.disabled) return;
  if (_openDateState && _openDateState.inputEl === inputEl) {
    closeCustomDatePicker({ returnFocus: true });
    return;
  }
  closeCustomSelect();
  closeCustomDatePicker();

  const { wrap, trigger } = entry;
  const parsed = _parseYmd(inputEl.value);
  const now = new Date();
  const pop = document.createElement("div");
  pop.className = "gtt-date-pop";
  pop.setAttribute("role", "dialog");
  pop.setAttribute("aria-label", "Выбор даты");
  pop.setAttribute("data-stop-prop", "1");

  const st = {
    inputEl,
    wrap,
    trigger,
    pop,
    viewYear: parsed ? parsed.y : now.getFullYear(),
    viewMonth: parsed ? parsed.mo : now.getMonth(),
  };
  _renderDatePopContents(st);
  document.body.appendChild(pop);
  _positionDatePop(trigger, pop);

  wrap.classList.add("is-open");
  trigger.setAttribute("aria-expanded", "true");
  _openDateState = st;
}

function _enhanceOneDateInput(inputEl) {
  if (!(inputEl instanceof HTMLInputElement) || inputEl.type !== "date") return;
  if (_CUSTOM_DATE_MAP.has(inputEl)) {
    syncCustomDateInput(inputEl);
    return;
  }
  const parent = inputEl.parentNode;
  if (!parent) return;

  _initCustomDateGlobalListeners();

  const wrap = document.createElement("div");
  wrap.className = "gtt-date";
  wrap.setAttribute("data-stop-prop", "1");

  const trigger = document.createElement("button");
  trigger.type = "button";
  trigger.className = "gtt-date-trigger";
  trigger.setAttribute("aria-haspopup", "dialog");
  trigger.setAttribute("aria-expanded", "false");

  const labelEl = document.createElement("span");
  labelEl.className = "gtt-date-label";
  const iconEl = document.createElement("span");
  iconEl.className = "gtt-date-icon";
  iconEl.innerHTML = _DATE_CAL_SVG;

  trigger.appendChild(labelEl);
  trigger.appendChild(iconEl);

  parent.insertBefore(wrap, inputEl);
  wrap.appendChild(inputEl);
  wrap.appendChild(trigger);

  inputEl.classList.add("gtt-date-native");
  inputEl.tabIndex = -1;
  inputEl.setAttribute("aria-hidden", "true");

  _CUSTOM_DATE_MAP.set(inputEl, { wrap, trigger, labelEl });

  if (_NATIVE_INPUT_VALUE_DESC && _NATIVE_INPUT_VALUE_DESC.get && _NATIVE_INPUT_VALUE_DESC.set) {
    Object.defineProperty(inputEl, "value", {
      configurable: true,
      get() {
        return _NATIVE_INPUT_VALUE_DESC.get.call(this);
      },
      set(val) {
        _NATIVE_INPUT_VALUE_DESC.set.call(this, val);
        syncCustomDateInput(this);
      },
    });
  }

  inputEl.addEventListener("change", () => syncCustomDateInput(inputEl));
  trigger.addEventListener("click", (e) => {
    e.preventDefault();
    e.stopPropagation();
    _openCustomDatePicker(inputEl);
  });
  trigger.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " " || e.key === "ArrowDown") {
      e.preventDefault();
      _openCustomDatePicker(inputEl);
    } else if (e.key === "Escape" && isCustomDatePickerOpen() && _openDateState.inputEl === inputEl) {
      e.preventDefault();
      e.stopPropagation();
      closeCustomDatePicker({ returnFocus: true });
    }
  });

  syncCustomDateInput(inputEl);
}

function enhanceCustomDateInputs(root = document) {
  if (!root || typeof HTMLInputElement === "undefined") return;
  if (root instanceof HTMLInputElement && root.type === "date") {
    _enhanceOneDateInput(root);
    return;
  }
  if (typeof root.querySelectorAll === "function") {
    root.querySelectorAll('input[type="date"]').forEach(_enhanceOneDateInput);
  }
}

let _dynStyleObserver = null;
function initDynamicStylesObserver() {
  if (_dynStyleObserver || typeof MutationObserver === "undefined" || !document.body) return;
  applyDynamicStyles(document.body);
  enhanceCustomSelects(document.body);
  enhanceCustomDateInputs(document.body);
  _dynStyleObserver = new MutationObserver((mutations) => {
    if (_openSelectState && (!_openSelectState.selectEl || !_openSelectState.selectEl.isConnected)) {
      closeCustomSelect();
    }
    if (_openDateState && (!_openDateState.inputEl || !_openDateState.inputEl.isConnected)) {
      closeCustomDatePicker();
    }
    for (const m of mutations) {
      if (m.target instanceof HTMLSelectElement) {
        syncCustomSelect(m.target);
        continue;
      }
      for (const node of m.addedNodes) {
        if (node.nodeType === 1) {
          applyDynamicStyles(node);
          enhanceCustomSelects(node);
          enhanceCustomDateInputs(node);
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
  const visibleHtml = list
    .slice(0, initialLimit)
    .map((s) => renderSessionStripHtml(s, showProcess, customStates, { slug }))
    .join("");
  const extraHtml = hasMore
    ? `<div id="moreSessions_${safeScope}" class="is-hidden">${list
        .slice(initialLimit)
        .map((s) => renderSessionStripHtml(s, showProcess, customStates, { slug }))
        .join("")}</div>`
    : "";
  return `
    <div class="card u-mb-16px">
      <div class="u-d-flex u-justify-space-between u-items-center u-gap-8px u-mb-10px u-flex-wrap">
        <div class="card-title u-m-0">Ленты сессий <span class="u-fs-11d5px u-c-text-muted u-fw-500">(нажмите на сессию для деталей)</span></div>
        ${hasMore ? `<button type="button" class="btn u-h-26px u-p-0-10px u-fs-11d5px" data-action="sessions-toggle-all" data-scope="${safeScope}" data-total="${total}">Показать все (${total})</button>` : ""}
      </div>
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
  closeCustomDatePicker,
  closeCustomSelect,
  closeGameContextMenu,
  closeModal,
  enhanceCustomDateInputs,
  enhanceCustomSelects,
  isCustomDatePickerOpen,
  isCustomSelectOpen,
  syncCustomDateInput,
  syncCustomSelect,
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

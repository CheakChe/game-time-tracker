/**
 * Слой 3 (UI Controls): единые кастомные компоненты форм (.gtt-select и .gtt-date)
 * и MutationObserver для автоматического улучшения динамически добавляемых полей.
 */

import { esc } from "./utils.js";
import { setElStyle } from "./ui_primitives.js";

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

let _controlsObserver = null;
function initCustomControlsObserver() {
  if (_controlsObserver || typeof MutationObserver === "undefined" || !document.body) return;
  enhanceCustomSelects(document.body);
  enhanceCustomDateInputs(document.body);
  _controlsObserver = new MutationObserver((mutations) => {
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
          enhanceCustomSelects(node);
          enhanceCustomDateInputs(node);
        }
      }
    }
  });
  _controlsObserver.observe(document.body, { childList: true, subtree: true });
}

export {
  closeCustomDatePicker,
  closeCustomSelect,
  enhanceCustomDateInputs,
  enhanceCustomSelects,
  initCustomControlsObserver,
  isCustomDatePickerOpen,
  isCustomSelectOpen,
  syncCustomDateInput,
  syncCustomSelect,
};

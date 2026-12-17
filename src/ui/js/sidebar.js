/**
 * Слой 3 (Feature): сайдбар библиотеки, поиск, сортировка, поповер фильтров и ресайзер.
 * Все персистентные настройки сохраняются в app_config.json через set_ui_prefs / set_ui_pref
 * (без localStorage).
 */

import { callApi } from "./api.js";
import { debounce, esc, isSafeUiUrl, storeIconSvg, storeLabel } from "./utils.js";
import { APP_HOOKS, LIB_STATE_LABELS, PLAY_STATUS_LABELS, STATE, createDefaultLibFilters, gameBySlug } from "./state.js";
import { openGameContextMenu, setElStyle, setHidden } from "./ui_primitives.js";

const _persistSidebarPrefs = debounce(() => {
  callApi("set_ui_prefs", [{
    lib_filters: STATE.libFilters,
    lib_sort: STATE.libSort,
    lib_sort_dir: STATE.libSortDir,
  }], { silent: true });
}, 180);

function saveSidebarPrefs() {
  _persistSidebarPrefs();
}

function onSidebarSearchInput() {
  const inp = document.getElementById("searchInput");
  const clr = document.getElementById("searchClearBtn");
  setHidden(clr, !(inp && inp.value));
  renderSidebar();
}

function clearSidebarSearch() {
  const inp = document.getElementById("searchInput");
  if (inp) inp.value = "";
  const clr = document.getElementById("searchClearBtn");
  setHidden(clr, true);
  renderSidebar();
}

function setLibSort(val) {
  STATE.libSort = val || "title";
  STATE.libSortDir = (STATE.libSort === "title") ? "asc" : "desc";
  saveSidebarPrefs();
  renderSidebar();
}

function toggleLibSortDir() {
  STATE.libSortDir = (STATE.libSortDir === "asc") ? "desc" : "asc";
  saveSidebarPrefs();
  renderSidebar();
}

function quickSortRecent() {
  if (STATE.libSort === "recent") {
    STATE.libSort = "title";
    STATE.libSortDir = "asc";
  } else {
    STATE.libSort = "recent";
    STATE.libSortDir = "desc";
  }
  saveSidebarPrefs();
  renderSidebar();
}

function toggleQuickInstalled() {
  const arr = STATE.libFilters.states || [];
  if (!arr.includes("installed")) {
    const uIdx = arr.indexOf("uninstalled");
    if (uIdx >= 0) arr.splice(uIdx, 1);
  }
  toggleLibFilterValue("states", "installed");
}

function toggleQuickFavorite() {
  toggleLibFilterValue("states", "favorite");
}

function toggleHiddenSection() {
  STATE.hiddenSectionOpen = !STATE.hiddenSectionOpen;
  renderSidebar();
}

function positionLibFilterPopover() {
  const pop = document.getElementById("libFilterPopover");
  if (!pop) return;
  const sidebar = document.querySelector(".sidebar");
  const btn = document.getElementById("sbFilterBtn");
  const sbRect = sidebar ? sidebar.getBoundingClientRect() : { right: 268 };
  const btnRect = btn ? btn.getBoundingClientRect() : { top: 96 };
  const left = Math.round(sbRect.right + 10);
  const top = Math.max(60, Math.round(btnRect.top - 4));
  const maxW = Math.max(280, window.innerWidth - left - 18);
  const maxH = Math.max(220, window.innerHeight - top - 20);
  setElStyle(pop, "left", `${left}px`);
  setElStyle(pop, "top", `${top}px`);
  setElStyle(pop, "maxWidth", `${maxW}px`);
  setElStyle(pop, "maxHeight", `${maxH}px`);
}

function toggleLibFilterPopover(e) {
  if (e) e.stopPropagation();
  STATE.libFilterOpen = !STATE.libFilterOpen;
  const pop = document.getElementById("libFilterPopover");
  if (pop) {
    pop.classList.toggle("open", STATE.libFilterOpen);
    if (STATE.libFilterOpen) {
      positionLibFilterPopover();
      renderLibFilterPopover();
    }
  }
}

function closeLibFilterPopover() {
  STATE.libFilterOpen = false;
  const pop = document.getElementById("libFilterPopover");
  if (pop) pop.classList.remove("open");
}

function toggleLibFilterValue(group, value) {
  const arr = STATE.libFilters[group] || [];
  const idx = arr.indexOf(value);
  if (idx >= 0) arr.splice(idx, 1);
  else arr.push(value);
  STATE.libFilters[group] = arr;
  saveSidebarPrefs();
  renderSidebar();
  if (STATE.libFilterOpen) renderLibFilterPopover();
}

function resetLibFilters() {
  STATE.libFilters = createDefaultLibFilters();
  saveSidebarPrefs();
  renderSidebar();
  if (STATE.libFilterOpen) renderLibFilterPopover();
}

function getActiveLibFilterCount() {
  const f = STATE.libFilters || {};
  return (f.stores ? f.stores.length : 0) + (f.states ? f.states.length : 0) + (f.genres ? f.genres.length : 0) + (f.statuses ? f.statuses.length : 0) + (f.tags ? f.tags.length : 0);
}

function _sortGamesList(list) {
  const dir = STATE.libSortDir === "desc" ? -1 : 1;
  return list.sort((a, b) => {
    const ma = a.meta || {};
    const mb = b.meta || {};
    const ta = a.totals || {};
    const tb = b.totals || {};
    let cmp = 0;
    if (STATE.libSort === "recent") {
      cmp = String(ma.last_played || "").localeCompare(String(mb.last_played || ""));
    } else if (STATE.libSort === "playtime") {
      cmp = (ta.real_play_sec || 0) - (tb.real_play_sec || 0);
    } else if (STATE.libSort === "store_time") {
      const sa = ta.store_playtime_sec || ma.store_playtime_sec || 0;
      const sb = tb.store_playtime_sec || mb.store_playtime_sec || 0;
      cmp = sa - sb;
    } else if (STATE.libSort === "size") {
      cmp = (ma.size_bytes || 0) - (mb.size_bytes || 0);
    } else if (STATE.libSort === "rating") {
      const ra = (ma.rating != null && ma.rating > 0) ? Number(ma.rating) : -1;
      const rb = (mb.rating != null && mb.rating > 0) ? Number(mb.rating) : -1;
      if (ra < 0 && rb >= 0) return 1;
      if (rb < 0 && ra >= 0) return -1;
      cmp = ra - rb;
    } else if (STATE.libSort === "deaths") {
      cmp = (ta.deaths || 0) - (tb.deaths || 0);
    } else if (STATE.libSort === "added") {
      cmp = String(ma.added_at || "").localeCompare(String(mb.added_at || ""));
    } else {
      cmp = String(ma.title || "").localeCompare(String(mb.title || ""), "ru", { sensitivity: "base" });
    }
    if (cmp === 0) {
      return String(ma.title || "").localeCompare(String(mb.title || ""), "ru", { sensitivity: "base" });
    }
    return cmp * dir;
  });
}

function getFilteredSortedGames({ includeHidden = false } = {}) {
  const inp = document.getElementById("searchInput");
  const q = ((inp && inp.value) || "").trim().toLowerCase();
  const f = STATE.libFilters || createDefaultLibFilters();

  const list = STATE.games.filter((g) => {
    const m = g.meta || {};
    const t = g.totals || {};
    const p = g.profile || {};
    if (!includeHidden && m.hidden) return false;
    if (q) {
      const hay = `${m.title || ""} ${m.process_name || ""} ${(m.genres || []).join(" ")} ${(m.tags || []).join(" ")} ${m.developer || ""}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    if (f.stores && f.stores.length && !f.stores.includes(m.store || "manual")) return false;
    if (f.genres && f.genres.length) {
      const gGenres = m.genres || [];
      if (!f.genres.some((gn) => gGenres.includes(gn))) return false;
    }
    if (f.statuses && f.statuses.length) {
      const stVal = m.play_status || (m.completed ? "completed" : "");
      if (!f.statuses.includes(stVal)) return false;
    }
    if (f.tags && f.tags.length) {
      const gTags = m.tags || [];
      if (!f.tags.some((tg) => gTags.includes(tg))) return false;
    }
    if (f.states && f.states.length) {
      const anyTime = (t.real_play_sec || 0) > 0
        || (t.launched_sec || 0) > 0
        || (t.store_playtime_sec || m.store_playtime_sec || 0) > 0;
      const hasHltb = !!(m.hltb_main_hours || m.hltb_extra_hours || m.hltb_complete_hours);
      for (const st of f.states) {
        if (st === "running" && !g.is_running) return false;
        if (st === "installed" && g.is_installed === false) return false;
        if (st === "uninstalled" && g.is_installed !== false) return false;
        if (st === "played" && !anyTime) return false;
        if (st === "unplayed" && anyTime) return false;
        if (st === "completed" && !m.completed) return false;
        if (st === "uncompleted" && m.completed) return false;
        if (st === "rated" && (m.rating == null || m.rating <= 0)) return false;
        if (st === "favorite" && !m.favorite) return false;
        if (st === "tracked" && !p.enabled) return false;
        if (st === "hltb" && !hasHltb) return false;
      }
    }
    return true;
  });

  return _sortGamesList(list);
}

function renderLibFilterPopover() {
  const body = document.getElementById("libFilterBody");
  if (!body) return;
  const f = STATE.libFilters;
  const stores = ["steam", "epic", "gog", "xbox", "ubisoft", "ea", "itch", "minecraft", "horizon", "emulator", "manual"];
  const states = [
    "running", "installed", "uninstalled", "played", "unplayed",
    "completed", "uncompleted", "rated", "favorite", "tracked", "hltb",
  ];
  const genreCounts = {};
  for (const g of STATE.games) {
    for (const gn of ((g.meta && g.meta.genres) || [])) {
      genreCounts[gn] = (genreCounts[gn] || 0) + 1;
    }
  }
  const genres = Object.keys(genreCounts).sort((a, b) => (genreCounts[b] - genreCounts[a]) || a.localeCompare(b));
  const playStatuses = ["backlog", "playing", "completed", "perfect", "paused", "dropped"];
  const tagCounts = {};
  for (const g of STATE.games) {
    for (const tg of ((g.meta && g.meta.tags) || [])) {
      tagCounts[tg] = (tagCounts[tg] || 0) + 1;
    }
  }
  const tags = Object.keys(tagCounts).sort((a, b) => (tagCounts[b] - tagCounts[a]) || a.localeCompare(b));

  body.innerHTML = `
    <div class="lfp-col">
      <div class="lfp-col-title">Магазин</div>
      <div class="lfp-col-list">
        ${stores.map((s) => `
          <label class="lfp-check">
            <input type="checkbox" ${f.stores.includes(s) ? "checked" : ""} data-change="lib-filter-val" data-group="stores" data-val="${esc(s)}" />
            <span>${esc(storeLabel(s))}</span>
          </label>`).join("")}
      </div>
    </div>
    <div class="lfp-col">
      <div class="lfp-col-title">Состояние</div>
      <div class="lfp-col-list">
        ${states.map((st) => `
          <label class="lfp-check">
            <input type="checkbox" ${f.states.includes(st) ? "checked" : ""} data-change="lib-filter-val" data-group="states" data-val="${esc(st)}" />
            <span>${esc(LIB_STATE_LABELS[st])}</span>
          </label>`).join("")}
      </div>
    </div>
    <div class="lfp-col">
      <div class="lfp-col-title">Жанры (${genres.length})</div>
      <div class="lfp-col-list">
        ${genres.length ? genres.map((gn) => `
          <label class="lfp-check">
            <input type="checkbox" ${f.genres.includes(gn) ? "checked" : ""} data-change="lib-filter-val" data-group="genres" data-val="${esc(gn)}" />
            <span class="u-ov-hidden u-to-ellipsis u-ws-nowrap" title="${esc(gn)}">${esc(gn)} <span class="u-c-text-muted u-fs-11px">(${genreCounts[gn]})</span></span>
          </label>`).join("") : `<div class="u-fs-12px u-c-text-muted">Обновите данные игр, чтобы появились жанры</div>`}
        <div class="lfp-col-title u-mt-10px">Статус прохождения</div>
        ${playStatuses.map((ps) => `
          <label class="lfp-check">
            <input type="checkbox" ${(f.statuses || []).includes(ps) ? "checked" : ""} data-change="lib-filter-val" data-group="statuses" data-val="${esc(ps)}" />
            <span>${esc(PLAY_STATUS_LABELS[ps] || ps)}</span>
          </label>`).join("")}
        ${tags.length ? `
          <div class="lfp-col-title u-mt-10px">Теги (${tags.length})</div>
          ${tags.map((tg) => `
            <label class="lfp-check">
              <input type="checkbox" ${(f.tags || []).includes(tg) ? "checked" : ""} data-change="lib-filter-val" data-group="tags" data-val="${esc(tg)}" />
              <span class="u-ov-hidden u-to-ellipsis u-ws-nowrap" title="${esc(tg)}">${esc(tg)} <span class="u-c-text-muted u-fs-11px">(${tagCounts[tg]})</span></span>
            </label>`).join("")}` : ""}
      </div>
    </div>
  `;
  const cnt = document.getElementById("libFilterCount");
  if (cnt) cnt.textContent = `Показано игр: ${getFilteredSortedGames().length} из ${STATE.games.length}`;
}

function renderSidebar() {
  const sel = document.getElementById("sbSortSelect");
  if (sel && sel.value !== STATE.libSort) sel.value = STATE.libSort;
  const dirBtn = document.getElementById("sbSortDirBtn");
  if (dirBtn) {
    const isDesc = STATE.libSortDir !== "asc";
    dirBtn.classList.toggle("is-desc", isDesc);
    dirBtn.title = isDesc ? "По убыванию (нажмите для смены)" : "По возрастанию (нажмите для смены)";
  }
  const recBtn = document.getElementById("sbRecentQuickBtn");
  if (recBtn) recBtn.classList.toggle("active", STATE.libSort === "recent");
  const instBtn = document.getElementById("sbInstalledQuickBtn");
  if (instBtn) instBtn.classList.toggle("active", (STATE.libFilters.states || []).includes("installed"));
  const favBtn = document.getElementById("sbFavoriteQuickBtn");
  if (favBtn) favBtn.classList.toggle("active", (STATE.libFilters.states || []).includes("favorite"));

  const fCnt = getActiveLibFilterCount();
  const fBtn = document.getElementById("sbFilterBtn");
  const fBadge = document.getElementById("sbFilterBadge");
  if (fBtn) fBtn.classList.toggle("active", fCnt > 0 || STATE.libFilterOpen);
  if (fBadge) {
    setHidden(fBadge, fCnt <= 0);
    fBadge.textContent = String(fCnt);
  }

  const chipsEl = document.getElementById("sbActiveChips");
  if (chipsEl) {
    const chips = [];
    for (const s of (STATE.libFilters.stores || [])) {
      chips.push(`<span class="sb-chip">${esc(storeLabel(s))} <button data-action="lib-filter-val" data-group="stores" data-val="${esc(s)}">✕</button></span>`);
    }
    for (const st of (STATE.libFilters.states || [])) {
      chips.push(`<span class="sb-chip">${esc(LIB_STATE_LABELS[st] || st)} <button data-action="lib-filter-val" data-group="states" data-val="${esc(st)}">✕</button></span>`);
    }
    for (const gn of (STATE.libFilters.genres || [])) {
      chips.push(`<span class="sb-chip">${esc(gn)} <button data-action="lib-filter-val" data-group="genres" data-val="${esc(gn)}">✕</button></span>`);
    }
    for (const ps of (STATE.libFilters.statuses || [])) {
      chips.push(`<span class="sb-chip">${esc(PLAY_STATUS_LABELS[ps] || ps)} <button data-action="lib-filter-val" data-group="statuses" data-val="${esc(ps)}">✕</button></span>`);
    }
    for (const tg of (STATE.libFilters.tags || [])) {
      chips.push(`<span class="sb-chip">#${esc(tg)} <button data-action="lib-filter-val" data-group="tags" data-val="${esc(tg)}">✕</button></span>`);
    }
    setHidden(chipsEl, !chips.length);
    chipsEl.innerHTML = chips.join("");
  }

  const activeSlug = (STATE.nav !== "analytics" && STATE.nav !== "dev" && STATE.nav !== "session") ? STATE.selectedSlug : null;
  const filtered = getFilteredSortedGames();
  const list = document.getElementById("sidebarList");
  if (list) {
    if (!filtered.length) {
      list.removeAttribute("data-sb-sig");
      list.innerHTML = `<div class="u-p-20px-12px u-c-text-muted u-fs-12d5px u-ta-center">
        ${STATE.games.length ? "Ничего не найдено по фильтрам" : "Библиотека пуста.<br/>Нажмите «Сканировать ПК» или «+ Добавить»."}
      </div>`;
    } else {
      _renderGameRowsInto(list, filtered, activeSlug, "data-sb-sig");
    }
  }

  _renderHiddenSidebarSection(activeSlug);
}

function _gameRowsSignature(games) {
  return games.map((g) => {
    const isLive = g.live_state && g.live_state !== "NOT_RUNNING" && g.live_state !== "—";
    return `${g.meta.slug}|${g.meta.title}|${isLive ? g.live_state : ""}|${g.meta.completed ? 1 : 0}|${g.is_installed === false ? 0 : 1}|${g.icon_url || ""}|${g.meta.store || ""}|${g.meta.hidden ? 1 : 0}`;
  }).join("\n");
}

function renderGameRowHtml(g, activeSlug) {
  const active = g.meta.slug === activeSlug;
  const isLive = g.live_state && g.live_state !== "NOT_RUNNING" && g.live_state !== "—";
  const safeIcon = isSafeUiUrl(g.icon_url) ? g.icon_url : "";
  const thumb = safeIcon
    ? `<img src="${esc(safeIcon)}" alt="" loading="lazy" decoding="async" />`
    : esc((g.meta.title || "?").slice(0, 2).toUpperCase());
  const isUninst = g.is_installed === false;
  return `<div class="game-row ${active ? "active" : ""} ${isUninst ? "uninstalled" : ""}" data-action="game-select" data-contextmenu="game-context-menu" data-slug="${esc(g.meta.slug)}">
    <div class="game-thumb">${thumb}</div>
    <div class="game-row-title" title="${esc(g.meta.title)}${isUninst ? " (не установлена)" : ""}">${esc(g.meta.title)}</div>
    ${isLive ? `<span class="live-dot" title="${esc(g.live_state)}"></span>` : ""}
    ${isUninst ? `<span class="game-row-uninstalled" title="Не установлена на диске"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg></span>` : ""}
    ${g.meta.completed ? `<span class="game-row-done" title="Игра пройдена"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg></span>` : ""}
    <span class="game-row-store" title="${esc(storeLabel(g.meta.store))}">${storeIconSvg(g.meta.store)}</span>
  </div>`;
}

function _renderGameRowsInto(container, games, activeSlug, sigAttr) {
  const sig = _gameRowsSignature(games);
  if (container.getAttribute(sigAttr) === sig) {
    container.querySelectorAll(".game-row[data-slug]").forEach((el) => {
      el.classList.toggle("active", el.getAttribute("data-slug") === activeSlug);
    });
    return;
  }
  container.setAttribute(sigAttr, sig);
  const prevScroll = container.scrollTop;
  container.innerHTML = games.map((g) => renderGameRowHtml(g, activeSlug)).join("");
  container.scrollTop = prevScroll;
}

function _renderHiddenSidebarSection(activeSlug) {
  const sec = document.getElementById("sidebarHiddenSection");
  const toggleBtn = document.getElementById("sidebarHiddenToggle");
  const labelEl = document.getElementById("sidebarHiddenLabel");
  const listEl = document.getElementById("sidebarHiddenList");
  if (!sec || !listEl) return;
  const allHidden = _sortGamesList(STATE.games.filter((g) => !!(g.meta && g.meta.hidden)));
  if (!allHidden.length) {
    setHidden(sec, true);
    listEl.removeAttribute("data-sb-hidden-sig");
    return;
  }
  setHidden(sec, false);
  sec.classList.toggle("is-open", !!STATE.hiddenSectionOpen);
  if (toggleBtn) toggleBtn.setAttribute("aria-expanded", STATE.hiddenSectionOpen ? "true" : "false");
  if (labelEl) labelEl.textContent = `Скрытые (${allHidden.length})`;
  setHidden(listEl, !STATE.hiddenSectionOpen);
  if (STATE.hiddenSectionOpen) {
    _renderGameRowsInto(listEl, allHidden, activeSlug, "data-sb-hidden-sig");
  }
}

function initSidebarResizer() {
  const sidebar = document.querySelector(".sidebar");
  const handle = document.getElementById("sidebarResizer");
  if (!sidebar || !handle) return;
  const MIN_W = 220;
  const MAX_W = 460;

  let dragging = false;
  let startX = 0;
  let startW = 268;

  handle.addEventListener("mousedown", (e) => {
    dragging = true;
    startX = e.clientX;
    startW = sidebar.getBoundingClientRect().width;
    handle.classList.add("dragging");
    document.body.classList.add("is-resizing-col");
    e.preventDefault();
  });

  window.addEventListener("mousemove", (e) => {
    if (!dragging) return;
    const nextW = Math.max(MIN_W, Math.min(MAX_W, Math.round(startW + (e.clientX - startX))));
    setElStyle(sidebar, "width", `${nextW}px`);
    if (STATE.libFilterOpen) positionLibFilterPopover();
  });

  window.addEventListener("resize", () => {
    if (STATE.libFilterOpen) positionLibFilterPopover();
  });

  window.addEventListener("mouseup", () => {
    if (!dragging) return;
    dragging = false;
    handle.classList.remove("dragging");
    document.body.classList.remove("is-resizing-col");
    const w = Math.max(MIN_W, Math.min(MAX_W, Math.round(sidebar.getBoundingClientRect().width)));
    callApi("set_ui_pref", ["sidebar_width", w], { silent: true });
  });
}

function registerSidebarActions(reg) {
  reg.onChange("lib-sort", (el) => setLibSort(el.value));
  reg.onClick("lib-sort-dir", () => toggleLibSortDir());
  reg.onClick("lib-quick-recent", () => quickSortRecent());
  reg.onClick("lib-quick-installed", () => toggleQuickInstalled());
  reg.onClick("lib-quick-favorite", () => toggleQuickFavorite());
  reg.onClick("sidebar-hidden-toggle", () => toggleHiddenSection());
  reg.onInput("sidebar-search", () => onSidebarSearchInput());
  reg.onClick("sidebar-search-clear", () => clearSidebarSearch());
  reg.onClick("lib-filter-toggle", (_el, e) => toggleLibFilterPopover(e));
  reg.onClick("lib-filter-close", () => closeLibFilterPopover());
  reg.onClick("lib-filter-reset", () => resetLibFilters());
  reg.onChange("lib-filter-val", (el) => toggleLibFilterValue(el.dataset.group, el.dataset.val));
  reg.onClick("lib-filter-val", (el) => toggleLibFilterValue(el.dataset.group, el.dataset.val));
  reg.onClick("game-select", (el) => APP_HOOKS.selectGame(el.dataset.slug));
  reg.onContextMenu("game-context-menu", (el, e) => {
    const g = gameBySlug(el.dataset.slug);
    if (g) openGameContextMenu(g, { x: e.clientX, y: e.clientY });
  });
}

export {
  closeLibFilterPopover,
  getFilteredSortedGames,
  initSidebarResizer,
  registerSidebarActions,
  renderSidebar,
};

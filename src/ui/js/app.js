/**
 * Слой 4 (Entry Point / Orchestrator): маршрутизация экранов и вкладок,
 * регистрация глобальных хуков и делегированных действий, горячие клавиши,
 * фоновый опрос состояния трекера и инициализация приложения.
 */

import { callApi, isApiReady } from "./api.js";
import { esc, fmtDur, storeLabel, trackingToggleState } from "./utils.js";
import {
  ACH_UI,
  LAUNCHING_SLUGS,
  STATE,
  createDefaultLibFilters,
  currentGame,
  gameBySlug,
  invalidateAnalyticsCache,
  isGameLaunching,
  registerAppHooks,
} from "./state.js";
import {
  closeGameContextMenu,
  closeModal,
  closeTopModal,
  isGameContextMenuOpen,
  openGameContextMenu,
  createActionRegistry,
  getLastUserScrollTs,
  initDynamicStylesObserver,
  initEventDelegation,
  resolveAppConfirm,
  renderEmptyState,
  setElStyle,
  setHidden,
  withPreservedScroll,
} from "./ui_primitives.js";
import {
  closeCustomDatePicker,
  closeCustomSelect,
  initCustomControlsObserver,
} from "./ui_controls.js";
import {
  closeLibFilterPopover,
  getFilteredSortedGames,
  initSidebarResizer,
  registerSidebarActions,
  renderSidebar,
} from "./sidebar.js";
import {
  registerSessionActions,
  renderCurrentSessionView,
  patchOverviewLiveTotals,
  renderOverviewSubtab,
  syncPlayStopButton,
} from "./session.js";
import {
  clearIntervalSelection,
  initTimelineKeyboardNav,
  refreshTimelineOnly,
  registerTimelineActions,
  renderTimelineSubtab,
} from "./timeline.js";
import {
  openDeathModal,
  openSessionDetailModal,
  prefillChildLabelInSession,
  refreshAfterTimelineChange,
  registerTimelineModalActions,
  startLiveAnnotationFromSession,
  stopLiveAnnotation,
} from "./timeline_modals.js";
import {
  openSessionEditorModal,
  registerSessionEditorActions,
} from "./session_editor.js";
import {
  onAchImgError,
  registerAchievementsActions,
  renderAchievementsSubtab,
} from "./achievements.js";
import {
  closeAnalyticsGamePicker,
  refreshGlobalAnalyticsOnly,
  registerAnalyticsActions,
  renderGlobalAnalytics,
} from "./analytics.js";
import {
  registerSettingsActions,
  renderSettingsSubtab,
} from "./settings.js";
import {
  registerLibraryModalActions,
  updateNetPolicyButton,
} from "./library_modals.js";
import { registerLibraryScanModalActions } from "./library_scan_modal.js";
import { registerStorageModalActions } from "./storage_modal.js";
import {
  appendDebugLogs,
  checkNewIntegrationErrors,
  refreshDevNetLog,
  registerDevHealthActions,
  renderDebugSubtab,
  renderDevView,
  toggleDevSection,
  updateHealthBadge,
} from "./dev_health.js";

let _liveTickCount = 0;

function updateTopChrome() {
  const btn = document.getElementById("trackToggleBtn");
  if (btn) {
    const track = trackingToggleState(STATE.platform, STATE.trackingToggleLabel);
    btn.disabled = !track.canTrack;
    if (track.label) btn.textContent = track.label;
    btn.title = track.title;
    btn.classList.toggle("btn-track-on", track.canTrack && STATE.trackingRunning);
  }
  const countEl = document.getElementById("gamesCountLabel");
  if (countEl) {
    countEl.textContent = `${STATE.games.length} игр`;
  }

  const dot = document.getElementById("navSessionDot");
  if (dot) {
    const anyRun = (STATE.liveSessions || []).some((s) => s.is_running);
    setHidden(dot, !anyRun);
  }
  const marksBar = document.getElementById("sidebarActiveMarksBar");
  if (marksBar) {
    const cnt = (STATE.activeLabels || []).length;
    if (cnt > 0) {
      const first = STATE.activeLabels[0];
      setHidden(marksBar, false);
      marksBar.textContent = cnt === 1
        ? `Активная метка: ${first.label} (${fmtDur(first.elapsed_sec)}${first.is_running ? "" : " · пауза"})`
        : `Активных меток: ${cnt}`;
    } else {
      setHidden(marksBar, true);
    }
  }
}

function setNav(nav) {
  if (STATE.nav === nav) return;
  STATE.nav = nav;
  document.querySelectorAll(".nav-tab").forEach((b) => b.classList.toggle("active", b.dataset.nav === nav));
  renderSidebar();
  renderMain();
}

function selectGame(slug) {
  if (STATE.selectedSlug === slug && STATE.nav === "games") return;
  STATE.selectedSlug = slug;
  STATE._userClearedSelection = false;
  STATE.selectedIntervals.clear();
  STATE.intervalAnchorIdx = null;
  STATE.intervalCursorIdx = null;
  if (STATE.nav === "analytics" || STATE.nav === "dev" || STATE.nav === "session") {
    STATE.nav = "games";
    document.querySelectorAll(".nav-tab").forEach((b) => b.classList.toggle("active", b.dataset.nav === "games"));
  }
  renderSidebar();
  renderMain();
}

async function setSubtab(st) {
  if (STATE.subtab === st) return;
  STATE.subtab = st;
  const g = currentGame();
  const body = document.getElementById("subtabBody");
  if (
    g
    && body
    && STATE.nav === "games"
    && body.getAttribute("data-game-slug") === g.meta.slug
  ) {
    document.querySelectorAll(".subtabs .subtab[data-subtab]").forEach((b) => {
      b.classList.toggle("active", b.getAttribute("data-subtab") === st);
    });
    if (st === "overview") renderOverviewSubtab(body, g);
    else if (st === "achievements") await renderAchievementsSubtab(body, g);
    else if (st === "timeline") await renderTimelineSubtab(body, g, false);
    else if (st === "settings") renderSettingsSubtab(body, g);
    else if (st === "debug") renderDebugSubtab(body);
    return;
  }
  await renderMain();
}

async function renderMain() {
  const main = document.getElementById("mainContent");
  if (!main) return;
  if (STATE.nav === "dev") {
    await renderDevView(main);
    return;
  }
  if (STATE.nav === "session") {
    renderCurrentSessionView(main);
    return;
  }
  if (STATE.nav === "analytics") {
    await renderGlobalAnalytics(main, false);
    return;
  }
  const g = currentGame();
  if (!g) {
    if (STATE.games.length === 0) {
      main.innerHTML = renderEmptyState({
        title: "Добро пожаловать в Game Time Tracker",
        subtitle: "Просканируйте установленные игры из Steam, Epic, GOG, Minecraft и Horizon или добавьте игру вручную. Каждая игра хранится в отдельной папке со своим профилем, логами и обложкой.",
        actionHtml: `<button class="btn btn-primary" data-action="scan-open">Сканировать игры</button>
          <button class="btn" data-action="manual-open">+ Добавить вручную</button>`,
      });
    } else {
      main.innerHTML = renderEmptyState({
        title: "Выберите игру в списке слева",
      });
    }
    return;
  }

  const m = g.meta;
  const heroBg = g.hero_url
    ? `<img class="hero-img" src="${esc(g.hero_url)}" alt="${esc(m.title)}" decoding="async" />`
    : "";

  const playStopHtml = g.is_running
    ? `<button id="playStopBtn" class="btn btn-danger btn-play" data-action="game-close">Закрыть</button>`
    : (isGameLaunching(m.slug)
      ? `<button id="playStopBtn" class="btn btn-play btn-launching" disabled><span class="btn-spin"></span><span>Запускается…</span></button>`
      : (g.is_installed === false
        ? (m.launch_uri
          ? `<button id="playStopBtn" class="btn btn-play btn-install" title="Игра не найдена на диске — открыть установку в магазине" data-action="game-launch">Установить</button>`
          : `<button id="playStopBtn" class="btn btn-play" disabled title="Файл игры не найден на диске">Не установлена</button>`)
        : `<button id="playStopBtn" class="btn btn-primary btn-play" data-action="game-launch">Играть</button>`));

  main.innerHTML = `
    <div class="hero-wrap">
      ${heroBg}
      <div class="hero-badges">
        <span class="pill">${esc(storeLabel(m.store))}</span>
        ${g.is_installed === false ? `<span class="pill pill-uninstalled" title="Папка или файл игры не найдены на диске">Не установлена</span>` : ""}
        ${m.completed ? `<span class="pill pill-completed">Пройдена</span>` : ""}
        ${(m.rating != null && m.rating > 0) ? `<span class="pill pill-rating">★ ${Number(m.rating).toFixed(1)}</span>` : ""}
      </div>
      <div class="hero-overlay">
        <div class="hero-title">${esc(m.title)}</div>
      </div>
    </div>

    <div class="action-bar">
      <div class="action-left">
        ${playStopHtml}
        <button class="btn btn-icon${m.favorite ? " is-favorite" : ""}" title="В избранное" aria-label="В избранное" data-action="game-favorite" data-slug="${esc(m.slug)}"><svg width="15" height="15" viewBox="0 0 24 24" fill="${m.favorite ? "currentColor" : "none"}" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78l1.06 1.06L12 21.23l7.78-7.78 1.06-1.06a5.5 5.5 0 0 0 0-7.78z"/></svg></button>
        <button class="btn btn-completed-toggle${m.completed ? " is-completed" : ""}" title="${m.completed ? "Снять отметку о завершении" : "Отметить игру как завершённую"}" data-action="game-completed" data-slug="${esc(m.slug)}">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>
          <span>${m.completed ? "Пройдена" : "Завершить"}</span>
        </button>
        <button type="button" class="btn btn-icon" title="Ещё действия" aria-label="Ещё действия" data-action="more-menu-toggle" data-slug="${esc(m.slug)}" data-stop-prop="1"><svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><circle cx="5" cy="12" r="1.8"/><circle cx="12" cy="12" r="1.8"/><circle cx="19" cy="12" r="1.8"/></svg></button>
      </div>
      <div class="meta-strip">
        <div class="meta-kv"><span class="meta-k">Размер на диске</span><span class="meta-v">${esc(g.size_label || "—")}</span></div>
        <div class="meta-kv"><span class="meta-k">Последнее обновление</span><span class="meta-v">${esc(m.last_updated || "—")}</span></div>
        <div class="meta-kv"><span class="meta-k">Версия</span><span class="meta-v">${esc(m.version || "—")}</span></div>
      </div>
    </div>

    <div class="subtabs">
      <button class="subtab ${STATE.subtab === "overview" ? "active" : ""}" data-action="subtab-set" data-subtab="overview">Обзор</button>
      <button class="subtab ${STATE.subtab === "achievements" ? "active" : ""}" data-action="subtab-set" data-subtab="achievements">Ачивки${(g.achievements_summary && g.achievements_summary.total > 0) ? ` <span class="u-fs-11d5px u-c-text-muted u-fw-600 u-ml-4px" id="achSubtabCount">${g.achievements_summary.unlocked}/${g.achievements_summary.total}</span>` : ""}</button>
      <button class="subtab ${STATE.subtab === "timeline" ? "active" : ""}" data-action="subtab-set" data-subtab="timeline">Хронология и метки</button>
      <button class="subtab ${STATE.subtab === "settings" ? "active" : ""}" data-action="subtab-set" data-subtab="settings">Настройки OCR и словари</button>
      <button class="subtab ${STATE.subtab === "debug" ? "active" : ""}" data-action="subtab-set" data-subtab="debug">Debug-лог</button>
    </div>

    <div id="subtabBody" data-game-slug="${esc(m.slug)}"></div>`;

  const body = document.getElementById("subtabBody");
  if (STATE.subtab === "overview") renderOverviewSubtab(body, g);
  else if (STATE.subtab === "achievements") await renderAchievementsSubtab(body, g);
  else if (STATE.subtab === "timeline") await renderTimelineSubtab(body, g, false);
  else if (STATE.subtab === "settings") renderSettingsSubtab(body, g);
  else if (STATE.subtab === "debug") renderDebugSubtab(body);
}

async function bootstrap() {
  if (!isApiReady()) return;
  invalidateAnalyticsCache();
  const data = await callApi("get_bootstrap");
  if (!data) return;
  STATE.games = data.games || [];
  STATE.trackingRunning = !!data.tracking_running;
  STATE.trackingAutoStarted = !!data.tracking_auto_started;
  if (typeof data.tracking_toggle_label === "string") {
    STATE.trackingToggleLabel = data.tracking_toggle_label;
  }
  if (data.platform && typeof data.platform === "object") {
    STATE.platform = data.platform;
  }
  STATE.debugEnabled = !!data.debug_enabled;
  if (Array.isArray(data.debug_lines) && data.debug_lines.length && !STATE.debugLines.length) {
    STATE.debugLines = data.debug_lines.slice(-500);
  }
  if (data.network_policy) STATE.networkPolicy = data.network_policy;
  updateNetPolicyButton();
  STATE.availableOcr = data.available_ocr || [];
  if (data.ui_prefs) {
    const sb = document.querySelector(".sidebar");
    if (data.ui_prefs.sidebar_width) {
      const w = Math.max(220, Math.min(460, parseInt(data.ui_prefs.sidebar_width, 10) || 268));
      setElStyle(sb, "width", w + "px");
    } else if (!STATE._uiPrefsLoaded && sb) {
      setElStyle(sb, "width", "268px");
    }
    if (!STATE._uiPrefsLoaded) {
      STATE.libFilters = createDefaultLibFilters();
      if (data.ui_prefs.lib_filters && typeof data.ui_prefs.lib_filters === "object") {
        const lf = data.ui_prefs.lib_filters;
        STATE.libFilters = {
          stores: Array.isArray(lf.stores) ? lf.stores.slice() : [],
          states: Array.isArray(lf.states) ? lf.states.slice() : [],
          genres: Array.isArray(lf.genres) ? lf.genres.slice() : [],
          statuses: Array.isArray(lf.statuses) ? lf.statuses.slice() : [],
          tags: Array.isArray(lf.tags) ? lf.tags.slice() : [],
        };
      }
      STATE.libSort = (typeof data.ui_prefs.lib_sort === "string" && data.ui_prefs.lib_sort)
        ? data.ui_prefs.lib_sort
        : "title";
      STATE.libSortDir = (data.ui_prefs.lib_sort_dir === "asc" || data.ui_prefs.lib_sort_dir === "desc")
        ? data.ui_prefs.lib_sort_dir
        : "asc";
      const allowedAchSorts = new Set(["default", "name", "rarity", "unlocked_at", "status", "progress"]);
      ACH_UI.sort = (typeof data.ui_prefs.ach_sort === "string" && allowedAchSorts.has(data.ui_prefs.ach_sort))
        ? data.ui_prefs.ach_sort
        : "default";
      ACH_UI.sortDir = (data.ui_prefs.ach_sort_dir === "asc" || data.ui_prefs.ach_sort_dir === "desc")
        ? data.ui_prefs.ach_sort_dir
        : "asc";
      STATE._uiPrefsLoaded = true;
    }
  }
  const visibleGames = getFilteredSortedGames();
  if (STATE.selectedSlug && !STATE.games.find((g) => g.meta.slug === STATE.selectedSlug)) {
    STATE.selectedSlug = null;
  }
  if (!STATE.selectedSlug && !STATE._userClearedSelection && STATE.nav === "games" && visibleGames.length > 0) {
    STATE.selectedSlug = visibleGames[0].meta.slug;
  }
  updateTopChrome();
  renderSidebar();
  await renderMain();
}

async function syncLiveState(force = false) {
  if (!isApiReady()) return;
  _liveTickCount++;
  if (!force && !STATE.trackingRunning && STATE.nav !== "session" && STATE.nav !== "dev" && (_liveTickCount % 3 !== 0)) {
    return;
  }
  try {
    const live = await callApi("get_live_state", [], { silent: true });
    if (!live) return;
    STATE.trackingRunning = !!live.tracking_running;
    STATE.trackingAutoStarted = !!live.tracking_auto_started;
    if (typeof live.tracking_toggle_label === "string") {
      STATE.trackingToggleLabel = live.tracking_toggle_label;
    }
    STATE.activeLabels = live.active_labels || [];
    STATE.liveSessions = live.live_sessions || [];
    updateHealthBadge(live.health_error_count, live.health_overall);
    appendDebugLogs(live.logs);

    let stateChanged = false;
    let totalsChanged = false;
    let anyRunning = false;
    const changedSlugs = new Set();
    const statesMap = live.states || {};
    const totalsMap = live.totals || {};
    const runningMap = live.running || {};
    for (const g of STATE.games) {
      const sl = g.meta.slug;
      const newSt = statesMap[sl] || "—";
      const newRun = !!runningMap[sl];
      if (newRun) anyRunning = true;
      if (g.live_state !== newSt || g.is_running !== newRun) {
        g.live_state = newSt;
        g.is_running = newRun;
        stateChanged = true;
        changedSlugs.add(sl);
      }
      if (totalsMap[sl]) {
        const prev = g.totals || {};
        const nxt = totalsMap[sl];
        if (
          Math.floor(prev.real_play_sec || 0) !== Math.floor(nxt.real_play_sec || 0)
          || Math.floor(prev.launched_sec || 0) !== Math.floor(nxt.launched_sec || 0)
          || Math.floor(prev.store_playtime_sec || 0) !== Math.floor(nxt.store_playtime_sec || 0)
          || (prev.deaths || 0) !== (nxt.deaths || 0)
        ) {
          totalsChanged = true;
          changedSlugs.add(sl);
        }
        g.totals = nxt;
      }
    }
    if (changedSlugs.size > 0) {
      for (const sl of changedSlugs) {
        invalidateAnalyticsCache(sl);
      }
    }
    updateTopChrome();
    if (stateChanged) {
      renderSidebar();
    }

    const userBusyScrolling = (Date.now() - getLastUserScrollTs()) < 1500;
    const hasTextSel = !!(window.getSelection && String(window.getSelection()).trim());

    if (STATE.nav === "session") {
      const ae = document.activeElement;
      const typing = ae && (ae.tagName === "INPUT" || ae.tagName === "SELECT" || ae.tagName === "TEXTAREA");
      if (!typing && !userBusyScrolling && !hasTextSel) {
        await withPreservedScroll(() => renderCurrentSessionView(document.getElementById("mainContent")));
      }
    } else if (STATE.nav === "dev") {
      if (_liveTickCount % 2 === 0 && !userBusyScrolling && !hasTextSel) {
        await withPreservedScroll(() => refreshDevNetLog(false));
      }
    } else if (STATE.nav !== "analytics") {
      const g = currentGame();
      if (g) {
        if (stateChanged || LAUNCHING_SLUGS[g.meta.slug]) {
          syncPlayStopButton(g);
        }
        if (!userBusyScrolling && !hasTextSel) {
          if (STATE.subtab === "overview" && (stateChanged || totalsChanged)) {
            const body = document.getElementById("subtabBody");
            if (body && !patchOverviewLiveTotals(body, g)) {
              await withPreservedScroll(() => renderOverviewSubtab(body, g));
            }
          }
          if (
            STATE.subtab === "timeline"
            && STATE.trackingRunning
            && g.is_running
            && STATE.selectedIntervals.size === 0
            && _liveTickCount % 4 === 0
          ) {
            const ae = document.activeElement;
            const typing = ae && (ae.tagName === "INPUT" || ae.tagName === "SELECT" || ae.tagName === "TEXTAREA");
            const body = document.getElementById("subtabBody");
            if (body && !typing) await withPreservedScroll(() => renderTimelineSubtab(body, g, true));
          }
        }
      }
    } else if (
      STATE.trackingRunning
      && anyRunning
      && !STATE.analyticsPickerOpen
      && !userBusyScrolling
      && !hasTextSel
      && _liveTickCount % 4 === 0
    ) {
      const main = document.getElementById("mainContent");
      if (main) await withPreservedScroll(() => renderGlobalAnalytics(main, true));
    }
  } catch (_) { /* ignore polling hiccup */ }
}


function initGlobalListeners() {
  document.addEventListener("click", (e) => {
    const insideStopProp = e.target instanceof Element && e.target.closest("[data-stop-prop='1']");
    if (!insideStopProp) {
      closeGameContextMenu();
      if (STATE.analyticsPickerOpen) {
        closeAnalyticsGamePicker();
      }
      if (STATE.libFilterOpen) {
        closeLibFilterPopover();
        renderSidebar();
      }
    }
  });

  document.addEventListener("keydown", (e) => {
    if (e.altKey && e.shiftKey && (e.key === "K" || e.key === "k" || e.code === "KeyK")) {
      const g = currentGame();
      if (g) { e.preventDefault(); openDeathModal(null); return; }
    }
    if ((e.altKey && e.key === "F9") || (e.ctrlKey && e.shiftKey && (e.key === "D" || e.key === "d" || e.code === "KeyD"))) {
      e.preventDefault();
      toggleDevSection();
      return;
    }
    if (e.key !== "Escape") return;
    if (closeCustomDatePicker({ returnFocus: true })) return;
    if (closeCustomSelect({ returnFocus: true })) return;
    if (closeTopModal()) return;
    if (isGameContextMenuOpen()) {
      closeGameContextMenu();
      return;
    }
    if (STATE.libFilterOpen) {
      closeLibFilterPopover();
      return;
    }
    if (STATE.analyticsPickerOpen) {
      closeAnalyticsGamePicker();
      return;
    }
    const tag = ((document.activeElement && document.activeElement.tagName) || "").toUpperCase();
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
    if (STATE.subtab === "timeline" && STATE.selectedIntervals.size > 0) return;
    if (STATE.nav === "games" && STATE.selectedSlug) {
      e.preventDefault();
      STATE.selectedSlug = null;
      STATE._userClearedSelection = true;
      renderSidebar();
      renderMain();
    }
  });
}

function initApp() {
  registerAppHooks({
    bootstrap,
    renderSidebar,
    renderMain,
    setNav,
    selectGame,
    setSubtab,
    updateTopChrome,
    toggleDevSection,
    refreshTimelineOnly,
    refreshAfterTimelineChange,
    clearIntervalSelection,
    refreshGlobalAnalyticsOnly,
    checkNewIntegrationErrors,
    openSessionDetailModal,
    openSessionEditorModal,
    openDeathModal,
    prefillChildLabelInSession,
    stopLiveAnnotation,
    startLiveAnnotationFromSession,
    syncLiveState: () => syncLiveState(true),
  });

  const reg = createActionRegistry();
  reg.onClick("modal-close", (el) => {
    if (el.dataset.modal) closeModal(el.dataset.modal);
  });
  reg.onClick("confirm-resolve", (el) => resolveAppConfirm(el.dataset.val === "1"));
  reg.onClick("nav-set", (el) => setNav(el.dataset.nav));
  reg.onClick("subtab-set", (el) => setSubtab(el.dataset.subtab));
  reg.onClick("more-menu-toggle", (el, e) => {
    if (e) e.stopPropagation();
    const g = gameBySlug(el.dataset.slug || "");
    if (g) openGameContextMenu(g, { anchorEl: el });
  });

  registerSidebarActions(reg);
  registerSessionActions(reg);
  registerTimelineActions(reg);
  registerTimelineModalActions(reg);
  registerSessionEditorActions(reg);
  registerAchievementsActions(reg);
  registerAnalyticsActions(reg);
  registerSettingsActions(reg);
  registerLibraryModalActions(reg);
  registerLibraryScanModalActions(reg);
  registerStorageModalActions(reg);
  registerDevHealthActions(reg);

  initDynamicStylesObserver();
  initCustomControlsObserver();
  initEventDelegation(reg, { onAchImgError });
  initSidebarResizer();
  initTimelineKeyboardNav();
  initGlobalListeners();

  setInterval(() => syncLiveState(false), 1000);
  window.addEventListener("pywebviewready", bootstrap);
  if (isApiReady()) {
    bootstrap();
  }
}

initApp();

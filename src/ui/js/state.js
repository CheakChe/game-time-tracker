/**
 * Слой 1 (State & Constants): единый реактивный контейнер состояния,
 * кэши и справочные константы фронтенда.
 */

import { fmtYmd } from "./utils.js";

const PLAY_STATUS_LABELS = {
  "": "Без статуса",
  backlog: "Бэклог",
  playing: "Играю",
  completed: "Пройдено",
  perfect: "100%",
  paused: "На паузе",
  dropped: "Брошено",
};

const LIB_STATE_LABELS = {
  running: "Запущена сейчас",
  installed: "Установлена",
  uninstalled: "Не установлена",
  played: "Играл (есть время)",
  unplayed: "Не играл",
  completed: "Пройдена",
  uncompleted: "Не пройдена",
  rated: "С оценкой",
  favorite: "Избранное",
  tracked: "Трекинг включён",
  hltb: "Есть данные HLTB",
};

const STATE_COLORS = {
  GAMEPLAY: "#38d39f",
  INVENTORY: "#26bbff",
  CUTSCENE: "#9b87f5",
  PAUSE: "#f5b942",
  MENU: "#f5b942",
  SETTINGS: "#e6a23c",
  LOADING: "#686b78",
  AFK: "#e07a5f",
  UNFOCUSED: "#4c5060",
  DEATH: "#f25f5c",
};

const NET_SOURCE_META = [
  { key: "steam", label: "Steam Store" },
  { key: "epic", label: "Epic Games" },
  { key: "gog", label: "GOG Catalog" },
  { key: "wikipedia", label: "Wikipedia" },
  { key: "wikidata", label: "Wikidata" },
  { key: "pcgamingwiki", label: "PCGamingWiki" },
  { key: "hltb", label: "HowLongToBeat (HLTB)" },
  { key: "retroachievements", label: "RetroAchievements" },
];

function createDefaultLibFilters() {
  return {
    stores: [],          // ["steam", "epic", "gog", "manual"]
    states: [],          // ["running", "played", "unplayed", "favorite", "tracked", "hltb", ...]
    genres: [],          // ["Action", "RPG", ...]
    statuses: [],        // ["backlog", "playing", "completed", "perfect", "paused", "dropped"]
    tags: [],            // пользовательские теги
  };
}

const STATE = {
  nav: "games",          // games | session | analytics | dev
  hiddenSectionOpen: false,
  libSort: "title",      // title | recent | playtime | store_time | size | rating | deaths | added
  libSortDir: "asc",     // asc | desc
  libFilterOpen: false,
  libFilters: createDefaultLibFilters(),
  subtab: "overview",    // overview | achievements | timeline | settings | debug
  games: [],             // [{meta, profile, totals, live_state, hero_url, icon_url}]
  selectedSlug: null,
  trackingRunning: false,
  trackingAutoStarted: false,
  trackingToggleLabel: "",
  platform: {
    os: "",
    live_tracking: true,
    focus_polling: true,
    // SUPPORTS_LAUNCHED_TIME истинен на любой ОС; до bootstrap() то же значение.
    launched_tracking: true,
    system_tray: true,
    autostart: true,
    dxgi_capture: true,
    winrt_ocr: true,
    dpapi: true,
    native_window: true,
    menu_bar: false,
    login_item: false,
    keychain: false,
  },
  debugEnabled: false,
  networkPolicy: {
    offline_mode: false,
    enabled_sources: {
      steam: true,
      epic: true,
      gog: true,
      wikipedia: true,
      wikidata: true,
      pcgamingwiki: true,
      hltb: true,
    },
    has_ra_api_key: false,
    ra_api_key_protected: false,
    ra_api_key_unreadable: false,
    dpapi_available: false,
  },
  availableOcr: [],
  activeLabels: [],
  liveSessions: [],
  editingAnnId: null,
  editingAnnSlug: "",
  lastAnnotations: [],
  editingCsIdx: -1,
  scanned: [],
  analytics: null,
  excludeTests: false,
  analyticsDays: 0,      // 0 = all time, 7, 30, 90, -1 = custom
  analyticsDateFrom: "",
  analyticsDateTo: "",
  _userClearedSelection: false,
  _uiPrefsLoaded: false,
  analyticsSlugs: [],    // [] = all games
  analyticsGameSearch: "",
  _renderReqId: 0,
  analyticsPickerOpen: false,
  selectedIntervals: new Set(),
  intervalAnchorIdx: null,
  intervalCursorIdx: null,
  timelineFilterQuery: "",
  timelineFilterState: "all",
  lastTimelineRecords: [],
  lastTimelineCustomStates: [],
  kwState: "DEATH",
  debugLines: [],
  prevNav: "games",
  devNetEnabled: false,
  devNetEverEntered: false,
  devNetEntries: [],
  devNetLastSig: "",
  devFilterQuery: "",
  devFilterSource: "all",
  devFilterStatus: "all",
  devFilterMethod: "all",
  devSelectedId: null,
  periodSummaryPeriod: "month",
  periodSummaryYear: 0,
  periodSummaryMonth: 0,
};

// Клиентские кэши (с точечной инвалидацией)
const ANALYTICS_CACHE = new Map();
let _analyticsCacheVer = 0;

const ACH_CACHE = new Map();
const ACH_UI = {
  filter: "all",       // all | unlocked | locked
  typeFilter: "all",   // all | event | cumulative | constraint
  confFilter: "all",   // all | verified | ai_suggested | manual
  sort: "default",     // default | name | rarity | unlocked_at | status | progress
  sortDir: "asc",      // asc | desc
  query: "",
  showHidden: false,
  showAddForm: false,
  editingId: "",
  syncing: false,
  searchProvider: "steam_web",
  searchCandidates: [],
  localSources: [],
};

// Состояние запускаемых игр (защита от двойного клика)
const LAUNCHING_SLUGS = {};

// Реестр колбэков оркестрации (регистрируется в app.js, разрывает циклы между feature-модулями)
const APP_HOOKS = {
  bootstrap: async () => {},
  renderSidebar: () => {},
  renderMain: async () => {},
  setNav: () => {},
  selectGame: () => {},
  setSubtab: async () => {},
  updateTopChrome: () => {},
  toggleDevSection: async () => {},
  refreshTimelineOnly: async () => {},
  clearIntervalSelection: () => {},
  refreshGlobalAnalyticsOnly: async () => {},
  checkNewIntegrationErrors: async () => {},
  openSessionDetailModal: async () => {},
  openSessionEditorModal: () => {},
  openDeathModal: () => {},
  prefillChildLabelInSession: () => {},
  stopLiveAnnotation: async () => {},
  startLiveAnnotationFromSession: async () => {},
  syncLiveState: async () => {},
};

function registerAppHooks(hooks) {
  Object.assign(APP_HOOKS, hooks);
}

function getAnalyticsCacheVer() {
  return _analyticsCacheVer;
}

function invalidateAnalyticsCache(slug = "") {
  _analyticsCacheVer++;
  if (!slug) {
    ANALYTICS_CACHE.clear();
    return;
  }
  const needle = `|${slug}|`;
  for (const key of ANALYTICS_CACHE.keys()) {
    if (key.includes(needle) || key.startsWith("global|")) {
      ANALYTICS_CACHE.delete(key);
    }
  }
}

function gameBySlug(slug) {
  const target = slug || STATE.selectedSlug;
  if (!target) return null;
  return STATE.games.find((g) => g.meta.slug === target) || null;
}

function currentGame() {
  return gameBySlug(STATE.selectedSlug);
}

function isGameLaunching(slug) {
  if (!slug || !LAUNCHING_SLUGS[slug]) return false;
  if (Date.now() >= LAUNCHING_SLUGS[slug]) {
    delete LAUNCHING_SLUGS[slug];
    return false;
  }
  return true;
}

function getCustomStateMeta(stateName, customStatesList) {
  const lists = [];
  if (Array.isArray(customStatesList)) lists.push(customStatesList);
  const cg = currentGame();
  if (cg && cg.profile && Array.isArray(cg.profile.custom_states)) {
    lists.push(cg.profile.custom_states);
  }
  for (const g of (STATE.games || [])) {
    if (g.profile && Array.isArray(g.profile.custom_states)) {
      lists.push(g.profile.custom_states);
    }
  }
  const low = String(stateName || "").toLowerCase();
  for (const lst of lists) {
    for (const cs of lst) {
      if (String(cs.name || "").toLowerCase() === low) return cs;
    }
  }
  return null;
}

function timelineStateName(stateName) {
  return stateName === "FOCUSED" ? "GAMEPLAY" : stateName;
}

function getStateColor(stateName, customStatesList) {
  const key = timelineStateName(stateName);
  if (STATE_COLORS[key]) return STATE_COLORS[key];
  const cs = getCustomStateMeta(stateName, customStatesList);
  return (cs && cs.color) ? cs.color : "#a855f7";
}

function getStateLabel(stateName, customStatesList) {
  const name = timelineStateName(stateName);
  if (name !== stateName) return name;
  const cs = getCustomStateMeta(stateName, customStatesList);
  return (cs && cs.label) ? cs.label : String(stateName || "");
}

function gameTitleForProcess(proc) {
  if (!proc) return "";
  const low = String(proc).toLowerCase();
  const found = (STATE.games || []).find((g) => (
    ((g.profile && g.profile.process_name) || (g.meta && g.meta.process_name) || "").toLowerCase() === low
  ));
  return (found && found.meta && found.meta.title) ? found.meta.title : String(proc);
}

function ensureDefaultCustomDates() {
  if (!STATE.analyticsDateFrom || !STATE.analyticsDateTo) {
    const today = new Date();
    const monthAgo = new Date(today.getTime() - 29 * 86400000);
    if (!STATE.analyticsDateTo) STATE.analyticsDateTo = fmtYmd(today);
    if (!STATE.analyticsDateFrom) STATE.analyticsDateFrom = fmtYmd(monthAgo);
  }
}

export {
  ACH_CACHE,
  ACH_UI,
  ANALYTICS_CACHE,
  APP_HOOKS,
  LAUNCHING_SLUGS,
  LIB_STATE_LABELS,
  PLAY_STATUS_LABELS,
  NET_SOURCE_META,
  STATE,
  STATE_COLORS,
  createDefaultLibFilters,
  currentGame,
  gameBySlug,
  ensureDefaultCustomDates,
  gameTitleForProcess,
  getAnalyticsCacheVer,
  getCustomStateMeta,
  getStateColor,
  getStateLabel,
  invalidateAnalyticsCache,
  isGameLaunching,
  registerAppHooks,
};

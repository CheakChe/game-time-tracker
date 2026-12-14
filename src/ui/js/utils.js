/**
 * Слой 0 (Pure Utils): чистые функции форматирования, экранирования,
 * построения дерева меток и валидации URL.
 * Не зависит от DOM, STATE и других модулей.
 */

function esc(str) {
  return String(str == null ? "" : str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function fmtDur(sec) {
  const total = Math.max(0, Math.round(sec || 0));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  if (h > 0) return `${h}ч ${m}м`;
  if (m > 0) return `${m}м ${s}с`;
  return `${s}с`;
}

function fmtBytes(n) {
  const num = Number(n || 0);
  if (num < 1024) return `${num} Б`;
  if (num < 1024 * 1024) return `${(num / 1024).toFixed(1)} КБ`;
  if (num < 1024 * 1024 * 1024) return `${(num / (1024 * 1024)).toFixed(2)} МБ`;
  return `${(num / (1024 * 1024 * 1024)).toFixed(2)} ГБ`;
}

const formatBackupBytes = fmtBytes;

function fmtYmd(d) {
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${y}-${m}-${day}`;
}


const _MONTH_NAME_MAP = {
  // Russian (short, genitive, nominative)
  "янв": 1, "января": 1, "январь": 1,
  "фев": 2, "февр": 2, "февраля": 2, "февраль": 2,
  "мар": 3, "март": 3, "марта": 3,
  "апр": 4, "апреля": 4, "апрель": 4,
  "май": 5, "мая": 5,
  "июн": 6, "июня": 6, "июнь": 6,
  "июл": 7, "июля": 7, "июль": 7,
  "авг": 8, "августа": 8, "август": 8,
  "сен": 9, "сент": 9, "сентября": 9, "сентябрь": 9,
  "окт": 10, "октября": 10, "октябрь": 10,
  "ноя": 11, "нояб": 11, "ноября": 11, "ноябрь": 11,
  "дек": 12, "декабря": 12, "декабрь": 12,
  // English (short & full)
  "jan": 1, "january": 1,
  "feb": 2, "february": 2,
  "mar": 3, "march": 3,
  "apr": 4, "april": 4,
  "may": 5,
  "jun": 6, "june": 6,
  "jul": 7, "july": 7,
  "aug": 8, "august": 8,
  "sep": 9, "sept": 9, "september": 9,
  "oct": 10, "october": 10,
  "nov": 11, "november": 11,
  "dec": 12, "december": 12,
};

function _pad2(n) {
  return String(n).padStart(2, "0");
}

function fmtReleaseDate(raw) {
  const s = String(raw == null ? "" : raw).trim();
  if (!s) return "—";
  // ISO: YYYY-MM-DD (optional T...)
  let m = s.match(/^(\d{4})-(\d{1,2})-(\d{1,2})(?:[T\s].*)?$/);
  if (m) {
    const [, y, mo, d] = m;
    if (+mo >= 1 && +mo <= 12 && +d >= 1 && +d <= 31) {
      return `${_pad2(d)}.${_pad2(mo)}.${y}`;
    }
  }
  // DD.MM.YYYY or D.M.YYYY
  m = s.match(/^(\d{1,2})\.(\d{1,2})\.(\d{4})$/);
  if (m) {
    const [, d, mo, y] = m;
    if (+mo >= 1 && +mo <= 12 && +d >= 1 && +d <= 31) {
      return `${_pad2(d)}.${_pad2(mo)}.${y}`;
    }
  }
  // ISO month: YYYY-MM
  m = s.match(/^(\d{4})-(\d{1,2})$/);
  if (m) {
    const [, y, mo] = m;
    if (+mo >= 1 && +mo <= 12) return `${_pad2(mo)}.${y}`;
  }
  // Year only: YYYY
  if (/^\d{4}$/.test(s)) return s;
  // Day Month Year (Russian/English): "1 апр. 2015 г.", "25 Sep, 2001", "13-Nov-2026"
  m = s.match(/^(\d{1,2})[\s\-.,]+([A-Za-zА-Яа-яЁё]+)\.?[\s\-.,]+(\d{4})(?:\s*г\.?)?$/i);
  if (m) {
    const mo = _MONTH_NAME_MAP[m[2].toLowerCase()];
    const d = Number(m[1]);
    if (mo && d >= 1 && d <= 31) return `${_pad2(d)}.${_pad2(mo)}.${m[3]}`;
  }
  // Month Day, Year (English): "Apr 1, 2015", "September 25, 2001"
  m = s.match(/^([A-Za-zА-Яа-яЁё]+)\.?\s+(\d{1,2}),?\s+(\d{4})(?:\s*г\.?)?$/i);
  if (m) {
    const mo = _MONTH_NAME_MAP[m[1].toLowerCase()];
    const d = Number(m[2]);
    if (mo && d >= 1 && d <= 31) return `${_pad2(d)}.${_pad2(mo)}.${m[3]}`;
  }
  // Month Year: "Apr 2015", "апр. 2015 г."
  m = s.match(/^([A-Za-zА-Яа-яЁё]+)\.?\s+(\d{4})(?:\s*г\.?)?$/i);
  if (m) {
    const mo = _MONTH_NAME_MAP[m[1].toLowerCase()];
    if (mo) return `${_pad2(mo)}.${m[2]}`;
  }
  return s;
}

function toLocalIsoNoTz(d) {
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

function storeLabel(st) {
  return {
    steam: "Steam",
    epic: "Epic Games",
    gog: "GOG",
    xbox: "Xbox / Game Pass",
    ubisoft: "Ubisoft Connect",
    ea: "EA App",
    itch: "Itch.io",
    minecraft: "Minecraft",
    horizon: "Horizon",
    emulator: "Эмулятор",
    manual: "Вручную",
  }[st] || st;
}

function ratingColorClass(r) {
  if (r == null) return "";
  const v = Number(r);
  if (v >= 7.5) return "rating-badge-high";
  if (v >= 5.0) return "rating-badge-mid";
  return "rating-badge-low";
}

function storeIconSvg(store) {
  const s = String(store || "manual").toLowerCase();
  if (s === "steam") {
    return `<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M11.98 0C5.67 0 .51 4.86.04 11.05l6.43 2.66a3.4 3.4 0 0 1 1.93-.6l2.88-4.18v-.06a4.54 4.54 0 1 1 4.54 4.54h-.1l-4.12 2.94c0 .05.01.1.01.15a3.42 3.42 0 0 1-6.8.52L.2 15.11A12 12 0 1 0 11.98 0zm-4.46 18.2l-1.47-.61a2.57 2.57 0 0 0 4.66-1.49 2.56 2.56 0 0 0-3.52-2.38l1.52.63a1.88 1.88 0 1 1-1.19 3.85zm8.3-6.3a3.03 3.03 0 1 0 0-6.06 3.03 3.03 0 0 0 0 6.06zm0-5.3a2.27 2.27 0 1 1 0 4.54 2.27 2.27 0 0 1 0-4.54z"/></svg>`;
  }
  if (s === "epic") {
    return `<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path fill-rule="evenodd" clip-rule="evenodd" d="M5.5 2h13A1.5 1.5 0 0 1 20 3.5v13.2a1.8 1.8 0 0 1-.95 1.58l-6.35 3.55a1.5 1.5 0 0 1-1.4 0l-6.35-3.55A1.8 1.8 0 0 1 4 16.7V3.5A1.5 1.5 0 0 1 5.5 2zM8.2 5.5v10h7.6v-2.1h-5.5v-1.9H15v-2h-4.7V7.6h5.5V5.5H8.2zm1 11.8h5.6L12 19.6l-2.8-2.3z"/></svg>`;
  }
  if (s === "gog") {
    return `<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M12 2a10 10 0 1 0 10 10A10 10 0 0 0 12 2zm0 16.2a6.2 6.2 0 1 1 5.64-8.8h-2.4a3.9 3.9 0 1 0 .54 3.6H12v-2h6.12a6.2 6.2 0 0 1-6.12 7.2z"/></svg>`;
  }
  return `<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M4 5h16a1 1 0 0 1 1 1v10a1 1 0 0 1-1 1h-6v2h3v2H7v-2h3v-2H4a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1zm1 2v8h14V7H5z"/></svg>`;
}

function isSafeUiUrl(url) {
  const s = String(url || "").trim();
  if (!s) return false;
  if (s.startsWith("/") && !s.startsWith("//")) return true;
  if (/^data:image\/(?:svg\+xml|png|jpeg|webp)[;,]/i.test(s)) return true;
  return /^http:\/\/(?:127\.0\.0\.1|localhost)(?::\d+)?\//i.test(s);
}

function orderAnnotationsTree(list) {
  const byId = new Map();
  for (const a of (list || [])) byId.set(a.id, a);
  const childrenMap = new Map();
  const roots = [];
  for (const a of (list || [])) {
    if (a.parent_id && byId.has(a.parent_id) && a.parent_id !== a.id) {
      if (!childrenMap.has(a.parent_id)) childrenMap.set(a.parent_id, []);
      childrenMap.get(a.parent_id).push(a);
    } else {
      roots.push(a);
    }
  }
  const out = [];
  const visited = new Set();
  function walk(node, depth) {
    if (visited.has(node.id)) return;
    visited.add(node.id);
    out.push({ ann: node, depth });
    const kids = childrenMap.get(node.id) || [];
    for (const k of kids) walk(k, Math.min(depth + 1, 4));
  }
  for (const r of roots) walk(r, 0);
  for (const a of (list || [])) if (!visited.has(a.id)) out.push({ ann: a, depth: 0 });
  return out;
}

function trackingToggleState(platform, running, autoStarted) {
  const fullTrack = !platform || platform.live_tracking !== false;
  const canTrack = fullTrack || !!(platform && platform.launched_tracking);
  const launchedHint = "Считает, сколько времени процесс игры был запущен.";
  if (!canTrack) {
    return {
      fullTrack,
      canTrack,
      label: "Трекинг только в Windows",
      title: "Захват экрана, OCR и опрос окна доступны только в Windows.",
    };
  }
  if (running && fullTrack) {
    return {
      fullTrack,
      canTrack,
      label: autoStarted ? "Остановить трекинг (авто)" : "Остановить трекинг",
      title: "",
    };
  }
  if (running) {
    return { fullTrack, canTrack, label: "Остановить учёт запуска", title: launchedHint };
  }
  if (fullTrack) {
    return { fullTrack, canTrack, label: "Запустить трекинг", title: "" };
  }
  return { fullTrack, canTrack, label: "Считать время запуска", title: launchedHint };
}

function manualAddCopy(platform) {
  if (platform && platform.os === "macos") {
    return {
      emptyButton: "+ Добавить вручную",
      needNameToast: "Укажите название или имя процесса",
      exeLabel: "Приложение или файл игры",
      exePlaceholder: "/Applications/Game.app",
      exeHint: "Укажите .app или файл игры — по нему определятся размер, дата обновления и версия.",
      procLabel: "Имя процесса для трекера",
      procPlaceholder: "Game",
    };
  }
  return {
    emptyButton: "+ Добавить .exe вручную",
    needNameToast: "Укажите название или .exe",
    exeLabel: "Исполняемый файл (.exe)",
    exePlaceholder: "C:\\Games\\...\\Game.exe",
    exeHint: "Укажите путь к .exe — по нему автоматически определятся размер, дата обновления и версия игры.",
    procLabel: "Имя процесса для трекера (.exe)",
    procPlaceholder: "Game.exe",
  };
}

function debounce(fn, waitMs = 200) {
  let timer = null;
  return (...args) => {
    clearTimeout(timer);
    timer = setTimeout(() => fn(...args), waitMs);
  };
}

export {
  debounce,
  esc,
  manualAddCopy,
  fmtBytes,
  fmtDur,
  fmtReleaseDate,
  fmtYmd,
  formatBackupBytes,
  isSafeUiUrl,
  orderAnnotationsTree,
  ratingColorClass,
  storeIconSvg,
  storeLabel,
  toLocalIsoNoTz,
  trackingToggleState,
};

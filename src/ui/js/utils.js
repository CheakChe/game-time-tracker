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
  return `${(num / (1024 * 1024)).toFixed(2)} МБ`;
}

function formatBackupBytes(bytes) {
  const b = Number(bytes || 0);
  if (b < 1024) return `${b} Б`;
  if (b < 1024 * 1024) return `${(b / 1024).toFixed(1)} КБ`;
  if (b < 1024 * 1024 * 1024) return `${(b / (1024 * 1024)).toFixed(1)} МБ`;
  return `${(b / (1024 * 1024 * 1024)).toFixed(2)} ГБ`;
}

function fmtYmd(d) {
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${y}-${m}-${day}`;
}

function toLocalIsoNoTz(d) {
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

function storeLabel(st) {
  return { steam: "Steam", epic: "Epic Games", gog: "GOG", manual: "Вручную" }[st] || st;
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
  if (s.startsWith("data:image/svg+xml")) return true;
  return /^https?:\/\//i.test(s);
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
  fmtBytes,
  fmtDur,
  fmtYmd,
  formatBackupBytes,
  isSafeUiUrl,
  orderAnnotationsTree,
  ratingColorClass,
  storeIconSvg,
  storeLabel,
  toLocalIsoNoTz,
};

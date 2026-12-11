/**
 * Слой 3 (Feature): диагностика интеграций (INTEGRATION_HEALTH),
 * вкладка Debug-лога OCR и Dev-монитор сетевых запросов (Alt+F9 / Ctrl+Shift+D).
 */

import { callApi, hasApiMethod, uiLog } from "./api.js";
import { esc, fmtBytes } from "./utils.js";
import { APP_HOOKS, STATE } from "./state.js";
import { openModal, showToast } from "./ui_primitives.js";

let _lastHealthErrCount = 0;
let _lastNotifiedHealthId = 0;

function updateHealthBadge(errCount, overall) {
  const cnt = Number(errCount || 0);
  _lastHealthErrCount = cnt;
  const dot = document.getElementById("healthBtnDot");
  const txt = document.getElementById("healthBtnText");
  if (dot) {
    dot.className = "health-dot" + (overall === "error" ? " error" : (overall === "degraded" || cnt > 0 ? " warning" : ""));
  }
  if (txt) {
    txt.textContent = cnt > 0 ? `Интеграции · ${cnt}` : "Интеграции";
  }
}

async function checkNewIntegrationErrors(actionLabel) {
  const res = await callApi("get_integration_health", [], { silent: true });
  if (!res.ok) return;
  updateHealthBadge(res.total_errors, res.overall);
  const errs = Array.isArray(res.recent_errors) ? res.recent_errors : [];
  if (errs.length > 0 && Number(errs[0].id || 0) > _lastNotifiedHealthId) {
    _lastNotifiedHealthId = Number(errs[0].id || 0);
    const top = errs[0];
    showToast(`⚠ ${actionLabel}: сбой в «${top.label}» — ${top.message}. Подробности в «Интеграции».`);
  }
}

function _healthStatusLabel(st) {
  return { ok: "ОК", error: "Сбой", warning: "Предупр.", idle: "Ожидание" }[st] || st;
}

function _healthCatLabel(cat) {
  return {
    http_error: "HTTP",
    timeout: "Таймаут",
    network: "Сеть",
    parse_error: "Парсинг",
    schema_changed: "Схема API/HTML",
    db_locked: "БД заблокирована",
    local_io: "Локальный файл",
    permission: "Права доступа",
    runtime: "Сбой модуля",
  }[cat] || cat || "Ошибка";
}

function _renderHealthCard(it) {
  const st = it.status || "idle";
  const badgeCls = st === "ok" ? "ok" : (st === "error" ? "error" : (st === "warning" ? "warning" : ""));
  const errHtml = it.last_error
    ? `<div class="health-err-box"><strong>${esc(_healthCatLabel(it.last_category))}:</strong> ${esc(it.last_error)}${it.last_error_ts ? ` <span class="csp-u55">(${esc(it.last_error_ts)})</span>` : ""}</div>`
    : "";
  return `<div class="health-card st-${esc(st)}">
    <div class="health-card-top">
      <div class="health-card-title-wrap" title="${esc(it.label)}">
        <span class="health-mini-dot ${badgeCls}"></span>
        <span class="health-card-title">${esc(it.label)}</span>
      </div>
      <span class="health-badge ${badgeCls}">${esc(_healthStatusLabel(st))}</span>
    </div>
    <div class="health-meta">
      <span>Успешно: <strong>${it.ok_count || 0}</strong></span>
      <span>·</span>
      <span>Ошибок: <strong class="${(it.error_count || 0) > 0 ? "u-text-red-soft" : ""}">${it.error_count || 0}</strong></span>
      ${it.last_ok_ts ? `<span>· ОК в ${esc(it.last_ok_ts)}</span>` : ""}
    </div>
    ${errHtml}
  </div>`;
}

async function refreshHealthModal() {
  if (!hasApiMethod("get_integration_health")) {
    const sum = document.getElementById("healthModalSummary");
    if (sum) sum.textContent = "Метод get_integration_health() недоступен. Перезапустите приложение.";
    return;
  }
  const res = await callApi("get_integration_health", [], { silent: true });
  if (!res.ok) return;
  updateHealthBadge(res.total_errors, res.overall);
  const ov = document.getElementById("healthModalOverall");
  if (ov) {
    ov.className = "health-badge " + (res.overall === "error" ? "error" : (res.overall === "degraded" ? "warning" : "ok"));
    ov.textContent = res.overall === "error" ? "Есть активные сбои" : (res.overall === "degraded" ? "Были предупреждения" : "Всё работает");
  }
  const sum = document.getElementById("healthModalSummary");
  if (sum) {
    sum.innerHTML = `<span>Всего ошибок за сессию: <strong class="${(res.total_errors || 0) > 0 ? "u-text-red-soft" : "u-text-base"}">${res.total_errors || 0}</strong></span><span class="health-log-path" title="${esc(res.log_path || "integration_errors.log")}">Лог: ${esc(res.log_path || "integration_errors.log")}</span>`;
  }
  const list = Array.isArray(res.integrations) ? res.integrations : [];
  const netGrid = document.getElementById("healthNetGrid");
  const locGrid = document.getElementById("healthLocalGrid");
  if (netGrid) netGrid.innerHTML = list.filter((x) => x.group === "network").map(_renderHealthCard).join("");
  if (locGrid) locGrid.innerHTML = list.filter((x) => x.group !== "network").map(_renderHealthCard).join("");

  const errs = Array.isArray(res.recent_errors) ? res.recent_errors : [];
  const cntLbl = document.getElementById("healthErrCountLabel");
  if (cntLbl) cntLbl.textContent = errs.length ? `Показано последних: ${errs.length}` : "Сбоев не зафиксировано";
  const logBox = document.getElementById("healthLogList");
  if (logBox) {
    if (!errs.length) {
      logBox.innerHTML = `<div class="health-log-empty">За текущую сессию ошибок интеграций не зафиксировано.</div>`;
    } else {
      logBox.innerHTML = errs.map((e) => `
        <div class="health-log-row">
          <div class="health-log-head">
            <span class="csp-u195">${esc(e.ts)}</span>
            <strong>${esc(e.label)}</strong>
            <span class="health-cat">${esc(_healthCatLabel(e.category))}</span>
          </div>
          <div class="csp-u196">${esc(e.message)}</div>
          ${e.context ? `<div class="csp-u197">${esc(e.context)}</div>` : ""}
        </div>
      `).join("");
    }
  }
}

async function openHealthModal() {
  openModal("healthModal");
  try {
    await refreshHealthModal();
  } catch (e) {
    const sum = document.getElementById("healthModalSummary");
    if (sum) sum.textContent = "Ошибка загрузки диагностики: " + (e && e.message ? e.message : e);
  }
}

async function clearHealthErrors() {
  const res = await callApi("clear_integration_health", [], { onError: showToast });
  if (!res.ok) return;
  _lastNotifiedHealthId = 0;
  await refreshHealthModal();
  showToast("Счётчики диагностики сброшены");
}

async function openHealthLogFile() {
  const res = await callApi("open_integration_log", [], { silent: true });
  if (!res.ok) showToast(res.message || res.error || "Не удалось открыть лог");
}

/* ---------- Debug OCR Subtab ---------- */

function appendDebugLogs(logs) {
  if (!logs || !logs.length) return;
  STATE.debugLines.push(...logs);
  if (STATE.debugLines.length > 500) STATE.debugLines = STATE.debugLines.slice(-500);
  const box = document.getElementById("debugConsole");
  if (box) {
    box.textContent = STATE.debugLines.join("\n");
    box.scrollTop = box.scrollHeight;
  }
}

async function toggleDebugFlag(enabled) {
  const res = await callApi("set_debug", [enabled], { onError: showToast });
  if (res.ok) STATE.debugEnabled = !!enabled;
}

function clearDebugConsole() {
  STATE.debugLines = [];
  const box = document.getElementById("debugConsole");
  if (box) box.textContent = "";
}

function renderDebugSubtab(container) {
  container.innerHTML = `
    <div class="card">
      <div class="csp-u198">
        <label class="check-row">
          <input type="checkbox" ${STATE.debugEnabled ? "checked" : ""} data-change="debug-toggle" />
          Включить подробный Debug-лог OCR
        </label>
        <button class="btn" data-action="debug-clear">Очистить</button>
      </div>
      <div id="debugConsole" class="console-box">${esc(STATE.debugLines.join("\n"))}</div>
    </div>
  `;
  const box = document.getElementById("debugConsole");
  if (box) box.scrollTop = box.scrollHeight;
}

/* ---------- Dev Network Monitor ---------- */

async function toggleDevSection() {
  uiLog(`toggleDevSection nav=${STATE.nav} everEntered=${STATE.devNetEverEntered}`);
  if (STATE.nav !== "dev") {
    STATE.prevNav = STATE.nav || "games";
    STATE.nav = "dev";
    document.querySelectorAll(".nav-tab").forEach((b) => b.classList.remove("active"));
    if (!STATE.devNetEverEntered) {
      STATE.devNetEverEntered = true;
      const r = await callApi("set_net_log_enabled", [true], {
        onError: (msg) => showToast("Ошибка включения сетевого монитора: " + msg),
      });
      if (r.ok) STATE.devNetEnabled = !!r.enabled;
    }
    APP_HOOKS.renderSidebar();
    await APP_HOOKS.renderMain();
  } else {
    const back = STATE.prevNav && STATE.prevNav !== "dev" ? STATE.prevNav : "games";
    APP_HOOKS.setNav(back);
  }
}

async function toggleDevRecording() {
  const next = !STATE.devNetEnabled;
  const r = await callApi("set_net_log_enabled", [next], {
    onError: (msg) => showToast("Ошибка переключения записи: " + msg),
  });
  if (!r.ok) return;
  STATE.devNetEnabled = !!r.enabled;
  showToast(STATE.devNetEnabled ? "Запись сетевых запросов включена" : "Запись сетевых запросов на паузе");
  updateDevRecButton();
  await refreshDevNetLog(true);
}

async function clearDevNetLog() {
  const r = await callApi("clear_net_log", [], {
    onError: (msg) => showToast("Ошибка очистки лога: " + msg),
  });
  if (!r.ok) return;
  STATE.devNetEntries = [];
  STATE.devSelectedId = null;
  STATE.devNetLastSig = "";
  renderDevBody();
  showToast("Лог сетевых запросов очищен");
}

function updateDevRecButton() {
  const btn = document.getElementById("devRecToggleBtn");
  if (!btn) return;
  if (STATE.devNetEnabled) {
    btn.className = "btn dev-rec-btn on";
    btn.textContent = "● Запись активна";
  } else {
    btn.className = "btn dev-rec-btn off";
    btn.textContent = "○ Запись на паузе";
  }
}

async function refreshDevNetLog(forceRender = false) {
  const snap = await callApi("get_net_log", [], { silent: true });
  if (!snap.ok) return;
  const entries = snap.entries || [];
  const enabled = !!snap.enabled;
  const sig = `${enabled}|${entries.length}|${entries.length ? entries[0].id : 0}`;
  STATE.devNetEnabled = enabled;
  STATE.devNetEntries = entries;
  updateDevRecButton();
  if (forceRender || sig !== STATE.devNetLastSig) {
    STATE.devNetLastSig = sig;
    renderDevBody();
  }
}

function getFilteredDevEntries() {
  const q = (STATE.devFilterQuery || "").trim().toLowerCase();
  const src = STATE.devFilterSource || "all";
  const st = STATE.devFilterStatus || "all";
  const mth = STATE.devFilterMethod || "all";
  return (STATE.devNetEntries || []).filter((e) => {
    if (src !== "all" && e.source !== src) return false;
    if (st === "ok" && !e.ok) return false;
    if (st === "err" && e.ok) return false;
    if (mth !== "all" && (e.method || "").toUpperCase() !== mth) return false;
    if (q) {
      const hay = `${e.url || ""} ${e.host || ""} ${e.source || ""} ${e.error || ""} ${e.resp_preview || ""} ${e.req_body_preview || ""}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });
}

function selectDevEntry(id) {
  const numId = Number(id);
  STATE.devSelectedId = (STATE.devSelectedId === numId) ? null : numId;
  renderDevBody();
}

function setDevSourceFilter(src) {
  STATE.devFilterSource = (STATE.devFilterSource === src) ? "all" : src;
  const sel = document.getElementById("devFilterSourceSel");
  if (sel) sel.value = STATE.devFilterSource;
  renderDevBody();
}

async function renderDevView(container) {
  let devApiError = "";
  const snap = await callApi("get_net_log", [], { silent: true });
  if (!snap.ok) {
    devApiError = snap.error || "Ошибка получения сетевого лога";
    STATE.devNetEnabled = false;
    STATE.devNetEntries = [];
  } else {
    STATE.devNetEnabled = !!snap.enabled;
    STATE.devNetEntries = snap.entries || [];
  }
  STATE.devNetLastSig = `${STATE.devNetEnabled}|${STATE.devNetEntries.length}|${STATE.devNetEntries.length ? STATE.devNetEntries[0].id : 0}`;

  const sources = [...new Set(STATE.devNetEntries.map((e) => e.source).filter(Boolean))].sort();
  if (STATE.devFilterSource !== "all" && !sources.includes(STATE.devFilterSource)) {
    sources.push(STATE.devFilterSource);
    sources.sort();
  }

  container.innerHTML = `
    <div class="dev-header">
      <div>
        <h2 class="csp-u199">
          Dev — Сетевой монитор
          <span class="csp-u181">Alt + F9 / Ctrl + Shift + D</span>
        </h2>
        <div class="csp-u200">
          Фиксирует внешние HTTP-запросы приложения (Steam, Epic, GOG, Wikipedia, HLTB, обложки) в памяти до перезапуска или отключения тоггла.
        </div>
      </div>
      <div class="csp-u201">
        <button id="devRecToggleBtn" class="btn dev-rec-btn ${STATE.devNetEnabled ? "on" : "off"}" data-action="dev-rec-toggle">${STATE.devNetEnabled ? "● Запись активна" : "○ Запись на паузе"}</button>
        <button class="btn" data-action="dev-refresh">Обновить</button>
        <button class="btn btn-danger" data-action="dev-clear">Очистить</button>
        <button class="btn" data-action="dev-toggle">✕ Выйти</button>
      </div>
    </div>

    <div class="dev-filters">
      <input class="csp-u202" id="devSearchInput" type="text"
        placeholder="Фильтр по URL, хосту, ошибке, телу ответа..."
        value="${esc(STATE.devFilterQuery)}"
        data-input="dev-filter-query" />
      <select id="devFilterSourceSel" data-change="dev-filter-source">
        <option value="all" ${STATE.devFilterSource === "all" ? "selected" : ""}>Все источники</option>
        ${sources.map((s) => `<option value="${esc(s)}" ${STATE.devFilterSource === s ? "selected" : ""}>${esc(s)}</option>`).join("")}
      </select>
      <select data-change="dev-filter-status">
        <option value="all" ${STATE.devFilterStatus === "all" ? "selected" : ""}>Все статусы</option>
        <option value="ok" ${STATE.devFilterStatus === "ok" ? "selected" : ""}>Только 2xx OK</option>
        <option value="err" ${STATE.devFilterStatus === "err" ? "selected" : ""}>Только ошибки</option>
      </select>
      <select data-change="dev-filter-method">
        <option value="all" ${STATE.devFilterMethod === "all" ? "selected" : ""}>Все методы</option>
        <option value="GET" ${STATE.devFilterMethod === "GET" ? "selected" : ""}>GET</option>
        <option value="POST" ${STATE.devFilterMethod === "POST" ? "selected" : ""}>POST</option>
      </select>
    </div>

    ${devApiError ? `<div class="card csp-u203"><b>Требуется обновление backend:</b> ${esc(devApiError)}</div>` : ""}
    <div id="devBody"></div>
  `;
  renderDevBody();
}

function renderDevBody() {
  const body = document.getElementById("devBody");
  if (!body) return;

  const srcSel = document.getElementById("devFilterSourceSel");
  if (srcSel) {
    const allSources = [...new Set((STATE.devNetEntries || []).map((e) => e.source).filter(Boolean))].sort();
    const curOpts = [...srcSel.options].map((o) => o.value);
    const wantOpts = ["all", ...allSources];
    if (wantOpts.join("|") !== curOpts.join("|")) {
      srcSel.innerHTML = `<option value="all">Все источники</option>` +
        allSources.map((s) => `<option value="${esc(s)}">${esc(s)}</option>`).join("");
      srcSel.value = wantOpts.includes(STATE.devFilterSource) ? STATE.devFilterSource : "all";
    }
  }

  const allEntries = STATE.devNetEntries || [];
  const filtered = getFilteredDevEntries();

  const total = filtered.length;
  const okCount = filtered.filter((e) => e.ok).length;
  const errCount = total - okCount;
  const okPct = total ? Math.round((okCount / total) * 100) : 0;
  const avgMs = total ? Math.round(filtered.reduce((a, e) => a + (e.duration_ms || 0), 0) / total) : 0;
  const maxMs = total ? Math.round(Math.max(...filtered.map((e) => e.duration_ms || 0))) : 0;
  const totalBytes = filtered.reduce((a, e) => a + (e.bytes || 0), 0);

  const bySrc = {};
  for (const e of allEntries) {
    const k = e.source || "Other";
    if (!bySrc[k]) bySrc[k] = { count: 0, err: 0, msSum: 0, bytes: 0 };
    bySrc[k].count++;
    if (!e.ok) bySrc[k].err++;
    bySrc[k].msSum += (e.duration_ms || 0);
    bySrc[k].bytes += (e.bytes || 0);
  }
  const srcRows = Object.entries(bySrc).sort((a, b) => b[1].count - a[1].count);
  const selected = filtered.find((e) => e.id === STATE.devSelectedId) || null;

  body.innerHTML = `
    <div class="kpi-grid-6 csp-u204">
      <div class="kpi-card">
        <div class="kpi-lbl">Запросов (фильтр / всего)</div>
        <div class="kpi-val">${total} <span class="csp-u205">/ ${allEntries.length}</span></div>
        <div class="kpi-sub">OK: <b class="csp-u160">${okCount}</b> · Ошибки: <b class="csp-u162">${errCount}</b></div>
      </div>
      <div class="kpi-card">
        <div class="kpi-lbl">Успешность</div>
        <div class="kpi-val ${errCount ? (okPct >= 80 ? "u-text-amber" : "u-text-red") : "u-text-green"}">${total ? okPct + "%" : "—"}</div>
        <div class="kpi-sub">${STATE.devNetEnabled ? "Запись идёт в фоне" : "Запись приостановлена"}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-lbl">Средняя задержка</div>
        <div class="kpi-val csp-u161">${total ? avgMs + " мс" : "—"}</div>
        <div class="kpi-sub">Макс: ${total ? maxMs + " мс" : "—"}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-lbl">Скачано трафика</div>
        <div class="kpi-val">${fmtBytes(totalBytes)}</div>
        <div class="kpi-sub">Буфер: до 500 запросов</div>
      </div>
    </div>

    ${srcRows.length ? `
      <div class="dev-source-pills">
        ${srcRows.map(([src, st]) => `
          <div class="dev-src-pill ${STATE.devFilterSource === src ? "active" : ""}" data-action="dev-source-pill" data-src="${esc(src)}" title="Клик для фильтрации по ${esc(src)}">
            <b>${esc(src)}</b>
            <span class="csp-u173">${st.count}</span>
            ${st.err ? `<span class="csp-u206">✕${st.err}</span>` : ""}
            <span class="csp-u207">${Math.round(st.msSum / st.count)} мс</span>
          </div>`).join("")}
      </div>` : ""}

    <div class="card csp-u204">
      <div class="card-title csp-u50">
        <span>Журнал исходящих запросов (${total})</span>
        <span class="csp-u208">Клик по строке — инспектор заголовков и тела</span>
      </div>
      <div class="csp-u191">
        <table>
          <thead>
            <tr>
              <th class="csp-u209">Время</th>
              <th class="csp-u210">Источник</th>
              <th class="csp-u211">Метод</th>
              <th class="csp-u212">Статус</th>
              <th>URL</th>
              <th class="csp-u213">Время</th>
              <th class="csp-u214">Размер</th>
            </tr>
          </thead>
          <tbody>
            ${filtered.length ? filtered.map((e) => `
              <tr class="selectable ${STATE.devSelectedId === e.id ? "selected" : ""}" data-action="dev-select-entry" data-id="${e.id}">
                <td class="csp-u215">${esc(e.ts)}</td>
                <td><span class="badge-chip csp-u24">${esc(e.source)}</span></td>
                <td class="csp-u216">${esc(e.method)}</td>
                <td><span class="dev-status ${e.ok ? "ok" : "err"}">${e.status || "ERR"}</span></td>
                <td><div class="dev-url-cell" title="${esc(e.url)}">${esc(e.url)}</div></td>
                <td class="csp-u217">${Math.round(e.duration_ms || 0)} мс</td>
                <td class="csp-u218">${fmtBytes(e.bytes)}</td>
              </tr>`).join("") : `
              <tr>
                <td class="csp-u219" colspan="7">
                  ${allEntries.length
      ? "Нет запросов, подходящих под выбранные фильтры."
      : (STATE.devNetEnabled
        ? "Запись включена. Нажмите «Обновить обложку и описание» у любой игры или «Сканировать ПК», чтобы увидеть сетевые запросы."
        : "Запись выключена. Включите тоггл выше, чтобы начать перехват запросов.")}
                </td>
              </tr>`}
          </tbody>
        </table>
      </div>
    </div>

    ${selected ? `
      <div class="card">
        <div class="card-title csp-u50">
          <span>Детали запроса #${selected.id} · ${esc(selected.method)} ${selected.status || "ERR"}</span>
          <button class="btn csp-u182" data-action="dev-hide-detail">Скрыть</button>
        </div>
        <div class="detail-row"><span class="detail-k">URL</span><span class="detail-v csp-u220">${esc(selected.url)}</span></div>
        <div class="detail-row"><span class="detail-k">Хост / Источник</span><span class="detail-v">${esc(selected.host)} · ${esc(selected.source)}</span></div>
        <div class="detail-row"><span class="detail-k">Content-Type / Размер / Задержка</span><span class="detail-v">${esc(selected.content_type || "—")} · ${fmtBytes(selected.bytes)} · ${Math.round(selected.duration_ms || 0)} мс</span></div>
        ${selected.error ? `<div class="detail-row"><span class="detail-k csp-u221">Ошибка</span><span class="detail-v csp-u222">${esc(selected.error)}</span></div>` : ""}
        ${selected.req_headers && Object.keys(selected.req_headers).length ? `
          <div class="csp-u223">Заголовки запроса:</div>
          <pre class="dev-pre">${esc(JSON.stringify(selected.req_headers, null, 2))}</pre>` : ""}
        ${selected.req_body_preview ? `
          <div class="csp-u223">Тело запроса (preview):</div>
          <pre class="dev-pre">${esc(selected.req_body_preview)}</pre>` : ""}
        ${selected.resp_preview ? `
          <div class="csp-u223">Ответ сервера (preview):</div>
          <pre class="dev-pre">${esc(selected.resp_preview)}</pre>` : ""}
      </div>` : ""}
  `;
}

function registerDevHealthActions(reg) {
  reg.onClick("health-open", () => openHealthModal());
  reg.onClick("health-open-log", () => openHealthLogFile());
  reg.onClick("health-clear", () => clearHealthErrors());
  reg.onClick("health-refresh", () => refreshHealthModal());

  reg.onChange("debug-toggle", (el) => toggleDebugFlag(el.checked));
  reg.onClick("debug-clear", () => clearDebugConsole());

  reg.onClick("dev-toggle", () => toggleDevSection());
  reg.onClick("dev-rec-toggle", () => toggleDevRecording());
  reg.onClick("dev-refresh", () => refreshDevNetLog(true));
  reg.onClick("dev-clear", () => clearDevNetLog());
  reg.onInput("dev-filter-query", (el) => {
    STATE.devFilterQuery = el.value;
    renderDevBody();
  });
  reg.onChange("dev-filter-source", (el) => {
    STATE.devFilterSource = el.value;
    renderDevBody();
  });
  reg.onChange("dev-filter-status", (el) => {
    STATE.devFilterStatus = el.value;
    renderDevBody();
  });
  reg.onChange("dev-filter-method", (el) => {
    STATE.devFilterMethod = el.value;
    renderDevBody();
  });
  reg.onClick("dev-source-pill", (el) => setDevSourceFilter(el.dataset.src));
  reg.onClick("dev-select-entry", (el) => selectDevEntry(el.dataset.id));
  reg.onClick("dev-hide-detail", () => {
    STATE.devSelectedId = null;
    renderDevBody();
  });
}

export {
  appendDebugLogs,
  checkNewIntegrationErrors,
  clearDebugConsole,
  clearDevNetLog,
  clearHealthErrors,
  getFilteredDevEntries,
  openHealthLogFile,
  openHealthModal,
  refreshDevNetLog,
  refreshHealthModal,
  registerDevHealthActions,
  renderDebugSubtab,
  renderDevBody,
  renderDevView,
  selectDevEntry,
  setDevSourceFilter,
  toggleDebugFlag,
  toggleDevRecording,
  toggleDevSection,
  updateDevRecButton,
  updateHealthBadge,
};

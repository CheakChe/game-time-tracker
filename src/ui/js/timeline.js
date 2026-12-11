/**
 * Слой 3 (Feature): вкладка «Хронология и метки», выделение интервалов (Shift+клик / клавиатура),
 * CRUD меток периодов (включая вложенные и живые), CRUD смертей и модалка деталей сессии/метки.
 */

import { callApi } from "./api.js";
import { esc, fmtDur, orderAnnotationsTree, toLocalIsoNoTz } from "./utils.js";
import {
  ANALYTICS_CACHE,
  APP_HOOKS,
  STATE,
  currentGame,
  ensureDefaultCustomDates,
  getAnalyticsCacheVer,
  getStateColor,
  getStateLabel,
  invalidateAnalyticsCache,
} from "./state.js";
import {
  appConfirm,
  closeModal,
  openModal,
  renderAnalyticsSkeleton,
  renderSessionStripHtml,
  showToast,
  withPreservedScroll,
} from "./ui_primitives.js";

let _sessDetTargetSlug = "";
let _sessDetIntervals = [];
let _sessDetCustomStates = [];
let _sessDetDeathEvents = [];
let _sessDetContext = null;
let _deathEditCtx = { slug: "", eventId: "", sessionId: "" };

async function refreshTimelineOnly() {
  const g = currentGame();
  const body = document.getElementById("subtabBody");
  if (!g || !body) return;
  await withPreservedScroll(() => renderTimelineSubtab(body, g, true));
}

function onPeriodSelectChange(val, target) {
  STATE.analyticsDays = Number(val);
  if (STATE.analyticsDays === -1) ensureDefaultCustomDates();
  if (target === "timeline") refreshTimelineOnly();
  else APP_HOOKS.refreshGlobalAnalyticsOnly();
}

function onCustomDateChange(which, val, target) {
  if (which === "from") STATE.analyticsDateFrom = val || "";
  else STATE.analyticsDateTo = val || "";
  if (target === "timeline") refreshTimelineOnly();
  else APP_HOOKS.refreshGlobalAnalyticsOnly();
}

async function renderTimelineSubtab(container, g, silent = false) {
  const reqId = ++STATE._renderReqId;
  const dFrom = STATE.analyticsDays === -1 ? STATE.analyticsDateFrom : "";
  const dTo = STATE.analyticsDays === -1 ? STATE.analyticsDateTo : "";
  const cacheKey = `tl|${getAnalyticsCacheVer()}|${g.meta.slug}|${STATE.excludeTests ? 1 : 0}|${STATE.analyticsDays}|${dFrom}|${dTo}`;
  let data = !silent ? ANALYTICS_CACHE.get(cacheKey) : null;
  if (!data) {
    if (!silent && container && !container.querySelector(".kpi-grid-6")) {
      renderAnalyticsSkeleton(container, "");
    }
    data = await callApi("get_analytics", [
      g.meta.slug,
      STATE.excludeTests,
      STATE.analyticsDays === -1 ? 0 : STATE.analyticsDays,
      null,
      dFrom,
      dTo,
    ], { silent: true });
    if (reqId !== STATE._renderReqId) return;
    if (data && data.ok !== false) {
      ANALYTICS_CACHE.set(cacheKey, data);
    }
  }
  const totals = data.totals || {};
  const eff = data.efficiency || {};
  const sess = data.sessions || {};
  const da = data.deaths_analytics || {};
  const byState = data.breakdown_sec || {};
  const maxSt = Math.max(1, ...Object.values(byState));
  const records = data.recent_records || [];
  const byAnn = data.by_annotation || [];
  STATE.lastAnnotations = byAnn;
  const customStates = data.custom_states || g.profile.custom_states || [];

  container.innerHTML = `
    <div class="csp-u277">
      <div class="csp-u201">
        <label class="check-row">
          <input type="checkbox" ${STATE.excludeTests ? "checked" : ""} data-change="tl-exclude-tests" />
          Скрыть тестовые периоды
        </label>
        <select class="csp-u278" data-change="period-select" data-target="timeline">
          <option value="0" ${STATE.analyticsDays === 0 ? "selected" : ""}>Всё время</option>
          <option value="7" ${STATE.analyticsDays === 7 ? "selected" : ""}>Последние 7 дней</option>
          <option value="30" ${STATE.analyticsDays === 30 ? "selected" : ""}>Последние 30 дней</option>
          <option value="90" ${STATE.analyticsDays === 90 ? "selected" : ""}>Последние 90 дней</option>
          <option value="-1" ${STATE.analyticsDays === -1 ? "selected" : ""}>Произвольный период</option>
        </select>
        ${STATE.analyticsDays === -1 ? `
          <div class="csp-u159">
            <span class="csp-u3">с</span>
            <input type="date" class="date-range-input" value="${esc(STATE.analyticsDateFrom)}" data-change="period-date" data-which="from" data-target="timeline" />
            <span class="csp-u3">по</span>
            <input type="date" class="date-range-input" value="${esc(STATE.analyticsDateTo)}" data-change="period-date" data-which="to" data-target="timeline" />
          </div>` : ""}
      </div>
    </div>

    <div class="kpi-grid-6">
      <div class="kpi-card">
        <div class="kpi-lbl">Чистый геймплей</div>
        <div class="kpi-val csp-u160">${fmtDur(totals.real_play_sec)}</div>
        <div class="kpi-sub">Из ${fmtDur(totals.launched_sec)} запущено</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-lbl">КПД (чистая игра)</div>
        <div class="kpi-val csp-u161">${eff.real_pct || 0}%</div>
        <div class="kpi-sub">В фокусе: ${eff.focus_pct || 0}%</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-lbl">Смерти</div>
        <div class="kpi-val csp-u162">${da.total || 0}</div>
        <div class="kpi-sub">${da.deaths_per_hour || 0} / час игры</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-lbl">Рекорд без смертей</div>
        <div class="kpi-val">${fmtDur(da.longest_deathless_sec)}</div>
        <div class="kpi-sub">Ср. жизнь: ${fmtDur(da.avg_survival_sec)}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-lbl">Сессии (${sess.count || 0})</div>
        <div class="kpi-val">${fmtDur(sess.avg_real_sec)}</div>
        <div class="kpi-sub">Марафон: ${fmtDur(sess.longest_real_sec)}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-lbl">Отвлечения</div>
        <div class="kpi-val">${eff.alttabs_per_hour || 0}/ч</div>
        <div class="kpi-sub">Alt-Tab · Загр: ${fmtDur(eff.loading_sec)}</div>
      </div>
    </div>

    ${(sess.list && sess.list.length) ? `
      <div class="card csp-u179">
        <div class="csp-u180">
          <div class="card-title csp-u24">Ленты сессий <span class="csp-u181">(нажмите на сессию для деталей)</span></div>
          ${sess.list.length > 6 ? `<button class="btn csp-u182" data-action="sessions-toggle-all" data-scope="game">Показать все (${sess.list.length})</button>` : ""}
        </div>
        ${sess.list.slice(0, 6).map((s) => renderSessionStripHtml(s, false, customStates, { slug: g.meta.slug })).join("")}
        ${sess.list.length > 6 ? `<div id="moreSessions_game" data-dyn-display="none">${sess.list.slice(6).map((s) => renderSessionStripHtml(s, false, customStates, { slug: g.meta.slug })).join("")}</div>` : ""}
      </div>` : ""}

    <div class="analytics-grid-2">
      <div class="card">
        <div class="card-title">Распределение по состояниям</div>
        ${Object.keys(byState).length ? Object.entries(byState).sort((a, b) => b[1] - a[1]).map(([st, sec]) => `
          <div class="bar-row">
            <div class="bar-head"><span>${esc(getStateLabel(st, customStates))}</span><span>${fmtDur(sec)} (${totals.launched_sec ? Math.round(sec / totals.launched_sec * 100) : 0}%)</span></div>
            <div class="bar-track"><div class="bar-fill" data-dyn-w="${Math.round(sec / maxSt * 100)}%" data-dyn-bg="${esc(getStateColor(st, customStates))}"></div></div>
          </div>`).join("") : `<div class="csp-u177">Нет данных за выбранный период.</div>`}
      </div>

      <div class="card">
        <div class="csp-u279">
          <div class="card-title csp-u24">Смерти, возвраты и «утечки»</div>
          <button class="btn csp-u182" data-action="death-open" data-slug="${esc(g.meta.slug)}">+ Добавить смерть</button>
        </div>
        <div class="pill-grid csp-u12">
          <div class="mini-stat"><div class="k">Макс. непрерывный бой</div><div class="v">${fmtDur(eff.longest_gameplay_block_sec)}</div></div>
          <div class="mini-stat"><div class="k">Ср. возврат после смерти</div><div class="v">${da.avg_recovery_sec ? fmtDur(da.avg_recovery_sec) : "—"}</div></div>
          <div class="mini-stat"><div class="k">Загрузки (${eff.loading_count || 0})</div><div class="v">${fmtDur(eff.loading_sec)}</div></div>
          <div class="mini-stat"><div class="k">Паузы + Меню + AFK</div><div class="v">${fmtDur((eff.pause_sec || 0) + (eff.menu_sec || 0) + (eff.afk_sec || 0))}</div></div>
        </div>
        ${(da.tilt_bursts && da.tilt_bursts.length) ? `
          <div class="csp-u183">Всплески смертей («стены», 3+ за 15 мин):</div>
          ${da.tilt_bursts.slice(0, 3).map((b) => `
            <div class="detail-row">
              <span>${esc(b.day)} ${esc(b.time_range)}${b.label ? ` · <b>${esc(b.label)}</b>` : ""}</span>
              <span class="csp-u184">Смерти: ${b.count}</span>
            </div>`).join("")}` : ""}
        ${(da.by_matched && da.by_matched.length) ? `
          <div class="csp-u280">Сработавшие фразы OCR:</div>
          <div>${da.by_matched.map((p) => `<span class="badge-chip">${esc(p.phrase)} × ${p.count}</span>`).join("")}</div>` : ""}
      </div>
    </div>

    <div class="card csp-u179">
      <div class="csp-u281">
        <div class="card-title csp-u24">Метки периодов — главы, боссы, этапы (${byAnn.length})</div>
        <button class="btn csp-u4" data-action="ann-open-manual">+ Добавить вручную</button>
      </div>
      <div class="ann-quick-bar">
        <input class="csp-u282" id="gameMarkLabel" type="text" placeholder="Начать живую метку (глава, босс)..." />
        <select class="csp-u283" id="gameMarkParent">
          <option value="">Без родителя (верхний уровень)</option>
          ${byAnn.map((a) => `<option value="${esc(a.id)}">${esc(a.label)}${a.active ? " (активна)" : ""}</option>`).join("")}
        </select>
        <label class="check-row csp-u245"><input id="gameMarkTest" type="checkbox" /> Тест</label>
        <button class="btn btn-primary csp-u246" data-action="ann-start-game" data-slug="${esc(g.meta.slug)}">Начать метку</button>
      </div>
      ${byAnn.length ? `
        <table>
          <thead><tr><th>Метка</th><th>Период</th><th>Чистая игра</th><th>Запущено</th><th>Смерти</th><th class="csp-u284">Действия</th></tr></thead>
          <tbody>
            ${orderAnnotationsTree(byAnn).map(({ ann: a, depth }) => `
              <tr>
                <td class="csp-u171${depth > 0 ? " ann-child-indent" : ""}" title="Нажмите для детального просмотра метки" data-action="ann-detail-open" data-slug="${esc(g.meta.slug)}" data-id="${esc(a.id)}">
                  ${depth > 0 ? `<span class="csp-u188">↳</span>` : ""}<b class="csp-u83">${esc(a.label)}</b>
                  ${a.active ? `<span class="ann-pill ann-pill-active">Активна</span>` : ""}
                  ${a.is_test ? `<span class="ann-pill ann-pill-test">Тест</span>` : ""}
                  ${(a.segments_count && a.segments_count > 1) ? `<span class="ann-pill ann-pill-seg">${a.segments_count} отр.</span>` : ""}
                </td>
                <td class="csp-u3">${esc((a.start || "").replace("T", " ").slice(0, 16))} → ${a.active ? "сейчас" : esc((a.end || "").replace("T", " ").slice(11, 16))}</td>
                <td class="csp-u190">${fmtDur(a.real_play_sec)}</td>
                <td>${fmtDur(a.launched_sec)}</td>
                <td class="csp-u162">${a.deaths || 0}</td>
                <td class="csp-u240">
                  ${a.active
                    ? `<button class="btn btn-danger csp-u285" data-action="ann-stop" data-slug="${esc(g.meta.slug)}" data-id="${esc(a.id)}">Завершить</button>`
                    : `<button class="btn csp-u285" data-action="ann-resume" data-slug="${esc(g.meta.slug)}" data-id="${esc(a.id)}">Продолжить</button>`}
                  <button class="btn csp-u285" title="Детальная статистика и хронология метки" data-action="ann-detail-open" data-slug="${esc(g.meta.slug)}" data-id="${esc(a.id)}">Детали</button>
                  <button class="btn csp-u285" title="Начать вложенную метку внутри этой" data-action="ann-prefill-child" data-id="${esc(a.id)}">Вложить</button>
                  <button class="btn csp-u285" data-action="ann-edit" data-slug="${esc(g.meta.slug)}" data-id="${esc(a.id)}">Изм.</button>
                  <button class="btn btn-danger csp-u286" data-action="ann-delete" data-slug="${esc(g.meta.slug)}" data-id="${esc(a.id)}">✕</button>
                </td>
              </tr>`).join("")}
          </tbody>
        </table>` : `<div class="csp-u185">Запустите живую метку выше или выделите интервалы в хронологии ниже. Активные метки сохраняются на диске и не сбрасываются при закрытии игры.</div>`}
    </div>

    <div class="card">
      <div class="csp-u281">
        <div>
          <div class="card-title csp-u24">Хронология интервалов и событий</div>
          <div class="csp-u287">Клик, Shift+клик или Shift+↑/↓ для выделения диапазона</div>
        </div>
        <div class="csp-u32">
          <button class="btn csp-u288" data-action="death-open-timeline" data-slug="${esc(g.meta.slug)}">+ Смерть</button>
          <button id="clearSelIntervalsBtn" class="btn btn-tl-clear"${STATE.selectedIntervals.size ? "" : ' data-dyn-display="none"'} data-action="tl-sel-clear">Снять выделение</button>
          <button id="annotateSelBtn" class="btn btn-primary csp-u71" data-action="tl-annotate-sel">Пометить выделенный период${STATE.selectedIntervals.size ? ` (${STATE.selectedIntervals.size})` : ""}</button>
        </div>
      </div>
      <div class="csp-u289">
        <input class="csp-u290" id="tlSearchInput" type="text" value="${esc(STATE.timelineFilterQuery || "")}" placeholder="Поиск по дате, времени, состоянию, деталям..." data-input="tl-filter" />
        <select class="csp-u291" id="tlStateFilter" data-change="tl-filter">
          <option value="all" ${STATE.timelineFilterState === "all" ? "selected" : ""}>Все состояния</option>
          ${[...new Set(records.map((r) => r.kind).filter(Boolean))].sort().map((st) => `<option value="${esc(st)}" ${STATE.timelineFilterState === st ? "selected" : ""}>${esc(getStateLabel(st, customStates))}</option>`).join("")}
        </select>
        <span class="csp-u292" id="tlFilterCount"></span>
        <button id="tlFilterResetBtn" class="btn csp-u293" data-action="tl-filter-reset" data-dyn-display="none">Сбросить</button>
      </div>
      <div id="timelineTableWrap" class="timeline-table-wrap" tabindex="0">
        <table>
          <thead><tr><th>Дата</th><th>Время</th><th>Событие / Состояние</th><th>Детали</th></tr></thead>
          <tbody id="timelineTbody"></tbody>
        </table>
      </div>
    </div>
  `;
  STATE.lastTimelineRecords = records;
  STATE.lastTimelineCustomStates = customStates;
  renderTimelineTableRows();
}

function onTimelineFilterChange() {
  const qEl = document.getElementById("tlSearchInput");
  const sEl = document.getElementById("tlStateFilter");
  STATE.timelineFilterQuery = qEl ? qEl.value : "";
  STATE.timelineFilterState = sEl ? sEl.value : "all";
  renderTimelineTableRows();
}

function resetTimelineFilter() {
  STATE.timelineFilterQuery = "";
  STATE.timelineFilterState = "all";
  const qEl = document.getElementById("tlSearchInput");
  const sEl = document.getElementById("tlStateFilter");
  if (qEl) qEl.value = "";
  if (sEl) sEl.value = "all";
  renderTimelineTableRows();
}

function renderTimelineTableRows() {
  const tbody = document.getElementById("timelineTbody");
  if (!tbody) return;
  const records = STATE.lastTimelineRecords || [];
  const cs = STATE.lastTimelineCustomStates || [];
  const q = (STATE.timelineFilterQuery || "").trim().toLowerCase();
  const stFilt = STATE.timelineFilterState || "all";

  const filtered = [];
  for (let idx = 0; idx < records.length; idx++) {
    const row = records[idx];
    if (stFilt !== "all" && row.kind !== stFilt) continue;
    if (q) {
      const lbl = getStateLabel(row.kind, cs);
      const hay = `${row.day || ""} ${row.time_range || ""} ${row.kind || ""} ${lbl || ""} ${row.detail || ""}`.toLowerCase();
      if (!hay.includes(q)) continue;
    }
    filtered.push({ row, idx });
  }

  const cntEl = document.getElementById("tlFilterCount");
  if (cntEl) {
    cntEl.textContent = (q || stFilt !== "all") ? `Показано ${filtered.length} из ${records.length}` : `Записей: ${records.length}`;
  }
  const rstEl = document.getElementById("tlFilterResetBtn");
  if (rstEl) rstEl.style.display = (q || stFilt !== "all") ? "" : "none";

  tbody.innerHTML = filtered.length ? filtered.map(({ row, idx }) => {
    const col = getStateColor(row.kind, cs);
    const lbl = getStateLabel(row.kind, cs);
    const curG = currentGame();
    const gSlug = curG ? curG.meta.slug : "";
    const isDeathRow = !row.is_interval && row.event_id && gSlug;
    const deathBtns = isDeathRow ? `
      <span class="csp-u294">
        <button class="btn csp-u295" data-action="death-edit" data-stop-prop="1" data-slug="${esc(gSlug)}" data-event-id="${esc(row.event_id)}">Изм.</button>
        <button class="btn btn-danger csp-u296" data-action="death-delete" data-stop-prop="1" data-slug="${esc(gSlug)}" data-event-id="${esc(row.event_id)}">✕</button>
      </span>` : "";
    return `
      <tr class="selectable ${STATE.selectedIntervals.has(idx) ? "selected" : ""} ${STATE.intervalCursorIdx === idx ? "cursor-row" : ""}" data-action="tl-row-toggle" data-idx="${idx}" data-start="${esc(row.sort_key)}" data-end="${esc(row.end_iso)}">
        <td>${esc(row.day)}</td>
        <td class="csp-u297">${esc(row.time_range)}</td>
        <td><span class="state-dot-8" data-dyn-bg="${esc(col)}"></span><b>${esc(lbl)}</b></td>
        <td><div class="csp-u233"><span>${esc(row.detail)}</span>${deathBtns}</div></td>
      </tr>`;
  }).join("") : `<tr><td class="csp-u298" colspan="4">${records.length ? "Ничего не найдено по фильтру" : "Записей пока нет"}</td></tr>`;
}

function updateIntervalSelectionUI(scrollToCursor = false) {
  const tbody = document.getElementById("timelineTbody");
  if (tbody) {
    tbody.querySelectorAll("tr.selectable").forEach((tr) => {
      const i = Number(tr.dataset.idx);
      tr.classList.toggle("selected", STATE.selectedIntervals.has(i));
      tr.classList.toggle("cursor-row", STATE.intervalCursorIdx === i);
      if (scrollToCursor && STATE.intervalCursorIdx === i) {
        tr.scrollIntoView({ block: "nearest" });
      }
    });
  }
  const n = STATE.selectedIntervals.size;
  const annBtn = document.getElementById("annotateSelBtn");
  if (annBtn) {
    annBtn.textContent = n ? `Пометить выделенный период (${n})` : "Пометить выделенный период";
  }
  const clrBtn = document.getElementById("clearSelIntervalsBtn");
  if (clrBtn) clrBtn.style.display = n ? "" : "none";
}

function clearIntervalSelection() {
  STATE.selectedIntervals.clear();
  STATE.intervalAnchorIdx = null;
  STATE.intervalCursorIdx = null;
  updateIntervalSelectionUI(false);
}

function selectIntervalRange(fromIdx, toIdx) {
  const a = Math.min(fromIdx, toIdx);
  const b = Math.max(fromIdx, toIdx);
  STATE.selectedIntervals.clear();
  for (let i = a; i <= b; i++) {
    STATE.selectedIntervals.add(i);
  }
}

function toggleIntervalRow(idx, _tr, ev) {
  const wrap = document.getElementById("timelineTableWrap");
  if (wrap) wrap.focus({ preventScroll: true });

  if (ev && ev.shiftKey && STATE.intervalAnchorIdx !== null) {
    if (window.getSelection) {
      try { window.getSelection().removeAllRanges(); } catch (_) { }
    }
    selectIntervalRange(STATE.intervalAnchorIdx, idx);
    STATE.intervalCursorIdx = idx;
  } else {
    if (STATE.selectedIntervals.has(idx)) {
      STATE.selectedIntervals.delete(idx);
    } else {
      STATE.selectedIntervals.add(idx);
    }
    STATE.intervalAnchorIdx = idx;
    STATE.intervalCursorIdx = idx;
  }
  updateIntervalSelectionUI(false);
}

function initTimelineKeyboardNav() {
  window.addEventListener("keydown", (e) => {
    if (STATE.nav === "analytics" || STATE.nav === "dev" || STATE.subtab !== "timeline") return;
    if (document.querySelector(".modal-backdrop.open")) return;
    const tag = (document.activeElement && document.activeElement.tagName || "").toUpperCase();
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;

    const tbody = document.getElementById("timelineTbody");
    if (!tbody) return;
    const rows = tbody.querySelectorAll("tr.selectable");
    if (!rows.length) return;

    if (e.key === "Escape" && STATE.selectedIntervals.size > 0) {
      e.preventDefault();
      clearIntervalSelection();
      return;
    }
    if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;

    const wrap = document.getElementById("timelineTableWrap");
    const isFocused = document.activeElement === wrap || STATE.intervalCursorIdx !== null || STATE.selectedIntervals.size > 0;
    if (!isFocused) return;

    e.preventDefault();
    const delta = e.key === "ArrowDown" ? 1 : -1;
    let nextIdx;
    if (STATE.intervalCursorIdx === null) {
      nextIdx = delta > 0 ? 0 : rows.length - 1;
    } else {
      nextIdx = Math.max(0, Math.min(rows.length - 1, STATE.intervalCursorIdx + delta));
    }

    if (e.shiftKey) {
      if (STATE.intervalAnchorIdx === null) {
        STATE.intervalAnchorIdx = STATE.intervalCursorIdx !== null ? STATE.intervalCursorIdx : nextIdx;
      }
      selectIntervalRange(STATE.intervalAnchorIdx, nextIdx);
      STATE.intervalCursorIdx = nextIdx;
    } else {
      STATE.intervalAnchorIdx = nextIdx;
      STATE.intervalCursorIdx = nextIdx;
      STATE.selectedIntervals.clear();
      STATE.selectedIntervals.add(nextIdx);
    }
    updateIntervalSelectionUI(true);
  });
}

/* ---------- Annotations CRUD ---------- */

function populateAnnParentSelect(excludeId = "", selectedParentId = "") {
  const sel = document.getElementById("annParentId");
  if (!sel) return;
  const opts = [`<option value="">— Без родителя (верхний уровень) —</option>`];
  for (const a of (STATE.lastAnnotations || [])) {
    if (a.id === excludeId) continue;
    opts.push(`<option value="${esc(a.id)}" ${a.id === selectedParentId ? "selected" : ""}>${esc(a.label)}${a.active ? " (активна)" : ""}</option>`);
  }
  sel.innerHTML = opts.join("");
}

function openAnnotationModal() {
  const rows = [...document.querySelectorAll("tr.selectable.selected")];
  let st = "";
  let en = "";
  if (rows.length) {
    const starts = rows.map((r) => r.dataset.start).filter(Boolean).sort();
    const ends = rows.map((r) => r.dataset.end).filter(Boolean).sort();
    st = starts[0] || "";
    en = ends[ends.length - 1] || "";
  } else {
    const nowD = new Date();
    const prevD = new Date(nowD.getTime() - 3600 * 1000);
    st = toLocalIsoNoTz(prevD);
    en = toLocalIsoNoTz(nowD);
  }
  STATE.editingAnnId = null;
  STATE.editingAnnSlug = "";
  document.getElementById("annModalTitle").textContent = "Добавить метку вручную";
  document.getElementById("annLabel").value = "";
  document.getElementById("annStart").value = st;
  document.getElementById("annEnd").value = en;
  document.getElementById("annIsTest").checked = false;
  populateAnnParentSelect("", "");
  openModal("annModal");
}

function openAnnotateFromSelection() {
  const rows = [...document.querySelectorAll("tr.selectable.selected")];
  let st = "";
  let en = "";
  if (rows.length) {
    const starts = rows.map((r) => r.dataset.start).filter(Boolean).sort();
    const ends = rows.map((r) => r.dataset.end).filter(Boolean).sort();
    st = starts[0] || "";
    en = ends[ends.length - 1] || "";
  } else {
    const now = new Date().toISOString().slice(0, 19);
    st = now;
    en = now;
  }
  STATE.editingAnnId = null;
  STATE.editingAnnSlug = "";
  document.getElementById("annModalTitle").textContent = "Пометить период";
  document.getElementById("annLabel").value = "";
  document.getElementById("annStart").value = st;
  document.getElementById("annEnd").value = en;
  document.getElementById("annIsTest").checked = false;
  populateAnnParentSelect("", "");
  openModal("annModal");
}

function openEditAnnotationModal(slug, annId) {
  const ann = (STATE.lastAnnotations || []).find((a) => a.id === annId);
  if (!ann) return;
  STATE.editingAnnId = annId;
  STATE.editingAnnSlug = slug;
  document.getElementById("annModalTitle").textContent = "Редактировать метку";
  document.getElementById("annLabel").value = ann.label || "";
  document.getElementById("annStart").value = ann.start || "";
  document.getElementById("annEnd").value = ann.active ? "" : (ann.end || "");
  document.getElementById("annIsTest").checked = !!ann.is_test;
  populateAnnParentSelect(annId, ann.parent_id || "");
  openModal("annModal");
}

async function refreshAfterAnnotationChange() {
  invalidateAnalyticsCache();
  if ((STATE.nav === "games" || STATE.nav === "favorites") && STATE.subtab === "timeline" && document.getElementById("subtabBody")) {
    await refreshTimelineOnly();
  } else if (STATE.nav === "analytics") {
    await APP_HOOKS.refreshGlobalAnalyticsOnly();
  } else {
    await withPreservedScroll(() => APP_HOOKS.renderMain());
  }
}

async function confirmSaveAnnotation() {
  const g = currentGame();
  const slug = STATE.editingAnnSlug || (g ? g.meta.slug : "");
  if (!slug) return;
  const label = document.getElementById("annLabel").value.trim();
  const start = document.getElementById("annStart").value.trim();
  const end = document.getElementById("annEnd").value.trim();
  const isTest = document.getElementById("annIsTest").checked;
  const parentId = (document.getElementById("annParentId") || {}).value || "";

  const res = STATE.editingAnnId
    ? await callApi("update_annotation", [slug, STATE.editingAnnId, label, start, end, isTest, parentId], { silent: true })
    : await callApi("add_annotation", [slug, label, start, end, isTest, parentId], { silent: true });

  if (!res.ok) {
    showToast(res.message || res.error || "Ошибка");
    return;
  }
  STATE.editingAnnId = null;
  STATE.editingAnnSlug = "";
  closeModal("annModal");
  STATE.selectedIntervals.clear();
  STATE.intervalAnchorIdx = null;
  STATE.intervalCursorIdx = null;
  showToast(res.message || "Метка сохранена");
  await refreshAfterAnnotationChange();
}

async function startLiveAnnotationFromGame(slug) {
  const inp = document.getElementById("gameMarkLabel");
  const par = document.getElementById("gameMarkParent");
  const tst = document.getElementById("gameMarkTest");
  const label = (inp ? inp.value : "").trim();
  if (!label) {
    showToast("Введите название метки");
    return;
  }
  const res = await callApi("start_annotation", [slug, label, par ? par.value : "", tst ? tst.checked : false], { silent: true });
  showToast(res.message || res.error || "Готово");
  if (inp) inp.value = "";
  await refreshAfterAnnotationChange();
}

async function startLiveAnnotationFromSession() {
  const sl = (document.getElementById("sessMarkGame") || {}).value || "";
  const inp = document.getElementById("sessMarkLabel");
  const par = document.getElementById("sessMarkParent");
  const tst = document.getElementById("sessMarkTest");
  const label = (inp ? inp.value : "").trim();
  if (!sl) {
    showToast("Выберите игру");
    return;
  }
  if (!label) {
    showToast("Введите название метки");
    return;
  }
  const res = await callApi("start_annotation", [sl, label, par ? par.value : "", tst ? tst.checked : false], { silent: true });
  showToast(res.message || res.error || "Готово");
  if (inp) inp.value = "";
  await APP_HOOKS.syncLiveState();
  await refreshAfterAnnotationChange();
}

function prefillChildLabelInGame(parentId) {
  const par = document.getElementById("gameMarkParent");
  const inp = document.getElementById("gameMarkLabel");
  if (par) par.value = parentId;
  if (inp) {
    inp.focus();
    inp.placeholder = "Название вложенной метки (например: Босс)...";
  }
}

function prefillChildLabelInSession(slug, parentId) {
  const gSel = document.getElementById("sessMarkGame");
  const par = document.getElementById("sessMarkParent");
  const inp = document.getElementById("sessMarkLabel");
  if (gSel) gSel.value = slug;
  if (par) par.value = parentId;
  if (inp) {
    inp.focus();
    inp.placeholder = "Название вложенной метки (например: Босс)...";
  }
}

async function stopLiveAnnotation(slug, annId) {
  const res = await callApi("stop_annotation", [slug, annId], { silent: true });
  showToast(res.message || res.error || "Метка завершена");
  await APP_HOOKS.syncLiveState();
  await refreshAfterAnnotationChange();
}

async function resumeLiveAnnotation(slug, annId) {
  const res = await callApi("resume_annotation", [slug, annId], { silent: true });
  showToast(res.message || res.error || "Метка продолжена");
  await APP_HOOKS.syncLiveState();
  await refreshAfterAnnotationChange();
}

async function deleteAnnotation(slug, annId) {
  const res = await callApi("delete_annotation", [slug, annId], { onError: showToast });
  if (!res.ok) return;
  showToast("Метка удалена");
  await refreshAfterAnnotationChange();
}

/* ---------- Deaths CRUD ---------- */

function _findDeathRecordById(eventId) {
  if (!eventId) return null;
  for (const d of (_sessDetDeathEvents || [])) {
    if (d && d.event_id === eventId) return { at: d.at || "", matched: d.matched || "", note: d.note || "" };
  }
  for (const r of (STATE.lastTimelineRecords || [])) {
    if (r && r.event_id === eventId) return { at: r.sort_key || "", matched: r.matched || "", note: r.note || "" };
  }
  return null;
}

function setDeathAtNow() {
  const el = document.getElementById("deathAt");
  if (el) el.value = toLocalIsoNoTz(new Date());
}

function openDeathModal(opts = {}) {
  const g = currentGame();
  const slug = opts.slug || (g ? g.meta.slug : "");
  if (!slug) {
    showToast("Сначала выберите игру");
    return;
  }
  const isEdit = !!opts.eventId;
  _deathEditCtx = {
    slug,
    eventId: opts.eventId || "",
    sessionId: opts.sessionId || "",
  };
  document.getElementById("deathModalTitle").textContent = isEdit ? "Редактировать смерть" : "Добавить смерть";
  document.getElementById("deathAt").value = opts.at || toLocalIsoNoTz(new Date());
  document.getElementById("deathMatched").value = opts.matched || (isEdit ? "" : "Ручная запись");
  document.getElementById("deathNote").value = opts.note || "";
  const delBtn = document.getElementById("deathDeleteBtn");
  if (delBtn) delBtn.style.display = isEdit ? "" : "none";
  openModal("deathModal");
}

function openDeathModalFromTimeline(slug) {
  const rows = [...document.querySelectorAll("tr.selectable.selected")];
  let at = toLocalIsoNoTz(new Date());
  let sessionId = "";
  if (rows.length) {
    const idx = Number(rows[0].dataset.idx);
    const rec = (STATE.lastTimelineRecords || [])[idx];
    if (rec) {
      at = rec.sort_key || at;
      sessionId = rec.session_id || "";
    }
  }
  openDeathModal({ slug, at, sessionId });
}

function openEditDeathById(slug, eventId) {
  const found = _findDeathRecordById(eventId);
  if (!found) {
    showToast("Запись о смерти не найдена");
    return;
  }
  openDeathModal({
    slug,
    eventId,
    at: found.at,
    matched: found.matched,
    note: found.note,
  });
}

async function refreshAfterDeathChange(slug, totals = null) {
  invalidateAnalyticsCache(slug);
  if (totals && slug) {
    const gObj = STATE.games.find((x) => x.meta.slug === slug);
    if (gObj) {
      gObj.totals = { ...(gObj.totals || {}), ...totals };
    }
  }
  APP_HOOKS.renderSidebar();
  const detModal = document.getElementById("sessionDetailModal");
  if (detModal && detModal.classList.contains("open") && _sessDetContext) {
    const ctx = _sessDetContext;
    if (ctx.isAnnotation) {
      await openAnnotationDetailModal(ctx.slug, ctx.annId, ctx.processName);
    } else if (ctx.sessionId) {
      await openSessionDetailModal(ctx.sessionId, ctx.processName, ctx.slug);
    }
  }
  if ((STATE.nav === "games" || STATE.nav === "favorites") && STATE.subtab === "timeline" && document.getElementById("subtabBody")) {
    await refreshTimelineOnly();
  } else if (STATE.nav === "analytics") {
    await APP_HOOKS.refreshGlobalAnalyticsOnly();
  } else if (STATE.nav === "session") {
    await APP_HOOKS.syncLiveState();
    await withPreservedScroll(() => APP_HOOKS.renderMain());
  } else {
    await withPreservedScroll(() => APP_HOOKS.renderMain());
  }
}

async function confirmSaveDeath() {
  const { slug, eventId, sessionId } = _deathEditCtx || {};
  if (!slug) return;
  const atIso = (document.getElementById("deathAt").value || "").trim();
  const matched = (document.getElementById("deathMatched").value || "").trim();
  const note = (document.getElementById("deathNote").value || "").trim();
  if (!atIso) {
    showToast("Укажите дату и время");
    return;
  }

  const res = eventId
    ? await callApi("update_death", [slug, eventId, atIso, matched, note], { silent: true })
    : await callApi("add_death", [slug, atIso, matched, note, sessionId || ""], { silent: true });

  if (!res.ok) {
    showToast(res.message || res.error || "Ошибка сохранения смерти");
    return;
  }
  closeModal("deathModal");
  showToast(res.message || "Смерть сохранена");
  await refreshAfterDeathChange(slug, res.totals || null);
}

async function deleteEditingDeath() {
  const { slug, eventId } = _deathEditCtx || {};
  if (!slug || !eventId) return;
  await confirmDeleteDeath(slug, eventId, true);
}

async function confirmDeleteDeath(slug, eventId, closeEditModal = false) {
  if (!slug || !eventId) return;
  const ok = await appConfirm({
    title: "Удаление смерти",
    message: "Удалить эту запись о смерти из истории?",
    confirmText: "Удалить",
    danger: true,
  });
  if (!ok) return;
  const res = await callApi("delete_death", [slug, eventId], { silent: true });
  if (!res.ok) {
    showToast(res.message || res.error || "Ошибка удаления");
    return;
  }
  if (closeEditModal) closeModal("deathModal");
  showToast(res.message || "Смерть удалена");
  await refreshAfterDeathChange(slug, res.totals || null);
}

/* ---------- Session & Annotation Detail Modal ---------- */

function resetSessionDetailFilter() {
  const qEl = document.getElementById("sessDetSearch");
  const sEl = document.getElementById("sessDetStateSel");
  if (qEl) qEl.value = "";
  if (sEl) sEl.value = "all";
  renderSessionDetailIntervals();
}

function renderSessionDetailIntervals() {
  const tbody = document.getElementById("sessDetIvTbody");
  if (!tbody) return;
  const ivs = _sessDetIntervals || [];
  const cs = _sessDetCustomStates || [];
  const q = ((document.getElementById("sessDetSearch") || {}).value || "").trim().toLowerCase();
  const stFilt = (document.getElementById("sessDetStateSel") || {}).value || "all";

  const filtered = ivs.filter((row) => {
    if (stFilt !== "all" && row.state !== stFilt) return false;
    if (q) {
      const lbl = getStateLabel(row.state, cs);
      const hay = `${row.time_range || ""} ${row.state || ""} ${lbl || ""} ${row.detail || ""}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  const cnt = document.getElementById("sessDetIvCount");
  if (cnt) cnt.textContent = (q || stFilt !== "all") ? `Показано ${filtered.length} из ${ivs.length}` : `Записей: ${ivs.length}`;
  const rst = document.getElementById("sessDetResetBtn");
  if (rst) rst.style.display = (q || stFilt !== "all") ? "" : "none";

  tbody.innerHTML = filtered.length ? filtered.map((row) => {
    const col = getStateColor(row.state, cs);
    const lbl = getStateLabel(row.state, cs);
    const canEditDeath = row.type === "death" && row.event_id && _sessDetTargetSlug;
    const deathBtns = canEditDeath ? `
      <span class="csp-u294">
        <button class="btn csp-u295" data-action="death-edit" data-slug="${esc(_sessDetTargetSlug)}" data-event-id="${esc(row.event_id)}">Изм.</button>
        <button class="btn btn-danger csp-u296" data-action="death-delete" data-slug="${esc(_sessDetTargetSlug)}" data-event-id="${esc(row.event_id)}">✕</button>
      </span>` : "";
    return `
      <tr>
        <td class="csp-u299">${esc(row.time_range)}</td>
        <td><span class="state-dot-8" data-dyn-bg="${esc(col)}"></span><b>${esc(lbl)}</b></td>
        <td><div class="csp-u233"><span>${esc(row.detail)}</span>${deathBtns}</div></td>
      </tr>`;
  }).join("") : `<tr><td class="csp-u298" colspan="3">${ivs.length ? "Ничего не найдено по фильтру" : "Нет интервалов"}</td></tr>`;
}

function toggleShowAllSessions(scope, btn) {
  const el = document.getElementById("moreSessions_" + scope);
  if (!el) return;
  const open = el.style.display !== "none";
  el.style.display = open ? "none" : "block";
  if (btn) {
    if (open) {
      const total = el.querySelectorAll(".sess-row").length + (scope === "game" ? 6 : 8);
      btn.textContent = `Показать все (${total})`;
    } else {
      btn.textContent = "Свернуть";
    }
  }
}

function openGameFromSessionModal() {
  if (!_sessDetTargetSlug) return;
  const sl = _sessDetTargetSlug;
  closeModal("sessionDetailModal");
  APP_HOOKS.selectGame(sl);
  APP_HOOKS.setNav("games");
}

function _renderSessionDetailPayload(s, isAnnotation = false) {
  const titleEl = document.getElementById("sessDetTitle");
  const rangeEl = document.getElementById("sessDetRange");
  const openBtn = document.getElementById("sessDetOpenGameBtn");
  const body = document.getElementById("sessDetBody");
  try {
    const cs = s.custom_states || [];
    _sessDetTargetSlug = s.slug || "";
    _sessDetDeathEvents = s.death_events || [];
    _sessDetContext = {
      isAnnotation: !!isAnnotation,
      sessionId: s.session_id || "",
      annId: s.annotation_id || "",
      processName: s.process || "",
      slug: s.slug || "",
    };
    const stTime = (s.start || "").slice(11, 16);
    const enTime = (s.end || "").slice(11, 16);
    if (isAnnotation) {
      const segsTxt = (s.segments_count && s.segments_count > 1) ? ` · ${s.segments_count} отр.` : "";
      if (titleEl) titleEl.textContent = `Метка: ${s.label || "Метка"} (${s.game_title || s.process || ""})`;
      if (rangeEl) rangeEl.textContent = `${s.day || ""} · ${stTime}–${s.active ? "сейчас" : enTime}${segsTxt}`;
    } else {
      if (titleEl) titleEl.textContent = `${s.game_title || s.process || "Сессия"}`;
      if (rangeEl) rangeEl.textContent = `${s.day || ""} · ${stTime}${enTime ? "–" + enTime : ""}`;
    }
    if (openBtn) openBtn.style.display = (s.slug && (STATE.nav === "analytics" || STATE.selectedSlug !== s.slug)) ? "" : "none";

    const byState = s.breakdown_sec || {};
    const totBreakdown = Math.max(1, Object.values(byState).reduce((a, b) => a + b, 0));
    const breakdownRows = Object.entries(byState).map(([st, sec]) => {
      const pct = Math.round((sec / totBreakdown) * 100);
      const col = getStateColor(st, cs);
      const lbl = getStateLabel(st, cs);
      return `
        <div class="bar-row csp-u300">
          <div class="bar-label csp-u301">
            <span class="state-dot-8" data-dyn-bg="${esc(col)}"></span>${esc(lbl)}
          </div>
          <div class="bar-track"><div class="bar-fill" data-dyn-w="${Math.max(2, pct)}%" data-dyn-bg="${esc(col)}"></div></div>
          <div class="bar-val csp-u302">${fmtDur(sec)} (${pct}%)</div>
        </div>`;
    }).join("");

    const stripHtml = renderSessionStripHtml(s, false, cs, null);
    const detSlug = s.slug || "";
    const defaultDeathAt = s.start || toLocalIsoNoTz(new Date());
    const addDeathBtnHtml = detSlug
      ? `<button class="btn csp-u303" data-action="death-open" data-slug="${esc(detSlug)}" data-at="${esc(defaultDeathAt)}" data-session-id="${esc(isAnnotation ? "" : (s.session_id || ""))}">+ Смерть</button>`
      : "";
    const deathsHtml = `
      <div class="card csp-u304">
        <div class="csp-u305">
          <div class="card-title csp-u306">${isAnnotation ? "Смерти в метке" : "Смерти в сессии"} (${s.deaths || 0})</div>
          ${addDeathBtnHtml}
        </div>
        ${(s.death_events && s.death_events.length) ? `
          <div class="csp-u307">
            ${s.death_events.map((d) => {
              const titleText = [d.time, d.matched, d.note].filter(Boolean).join(" · ");
              if (detSlug && d.event_id) {
                return `<span class="badge-chip csp-u308">
                  <span class="csp-u171" title="Редактировать смерть" data-action="death-edit" data-slug="${esc(detSlug)}" data-event-id="${esc(d.event_id)}">${esc(titleText)}</span>
                  <span class="csp-u309" title="Удалить смерть" data-action="death-delete" data-slug="${esc(detSlug)}" data-event-id="${esc(d.event_id)}">✕</span>
                </span>`;
              }
              return `<span class="badge-chip csp-u310">${esc(titleText)}</span>`;
            }).join("")}
          </div>` : `<div class="csp-u140">Смертей не зафиксировано.</div>`}
      </div>`;

    const ivs = s.intervals || [];
    _sessDetIntervals = ivs;
    _sessDetCustomStates = cs;
    const ivStates = [...new Set(ivs.map((r) => r.state).filter(Boolean))].sort();

    if (body) {
      body.innerHTML = `
        <div class="kpi-grid">
          <div class="kpi-card">
            <div class="kpi-label">Чистая игра</div>
            <div class="kpi-val csp-u160">${fmtDur(s.real_play_sec)}</div>
            <div class="kpi-sub">Эффективность: ${s.efficiency_pct || 0}%</div>
          </div>
          <div class="kpi-card">
            <div class="kpi-label">Запущено / В фокусе</div>
            <div class="kpi-val">${fmtDur(s.launched_sec)}</div>
            <div class="kpi-sub">В фокусе: ${fmtDur(s.focused_sec)} (${s.focus_pct || 0}%)</div>
          </div>
          <div class="kpi-card">
            <div class="kpi-label">Макс. блок геймплея</div>
            <div class="kpi-val">${fmtDur(s.longest_gameplay_block_sec)}</div>
            <div class="kpi-sub">Записей: ${ivs.length}</div>
          </div>
          <div class="kpi-card">
            <div class="kpi-label">Смерти</div>
            <div class="kpi-val ${s.deaths ? "u-text-red" : "u-text-base"}">${s.deaths || 0}</div>
            <div class="kpi-sub">${(s.death_events && s.death_events.length) ? "Последняя: " + esc(s.death_events[s.death_events.length - 1].time) : "Без смертей"}</div>
          </div>
        </div>

        <div class="card csp-u304">
          <div class="card-title csp-u311">Лента сессии</div>
          ${stripHtml}
        </div>

        <div class="card csp-u304">
          <div class="card-title csp-u311">Распределение по состояниям</div>
          ${breakdownRows || `<div class="csp-u140">Нет данных</div>`}
        </div>

        ${deathsHtml}

        <div class="card csp-u304">
          <div class="csp-u312">
            <div class="card-title csp-u306">Хронология сессии</div>
            <span class="csp-u146" id="sessDetIvCount">Записей: ${ivs.length}</span>
          </div>
          <div class="csp-u313">
            <input class="csp-u314" id="sessDetSearch" type="text" placeholder="Поиск по времени, состоянию, деталям..." data-input="sess-det-filter" />
            <select class="csp-u315" id="sessDetStateSel" data-change="sess-det-filter">
              <option value="all">Все состояния</option>
              ${ivStates.map((st) => `<option value="${esc(st)}">${esc(getStateLabel(st, cs))}</option>`).join("")}
            </select>
            <button id="sessDetResetBtn" class="btn csp-u293" data-action="sess-det-reset" data-dyn-display="none">Сбросить</button>
          </div>
          <div class="csp-u316">
            <table>
              <thead><tr><th>Время</th><th>Состояние</th><th>Длительность / Детали</th></tr></thead>
              <tbody id="sessDetIvTbody"></tbody>
            </table>
          </div>
        </div>
      `;
      renderSessionDetailIntervals();
    }
  } catch (_) {
    if (body) body.innerHTML = `<div class="csp-u317">Ошибка загрузки сессии.</div>`;
  }
}

async function openAnnotationDetailModal(slug = "", annId = "", processName = "") {
  if (!annId) return;
  const titleEl = document.getElementById("sessDetTitle");
  const rangeEl = document.getElementById("sessDetRange");
  const openBtn = document.getElementById("sessDetOpenGameBtn");
  const body = document.getElementById("sessDetBody");
  _sessDetTargetSlug = slug || "";
  if (titleEl) titleEl.textContent = "Детали метки";
  if (rangeEl) rangeEl.textContent = "";
  if (openBtn) openBtn.style.display = "none";
  if (body) body.innerHTML = `<div class="csp-u318">Загрузка деталей метки...</div>`;
  openModal("sessionDetailModal");

  const res = await callApi("get_annotation_detail", [slug || "", annId, processName || ""], { silent: true });
  if (!res.ok || !res.session) {
    if (body) body.innerHTML = `<div class="csp-u317">${esc(res.message || res.error || "Не удалось загрузить метку.")}</div>`;
    return;
  }
  _renderSessionDetailPayload(res.session, true);
}

async function openSessionDetailModal(sessionId, processName = "", slug = "") {
  if (!sessionId) return;
  const titleEl = document.getElementById("sessDetTitle");
  const rangeEl = document.getElementById("sessDetRange");
  const openBtn = document.getElementById("sessDetOpenGameBtn");
  const body = document.getElementById("sessDetBody");
  _sessDetTargetSlug = slug || "";
  if (titleEl) titleEl.textContent = "Детали сессии";
  if (rangeEl) rangeEl.textContent = "";
  if (openBtn) openBtn.style.display = "none";
  if (body) body.innerHTML = `<div class="csp-u318">Загрузка деталей сессии...</div>`;
  openModal("sessionDetailModal");

  const res = await callApi("get_session_detail", [sessionId, processName || "", slug || ""], { silent: true });
  if (!res.ok || !res.session) {
    if (body) body.innerHTML = `<div class="csp-u317">${esc(res.message || res.error || "Не удалось загрузить сессию.")}</div>`;
    return;
  }
  _renderSessionDetailPayload(res.session, false);
}

function registerTimelineActions(reg) {
  reg.onChange("tl-exclude-tests", (el) => {
    STATE.excludeTests = el.checked;
    refreshTimelineOnly();
  });
  reg.onChange("period-select", (el) => onPeriodSelectChange(el.value, el.dataset.target));
  reg.onChange("period-date", (el) => onCustomDateChange(el.dataset.which, el.value, el.dataset.target));
  reg.onClick("sessions-toggle-all", (el) => toggleShowAllSessions(el.dataset.scope, el));
  reg.onClick("ann-open-manual", () => openAnnotationModal());
  reg.onClick("ann-start-game", (el) => startLiveAnnotationFromGame(el.dataset.slug));
  reg.onClick("sess-ann-start", () => startLiveAnnotationFromSession());
  reg.onClick("sess-ann-prefill-child", (el) => prefillChildLabelInSession(el.dataset.slug, el.dataset.id));
  reg.onClick("ann-detail-open", (el) => openAnnotationDetailModal(el.dataset.slug || "", el.dataset.id, el.dataset.process || ""));
  reg.onClick("ann-stop", (el) => stopLiveAnnotation(el.dataset.slug, el.dataset.id));
  reg.onClick("ann-resume", (el) => resumeLiveAnnotation(el.dataset.slug, el.dataset.id));
  reg.onClick("ann-prefill-child", (el) => prefillChildLabelInGame(el.dataset.id));
  reg.onClick("ann-edit", (el) => openEditAnnotationModal(el.dataset.slug, el.dataset.id));
  reg.onClick("ann-delete", (el) => deleteAnnotation(el.dataset.slug, el.dataset.id));
  reg.onClick("ann-save", () => confirmSaveAnnotation());
  reg.onClick("tl-sel-clear", () => clearIntervalSelection());
  reg.onClick("tl-annotate-sel", () => openAnnotateFromSelection());
  reg.onInput("tl-filter", () => onTimelineFilterChange());
  reg.onChange("tl-filter", () => onTimelineFilterChange());
  reg.onClick("tl-filter-reset", () => resetTimelineFilter());
  reg.onClick("tl-row-toggle", (el, e) => toggleIntervalRow(Number(el.dataset.idx), el, e));

  reg.onClick("death-open", (el) => openDeathModal({
    slug: el.dataset.slug || "",
    at: el.dataset.at || "",
    sessionId: el.dataset.sessionId || "",
  }));
  reg.onClick("death-open-timeline", (el) => openDeathModalFromTimeline(el.dataset.slug));
  reg.onClick("death-edit", (el) => openEditDeathById(el.dataset.slug, el.dataset.eventId));
  reg.onClick("death-delete", (el) => confirmDeleteDeath(el.dataset.slug, el.dataset.eventId));
  reg.onClick("death-delete-editing", () => deleteEditingDeath());
  reg.onClick("death-set-now", () => setDeathAtNow());
  reg.onClick("death-save", () => confirmSaveDeath());

  reg.onClick("sess-detail-open", (el) => openSessionDetailModal(el.dataset.sessionId, el.dataset.process || "", el.dataset.slug || ""));
  reg.onClick("sess-detail-open-game", () => openGameFromSessionModal());
  reg.onInput("sess-det-filter", () => renderSessionDetailIntervals());
  reg.onChange("sess-det-filter", () => renderSessionDetailIntervals());
  reg.onClick("sess-det-reset", () => resetSessionDetailFilter());
}

export {
  clearIntervalSelection,
  confirmDeleteDeath,
  confirmSaveAnnotation,
  confirmSaveDeath,
  deleteAnnotation,
  deleteEditingDeath,
  initTimelineKeyboardNav,
  onCustomDateChange,
  onPeriodSelectChange,
  onTimelineFilterChange,
  openAnnotateFromSelection,
  openAnnotationDetailModal,
  openAnnotationModal,
  openDeathModal,
  openDeathModalFromTimeline,
  openEditAnnotationModal,
  openEditDeathById,
  openGameFromSessionModal,
  openSessionDetailModal,
  populateAnnParentSelect,
  prefillChildLabelInGame,
  prefillChildLabelInSession,
  refreshAfterAnnotationChange,
  refreshAfterDeathChange,
  refreshTimelineOnly,
  registerTimelineActions,
  renderSessionDetailIntervals,
  renderTimelineSubtab,
  renderTimelineTableRows,
  resetSessionDetailFilter,
  resetTimelineFilter,
  resumeLiveAnnotation,
  selectIntervalRange,
  setDeathAtNow,
  startLiveAnnotationFromGame,
  startLiveAnnotationFromSession,
  stopLiveAnnotation,
  toggleIntervalRow,
  toggleShowAllSessions,
  updateIntervalSelectionUI,
};

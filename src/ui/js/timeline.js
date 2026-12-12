/**
 * Слой 3 (Feature): вкладка «Хронология и метки», фильтры периода,
 * таблица интервалов, выделение диапазона (Shift+клик / клавиатура).
 */

import { callApi } from "./api.js";
import { esc, fmtDur, orderAnnotationsTree } from "./utils.js";
import {
  ANALYTICS_CACHE,
  APP_HOOKS,
  STATE,
  currentGame,
  ensureDefaultCustomDates,
  getAnalyticsCacheVer,
  getStateColor,
  getStateLabel,
} from "./state.js";
import {
  renderAnalyticsSkeleton,
  renderErrorBanner,
  renderSessionsFeedCard,
  setHidden,
  showToast,
  withPreservedScroll,
} from "./ui_primitives.js";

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
    if (!data || !data.ok) {
      container.innerHTML = renderErrorBanner((data && data.error) || "Не удалось загрузить хронологию.");
      return;
    }
    ANALYTICS_CACHE.set(cacheKey, data);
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
    <div class="u-d-flex u-justify-space-between u-items-center u-mb-14px u-flex-wrap u-gap-10px">
      <div class="u-d-flex u-gap-8px u-items-center u-flex-wrap">
        <label class="check-row">
          <input type="checkbox" ${STATE.excludeTests ? "checked" : ""} data-change="tl-exclude-tests" />
          Скрыть тестовые периоды
        </label>
        <select class="u-bg-surface u-c-text u-bd-1px-solid-border u-br-7px u-p-5px-10px" data-change="period-select" data-target="timeline">
          <option value="0" ${STATE.analyticsDays === 0 ? "selected" : ""}>Всё время</option>
          <option value="7" ${STATE.analyticsDays === 7 ? "selected" : ""}>Последние 7 дней</option>
          <option value="30" ${STATE.analyticsDays === 30 ? "selected" : ""}>Последние 30 дней</option>
          <option value="90" ${STATE.analyticsDays === 90 ? "selected" : ""}>Последние 90 дней</option>
          <option value="-1" ${STATE.analyticsDays === -1 ? "selected" : ""}>Произвольный период</option>
        </select>
        ${STATE.analyticsDays === -1 ? `
          <div class="u-d-flex u-items-center u-gap-6px">
            <span class="u-fs-12px u-c-text-dim">с</span>
            <input type="date" class="date-range-input" value="${esc(STATE.analyticsDateFrom)}" data-change="period-date" data-which="from" data-target="timeline" />
            <span class="u-fs-12px u-c-text-dim">по</span>
            <input type="date" class="date-range-input" value="${esc(STATE.analyticsDateTo)}" data-change="period-date" data-which="to" data-target="timeline" />
          </div>` : ""}
      </div>
    </div>

    <div class="kpi-grid-6">
      <div class="kpi-card">
        <div class="kpi-lbl">Чистый геймплей</div>
        <div class="kpi-val u-c-green">${fmtDur(totals.real_play_sec)}</div>
        <div class="kpi-sub">Из ${fmtDur(totals.launched_sec)} запущено</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-lbl">КПД (чистая игра)</div>
        <div class="kpi-val u-c-accent">${eff.real_pct || 0}%</div>
        <div class="kpi-sub">В фокусе: ${eff.focus_pct || 0}%</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-lbl">Смерти</div>
        <div class="kpi-val u-c-red">${da.total || 0}</div>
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

    ${renderSessionsFeedCard({
      sessions: sess.list,
      scope: "game",
      initialLimit: 6,
      showProcess: false,
      customStates,
      slug: g.meta.slug,
    })}

    <div class="analytics-grid-2">
      <div class="card">
        <div class="card-title">Распределение по состояниям</div>
        ${Object.keys(byState).length ? Object.entries(byState).sort((a, b) => b[1] - a[1]).map(([st, sec]) => `
          <div class="bar-row">
            <div class="bar-head"><span>${esc(getStateLabel(st, customStates))}</span><span>${fmtDur(sec)} (${totals.launched_sec ? Math.round(sec / totals.launched_sec * 100) : 0}%)</span></div>
            <div class="bar-track"><div class="bar-fill" data-dyn-w="${Math.round(sec / maxSt * 100)}%" data-dyn-bg="${esc(getStateColor(st, customStates))}"></div></div>
          </div>`).join("") : `<div class="u-c-text-muted">Нет данных за выбранный период.</div>`}
      </div>

      <div class="card">
        <div class="u-d-flex u-justify-space-between u-items-center u-gap-8px u-flex-wrap u-mb-10px">
          <div class="card-title u-m-0">Смерти, возвраты и «утечки»</div>
          <button class="btn u-h-26px u-p-0-10px u-fs-11d5px" data-action="death-open" data-slug="${esc(g.meta.slug)}">+ Добавить смерть</button>
        </div>
        <div class="pill-grid u-mb-12px">
          <div class="mini-stat"><div class="k">Макс. непрерывный бой</div><div class="v">${fmtDur(eff.longest_gameplay_block_sec)}</div></div>
          <div class="mini-stat"><div class="k">Ср. возврат после смерти</div><div class="v">${da.avg_recovery_sec ? fmtDur(da.avg_recovery_sec) : "—"}</div></div>
          <div class="mini-stat"><div class="k">Загрузки (${eff.loading_count || 0})</div><div class="v">${fmtDur(eff.loading_sec)}</div></div>
          <div class="mini-stat"><div class="k">Паузы + Меню + AFK</div><div class="v">${fmtDur((eff.pause_sec || 0) + (eff.menu_sec || 0) + (eff.afk_sec || 0))}</div></div>
        </div>
        ${(da.tilt_bursts && da.tilt_bursts.length) ? `
          <div class="u-fs-12px u-c-text-dim u-mb-6px u-fw-600">Всплески смертей («стены», 3+ за 15 мин):</div>
          ${da.tilt_bursts.slice(0, 3).map((b) => `
            <div class="detail-row">
              <span>${esc(b.day)} ${esc(b.time_range)}${b.label ? ` · <b>${esc(b.label)}</b>` : ""}</span>
              <span class="u-c-red u-fw-700">Смерти: ${b.count}</span>
            </div>`).join("")}` : ""}
        ${(da.by_matched && da.by_matched.length) ? `
          <div class="u-fs-12px u-c-text-dim u-m-8px-0-4px u-fw-600">Сработавшие фразы OCR:</div>
          <div>${da.by_matched.map((p) => `<span class="badge-chip">${esc(p.phrase)} × ${p.count}</span>`).join("")}</div>` : ""}
      </div>
    </div>

    <div class="card u-mb-16px">
      <div class="u-d-flex u-justify-space-between u-items-center u-gap-10px u-flex-wrap u-mb-10px">
        <div class="card-title u-m-0">Метки периодов — главы, боссы, этапы (${byAnn.length})</div>
        <button class="btn u-h-28px u-p-0-11px u-fs-12px" data-action="ann-open-manual">+ Добавить вручную</button>
      </div>
      <div class="ann-quick-bar">
        <input class="u-flex-1 u-minw-190px" id="gameMarkLabel" type="text" placeholder="Начать живую метку (глава, босс)..." />
        <select class="u-minw-170px" id="gameMarkParent">
          <option value="">Без родителя (верхний уровень)</option>
          ${byAnn.map((a) => `<option value="${esc(a.id)}">${esc(a.label)}${a.active ? " (активна)" : ""}</option>`).join("")}
        </select>
        <label class="check-row u-fs-12px"><input id="gameMarkTest" type="checkbox" /> Тест</label>
        <button class="btn btn-primary u-h-31px u-p-0-12px u-fs-12d5px" data-action="ann-start-game" data-slug="${esc(g.meta.slug)}">Начать метку</button>
      </div>
      ${byAnn.length ? `
        <table>
          <thead><tr><th>Метка</th><th>Период</th><th>Чистая игра</th><th>Запущено</th><th>Смерти</th><th class="u-ta-right">Действия</th></tr></thead>
          <tbody>
            ${orderAnnotationsTree(byAnn).map(({ ann: a, depth }) => `
              <tr>
                <td class="u-cur-pointer${depth > 0 ? " ann-child-indent" : ""}" title="Нажмите для детального просмотра метки" data-action="ann-detail-open" data-slug="${esc(g.meta.slug)}" data-id="${esc(a.id)}">
                  ${depth > 0 ? `<span class="u-c-text-muted u-mr-4px">↳</span>` : ""}<b class="u-c-text-strong">${esc(a.label)}</b>
                  ${a.active ? `<span class="ann-pill ann-pill-active">Активна</span>` : ""}
                  ${a.is_test ? `<span class="ann-pill ann-pill-test">Тест</span>` : ""}
                  ${(a.segments_count && a.segments_count > 1) ? `<span class="ann-pill ann-pill-seg">${a.segments_count} отр.</span>` : ""}
                </td>
                <td class="u-fs-12px u-c-text-dim">${esc((a.start || "").replace("T", " ").slice(0, 16))} → ${a.active ? "сейчас" : esc((a.end || "").replace("T", " ").slice(11, 16))}</td>
                <td class="u-c-green u-fw-600">${fmtDur(a.real_play_sec)}</td>
                <td>${fmtDur(a.launched_sec)}</td>
                <td class="u-c-red">${a.deaths || 0}</td>
                <td class="u-ta-right u-ws-nowrap">
                  ${a.active
                    ? `<button class="btn btn-danger u-h-24px u-p-0-8px u-fs-11px" data-action="ann-stop" data-slug="${esc(g.meta.slug)}" data-id="${esc(a.id)}">Завершить</button>`
                    : `<button class="btn u-h-24px u-p-0-8px u-fs-11px" data-action="ann-resume" data-slug="${esc(g.meta.slug)}" data-id="${esc(a.id)}">Продолжить</button>`}
                  <button class="btn u-h-24px u-p-0-8px u-fs-11px" title="Детальная статистика и хронология метки" data-action="ann-detail-open" data-slug="${esc(g.meta.slug)}" data-id="${esc(a.id)}">Детали</button>
                  <button class="btn u-h-24px u-p-0-8px u-fs-11px" title="Начать вложенную метку внутри этой" data-action="ann-prefill-child" data-id="${esc(a.id)}">Вложить</button>
                  <button class="btn u-h-24px u-p-0-8px u-fs-11px" data-action="ann-edit" data-slug="${esc(g.meta.slug)}" data-id="${esc(a.id)}">Изм.</button>
                  <button class="btn btn-danger u-h-24px u-p-0-7px u-fs-11px" data-action="ann-delete" data-slug="${esc(g.meta.slug)}" data-id="${esc(a.id)}">✕</button>
                </td>
              </tr>`).join("")}
          </tbody>
        </table>` : `<div class="u-c-text-muted u-fs-12d5px">Запустите живую метку выше или выделите интервалы в хронологии ниже. Активные метки сохраняются на диске и не сбрасываются при закрытии игры.</div>`}
    </div>

    <div class="card">
      <div class="u-d-flex u-justify-space-between u-items-center u-gap-10px u-flex-wrap u-mb-10px">
        <div>
          <div class="card-title u-m-0">Хронология интервалов и событий</div>
          <div class="u-fs-11d5px u-c-text-muted u-mt-2px">Клик, Shift+клик или Shift+↑/↓ для выделения диапазона</div>
        </div>
        <div class="u-d-flex u-gap-8px u-items-center">
          <button class="btn u-h-32px u-p-0-10px u-fs-12px" data-action="death-open-timeline" data-slug="${esc(g.meta.slug)}">+ Смерть</button>
          <button id="clearSelIntervalsBtn" class="${STATE.selectedIntervals.size ? "" : "is-hidden "}btn btn-tl-clear" data-action="tl-sel-clear">Снять выделение</button>
          <button id="annotateSelBtn" class="btn btn-primary u-h-32px u-fs-12d5px" data-action="tl-annotate-sel">Пометить выделенный период${STATE.selectedIntervals.size ? ` (${STATE.selectedIntervals.size})` : ""}</button>
        </div>
      </div>
      <div class="u-d-flex u-gap-8px u-items-center u-flex-wrap u-mb-10px">
        <input class="u-flex-1 u-minw-200px u-bg-bg-sidebar u-c-text u-bd-1px-solid-border u-br-7px u-p-6px-10px u-fs-12d5px u-ff-inherit" id="tlSearchInput" type="text" value="${esc(STATE.timelineFilterQuery || "")}" placeholder="Поиск по дате, времени, состоянию, деталям..." data-input="tl-filter" />
        <select class="u-bg-bg-sidebar u-c-text u-bd-1px-solid-border u-br-7px u-p-6px-10px u-fs-12d5px u-ff-inherit" id="tlStateFilter" data-change="tl-filter">
          <option value="all" ${STATE.timelineFilterState === "all" ? "selected" : ""}>Все состояния</option>
          ${[...new Set(records.map((r) => r.kind).filter(Boolean))].sort().map((st) => `<option value="${esc(st)}" ${STATE.timelineFilterState === st ? "selected" : ""}>${esc(getStateLabel(st, customStates))}</option>`).join("")}
        </select>
        <span class="u-fs-11d5px u-c-text-muted u-ws-nowrap" id="tlFilterCount"></span>
        <button id="tlFilterResetBtn" class="is-hidden btn u-h-30px u-p-0-9px u-fs-11d5px" data-action="tl-filter-reset">Сбросить</button>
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
  setHidden(rstEl, !(q || stFilt !== "all"));

  tbody.innerHTML = filtered.length ? filtered.map(({ row, idx }) => {
    const col = getStateColor(row.kind, cs);
    const lbl = getStateLabel(row.kind, cs);
    const curG = currentGame();
    const gSlug = curG ? curG.meta.slug : "";
    const isDeathRow = !row.is_interval && row.event_id && gSlug;
    const deathBtns = isDeathRow ? `
      <span class="u-d-inline-flex u-gap-4px u-ml-8px u-va-middle">
        <button class="btn u-h-21px u-p-0-7px u-fs-10d5px" data-action="death-edit" data-stop-prop="1" data-slug="${esc(gSlug)}" data-event-id="${esc(row.event_id)}">Изм.</button>
        <button class="btn btn-danger u-h-21px u-p-0-6px u-fs-10d5px" data-action="death-delete" data-stop-prop="1" data-slug="${esc(gSlug)}" data-event-id="${esc(row.event_id)}">✕</button>
      </span>` : "";
    return `
      <tr class="selectable ${STATE.selectedIntervals.has(idx) ? "selected" : ""} ${STATE.intervalCursorIdx === idx ? "cursor-row" : ""}" data-action="tl-row-toggle" data-idx="${idx}" data-start="${esc(row.sort_key)}" data-end="${esc(row.end_iso)}">
        <td>${esc(row.day)}</td>
        <td class="u-ff-consolas-monospace u-fs-12px">${esc(row.time_range)}</td>
        <td><span class="state-dot-8" data-dyn-bg="${esc(col)}"></span><b>${esc(lbl)}</b></td>
        <td><div class="u-d-flex u-justify-space-between u-items-center u-gap-6px"><span>${esc(row.detail)}</span>${deathBtns}</div></td>
      </tr>`;
  }).join("") : `<tr><td class="u-c-text-muted u-ta-center" colspan="4">${records.length ? "Ничего не найдено по фильтру" : "Записей пока нет"}</td></tr>`;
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
  setHidden(clrBtn, !n);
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


function registerTimelineActions(reg) {
  reg.onChange("tl-exclude-tests", (el) => {
    STATE.excludeTests = el.checked;
    refreshTimelineOnly();
  });
  reg.onChange("period-select", (el) => onPeriodSelectChange(el.value, el.dataset.target));
  reg.onChange("period-date", (el) => onCustomDateChange(el.dataset.which, el.value, el.dataset.target));
  reg.onClick("tl-sel-clear", () => clearIntervalSelection());
  reg.onInput("tl-filter", () => onTimelineFilterChange());
  reg.onChange("tl-filter", () => onTimelineFilterChange());
  reg.onClick("tl-filter-reset", () => resetTimelineFilter());
  reg.onClick("tl-row-toggle", (el, e) => toggleIntervalRow(Number(el.dataset.idx), el, e));
}

export {
  clearIntervalSelection,
  initTimelineKeyboardNav,
  refreshTimelineOnly,
  registerTimelineActions,
  renderTimelineSubtab,
};

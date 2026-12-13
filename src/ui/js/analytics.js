/**
 * Слой 3 (Feature): глобальная аналитика библиотеки (фильтры игр и периода,
 * KPI, оценки/прохождения, heatmap, графики по дням/дням недели/часам,
 * рейтинг игр, состояния, жанры/магазины, сессии, смерти, метки и записи).
 */

import { callApi } from "./api.js";
import {
  esc,
  fmtDur,
  fmtReleaseDate,
  fmtYmd,
  orderAnnotationsTree,
  ratingColorClass,
  storeLabel,
} from "./utils.js";
import {
  ANALYTICS_CACHE,
  APP_HOOKS,
  STATE,
  gameTitleForProcess,
  getAnalyticsCacheVer,
  getStateColor,
  getStateLabel,
} from "./state.js";
import {
  renderAnalyticsSkeleton,
  renderEmptyState,
  renderErrorBanner,
  renderLoadingState,
  renderSessionsFeedCard,
  setHidden,
  showToast,
  withPreservedScroll,
} from "./ui_primitives.js";

function buildDayAxis(dFrom, dTo) {
  const dayKeys = [];
  let spanDays = STATE.analyticsDays === 7 ? 7 : 14;
  if (STATE.analyticsDays === -1 && (dFrom || dTo)) {
    const endD = dTo ? new Date(dTo + "T00:00:00") : new Date();
    const startD = dFrom
      ? new Date(dFrom + "T00:00:00")
      : new Date(endD.getFullYear(), endD.getMonth(), endD.getDate() - 13);
    const aD = startD <= endD ? startD : endD;
    const bD = startD <= endD ? endD : startD;
    const totalDays = Math.max(1, Math.round((bD - aD) / 86400000) + 1);
    spanDays = Math.min(31, totalDays);
    for (let off = spanDays - 1; off >= 0; off--) {
      const dt = new Date(bD.getFullYear(), bD.getMonth(), bD.getDate() - off);
      dayKeys.push(fmtYmd(dt));
    }
  } else {
    const nowD = new Date();
    for (let off = spanDays - 1; off >= 0; off--) {
      const dt = new Date(nowD.getFullYear(), nowD.getMonth(), nowD.getDate() - off);
      dayKeys.push(fmtYmd(dt));
    }
  }
  return { dayKeys, spanDays };
}

function renderAnalyticsHeader() {
  const pickerLabel = (() => {
    const n = STATE.analyticsSlugs.length;
    const chev = `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="6 9 12 15 18 9"/></svg>`;
    if (n === 0) return `<span>Все игры</span>${chev}`;
    if (n === 1) {
      const found = STATE.games.find((x) => x.meta.slug === STATE.analyticsSlugs[0]);
      return `<span class="u-ov-hidden u-to-ellipsis u-ws-nowrap">${esc(found ? found.meta.title : "1 игра")}</span>${chev}`;
    }
    return `<span>Выбрано игр: ${n}</span>${chev}`;
  })();

  const qLow = (STATE.analyticsGameSearch || "").trim().toLowerCase();
  const gameItemsHtml = STATE.games.length
    ? STATE.games.map((g) => {
      const sl = g.meta.slug;
      const isSel = STATE.analyticsSlugs.includes(sl);
      const rSec = (g.totals && g.totals.real_play_sec) || 0;
      const titleLow = String(g.meta.title || "").toLowerCase();
      const hide = qLow && !titleLow.includes(qLow);
      return `
        <label class="multi-dd-item${hide ? " is-hidden" : ""}" data-title="${esc(titleLow)}">
          <span class="u-d-flex u-items-center u-gap-8px u-minw-0">
            <input class="u-accent-color-accent" type="checkbox" ${isSel ? "checked" : ""} data-change="analytics-slug-toggle" data-slug="${esc(sl)}" />
            <span class="u-ov-hidden u-to-ellipsis u-ws-nowrap">${esc(g.meta.title)}</span>
          </span>
          <span class="u-fs-11px u-c-text-muted u-ws-nowrap">${rSec ? fmtDur(rSec) : "—"}</span>
        </label>`;
    }).join("")
    : `<div class="u-c-text-muted u-fs-12px u-p-6px">В библиотеке пока нет игр</div>`;

  const chipsHtml = STATE.analyticsSlugs.length
    ? `
      <div class="filter-chips">
        ${STATE.analyticsSlugs.map((sl) => {
          const found = STATE.games.find((x) => x.meta.slug === sl);
          return `<span class="filter-chip">${esc(found ? found.meta.title : sl)} <button title="Убрать" data-action="analytics-slug-remove" data-slug="${esc(sl)}">✕</button></span>`;
        }).join("")}
        <button class="btn u-h-24px u-p-0-8px u-fs-11d5px" data-action="analytics-select-all">Сбросить (все игры)</button>
      </div>`
    : "";

  return `
    <div class="analytics-header-row${STATE.analyticsSlugs.length ? " is-compact" : ""}">
      <h2 class="analytics-header-title">Общая аналитика по библиотеке</h2>
      <div class="analytics-header-controls">
        <div class="multi-dd" data-stop-prop="1">
          <button type="button" class="btn multi-dd-trigger" data-action="analytics-picker-toggle" data-stop-prop="1">${pickerLabel}</button>
          <div id="analyticsGameMenu" class="multi-dd-menu ${STATE.analyticsPickerOpen ? "open" : ""}" data-stop-prop="1">
            <div class="multi-dd-head">
              <button class="btn u-h-26px u-p-0-9px u-fs-11d5px" data-action="analytics-select-all">Все игры</button>
              <button class="btn u-h-26px u-p-0-9px u-fs-11d5px" data-action="analytics-picker-close">Готово</button>
            </div>
            <div class="u-p-0-8px">
              <input id="analyticsGameSearch" class="analytics-search-inp" type="text" placeholder="Поиск игры..." value="${esc(STATE.analyticsGameSearch || "")}" data-input="analytics-game-search" data-stop-prop="1" />
            </div>
            <div id="analyticsGameList" class="multi-dd-list">${gameItemsHtml}</div>
          </div>
        </div>
        <label class="check-row">
          <input type="checkbox" ${STATE.excludeTests ? "checked" : ""} data-change="analytics-exclude-tests" />
          Скрыть тесты
        </label>
        <select class="u-bg-bg-elev u-c-text u-bd-1px-solid-border u-br-7px u-p-6px-10px" data-change="period-select" data-target="analytics">
          <option value="0" ${STATE.analyticsDays === 0 ? "selected" : ""}>Всё время</option>
          <option value="7" ${STATE.analyticsDays === 7 ? "selected" : ""}>Последние 7 дней</option>
          <option value="30" ${STATE.analyticsDays === 30 ? "selected" : ""}>Последние 30 дней</option>
          <option value="90" ${STATE.analyticsDays === 90 ? "selected" : ""}>Последние 90 дней</option>
          <option value="-1" ${STATE.analyticsDays === -1 ? "selected" : ""}>Произвольный период</option>
        </select>
        ${STATE.analyticsDays === -1 ? `
          <div class="u-d-flex u-items-center u-gap-6px">
            <span class="u-fs-12px u-c-text-dim">с</span>
            <input type="date" class="date-range-input" value="${esc(STATE.analyticsDateFrom)}" data-change="period-date" data-which="from" data-target="analytics" />
            <span class="u-fs-12px u-c-text-dim">по</span>
            <input type="date" class="date-range-input" value="${esc(STATE.analyticsDateTo)}" data-change="period-date" data-which="to" data-target="analytics" />
          </div>` : ""}
      </div>
    </div>
    ${chipsHtml}`;
}

function renderAnalyticsKpiRow(totals, eff, sess, da, habits) {
  return `
    <div class="kpi-grid-6">
      <div class="kpi-card">
        <div class="kpi-lbl">Реальная игра</div>
        <div class="kpi-val u-c-green">${fmtDur(totals.real_play_sec || 0)}</div>
        <div class="kpi-sub">Ср. день: ${fmtDur(habits.avg_day_real_sec)}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-lbl">Всего запущено</div>
        <div class="kpi-val">${fmtDur(totals.launched_sec || 0)}</div>
        <div class="kpi-sub">В фокусе: ${eff.focus_pct || 0}%</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-lbl">Чистый геймплей</div>
        <div class="kpi-val u-c-accent">${eff.real_pct || 0}%</div>
        <div class="kpi-sub">От фокуса: ${eff.real_of_focused_pct || 0}%</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-lbl">Сессии (${sess.count || 0})</div>
        <div class="kpi-val">${fmtDur(sess.avg_real_sec)}</div>
        <div class="kpi-sub">Медиана: ${fmtDur(sess.median_real_sec)} · Макс: ${fmtDur(sess.longest_real_sec)}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-lbl">Смерти</div>
        <div class="kpi-val u-c-red">${da.total || 0}</div>
        <div class="kpi-sub">${da.deaths_per_hour || 0}/ч · Рекорд: ${fmtDur(da.longest_deathless_sec)}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-lbl">Серия дней (стрик)</div>
        <div class="kpi-val u-c-amber">${habits.current_streak_days || 0} дн</div>
        <div class="kpi-sub">Макс: ${habits.longest_streak_days || 0} дн · Дней: ${totals.days_count || 0}</div>
      </div>
    </div>`;
}

function renderRatingsAndShowcase() {
  const scopeGames = STATE.analyticsSlugs.length
    ? STATE.games.filter((g) => STATE.analyticsSlugs.includes(g.meta.slug))
    : STATE.games;
  const completedGames = scopeGames.filter((g) => g.meta && g.meta.completed);
  const ratedGames = scopeGames.filter((g) => g.meta && g.meta.rating != null && Number(g.meta.rating) > 0);
  const reviewedGames = scopeGames.filter((g) => g.meta && g.meta.review && String(g.meta.review).trim().length > 0);
  const completedPct = scopeGames.length ? Math.round((completedGames.length / scopeGames.length) * 100) : 0;
  const avgRating = ratedGames.length
    ? (ratedGames.reduce((acc, g) => acc + Number(g.meta.rating), 0) / ratedGames.length)
    : null;
  const sortedByRating = ratedGames.slice().sort((a, b) => Number(b.meta.rating) - Number(a.meta.rating));
  const bestRated = sortedByRating.length ? sortedByRating[0] : null;
  const worstRated = sortedByRating.length > 1 ? sortedByRating[sortedByRating.length - 1] : null;
  const completedWithTime = completedGames.filter((g) => g.totals && g.totals.real_play_sec > 0);
  const avgCompletedSec = completedWithTime.length
    ? (completedWithTime.reduce((acc, g) => acc + (g.totals.real_play_sec || 0), 0) / completedWithTime.length)
    : 0;
  const ratingBuckets = [
    { label: "9.0 – 10.0 (Шедевры)", color: "var(--green)", count: ratedGames.filter((g) => Number(g.meta.rating) >= 9.0).length },
    { label: "7.5 – 8.9 (Отличные)", color: "var(--accent)", count: ratedGames.filter((g) => Number(g.meta.rating) >= 7.5 && Number(g.meta.rating) < 9.0).length },
    { label: "5.0 – 7.4 (Средние)", color: "var(--amber)", count: ratedGames.filter((g) => Number(g.meta.rating) >= 5.0 && Number(g.meta.rating) < 7.5).length },
    { label: "0.1 – 4.9 (Слабые)", color: "var(--red)", count: ratedGames.filter((g) => Number(g.meta.rating) < 5.0).length },
  ];
  const maxBucketCnt = Math.max(1, ...ratingBuckets.map((b) => b.count));
  const reviewShowcaseGames = scopeGames
    .filter((g) => g.meta && (g.meta.completed || (g.meta.rating != null && Number(g.meta.rating) > 0) || (g.meta.review && g.meta.review.trim())))
    .sort((a, b) => {
      const ra = (a.meta.rating != null && Number(a.meta.rating) > 0) ? Number(a.meta.rating) : -1;
      const rb = (b.meta.rating != null && Number(b.meta.rating) > 0) ? Number(b.meta.rating) : -1;
      if (rb !== ra) return rb - ra;
      if (!!b.meta.completed !== !!a.meta.completed) return b.meta.completed ? 1 : -1;
      return String(a.meta.title || "").localeCompare(String(b.meta.title || ""), "ru");
    });

  return `
    <div class="analytics-grid-2">
      <div class="card">
        <div class="card-title">Оценки и пройденные игры</div>
        <div class="u-d-grid u-grid-cols-repeat-2-minmax-0-1fr u-gap-10px u-mb-14px">
          <div class="mini-stat">
            <div class="k">Пройдено игр</div>
            <div class="v u-c-green">${completedGames.length} <span class="u-fs-12px u-c-text-dim u-fw-500">из ${scopeGames.length} (${completedPct}%)</span></div>
          </div>
          <div class="mini-stat">
            <div class="k">Средняя оценка</div>
            <div class="v u-c-amber">${avgRating != null ? avgRating.toFixed(1) + " / 10" : "—"} <span class="u-fs-12px u-c-text-dim u-fw-500">(${ratedGames.length} оц.)</span></div>
          </div>
          <div class="mini-stat">
            <div class="k">Ср. чистое время пройденных</div>
            <div class="v">${avgCompletedSec > 0 ? fmtDur(avgCompletedSec) : "—"}</div>
          </div>
          <div class="mini-stat">
            <div class="k">Написано отзывов</div>
            <div class="v">${reviewedGames.length}</div>
          </div>
        </div>
        ${ratedGames.length ? `
          <div class="u-mb-10px">
            ${ratingBuckets.map((b) => `
              <div class="bar-row u-mb-7px">
                <div class="bar-head"><span>${esc(b.label)}</span><span><b>${b.count}</b></span></div>
                <div class="bar-track"><div class="bar-fill" data-dyn-w="${Math.round((b.count / maxBucketCnt) * 100)}%" data-dyn-bg="${esc(b.color)}"></div></div>
              </div>`).join("")}
          </div>
          <div class="u-fs-12d5px u-c-text-dim u-d-flex u-flex-column u-gap-4px">
            ${bestRated ? `<div>Высшая оценка: <b class="u-c-green">${esc(bestRated.meta.title)}</b> (${Number(bestRated.meta.rating).toFixed(1)})</div>` : ""}
            ${worstRated ? `<div>Низшая оценка: <b class="u-c-red">${esc(worstRated.meta.title)}</b> (${Number(worstRated.meta.rating).toFixed(1)})</div>` : ""}
          </div>
        ` : `<div class="u-fs-13px u-c-text-muted">Пока нет оценённых игр — поставьте оценку во вкладке «Обзор» любой игры.</div>`}
      </div>

      <div class="card">
        <div class="card-title">Список оценённых и пройденных (${reviewShowcaseGames.length})</div>
        ${reviewShowcaseGames.length ? `
          <div class="u-maxh-280px u-ovy-auto">
            <table>
              <thead>
                <tr><th>Игра</th><th>Статус</th><th>Оценка</th><th>Чистое время</th><th>Отзыв</th></tr>
              </thead>
              <tbody>
                ${reviewShowcaseGames.map((g) => {
                  const m = g.meta || {};
                  const t = g.totals || {};
                  const rev = String(m.review || "").trim();
                  const revShort = rev.length > 48 ? rev.slice(0, 48) + "…" : rev;
                  return `
                    <tr class="u-cur-pointer" data-action="game-select" data-slug="${esc(m.slug)}" title="Открыть карточку игры">
                      <td><b class="u-c-text-strong">${esc(m.title)}</b></td>
                      <td>${m.completed ? `<span class="u-c-green u-fw-700">Пройдена</span>` : `<span class="u-c-text-dim">В процессе</span>`}</td>
                      <td>${(m.rating != null && Number(m.rating) > 0) ? `<span class="rating-badge ${ratingColorClass(m.rating)} u-p-2px-8px u-fs-12px">${Number(m.rating).toFixed(1)}</span>` : "—"}</td>
                      <td>${(t.real_play_sec || 0) > 0 ? fmtDur(t.real_play_sec) : "—"}</td>
                      <td class="u-c-text-dim u-maxw-200px u-ov-hidden u-to-ellipsis u-ws-nowrap" title="${esc(rev)}">${revShort ? esc(revShort) : "—"}</td>
                    </tr>`;
                }).join("")}
              </tbody>
            </table>
          </div>
        ` : `<div class="u-fs-13px u-c-text-muted">Отмечайте игры пройденными или ставьте оценки, чтобы они появились здесь.</div>`}
      </div>
    </div>`;
}

function renderHeatmapAndDaily(habits, byDayObj, dFrom, dTo) {
  const hm = habits.heatmap || [];
  const { dayKeys, spanDays } = buildDayAxis(dFrom, dTo);
  const hasAnyDayData = dayKeys.some((k) => byDayObj[k] && (byDayObj[k].launched_sec > 0 || byDayObj[k].real_play_sec > 0));
  const maxDayVal = Math.max(60, ...dayKeys.map((k) => (byDayObj[k] ? byDayObj[k].launched_sec || 0 : 0)));

  const hmMeta = habits.heatmap_meta || {};
  let hmTitle = "Календарь активности";
  if (STATE.analyticsDays === 7) hmTitle = "Календарь активности (7 дней)";
  else if (STATE.analyticsDays === 30) hmTitle = "Календарь активности (30 дней)";
  else if (STATE.analyticsDays === 90) hmTitle = "Календарь активности (90 дней)";
  else if (STATE.analyticsDays === -1 && (dFrom || dTo)) hmTitle = `Календарь активности (${dFrom || "…"} — ${dTo || "…"})`;
  else if (hmMeta.days_count) hmTitle = `Календарь активности (всё время · ${hmMeta.days_count} дн.)`;
  else hmTitle = "Календарь активности (всё время)";

  const monthNames = ["Янв", "Фев", "Мар", "Апр", "Май", "Июн", "Июл", "Авг", "Сен", "Окт", "Ноя", "Дек"];
  const weeksCount = Math.ceil(hm.length / 7);
  const monthLabels = [];
  let prevYm = "";
  let prevLblWeek = -10;
  for (let w = 0; w < weeksCount; w++) {
    let refCell = null;
    for (let d = 0; d < 7; d++) {
      const cell = hm[w * 7 + d];
      if (cell && cell.in_range !== false) {
        refCell = cell;
        break;
      }
    }
    if (!refCell) refCell = hm[w * 7] || null;
    const dayStr = refCell && refCell.day ? String(refCell.day) : "";
    const ym = dayStr.slice(0, 7);
    const mIdx = Number(dayStr.slice(5, 7)) - 1;
    let lbl = "";
    if (ym && ym !== prevYm && mIdx >= 0 && mIdx < 12) {
      if (weeksCount <= 6 || (w - prevLblWeek) >= 2) {
        lbl = monthNames[mIdx];
        prevLblWeek = w;
      }
      prevYm = ym;
    }
    monthLabels.push(lbl);
  }

  return `
    <div class="analytics-grid-2">
      <div class="card">
        <div class="u-d-flex u-justify-space-between u-items-center u-gap-8px u-flex-wrap">
          <div class="card-title u-m-0">${esc(hmTitle)}</div>
          ${habits.best_day ? `<span class="u-fs-11d5px u-c-text-dim">Рекорд: ${esc(habits.best_day.day)} (${fmtDur(habits.heatmap_color === "launched" ? (habits.best_day.launched_sec ?? habits.best_day.real_play_sec) : habits.best_day.real_play_sec)})</span>` : ""}
        </div>
        <div class="heatmap-container">
          <div class="heatmap-weekdays" aria-hidden="true">
            <span>Пн</span><span></span><span>Ср</span><span></span><span>Пт</span><span></span><span></span>
          </div>
          <div class="heatmap-scroll">
            <div class="heatmap-months">${monthLabels.map((m) => `<span class="heatmap-month-lbl">${esc(m)}</span>`).join("")}</div>
            <div class="heatmap-wrap">
              ${hm.map((c) => {
                if (c.in_range === false) return `<div class="hm-cell hm-out"></div>`;
                const shownSec = habits.heatmap_color === "launched" && c.launched_sec != null
                  ? c.launched_sec
                  : c.real_play_sec;
                return `<div class="hm-cell ${c.level ? "hm-l" + c.level : ""}" title="${esc(c.day)}: ${fmtDur(shownSec)}${c.deaths ? ", Смерти: " + c.deaths : ""}"></div>`;
              }).join("")}
            </div>
          </div>
        </div>
      </div>

      <div class="card">
        <div class="card-title">По дням (последние ${spanDays} дн · точка = смерти)</div>
        ${hasAnyDayData ? `
          <div class="chart-frame">
            <div class="chart-yaxis">
              <span>${fmtDur(maxDayVal)}</span>
              <span>${fmtDur(maxDayVal / 2)}</span>
              <span>0</span>
            </div>
            <div class="chart-plot-area">
              <div class="chart-gridlines"><span></span><span></span><span></span></div>
              <div class="vbar-chart">
                ${dayKeys.map((k, idx) => {
                  const d = byDayObj[k] || { launched_sec: 0, real_play_sec: 0, deaths: 0 };
                  const hasVal = (d.launched_sec || 0) > 0;
                  const lPct = hasVal ? Math.max(3, Math.round(((d.launched_sec || 0) / maxDayVal) * 92)) : 0;
                  const rPct = (d.real_play_sec || 0) > 0 ? Math.max(2, Math.round(((d.real_play_sec || 0) / maxDayVal) * 92)) : 0;
                  const topPct = Math.max(lPct, rPct);
                  const showLbl = spanDays <= 7 || idx % 2 === 0 || idx === dayKeys.length - 1;
                  return `
                    <div class="vbar-col" title="${esc(k)}: чистая ${fmtDur(d.real_play_sec)} / всего ${fmtDur(d.launched_sec)}${d.deaths ? ", Смерти: " + d.deaths : ""}">
                      <div class="vbar-stack">
                        ${d.deaths ? `<div class="vbar-death-dot" data-dyn-bottom-pct="${topPct}"></div>` : ""}
                        ${lPct ? `<div class="vbar-launch" data-dyn-h="${lPct}%"></div>` : ""}
                        ${rPct ? `<div class="vbar-real" data-dyn-h="${rPct}%"></div>` : ""}
                      </div>
                      <div class="vbar-lbl">${showLbl ? esc(k.slice(5)) : "&nbsp;"}</div>
                    </div>`;
                }).join("")}
              </div>
            </div>
          </div>` : `<div class="u-c-text-muted">Нет данных за последние ${spanDays} дней.</div>`}
      </div>
    </div>`;
}

function renderGameRankingAndStates(byGame, byState, eff, totLaunch, customStates) {
  const maxRealGame = Math.max(1, ...byGame.map((x) => x.real_play_sec || 0));
  const maxState = Math.max(1, ...Object.values(byState));

  return `
    <div class="analytics-grid-2">
      <div class="card">
        <div class="card-title">Рейтинг игр (чистая игра, КПД и смерти)</div>
        ${byGame.length ? byGame.map((row) => {
          const gEff = row.launched_sec > 0 ? Math.round((row.real_play_sec / row.launched_sec) * 100) : 0;
          return `
            <div class="bar-row">
              <div class="bar-head">
                <span><b>${esc(row.title || row.process)}</b> <span class="u-c-text-muted u-fs-11d5px">(${gEff}% КПД)</span></span>
                <span><b class="u-c-green">${fmtDur(row.real_play_sec)}</b> / ${fmtDur(row.launched_sec)} · Смерти: ${row.deaths}</span>
              </div>
              <div class="bar-track"><div class="bar-fill" data-dyn-w="${Math.round(((row.real_play_sec || 0) / maxRealGame) * 100)}%"></div></div>
            </div>`;
        }).join("") : `<div class="u-c-text-muted">Пока нет записанных сессий.</div>`}
      </div>

      <div class="card">
        <div class="card-title">Распределение по состояниям и «утечки»</div>
        <div class="pill-grid u-mb-12px">
          <div class="mini-stat"><div class="k">Загрузки (${eff.loading_count || 0})</div><div class="v">${fmtDur(eff.loading_sec)}</div></div>
          <div class="mini-stat"><div class="k">Alt-Tab (${eff.unfocused_count || 0})</div><div class="v">${eff.alttabs_per_hour || 0} / час</div></div>
          <div class="mini-stat"><div class="k">Паузы + Меню + AFK</div><div class="v">${fmtDur((eff.pause_sec || 0) + (eff.menu_sec || 0) + (eff.afk_sec || 0))}</div></div>
          <div class="mini-stat"><div class="k">Макс. непрерывная игра</div><div class="v">${fmtDur(eff.longest_gameplay_block_sec)}</div></div>
        </div>
        ${Object.entries(byState).sort((a, b) => b[1] - a[1]).slice(0, 8).map(([st, sec]) => `
          <div class="bar-row">
            <div class="bar-head"><span>${esc(getStateLabel(st, customStates))}</span><span>${fmtDur(sec)} (${totLaunch ? Math.round((sec / totLaunch) * 100) : 0}%)</span></div>
            <div class="bar-track"><div class="bar-fill" data-dyn-w="${Math.round((sec / maxState) * 100)}%" data-dyn-bg="${esc(getStateColor(st, customStates))}"></div></div>
          </div>`).join("")}
      </div>
    </div>`;
}

function renderWeekdayAndHourly(habits) {
  const weekdays = habits.by_weekday || [];
  const maxWd = Math.max(1, ...weekdays.map((w) => w.launched_sec || 0));
  const hours = habits.by_hour || [];
  const maxHr = Math.max(1, ...hours.map((h) => h.real_play_sec || 0));

  return `
    <div class="analytics-grid-2">
      <div class="card">
        <div class="card-title">Ритм по дням недели</div>
        <div class="chart-frame">
          <div class="chart-yaxis">
            <span>${fmtDur(maxWd)}</span>
            <span>${fmtDur(maxWd / 2)}</span>
            <span>0</span>
          </div>
          <div class="chart-plot-area">
            <div class="chart-gridlines"><span></span><span></span><span></span></div>
            <div class="vbar-chart">
              ${weekdays.map((w) => {
                const lPct = (w.launched_sec || 0) > 0 ? Math.max(3, Math.round(((w.launched_sec || 0) / maxWd) * 92)) : 0;
                const rPct = (w.real_play_sec || 0) > 0 ? Math.max(2, Math.round(((w.real_play_sec || 0) / maxWd) * 92)) : 0;
                const topPct = Math.max(lPct, rPct);
                return `
                  <div class="vbar-col" title="${esc(w.label)}: ${fmtDur(w.real_play_sec)} / ${fmtDur(w.launched_sec)}${w.deaths ? ", Смерти: " + w.deaths : ""}">
                    <div class="vbar-stack">
                      ${w.deaths ? `<div class="vbar-death-dot" data-dyn-bottom-pct="${topPct}"></div>` : ""}
                      ${lPct ? `<div class="vbar-launch" data-dyn-h="${lPct}%"></div>` : ""}
                      ${rPct ? `<div class="vbar-real" data-dyn-h="${rPct}%"></div>` : ""}
                    </div>
                    <div class="vbar-lbl">${esc(w.label)}</div>
                  </div>`;
              }).join("")}
            </div>
          </div>
        </div>
      </div>

      <div class="card">
        <div class="card-title">Активность по часам суток (00–23)</div>
        <div class="chart-frame">
          <div class="chart-yaxis">
            <span>${fmtDur(maxHr)}</span>
            <span>${fmtDur(maxHr / 2)}</span>
            <span>0</span>
          </div>
          <div class="chart-plot-area">
            <div class="chart-gridlines"><span></span><span></span><span></span></div>
            <div class="vbar-chart">
              ${hours.map((h) => {
                const rPct = (h.real_play_sec || 0) > 0 ? Math.max(4, Math.round(((h.real_play_sec || 0) / maxHr) * 92)) : 0;
                return `
                  <div class="vbar-col" title="${String(h.hour).padStart(2, "0")}:00 — ${fmtDur(h.real_play_sec)}${h.deaths ? ", Смерти: " + h.deaths : ""}">
                    <div class="vbar-stack">
                      ${h.deaths ? `<div class="vbar-death-dot" data-dyn-bottom-pct="${rPct}"></div>` : ""}
                      ${rPct ? `<div class="vbar-real" data-dyn-h="${rPct}%"></div>` : ""}
                    </div>
                    <div class="vbar-lbl">${h.hour % 3 === 0 ? String(h.hour).padStart(2, "0") : "&nbsp;"}</div>
                  </div>`;
              }).join("")}
            </div>
          </div>
        </div>
      </div>
    </div>`;
}

function renderGenreAndStore(byGenre, byStore) {
  if (!byGenre.length && !byStore.length) return "";
  return `
    <div class="analytics-grid-2">
      <div class="card">
        <div class="card-title">По жанрам</div>
        ${byGenre.length ? byGenre.slice(0, 6).map((g) => {
          const mG = Math.max(1, byGenre[0].real_play_sec || 1);
          return `
            <div class="bar-row">
              <div class="bar-head"><span>${esc(g.genre)}</span><span>${fmtDur(g.real_play_sec)}</span></div>
              <div class="bar-track"><div class="bar-fill bar-fill-purple" data-dyn-w="${Math.round((g.real_play_sec / mG) * 100)}%"></div></div>
            </div>`;
        }).join("") : `<div class="u-c-text-muted">Обновите метаданные игр, чтобы появились жанры.</div>`}
      </div>
      <div class="card">
        <div class="card-title">По магазинам</div>
        ${byStore.map((s) => {
          const mS = Math.max(1, byStore[0].real_play_sec || 1);
          return `
            <div class="bar-row">
              <div class="bar-head"><span>${esc(storeLabel(s.store))}</span><span>${fmtDur(s.real_play_sec)}</span></div>
              <div class="bar-track"><div class="bar-fill bar-fill-accent" data-dyn-w="${Math.round((s.real_play_sec / mS) * 100)}%"></div></div>
            </div>`;
        }).join("")}
      </div>
    </div>`;
}

function renderAnalyticsSessions(sess, customStates) {
  return renderSessionsFeedCard({
    sessions: sess.list,
    scope: "global",
    initialLimit: 8,
    showProcess: true,
    customStates,
    slug: "",
  });
}

function renderDeathsAndAnnotations(da, byAnn) {
  return `
    <div class="analytics-grid-2 u-mb-16px">
      <div class="card">
        <div class="card-title">Смерти, возвраты и всплески</div>
        <div class="pill-grid u-mb-12px">
          <div class="mini-stat"><div class="k">Ср. выживание</div><div class="v">${da.avg_survival_sec ? fmtDur(da.avg_survival_sec) : "—"}</div></div>
          <div class="mini-stat"><div class="k">Ср. возврат после смерти</div><div class="v">${da.avg_recovery_sec ? fmtDur(da.avg_recovery_sec) : "—"}</div></div>
          <div class="mini-stat"><div class="k">Рекорд без смертей</div><div class="v">${fmtDur(da.longest_deathless_sec)}</div></div>
          <div class="mini-stat"><div class="k">Смертей в час</div><div class="v">${da.deaths_per_hour || 0}/ч</div></div>
        </div>
        ${(da.tilt_bursts && da.tilt_bursts.length) ? `
          <div class="u-fs-12px u-c-text-dim u-mb-6px u-fw-600">Всплески смертей («стены», 3+ за 15 мин):</div>
          ${da.tilt_bursts.slice(0, 5).map((b) => `
            <div class="detail-row">
              <span>${esc(b.day)} ${esc(b.time_range)}${b.label ? ` · <b>${esc(b.label)}</b>` : ""}</span>
              <span class="u-c-red u-fw-700">Смерти: ${b.count}</span>
            </div>`).join("")}` : `<div class="u-c-text-muted u-fs-12d5px">Всплесков смертей не зафиксировано.</div>`}
        ${(da.by_matched && da.by_matched.length) ? `
          <div class="u-fs-12px u-c-text-dim u-m-10px-0-4px u-fw-600">Сработавшие фразы OCR:</div>
          <div>${da.by_matched.map((p) => `<span class="badge-chip">${esc(p.phrase)} × ${p.count}</span>`).join("")}</div>` : ""}
      </div>

      <div class="card">
        <div class="card-title">Метки периодов — главы, боссы, этапы (${byAnn.length})</div>
        ${byAnn.length ? `
          <div class="u-maxh-320px u-ovy-auto">
            <table>
              <thead><tr><th>Метка</th><th>Игра</th><th>Чистая</th><th>Смерти</th></tr></thead>
              <tbody>
                ${orderAnnotationsTree(byAnn).map(({ ann: a, depth }) => `
                  <tr class="u-cur-pointer" title="Нажмите для детального просмотра метки" data-action="ann-detail-open" data-slug="" data-id="${esc(a.id)}" data-process="${esc(a.process || "")}">
                    <td class="${depth > 0 ? "ann-child-indent" : ""}">
                      ${depth > 0 ? `<span class="u-c-text-muted u-mr-4px">↳</span>` : ""}<b class="u-c-text-strong">${esc(a.label)}</b> <span class="u-c-accent u-fs-11px">↗</span>
                      ${a.active ? `<span class="ann-pill ann-pill-active">Активна</span>` : ""}
                      ${a.is_test ? `<span class="ann-pill ann-pill-test">Тест</span>` : ""}
                    </td>
                    <td class="u-fs-12px u-c-text-dim">${esc(gameTitleForProcess(a.process || ""))}</td>
                    <td class="u-c-green u-fw-600">${fmtDur(a.real_play_sec)}</td>
                    <td class="u-c-red">${a.deaths || 0}</td>
                  </tr>`).join("")}
              </tbody>
            </table>
          </div>` : `<div class="u-c-text-muted u-fs-12d5px">Меток за выбранный период нет.</div>`}
      </div>
    </div>`;
}

function renderRecentRecords(recentRecords, customStates) {
  if (!recentRecords.length) return "";
  return `
    <div class="card">
      <div class="card-title">Последние интервалы и события (${Math.min(recentRecords.length, 60)})</div>
      <div class="u-maxh-360px u-ovy-auto">
        <table>
          <thead><tr><th>Дата</th><th>Время</th><th>Игра</th><th>Состояние / Событие</th><th>Детали</th></tr></thead>
          <tbody>
            ${recentRecords.slice(0, 60).map((r) => `
              <tr>
                <td class="u-fs-12px u-c-text-dim">${esc(r.day || "")}</td>
                <td class="u-fs-12px u-c-text-dim">${esc(r.time_range || "")}</td>
                <td class="u-fs-12px u-c-text-dim">${esc(gameTitleForProcess(r.process || ""))}</td>
                <td><span class="u-fw-600" data-dyn-color="${esc(r.is_interval ? getStateColor(r.kind, customStates) : "var(--red)")}">${esc(r.is_interval ? getStateLabel(r.kind, customStates) : (r.kind || ""))}</span></td>
                <td class="u-fs-12d5px u-c-text-dim">${esc(r.detail || "")}</td>
              </tr>`).join("")}
          </tbody>
        </table>
      </div>
    </div>`;
}

async function renderGlobalAnalytics(container, silent = false) {
  if (!container) return;
  const reqId = ++STATE._renderReqId;
  const validSlugs = new Set(STATE.games.map((g) => g.meta.slug));
  STATE.analyticsSlugs = (STATE.analyticsSlugs || []).filter((s) => validSlugs.has(s));
  const dFrom = STATE.analyticsDays === -1 ? STATE.analyticsDateFrom : "";
  const dTo = STATE.analyticsDays === -1 ? STATE.analyticsDateTo : "";
  const slugsKey = (STATE.analyticsSlugs || []).slice().sort().join(",");
  const cacheKey = `global|${getAnalyticsCacheVer()}|${STATE.excludeTests ? 1 : 0}|${STATE.analyticsDays}|${dFrom}|${dTo}|${slugsKey}`;
  let data = !silent ? ANALYTICS_CACHE.get(cacheKey) : null;
  if (!data) {
    if (!silent && !container.querySelector(".kpi-grid-6")) {
      renderAnalyticsSkeleton(container, "Общая аналитика по библиотеке");
    }
    data = await callApi("get_analytics", [
      "",
      STATE.excludeTests,
      STATE.analyticsDays === -1 ? 0 : STATE.analyticsDays,
      STATE.analyticsSlugs,
      dFrom,
      dTo,
    ], { onError: silent ? null : showToast });
    if (reqId !== STATE._renderReqId) return;
    if (!data || !data.ok) {
      if (!silent) {
        container.innerHTML = renderErrorBanner((data && data.error) || "Не удалось загрузить аналитику.");
      }
      return;
    }
    ANALYTICS_CACHE.set(cacheKey, data);
  }

  const totals = data.totals || {};
  const eff = data.efficiency || {};
  const sess = data.sessions || {};
  const da = data.deaths_analytics || {};
  const habits = data.habits || {};
  const byGame = data.by_game || [];
  const byState = data.breakdown_sec || {};
  const byDayObj = data.by_day || {};
  const byGenre = data.by_genre || [];
  const byStore = data.by_store || [];
  const customStates = data.custom_states || [];
  const byAnn = data.by_annotation || [];
  const recentRecords = data.recent_records || [];

  container.innerHTML = [
    renderAnalyticsHeader(),
    renderAnalyticsKpiRow(totals, eff, sess, da, habits),
    renderRatingsAndShowcase(),
    renderPeriodSummaryCard(totals, sess, habits, da, byGame, dFrom, dTo),
    `<div id="nestedAnnCompHost"></div>`,
    renderHeatmapAndDaily(habits, byDayObj, dFrom, dTo),
    renderGameRankingAndStates(byGame, byState, eff, totals.launched_sec || 0, customStates),
    renderWeekdayAndHourly(habits),
    renderGenreAndStore(byGenre, byStore),
    renderAnalyticsSessions(sess, customStates),
    renderDeathsAndAnnotations(da, byAnn),
    renderRecentRecords(recentRecords, customStates),
  ].join("");
  loadNestedAnnotationsComparisonBlock();
}


let _nestedCompReqId = 0;

function _analyticsPeriodLabel(dFrom, dTo) {
  const days = Number(STATE.analyticsDays || 0);
  if (days === 7) return "Последние 7 дней";
  if (days === 30) return "Последние 30 дней";
  if (days === 90) return "Последние 90 дней";
  if (days === -1) {
    const f = dFrom ? fmtReleaseDate(dFrom) : "…";
    const t = dTo ? fmtReleaseDate(dTo) : "…";
    return `${f} — ${t}`;
  }
  return "Всё время";
}

function renderPeriodSummaryCard(totals, sess, habits, da, byGame, dFrom, dTo) {
  const totalPlay = Number((totals && totals.real_play_sec) || 0);
  const totalSessions = Number((sess && sess.count) || 0);
  const gamesList = Array.isArray(byGame) ? byGame : [];
  const activeGames = gamesList.filter((g) => Number(g.real_play_sec || g.launched_sec || 0) > 0);
  const gamesCount = activeGames.length;
  const activeDays = Number((habits && habits.active_days) || 0);
  const totalDeaths = Number((da && da.total) || 0);
  const periodLabel = _analyticsPeriodLabel(dFrom, dTo);

  const topGames = activeGames
    .slice()
    .sort((a, b) => Number(b.real_play_sec || 0) - Number(a.real_play_sec || 0))
    .slice(0, 5);

  const topHtml = topGames.map((g, idx) => {
    const playSec = Number(g.real_play_sec || 0);
    const pct = totalPlay > 0 ? Math.max(0, Math.min(100, Math.round((playSec / totalPlay) * 1000) / 10)) : 0;
    const deaths = Number(g.deaths || 0);
    const deathsHtml = deaths
      ? `<span class="u-c-red">· смертей: ${deaths}</span>`
      : `<span class="u-c-text-muted">· без смертей</span>`;
    const gName = g.title || g.name || g.slug || "Игра";
    return `
      <div class="period-top-row">
        <div class="period-top-head">
          <div class="period-top-left">
            <span class="period-top-rank">${idx + 1}</span>
            <span class="period-top-name" title="${esc(gName)}">${esc(gName)}</span>
          </div>
          <div class="period-top-stats">
            <strong class="u-c-green">${fmtDur(playSec)}</strong>
            <span>(${pct}%)</span>
            ${deathsHtml}
          </div>
        </div>
        <div class="period-top-bar">
          <div class="period-top-fill" data-dyn-w="${pct}%"></div>
        </div>
      </div>`;
  }).join("") || renderEmptyState({ title: "За выбранный период сессий нет", compact: true });

  return `
    <div class="card u-mb-16px">
      <div class="u-d-flex u-justify-space-between u-items-center u-gap-10px u-flex-wrap u-mb-12px">
        <div class="card-title u-m-0">Итоги периода: <span class="u-c-accent">${esc(periodLabel)}</span></div>
      </div>
      <div class="period-kpi-grid">
        <div class="period-kpi-tile">
          <span class="period-kpi-lbl">Чистая игра</span>
          <span class="period-kpi-val u-c-green">${fmtDur(totalPlay)}</span>
        </div>
        <div class="period-kpi-tile">
          <span class="period-kpi-lbl">Сессий</span>
          <span class="period-kpi-val">${totalSessions}</span>
        </div>
        <div class="period-kpi-tile">
          <span class="period-kpi-lbl">Игр</span>
          <span class="period-kpi-val">${gamesCount}</span>
        </div>
        <div class="period-kpi-tile">
          <span class="period-kpi-lbl">Активных дней</span>
          <span class="period-kpi-val u-c-accent">${activeDays}</span>
        </div>
        <div class="period-kpi-tile">
          <span class="period-kpi-lbl">Смертей</span>
          <span class="period-kpi-val ${totalDeaths ? "u-c-red" : ""}">${totalDeaths}</span>
        </div>
      </div>
      <div class="period-top-list">${topHtml}</div>
    </div>`;
}

async function loadNestedAnnotationsComparisonBlock() {
  const host = document.getElementById("nestedAnnCompHost");
  if (!host || (STATE.analyticsSlugs || []).length !== 1) return;
  const reqId = ++_nestedCompReqId;
  const slug = STATE.analyticsSlugs[0];
  const res = await callApi("get_nested_annotations_comparison", [slug], { silent: true });
  if (reqId !== _nestedCompReqId || !host.isConnected) return;
  if (!res || !res.ok || !(res.ranked || []).length) return;
  const rows = (res.ranked || []).slice(0, 10).map((r) => `
    <div class="u-d-flex u-justify-space-between u-items-center u-fs-12d5px">
      <span>${r.parent_title ? `<span class="u-c-text-muted">${esc(r.parent_title)} / </span>` : ""}<strong>${esc(r.title)}</strong></span>
      <span class="u-c-text-dim">${fmtDur(r.play_sec)} · попыток: ${r.attempts} · смертей: ${r.deaths} (${r.deaths_per_hour}/ч)</span>
    </div>`).join("");
  host.innerHTML = `
    <div class="card u-mb-16px">
      <div class="card-title u-mb-10px">Сравнение вложенных меток (попытки и смерти)</div>
      <div class="u-d-flex u-flex-column u-gap-6px">${rows}</div>
    </div>
  `;
}

async function refreshGlobalAnalyticsOnly() {
  const main = document.getElementById("mainContent");
  if (!main) return;
  await withPreservedScroll(() => renderGlobalAnalytics(main, true));
}

function onAnalyticsGameSearch(val) {
  STATE.analyticsGameSearch = val || "";
  const q = STATE.analyticsGameSearch.trim().toLowerCase();
  const list = document.getElementById("analyticsGameList");
  if (!list) return;
  list.querySelectorAll(".multi-dd-item").forEach((el) => {
    const t = el.getAttribute("data-title") || "";
    setHidden(el, !(!q || t.includes(q)));
  });
}

function toggleAnalyticsGamePicker(e) {
  if (e) e.stopPropagation();
  STATE.analyticsPickerOpen = !STATE.analyticsPickerOpen;
  const m = document.getElementById("analyticsGameMenu");
  if (m) m.classList.toggle("open", STATE.analyticsPickerOpen);
}

function closeAnalyticsGamePicker() {
  STATE.analyticsPickerOpen = false;
  const m = document.getElementById("analyticsGameMenu");
  if (m) m.classList.remove("open");
}

function selectAllAnalyticsGames() {
  STATE.analyticsSlugs = [];
  STATE.analyticsPickerOpen = false;
  APP_HOOKS.renderMain();
}

function toggleAnalyticsSlug(slug, checked) {
  const set = new Set(STATE.analyticsSlugs || []);
  if (checked) set.add(slug);
  else set.delete(slug);
  STATE.analyticsSlugs = [...set];
  APP_HOOKS.renderMain();
}

function registerAnalyticsActions(reg) {
  reg.onClick("analytics-picker-toggle", (_el, e) => toggleAnalyticsGamePicker(e));
  reg.onClick("analytics-picker-close", () => closeAnalyticsGamePicker());
  reg.onClick("analytics-select-all", () => selectAllAnalyticsGames());
  reg.onInput("analytics-game-search", (el) => onAnalyticsGameSearch(el.value));
  reg.onChange("analytics-slug-toggle", (el) => toggleAnalyticsSlug(el.dataset.slug, el.checked));
  reg.onClick("analytics-slug-remove", (el) => toggleAnalyticsSlug(el.dataset.slug, false));
  reg.onChange("analytics-exclude-tests", (el) => {
    STATE.excludeTests = el.checked;
    refreshGlobalAnalyticsOnly();
  });
}

export {
  closeAnalyticsGamePicker,
  refreshGlobalAnalyticsOnly,
  registerAnalyticsActions,
  renderGlobalAnalytics,
};

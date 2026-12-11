/**
 * Слой 3 (Feature): глобальная аналитика библиотеки (фильтры игр и периода,
 * KPI, оценки/прохождения, heatmap, графики по дням/дням недели/часам,
 * рейтинг игр, состояния, жанры/магазины, сессии, смерти, метки и записи).
 */

import { callApi } from "./api.js";
import {
  esc,
  fmtDur,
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
  renderSessionStripHtml,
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
    if (n === 0) return "Все игры ▾";
    if (n === 1) {
      const found = STATE.games.find((x) => x.meta.slug === STATE.analyticsSlugs[0]);
      return `${esc(found ? found.meta.title : "1 игра")} ▾`;
    }
    return `Выбрано игр: ${n} ▾`;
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
        <label class="multi-dd-item${hide ? " u-hidden" : ""}" data-title="${esc(titleLow)}">
          <span class="csp-u150">
            <input class="csp-u151" type="checkbox" ${isSel ? "checked" : ""} data-change="analytics-slug-toggle" data-slug="${esc(sl)}" />
            <span class="csp-u6">${esc(g.meta.title)}</span>
          </span>
          <span class="csp-u152">${rSec ? fmtDur(rSec) : "—"}</span>
        </label>`;
    }).join("")
    : `<div class="csp-u153">В библиотеке пока нет игр</div>`;

  const chipsHtml = STATE.analyticsSlugs.length
    ? `
      <div class="filter-chips">
        ${STATE.analyticsSlugs.map((sl) => {
          const found = STATE.games.find((x) => x.meta.slug === sl);
          return `<span class="filter-chip">${esc(found ? found.meta.title : sl)} <button title="Убрать" data-action="analytics-slug-remove" data-slug="${esc(sl)}">✕</button></span>`;
        }).join("")}
        <button class="btn csp-u53" data-action="analytics-select-all">Сбросить (все игры)</button>
      </div>`
    : "";

  return `
    <div class="analytics-header-row${STATE.analyticsSlugs.length ? " is-compact" : ""}">
      <h2 class="csp-u154">Общая аналитика по библиотеке</h2>
      <div class="csp-u155">
        <div class="multi-dd" data-stop-prop="1">
          <button class="btn" data-action="analytics-picker-toggle" data-stop-prop="1">${pickerLabel}</button>
          <div id="analyticsGameMenu" class="multi-dd-menu ${STATE.analyticsPickerOpen ? "open" : ""}" data-stop-prop="1">
            <div class="multi-dd-head">
              <button class="btn csp-u156" data-action="analytics-select-all">Все игры</button>
              <button class="btn csp-u156" data-action="analytics-picker-close">Готово</button>
            </div>
            <div class="csp-u157">
              <input id="analyticsGameSearch" class="analytics-search-inp" type="text" placeholder="Поиск игры..." value="${esc(STATE.analyticsGameSearch || "")}" data-input="analytics-game-search" data-stop-prop="1" />
            </div>
            <div id="analyticsGameList" class="multi-dd-list">${gameItemsHtml}</div>
          </div>
        </div>
        <label class="check-row">
          <input type="checkbox" ${STATE.excludeTests ? "checked" : ""} data-change="analytics-exclude-tests" />
          Скрыть тесты
        </label>
        <select class="csp-u158" data-change="period-select" data-target="analytics">
          <option value="0" ${STATE.analyticsDays === 0 ? "selected" : ""}>Всё время</option>
          <option value="7" ${STATE.analyticsDays === 7 ? "selected" : ""}>Последние 7 дней</option>
          <option value="30" ${STATE.analyticsDays === 30 ? "selected" : ""}>Последние 30 дней</option>
          <option value="90" ${STATE.analyticsDays === 90 ? "selected" : ""}>Последние 90 дней</option>
          <option value="-1" ${STATE.analyticsDays === -1 ? "selected" : ""}>Произвольный период</option>
        </select>
        ${STATE.analyticsDays === -1 ? `
          <div class="csp-u159">
            <span class="csp-u3">с</span>
            <input type="date" class="date-range-input" value="${esc(STATE.analyticsDateFrom)}" data-change="period-date" data-which="from" data-target="analytics" />
            <span class="csp-u3">по</span>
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
        <div class="kpi-val csp-u160">${fmtDur(totals.real_play_sec || 0)}</div>
        <div class="kpi-sub">Ср. день: ${fmtDur(habits.avg_day_real_sec)}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-lbl">Всего запущено</div>
        <div class="kpi-val">${fmtDur(totals.launched_sec || 0)}</div>
        <div class="kpi-sub">В фокусе: ${eff.focus_pct || 0}%</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-lbl">Чистый геймплей</div>
        <div class="kpi-val csp-u161">${eff.real_pct || 0}%</div>
        <div class="kpi-sub">От фокуса: ${eff.real_of_focused_pct || 0}%</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-lbl">Сессии (${sess.count || 0})</div>
        <div class="kpi-val">${fmtDur(sess.avg_real_sec)}</div>
        <div class="kpi-sub">Медиана: ${fmtDur(sess.median_real_sec)} · Макс: ${fmtDur(sess.longest_real_sec)}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-lbl">Смерти</div>
        <div class="kpi-val csp-u162">${da.total || 0}</div>
        <div class="kpi-sub">${da.deaths_per_hour || 0}/ч · Рекорд: ${fmtDur(da.longest_deathless_sec)}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-lbl">Серия дней (стрик)</div>
        <div class="kpi-val csp-u163">${habits.current_streak_days || 0} дн</div>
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
        <div class="csp-u164">
          <div class="mini-stat">
            <div class="k">Пройдено игр</div>
            <div class="v csp-u160">${completedGames.length} <span class="csp-u165">из ${scopeGames.length} (${completedPct}%)</span></div>
          </div>
          <div class="mini-stat">
            <div class="k">Средняя оценка</div>
            <div class="v csp-u163">${avgRating != null ? avgRating.toFixed(1) + " / 10" : "—"} <span class="csp-u165">(${ratedGames.length} оц.)</span></div>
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
          <div class="csp-u166">
            ${ratingBuckets.map((b) => `
              <div class="bar-row csp-u167">
                <div class="bar-head"><span>${esc(b.label)}</span><span><b>${b.count}</b></span></div>
                <div class="bar-track"><div class="bar-fill" data-dyn-w="${Math.round((b.count / maxBucketCnt) * 100)}%" data-dyn-bg="${esc(b.color)}"></div></div>
              </div>`).join("")}
          </div>
          <div class="csp-u168">
            ${bestRated ? `<div>Высшая оценка: <b class="csp-u160">${esc(bestRated.meta.title)}</b> (${Number(bestRated.meta.rating).toFixed(1)})</div>` : ""}
            ${worstRated ? `<div>Низшая оценка: <b class="csp-u162">${esc(worstRated.meta.title)}</b> (${Number(worstRated.meta.rating).toFixed(1)})</div>` : ""}
          </div>
        ` : `<div class="csp-u169">Пока нет оценённых игр — поставьте оценку во вкладке «Обзор» любой игры.</div>`}
      </div>

      <div class="card">
        <div class="card-title">Список оценённых и пройденных (${reviewShowcaseGames.length})</div>
        ${reviewShowcaseGames.length ? `
          <div class="csp-u170">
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
                    <tr class="csp-u171" data-action="game-select" data-slug="${esc(m.slug)}" title="Открыть карточку игры">
                      <td><b class="csp-u83">${esc(m.title)}</b></td>
                      <td>${m.completed ? `<span class="csp-u172">Пройдена</span>` : `<span class="csp-u173">В процессе</span>`}</td>
                      <td>${(m.rating != null && Number(m.rating) > 0) ? `<span class="rating-badge ${ratingColorClass(m.rating)} csp-u174">${Number(m.rating).toFixed(1)}</span>` : "—"}</td>
                      <td>${(t.real_play_sec || 0) > 0 ? fmtDur(t.real_play_sec) : "—"}</td>
                      <td class="csp-u175" title="${esc(rev)}">${revShort ? esc(revShort) : "—"}</td>
                    </tr>`;
                }).join("")}
              </tbody>
            </table>
          </div>
        ` : `<div class="csp-u169">Отмечайте игры пройденными или ставьте оценки, чтобы они появились здесь.</div>`}
      </div>
    </div>`;
}

function renderHeatmapAndDaily(habits, byDayObj, dFrom, dTo) {
  const hm = habits.heatmap || [];
  const { dayKeys, spanDays } = buildDayAxis(dFrom, dTo);
  const hasAnyDayData = dayKeys.some((k) => byDayObj[k] && (byDayObj[k].launched_sec > 0 || byDayObj[k].real_play_sec > 0));
  const maxDayVal = Math.max(60, ...dayKeys.map((k) => (byDayObj[k] ? byDayObj[k].launched_sec || 0 : 0)));

  return `
    <div class="analytics-grid-2">
      <div class="card">
        <div class="csp-u50">
          <div class="card-title csp-u24">Календарь активности (90 дней)</div>
          ${habits.best_day ? `<span class="csp-u176">Рекорд: ${esc(habits.best_day.day)} (${fmtDur(habits.best_day.real_play_sec)})</span>` : ""}
        </div>
        <div class="heatmap-wrap">
          ${hm.map((c) => `<div class="hm-cell ${c.level ? "hm-l" + c.level : ""}" title="${esc(c.day)}: ${fmtDur(c.real_play_sec)}${c.deaths ? ", Смерти: " + c.deaths : ""}"></div>`).join("")}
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
          </div>` : `<div class="csp-u177">Нет данных за последние ${spanDays} дней.</div>`}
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
                <span><b>${esc(row.title || row.process)}</b> <span class="csp-u178">(${gEff}% КПД)</span></span>
                <span><b class="csp-u160">${fmtDur(row.real_play_sec)}</b> / ${fmtDur(row.launched_sec)} · Смерти: ${row.deaths}</span>
              </div>
              <div class="bar-track"><div class="bar-fill" data-dyn-w="${Math.round(((row.real_play_sec || 0) / maxRealGame) * 100)}%"></div></div>
            </div>`;
        }).join("") : `<div class="csp-u177">Пока нет записанных сессий.</div>`}
      </div>

      <div class="card">
        <div class="card-title">Распределение по состояниям и «утечки»</div>
        <div class="pill-grid csp-u12">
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
        }).join("") : `<div class="csp-u177">Обновите метаданные игр, чтобы появились жанры.</div>`}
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
  if (!sess.list || !sess.list.length) return "";
  return `
    <div class="card csp-u179">
      <div class="csp-u180">
        <div class="card-title csp-u24">Ленты сессий <span class="csp-u181">(нажмите на сессию для деталей)</span></div>
        ${sess.list.length > 8 ? `<button class="btn csp-u182" data-action="sessions-toggle-all" data-scope="global">Показать все (${sess.list.length})</button>` : ""}
      </div>
      ${sess.list.slice(0, 8).map((s) => renderSessionStripHtml(s, true, customStates, { slug: "" })).join("")}
      ${sess.list.length > 8 ? `<div id="moreSessions_global" data-dyn-display="none">${sess.list.slice(8).map((s) => renderSessionStripHtml(s, true, customStates, { slug: "" })).join("")}</div>` : ""}
    </div>`;
}

function renderDeathsAndAnnotations(da, byAnn) {
  return `
    <div class="analytics-grid-2 csp-u179">
      <div class="card">
        <div class="card-title">Смерти, возвраты и всплески</div>
        <div class="pill-grid csp-u12">
          <div class="mini-stat"><div class="k">Ср. выживание</div><div class="v">${da.avg_survival_sec ? fmtDur(da.avg_survival_sec) : "—"}</div></div>
          <div class="mini-stat"><div class="k">Ср. возврат после смерти</div><div class="v">${da.avg_recovery_sec ? fmtDur(da.avg_recovery_sec) : "—"}</div></div>
          <div class="mini-stat"><div class="k">Рекорд без смертей</div><div class="v">${fmtDur(da.longest_deathless_sec)}</div></div>
          <div class="mini-stat"><div class="k">Смертей в час</div><div class="v">${da.deaths_per_hour || 0}/ч</div></div>
        </div>
        ${(da.tilt_bursts && da.tilt_bursts.length) ? `
          <div class="csp-u183">Всплески смертей («стены», 3+ за 15 мин):</div>
          ${da.tilt_bursts.slice(0, 5).map((b) => `
            <div class="detail-row">
              <span>${esc(b.day)} ${esc(b.time_range)}${b.label ? ` · <b>${esc(b.label)}</b>` : ""}</span>
              <span class="csp-u184">Смерти: ${b.count}</span>
            </div>`).join("")}` : `<div class="csp-u185">Всплесков смертей не зафиксировано.</div>`}
        ${(da.by_matched && da.by_matched.length) ? `
          <div class="csp-u186">Сработавшие фразы OCR:</div>
          <div>${da.by_matched.map((p) => `<span class="badge-chip">${esc(p.phrase)} × ${p.count}</span>`).join("")}</div>` : ""}
      </div>

      <div class="card">
        <div class="card-title">Метки периодов — главы, боссы, этапы (${byAnn.length})</div>
        ${byAnn.length ? `
          <div class="csp-u187">
            <table>
              <thead><tr><th>Метка</th><th>Игра</th><th>Чистая</th><th>Смерти</th></tr></thead>
              <tbody>
                ${orderAnnotationsTree(byAnn).map(({ ann: a, depth }) => `
                  <tr class="csp-u171" title="Нажмите для детального просмотра метки" data-action="ann-detail-open" data-slug="" data-id="${esc(a.id)}" data-process="${esc(a.process || "")}">
                    <td class="${depth > 0 ? "ann-child-indent" : ""}">
                      ${depth > 0 ? `<span class="csp-u188">↳</span>` : ""}<b class="csp-u83">${esc(a.label)}</b> <span class="csp-u189">↗</span>
                      ${a.active ? `<span class="ann-pill ann-pill-active">Активна</span>` : ""}
                      ${a.is_test ? `<span class="ann-pill ann-pill-test">Тест</span>` : ""}
                    </td>
                    <td class="csp-u3">${esc(gameTitleForProcess(a.process || ""))}</td>
                    <td class="csp-u190">${fmtDur(a.real_play_sec)}</td>
                    <td class="csp-u162">${a.deaths || 0}</td>
                  </tr>`).join("")}
              </tbody>
            </table>
          </div>` : `<div class="csp-u185">Меток за выбранный период нет.</div>`}
      </div>
    </div>`;
}

function renderRecentRecords(recentRecords, customStates) {
  if (!recentRecords.length) return "";
  return `
    <div class="card">
      <div class="card-title">Последние интервалы и события (${Math.min(recentRecords.length, 60)})</div>
      <div class="csp-u191">
        <table>
          <thead><tr><th>Дата</th><th>Время</th><th>Игра</th><th>Состояние / Событие</th><th>Детали</th></tr></thead>
          <tbody>
            ${recentRecords.slice(0, 60).map((r) => `
              <tr>
                <td class="csp-u3">${esc(r.day || "")}</td>
                <td class="csp-u3">${esc(r.time_range || "")}</td>
                <td class="csp-u3">${esc(gameTitleForProcess(r.process || ""))}</td>
                <td><span class="u-fw-600" data-dyn-color="${esc(r.is_interval ? getStateColor(r.kind, customStates) : "var(--red)")}">${esc(r.is_interval ? getStateLabel(r.kind, customStates) : (r.kind || ""))}</span></td>
                <td class="csp-u28">${esc(r.detail || "")}</td>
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
    ]);
    if (reqId !== STATE._renderReqId || !data) return;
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
    renderHeatmapAndDaily(habits, byDayObj, dFrom, dTo),
    renderGameRankingAndStates(byGame, byState, eff, totals.launched_sec || 0, customStates),
    renderWeekdayAndHourly(habits),
    renderGenreAndStore(byGenre, byStore),
    renderAnalyticsSessions(sess, customStates),
    renderDeathsAndAnnotations(da, byAnn),
    renderRecentRecords(recentRecords, customStates),
  ].join("");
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
    el.style.display = (!q || t.includes(q)) ? "flex" : "none";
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
  onAnalyticsGameSearch,
  refreshGlobalAnalyticsOnly,
  registerAnalyticsActions,
  renderGlobalAnalytics,
  selectAllAnalyticsGames,
  toggleAnalyticsGamePicker,
  toggleAnalyticsSlug,
};

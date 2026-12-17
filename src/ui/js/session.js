/**
 * Слой 3 (Feature): вкладка «Обзор», экран «Текущая сессия»,
 * запуск/закрытие игры, избранное, завершённость, рейтинг/отзыв и время магазина.
 */

import { callApi } from "./api.js";
import { esc, fmtDur, fmtReleaseDate, ratingColorClass, storeLabel, trackingToggleState } from "./utils.js";
import {
  APP_HOOKS,
  LAUNCHING_SLUGS,
  STATE,
  currentGame,
  getStateColor,
  getStateLabel,
  isGameLaunching,
} from "./state.js";
import {
  appConfirm,
  closeModal,
  openModal,
  renderSessionStripHtml,
  showToast,
} from "./ui_primitives.js";

function renderOverviewSubtab(container, g) {
  const m = g.meta;
  const t = g.totals || { launched_sec: 0, real_play_sec: 0, deaths: 0 };
  const pct = t.launched_sec > 0 ? Math.round((t.real_play_sec / t.launched_sec) * 100) : 0;

  container.innerHTML = `
    <div class="overview-grid" data-ov-slug="${esc(m.slug)}">
      <div class="card">
        <div class="card-title">Активность</div>
        <div class="activity-row">
          <div class="act-icon u-c-green"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><polyline points="22 12 18 12 15 21 9 3 6 12 2 12"/></svg></div>
          <div>
            <div class="act-label">Реальное игровое время</div>
            <div class="act-sub" id="ovRealPlaySub">${fmtDur(t.real_play_sec)} (${pct}% от запущенного, без пауз/меню/AFK)</div>
          </div>
        </div>
        <div class="activity-row">
          <div class="act-icon u-c-accent"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><polyline points="12 7 12 12 15 14"/></svg></div>
          <div>
            <div class="act-label">Всего в игре (запущено)</div>
            <div class="act-sub" id="ovLaunchedSub">${fmtDur(t.launched_sec)}</div>
          </div>
        </div>
        <div class="activity-row u-justify-space-between">
          <div class="u-d-flex u-items-center u-gap-14px u-minw-0">
            <div class="act-icon u-c-purple"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M6 2 3 6v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V6l-3-4z"/><line x1="3" y1="6" x2="21" y2="6"/><path d="M16 10a4 4 0 0 1-8 0"/></svg></div>
            <div class="u-minw-0">
              <div class="act-label">Время в магазине (${esc(storeLabel(m.store))})</div>
              <div class="act-sub" id="ovStoreTimeSub">${((t.store_playtime_sec || m.store_playtime_sec) > 0) ? fmtDur(t.store_playtime_sec || m.store_playtime_sec) : "Не подтянуто — можно указать вручную"}</div>
            </div>
          </div>
          <button class="btn u-h-28px u-p-0-10px u-fs-12px u-shrink-0" data-action="store-time-open">${((t.store_playtime_sec || m.store_playtime_sec) > 0) ? "Изменить" : "Указать"}</button>
        </div>
        <div class="activity-row">
          <div class="act-icon u-c-red"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="11" r="7"/><path d="M9 18v3h6v-3"/><circle cx="9.5" cy="10.5" r="1" fill="currentColor"/><circle cx="14.5" cy="10.5" r="1" fill="currentColor"/></svg></div>
          <div>
            <div class="act-label">Смерти</div>
            <div class="act-sub" id="ovDeathsSub">${t.deaths || 0}</div>
          </div>
        </div>
        <div class="activity-row">
          <div class="act-icon u-c-amber"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="18" rx="2"/><line x1="16" y1="2" x2="16" y2="6"/><line x1="8" y1="2" x2="8" y2="6"/><line x1="3" y1="10" x2="21" y2="10"/></svg></div>
          <div>
            <div class="act-label">Последний запуск</div>
            <div class="act-sub">${m.last_played ? esc(m.last_played.replace("T", " ")) : "Ещё не запускалась через лаунчер"}</div>
          </div>
        </div>
      </div>

      <div class="card">
        <div class="card-title">Детали</div>
        <div class="detail-row"><span class="detail-k">Магазин</span><span class="detail-v">${esc(storeLabel(m.store))}</span></div>
        <div class="detail-row"><span class="detail-k">Процесс</span><span class="detail-v u-ff-consolas-monospace">${esc(m.process_name)}</span></div>
        <div class="detail-row"><span class="detail-k">Разработчик</span><span class="detail-v">${esc(m.developer || "—")}</span></div>
        <div class="detail-row"><span class="detail-k">Дата выхода</span><span class="detail-v">${esc(fmtReleaseDate(m.release_date))}</span></div>
        <div class="detail-row"><span class="detail-k">Прохождение (HLTB)</span><span class="detail-v">${(() => {
          const parts = [];
          if (m.hltb_main_hours) parts.push(`Сюжет: ${m.hltb_main_hours}ч`);
          if (m.hltb_extra_hours) parts.push(`+Доп: ${m.hltb_extra_hours}ч`);
          if (m.hltb_complete_hours) parts.push(`100%: ${m.hltb_complete_hours}ч`);
          return parts.length ? parts.join(" · ") : "—";
        })()}</span></div>
        <div class="detail-row"><span class="detail-k">Папка профиля</span><span class="detail-v u-ff-consolas-monospace">games/${esc(m.slug)}/</span></div>
        ${m.description ? `<div class="desc-text">${esc(m.description)}</div>` : ""}
      </div>
    </div>
    <div class="card review-card">
      <div class="review-head">
        <div class="review-badges">
          <div class="card-title u-m-0">Моя оценка и отзыв</div>
          ${(m.rating != null && m.rating > 0)
            ? `<span class="rating-badge ${ratingColorClass(m.rating)}">${Number(m.rating).toFixed(1)}<span class="u-fs-11d5px u-op-0d75 u-fw-500">/10</span></span>`
            : `<span class="rating-badge rating-badge-none">Без оценки</span>`}
          ${m.completed ? `<span class="completed-badge"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>Завершена</span>` : ""}
        </div>
        <button class="btn u-h-30px u-p-0-12px u-fs-12d5px" data-action="review-open">${(m.rating != null || (m.review && m.review.trim())) ? "Изменить" : "Оценить и написать отзыв"}</button>
      </div>
      ${(m.review && m.review.trim())
        ? `<div class="review-body">${esc(m.review)}</div>`
        : `<div class="review-empty">Отзыв ещё не добавлен. Можно поставить оценку от 0.1 до 10.0, написать впечатления и отметить игру как завершённую.</div>`}
    </div>
  `;
}

function renderCurrentSessionView(container) {
  const hiddenSlugs = new Set((STATE.games || []).filter((g) => g.meta && g.meta.hidden).map((g) => g.meta.slug));
  const sessions = (STATE.liveSessions || []).filter((s) => !hiddenSlugs.has(s.slug));
  const activeLabels = (STATE.activeLabels || []).filter((a) => !hiddenSlugs.has(a.slug));
  const visibleGames = (STATE.games || []).filter((g) => !(g.meta && g.meta.hidden));
  const gameOpts = visibleGames.map((g) => (
    `<option value="${esc(g.meta.slug)}" ${g.meta.slug === STATE.selectedSlug ? "selected" : ""}>${esc(g.meta.title)}</option>`
  )).join("");
  const track = trackingToggleState(STATE.platform, STATE.trackingToggleLabel);

  const activeParentOpts = activeLabels.map((a) => (
    `<option value="${esc(a.id)}">${esc(a.label)} (${esc(a.game_title)})</option>`
  )).join("");

  const sessionsHtml = sessions.length ? sessions.map((s) => {
    const stCol = getStateColor(s.state, s.custom_states);
    const stLbl = getStateLabel(s.state, s.custom_states);
    const byState = s.breakdown_sec || {};
    const maxSt = Math.max(1, ...Object.values(byState));
    const recentIvs = s.recent_intervals || [];
    const sessStrip = renderSessionStripHtml({
      day: s.is_running ? "Сейчас" : "Сессия",
      start: s.started_at,
      end: "",
      launched_sec: s.launched_sec,
      real_play_sec: s.real_play_sec,
      deaths: s.deaths,
      segments: s.segments || [],
      death_offsets_pct: [],
    }, false, s.custom_states);

    return `
      <div class="session-hero-card">
        <div class="u-d-flex u-justify-space-between u-items-center u-gap-12px u-flex-wrap u-mb-14px">
          <div class="u-d-flex u-items-center u-gap-10px u-flex-wrap">
            <h2 class="u-fs-20px u-fw-600">${esc(s.title)}</h2>
            <span class="badge-chip live-state-badge" data-dyn-border="${esc(stCol)}" data-dyn-color="${esc(stCol)}">
              <span class="state-dot-7" data-dyn-bg="${esc(stCol)}"></span>${esc(stLbl)} · ${fmtDur(s.current_interval_sec)}
            </span>
            ${s.activity_label ? `<span class="ann-pill ann-pill-seg">${esc(s.activity_label)}</span>` : ""}
            <span class="u-fs-12px u-c-text-muted">Старт: ${esc((s.started_at || "").replace("T", " ").slice(0, 19))}</span>
          </div>
          <div class="u-d-flex u-gap-8px">
            <button class="btn" data-action="sess-open-game" data-slug="${esc(s.slug)}">Открыть игру</button>
            ${s.is_running ? `<button class="btn btn-danger" data-action="sess-close-game" data-slug="${esc(s.slug)}">Закрыть игру</button>` : ""}
          </div>
        </div>

        <div class="kpi-grid u-mb-14px u-grid-cols-repeat-3-1fr">
          <div class="kpi-card">
            <div class="kpi-label">Чистая игра (сессия)</div>
            <div class="kpi-val u-c-green">${fmtDur(s.real_play_sec)}</div>
            <div class="kpi-sub">Эффективность: ${s.efficiency_pct || 0}%</div>
          </div>
          <div class="kpi-card">
            <div class="kpi-label">Запущено / В фокусе</div>
            <div class="kpi-val">${fmtDur(s.launched_sec)}</div>
            <div class="kpi-sub">В фокусе: ${fmtDur(s.focused_sec)}</div>
          </div>
          <div class="kpi-card">
            <div class="u-d-flex u-justify-space-between u-items-center u-gap-6px">
              <div class="kpi-label">Смерти в сессии</div>
              <button class="btn u-h-22px u-p-0-8px u-fs-11px" data-action="death-open" data-slug="${esc(s.slug)}" data-session-id="${esc(s.session_id || "")}">+ Смерть</button>
            </div>
            <div class="kpi-val u-c-red">${s.deaths || 0}</div>
            <div class="kpi-sub">${(s.death_events && s.death_events.length) ? "Последняя: " + esc((s.death_events[s.death_events.length - 1].at || "").slice(11, 19)) : "Без смертей"}</div>
          </div>
        </div>

        <div class="u-mb-14px">${sessStrip}</div>

        <div class="analytics-grid-2">
          <div class="card">
            <div class="card-title">Состояния в этой сессии</div>
            ${Object.keys(byState).length ? Object.entries(byState).sort((a, b) => b[1] - a[1]).map(([st, sec]) => `
              <div class="bar-row">
                <div class="bar-head"><span>${esc(getStateLabel(st, s.custom_states))}</span><span>${fmtDur(sec)} (${s.launched_sec ? Math.round(sec / s.launched_sec * 100) : 0}%)</span></div>
                <div class="bar-track"><div class="bar-fill" data-dyn-w="${Math.round(sec / maxSt * 100)}%" data-dyn-bg="${esc(getStateColor(st, s.custom_states))}"></div></div>
              </div>`).join("") : `<div class="u-c-text-muted">Ожидание данных...</div>`}
          </div>
          <div class="card">
            <div class="card-title">Последние интервалы сессии</div>
            ${recentIvs.length ? `
              <table>
                <thead><tr><th>Время</th><th>Состояние</th><th>Длительность</th></tr></thead>
                <tbody>
                  ${recentIvs.map((iv) => `
                    <tr>
                      <td class="u-fs-12px u-c-text-dim">${esc((iv.start || "").slice(11, 19))}–${esc((iv.end || "").slice(11, 19))}</td>
                      <td><span class="u-fw-600" data-dyn-color="${esc(getStateColor(iv.state, s.custom_states))}">${esc(getStateLabel(iv.state, s.custom_states))}</span></td>
                      <td>${fmtDur(iv.duration_sec)}</td>
                    </tr>`).join("")}
                </tbody>
              </table>` : `<div class="u-c-text-muted">Интервалы появятся после смены состояния или чекпоинта.</div>`}
          </div>
        </div>
      </div>
    `;
  }).join("") : `
    <div class="card u-ta-center u-p-36px-20px u-mb-16px">
      <h3 class="u-fs-17px u-fw-600 u-mb-8px">Сейчас ни одна игра не запущена</h3>
      <p class="u-c-text-dim u-maxw-440px u-m-0-auto-16px">Запустите игру из библиотеки или включите ручной трекинг — здесь появится живая статистика текущей сессии.</p>
      <div class="u-d-flex u-justify-center u-gap-10px">
        <button class="btn btn-primary" data-action="tracking-toggle"${track.canTrack ? "" : " disabled"}${track.title ? ` title="${esc(track.title)}"` : ""}>${esc(track.label)}</button>
        <button class="btn" data-action="nav-set" data-nav="games">Перейти к играм</button>
      </div>
    </div>
  `;

  const activeLabelsHtml = activeLabels.length ? `
    <table>
      <thead><tr><th>Метка</th><th>Игра</th><th>Идёт</th><th>Отрезки</th><th></th></tr></thead>
      <tbody>
        ${activeLabels.map((a) => `
          <tr>
            <td>
              <b>${esc(a.label)}</b>
              ${a.is_running
                ? `<span class="ann-pill ann-pill-active">Активна</span>`
                : `<span class="ann-pill u-bg-rgba-255-255-255-d07 u-c-text-dim">Ожидание игры</span>`}
              ${a.is_test ? `<span class="ann-pill ann-pill-test">Тест</span>` : ""}
            </td>
            <td class="u-c-text-dim">${esc(a.game_title)}</td>
            <td class="u-fw-600 ${a.is_running ? "u-c-green" : "u-c-text-dim"}">${fmtDur(a.elapsed_sec)}</td>
            <td class="u-c-text-dim">${a.segments_count || 1}</td>
            <td class="u-ta-right u-ws-nowrap">
              <button class="btn u-h-26px u-p-0-9px u-fs-11d5px" data-action="sess-ann-prefill-child" data-slug="${esc(a.slug)}" data-id="${esc(a.id)}">Вложить</button>
              <button class="btn btn-danger u-h-26px u-p-0-9px u-fs-11d5px" data-action="ann-stop" data-slug="${esc(a.slug)}" data-id="${esc(a.id)}">Завершить</button>
            </td>
          </tr>`).join("")}
      </tbody>
    </table>` : `<div class="u-c-text-muted u-fs-12d5px">Нет активных меток. Запущенные метки сохраняются на диске и не обрываются при закрытии игры или лаунчера.</div>`;

  container.innerHTML = `
    <div class="u-p-24px-28px u-w-100pct">
      <div class="u-d-flex u-justify-space-between u-items-center u-mb-16px">
        <div>
          <h1 class="u-fs-22px u-fw-600">Текущая сессия</h1>
          <div class="u-fs-12d5px u-c-text-dim">Живой мониторинг активных игр и текущих меток</div>
        </div>
      </div>

      ${sessionsHtml}

      <div class="card">
        <div class="card-title">Активные метки (${activeLabels.length})</div>
        <div class="ann-quick-bar">
          <select class="u-minw-160px" id="sessMarkGame">${gameOpts}</select>
          <input class="u-flex-1 u-minw-180px" id="sessMarkLabel" type="text" placeholder="Новая метка (например: Глава 1, Босс)..." />
          <select class="u-minw-160px" id="sessMarkParent">
            <option value="">Без родителя</option>
            ${activeParentOpts}
          </select>
          <label class="check-row u-fs-12px"><input id="sessMarkTest" type="checkbox" /> Тест</label>
          <button class="btn btn-primary u-h-31px u-p-0-12px u-fs-12d5px" data-action="sess-ann-start">Начать метку</button>
        </div>
        ${activeLabelsHtml}
      </div>
    </div>
  `;
}

function syncPlayStopButton(g) {
  const psBtn = document.getElementById("playStopBtn");
  if (!psBtn || !g || !g.meta) return;
  const slug = g.meta.slug;
  if (g.is_running) {
    delete LAUNCHING_SLUGS[slug];
    psBtn.disabled = false;
    psBtn.className = "btn btn-danger btn-play";
    psBtn.textContent = "Закрыть";
    psBtn.title = "";
    psBtn.dataset.action = "game-close";
  } else if (isGameLaunching(slug)) {
    psBtn.disabled = true;
    psBtn.className = "btn btn-play btn-launching";
    psBtn.innerHTML = `<span class="btn-spin"></span><span>Запускается…</span>`;
    delete psBtn.dataset.action;
  } else if (g.is_installed === false) {
    if (g.meta && g.meta.launch_uri) {
      psBtn.disabled = false;
      psBtn.className = "btn btn-play btn-install";
      psBtn.textContent = "Установить";
      psBtn.title = "Игра не найдена на диске — открыть установку в магазине";
      psBtn.dataset.action = "game-launch";
    } else {
      psBtn.disabled = true;
      psBtn.className = "btn btn-play";
      psBtn.textContent = "Не установлена";
      psBtn.title = "Файл игры не найден на диске";
      delete psBtn.dataset.action;
    }
  } else {
    psBtn.disabled = false;
    psBtn.className = "btn btn-primary btn-play";
    psBtn.textContent = "Играть";
    psBtn.title = "";
    psBtn.dataset.action = "game-launch";
  }
}

async function launchCurrentGame() {
  const g = currentGame();
  if (!g) return;
  const slug = g.meta.slug;
  if (g.is_running || isGameLaunching(slug)) return;
  const isUninst = g.is_installed === false;
  if (!isUninst) {
    LAUNCHING_SLUGS[slug] = Date.now() + 45000;
    syncPlayStopButton(g);
  }
  const res = await callApi("launch_game", [slug], { onError: showToast });
  if (res.ok) {
    showToast(res.message || "Готово");
    await APP_HOOKS.bootstrap();
  } else {
    delete LAUNCHING_SLUGS[slug];
    syncPlayStopButton(currentGame() || g);
  }
}

async function closeCurrentGame() {
  const g = currentGame();
  if (!g) return;
  if (!(await appConfirm({
    title: "Закрыть игру",
    message: `Закрыть игру «${g.meta.title}»?`,
    detail: "Будет отправлен мягкий запрос закрытия (WM_CLOSE), чтобы игра успела сохранить прогресс.",
    confirmText: "Закрыть игру",
    danger: false,
  }))) {
    return;
  }
  showToast(`Закрываю «${g.meta.title}»...`);
  const res = await callApi("close_game", [g.meta.slug, false], { silent: true });
  if (res.still_running) {
    if (await appConfirm({
      title: "Принудительное завершение",
      message: res.message || "Игра не закрылась по мягкому запросу.",
      detail: "Принудительно завершить процесс? Несохранённый прогресс может быть потерян.",
      confirmText: "Завершить принудительно",
      danger: true,
    })) {
      const fRes = await callApi("close_game", [g.meta.slug, true], { onError: showToast });
      if (fRes.ok) showToast(fRes.message || "Процесс завершён");
    }
  } else {
    showToast(res.ok ? (res.message || "Готово") : (res.error || "Не удалось закрыть игру"));
  }
  setTimeout(() => APP_HOOKS.bootstrap(), 800);
}

async function toggleTracking() {
  const method = STATE.trackingRunning ? "stop_tracking" : "start_tracking";
  const res = await callApi(method, [], { onError: showToast });
  if (res.ok) showToast(res.message || "Готово");
  await APP_HOOKS.bootstrap();
}

async function toggleFavorite(slug) {
  await callApi("toggle_favorite", [slug], { onError: showToast });
  await APP_HOOKS.bootstrap();
}

async function toggleCompleted(slug) {
  const res = await callApi("toggle_completed", [slug], { onError: showToast });
  if (res.message) showToast(res.message);
  await APP_HOOKS.bootstrap();
}

function openGameReviewModal() {
  const g = currentGame();
  if (!g) return;
  const m = g.meta || {};
  const inp = document.getElementById("reviewRatingInput");
  const rng = document.getElementById("reviewRatingRange");
  const statusSel = document.getElementById("reviewPlayStatusSelect");
  const txt = document.getElementById("reviewTextInput");
  if (m.rating != null && m.rating > 0) {
    const val = Number(m.rating).toFixed(1);
    if (inp) inp.value = val;
    if (rng) rng.value = val;
  } else {
    if (inp) inp.value = "";
    if (rng) rng.value = "8.0";
  }
  if (statusSel) statusSel.value = m.play_status || (m.completed ? "completed" : "");
  if (txt) txt.value = m.review || "";
  openModal("gameReviewModal");
}

function onReviewRatingInputChange() {
  const inp = document.getElementById("reviewRatingInput");
  const rng = document.getElementById("reviewRatingRange");
  if (!inp || !rng) return;
  const v = parseFloat(String(inp.value || "").replace(",", "."));
  if (!isNaN(v) && v >= 0.1 && v <= 10.0) {
    rng.value = v.toFixed(1);
  }
}

function onReviewRatingRangeChange() {
  const inp = document.getElementById("reviewRatingInput");
  const rng = document.getElementById("reviewRatingRange");
  if (!inp || !rng) return;
  inp.value = Number(rng.value).toFixed(1);
}

function clearReviewRating() {
  const inp = document.getElementById("reviewRatingInput");
  if (inp) inp.value = "";
}

async function saveGameReviewModal() {
  const g = currentGame();
  if (!g) return;
  const rawRating = (document.getElementById("reviewRatingInput").value || "").trim().replace(",", ".");
  let ratingVal = null;
  if (rawRating !== "") {
    const v = Math.round(parseFloat(rawRating) * 10) / 10;
    if (isNaN(v) || v < 0.1 || v > 10.0) {
      showToast("Оценка должна быть от 0.1 до 10.0");
      return;
    }
    ratingVal = v;
  }
  const statusSel = document.getElementById("reviewPlayStatusSelect");
  const playStatus = String((statusSel && statusSel.value) || "").trim();
  const completed = playStatus === "completed" || playStatus === "perfect";
  const review = document.getElementById("reviewTextInput").value || "";
  const res = await callApi("set_game_review", [g.meta.slug, ratingVal, review, completed, playStatus], {
    onError: showToast,
    fallbackError: "Не удалось сохранить",
  });
  if (!res.ok) return;
  closeModal("gameReviewModal");
  showToast(res.message || "Сохранено");
  await APP_HOOKS.bootstrap();
}

function openStoreTimeModal() {
  const g = currentGame();
  if (!g) return;
  const totalSec = Math.max(0, Math.round(((g.totals && g.totals.store_playtime_sec) || (g.meta && g.meta.store_playtime_sec)) || 0));
  const hrs = Math.floor(totalSec / 3600);
  const mins = Math.floor((totalSec % 3600) / 60);
  document.getElementById("storeTimeHours").value = hrs;
  document.getElementById("storeTimeMins").value = mins;
  openModal("storeTimeModal");
}

async function saveStoreTimeModal() {
  const g = currentGame();
  if (!g) return;
  const hrs = Math.max(0, parseInt(document.getElementById("storeTimeHours").value, 10) || 0);
  const mins = Math.max(0, Math.min(59, parseInt(document.getElementById("storeTimeMins").value, 10) || 0));
  const sec = hrs * 3600 + mins * 60;
  closeModal("storeTimeModal");
  const res = await callApi("set_store_playtime", [g.meta.slug, sec], { onError: showToast });
  if (res.ok) showToast(res.message || "Сохранено");
  await APP_HOOKS.bootstrap();
}

async function resetStoreTime() {
  const g = currentGame();
  if (!g) return;
  closeModal("storeTimeModal");
  const res = await callApi("set_store_playtime", [g.meta.slug, 0], { onError: showToast });
  if (res.ok) showToast(res.message || "Сброшено");
  await APP_HOOKS.bootstrap();
}

function registerSessionActions(reg) {
  reg.onClick("game-launch", () => launchCurrentGame());
  reg.onClick("game-close", () => closeCurrentGame());
  reg.onClick("tracking-toggle", () => toggleTracking());
  reg.onClick("game-favorite", (el) => toggleFavorite(el.dataset.slug));
  reg.onClick("game-completed", (el) => toggleCompleted(el.dataset.slug));
  reg.onClick("store-time-open", () => openStoreTimeModal());
  reg.onClick("store-time-save", () => saveStoreTimeModal());
  reg.onClick("store-time-reset", () => resetStoreTime());
  reg.onClick("review-open", () => openGameReviewModal());
  reg.onInput("review-rating-num", () => onReviewRatingInputChange());
  reg.onInput("review-rating-range", () => onReviewRatingRangeChange());
  reg.onClick("review-rating-clear", () => clearReviewRating());
  reg.onClick("review-save", () => saveGameReviewModal());
  reg.onClick("sess-open-game", (el) => {
    APP_HOOKS.selectGame(el.dataset.slug);
    APP_HOOKS.setNav("games");
  });
  reg.onClick("sess-close-game", (el) => {
    APP_HOOKS.selectGame(el.dataset.slug);
    closeCurrentGame();
  });
}


function patchOverviewLiveTotals(container, g) {
  if (!container || !g || !g.meta) return false;
  const grid = container.querySelector(".overview-grid[data-ov-slug]");
  if (!grid || grid.getAttribute("data-ov-slug") !== g.meta.slug) return false;
  const m = g.meta;
  const t = g.totals || { launched_sec: 0, real_play_sec: 0, deaths: 0 };
  const pct = t.launched_sec > 0 ? Math.round((t.real_play_sec / t.launched_sec) * 100) : 0;
  const realEl = container.querySelector("#ovRealPlaySub");
  const launchEl = container.querySelector("#ovLaunchedSub");
  const storeEl = container.querySelector("#ovStoreTimeSub");
  const deathsEl = container.querySelector("#ovDeathsSub");
  if (!realEl || !launchEl || !deathsEl) return false;
  realEl.textContent = `${fmtDur(t.real_play_sec)} (${pct}% от запущенного, без пауз/меню/AFK)`;
  launchEl.textContent = fmtDur(t.launched_sec);
  if (storeEl) {
    const sp = t.store_playtime_sec || m.store_playtime_sec || 0;
    storeEl.textContent = sp > 0 ? fmtDur(sp) : "Не подтянуто — можно указать вручную";
  }
  deathsEl.textContent = String(t.deaths || 0);
  return true;
}

export {
  registerSessionActions,
  renderCurrentSessionView,
  patchOverviewLiveTotals,
  renderOverviewSubtab,
  syncPlayStopButton,
};

/**
 * Слой 3 (Feature — Модалки хронологии):
 * CRUD пользовательских меток периодов (ручные, вложенные, живые),
 * CRUD событий смертей и детальный просмотр сессии / метки.
 */

import { callApi } from "./api.js";
import { esc, fmtDur, toLocalIsoNoTz } from "./utils.js";
import {
  APP_HOOKS,
  STATE,
  currentGame,
  getStateColor,
  getStateLabel,
  invalidateAnalyticsCache,
} from "./state.js";
import {
  appConfirm,
  closeModal,
  openModal,
  renderErrorBanner,
  renderLoadingState,
  renderSessionStripHtml,
  setHidden,
  showToast,
  withBusyButton,
} from "./ui_primitives.js";

let _sessDetTargetSlug = "";
let _sessDetIntervals = [];
let _sessDetCustomStates = [];
let _sessDetDeathEvents = [];
let _sessDetContext = null;
let _sessDetRawPayload = null;
let _deathEditCtx = { slug: "", eventId: "", sessionId: "" };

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
  if (STATE.nav === "games" && STATE.subtab === "timeline" && document.getElementById("subtabBody")) {
    await APP_HOOKS.refreshTimelineOnly();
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
    ? await callApi("update_annotation", [slug, STATE.editingAnnId, label, start, end, isTest, parentId], { onError: showToast })
    : await callApi("add_annotation", [slug, label, start, end, isTest, parentId], { onError: showToast });

  if (!res.ok) return;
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
  const res = await callApi("start_annotation", [slug, label, par ? par.value : "", tst ? tst.checked : false], { onError: showToast });
  if (res.ok) showToast(res.message || "Готово");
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
  const res = await callApi("start_annotation", [sl, label, par ? par.value : "", tst ? tst.checked : false], { onError: showToast });
  if (res.ok) showToast(res.message || "Готово");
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
  const res = await callApi("stop_annotation", [slug, annId], { onError: showToast });
  if (res.ok) showToast(res.message || "Метка завершена");
  await APP_HOOKS.syncLiveState();
  await refreshAfterAnnotationChange();
}

async function resumeLiveAnnotation(slug, annId) {
  const res = await callApi("resume_annotation", [slug, annId], { onError: showToast });
  if (res.ok) showToast(res.message || "Метка продолжена");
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
  setHidden(delBtn, !isEdit);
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
  if (STATE.nav === "games" && STATE.subtab === "timeline" && document.getElementById("subtabBody")) {
    await APP_HOOKS.refreshTimelineOnly();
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
    ? await callApi("update_death", [slug, eventId, atIso, matched, note], { onError: showToast, fallbackError: "Ошибка сохранения смерти" })
    : await callApi("add_death", [slug, atIso, matched, note, sessionId || ""], { onError: showToast, fallbackError: "Ошибка сохранения смерти" });

  if (!res.ok) return;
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
  const res = await callApi("delete_death", [slug, eventId], { onError: showToast, fallbackError: "Ошибка удаления" });
  if (!res.ok) return;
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
  setHidden(rst, !(q || stFilt !== "all"));

  tbody.innerHTML = filtered.length ? filtered.map((row) => {
    const col = getStateColor(row.state, cs);
    const lbl = getStateLabel(row.state, cs);
    const canEditDeath = row.type === "death" && row.event_id && _sessDetTargetSlug;
    const deathBtns = canEditDeath ? `
      <span class="u-d-inline-flex u-gap-4px u-ml-8px u-va-middle">
        <button class="btn u-h-21px u-p-0-7px u-fs-10d5px" data-action="death-edit" data-slug="${esc(_sessDetTargetSlug)}" data-event-id="${esc(row.event_id)}">Изм.</button>
        <button class="btn btn-danger u-h-21px u-p-0-6px u-fs-10d5px" data-action="death-delete" data-slug="${esc(_sessDetTargetSlug)}" data-event-id="${esc(row.event_id)}">✕</button>
      </span>` : "";
    return `
      <tr>
        <td class="u-ff-consolas-monospace u-fs-12px u-ws-nowrap">${esc(row.time_range)}</td>
        <td><span class="state-dot-8" data-dyn-bg="${esc(col)}"></span><b>${esc(lbl)}</b></td>
        <td><div class="u-d-flex u-justify-space-between u-items-center u-gap-6px"><span>${esc(row.detail)}</span>${deathBtns}</div></td>
      </tr>`;
  }).join("") : `<tr><td class="u-c-text-muted u-ta-center" colspan="3">${ivs.length ? "Ничего не найдено по фильтру" : "Нет интервалов"}</td></tr>`;
}

function toggleShowAllSessions(scope, btn) {
  const el = document.getElementById("moreSessions_" + scope);
  if (!el) return;
  const feedList = document.getElementById("sessionsFeedList_" + scope);
  const open = !el.classList.contains("is-hidden");
  setHidden(el, open);
  if (feedList) {
    feedList.classList.toggle("is-expanded", !open);
    if (open) feedList.scrollTop = 0;
  }
  if (btn) {
    if (open) {
      const total = Number(btn.dataset.total || 0) || (el.querySelectorAll(".sess-row").length + (scope === "game" ? 6 : 8));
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
    _sessDetRawPayload = isAnnotation ? null : s;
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
    setHidden(openBtn, !(s.slug && (STATE.nav === "analytics" || STATE.selectedSlug !== s.slug)));
    const canMutate = !isAnnotation && !!s.slug && !!s.session_id && !s.is_active_live;
    setHidden(document.getElementById("sessDetDeleteBtn"), !canMutate);
    setHidden(document.getElementById("sessDetEditBtn"), !canMutate);

    const byState = s.breakdown_sec || {};
    const totBreakdown = Math.max(1, Object.values(byState).reduce((a, b) => a + b, 0));
    const breakdownRows = Object.entries(byState).map(([st, sec]) => {
      const pct = Math.round((sec / totBreakdown) * 100);
      const col = getStateColor(st, cs);
      const lbl = getStateLabel(st, cs);
      return `
        <div class="bar-row u-mb-8px">
          <div class="bar-head">
            <span class="u-d-inline-flex u-items-center"><span class="state-dot-8" data-dyn-bg="${esc(col)}"></span>${esc(lbl)}</span>
            <span class="u-c-text-dim">${fmtDur(sec)} (${pct}%)</span>
          </div>
          <div class="bar-track"><div class="bar-fill" data-dyn-w="${Math.max(2, pct)}%" data-dyn-bg="${esc(col)}"></div></div>
        </div>`;
    }).join("");

    const stripHtml = renderSessionStripHtml(s, false, cs, null);
    const detSlug = s.slug || "";
    const defaultDeathAt = s.start || toLocalIsoNoTz(new Date());
    const addDeathBtnHtml = detSlug
      ? `<button class="btn u-h-24px u-p-0-9px u-fs-11px" data-action="death-open" data-slug="${esc(detSlug)}" data-at="${esc(defaultDeathAt)}" data-session-id="${esc(isAnnotation ? "" : (s.session_id || ""))}">+ Смерть</button>`
      : "";
    const deathsHtml = `
      <div class="card u-p-12px-14px u-bg-bg-input">
        <div class="u-d-flex u-justify-space-between u-items-center u-gap-8px u-mb-8px">
          <div class="card-title u-m-0 u-fs-13px">${isAnnotation ? "Смерти в метке" : "Смерти в сессии"} (${s.deaths || 0})</div>
          ${addDeathBtnHtml}
        </div>
        ${(s.death_events && s.death_events.length) ? `
          <div class="u-d-flex u-flex-wrap u-gap-6px">
            ${s.death_events.map((d) => {
              const titleText = [d.time, d.matched, d.note].filter(Boolean).join(" · ");
              if (detSlug && d.event_id) {
                return `<span class="badge-chip u-bdc-rgba-242-95-92-0d4 u-c-red u-bg-rgba-242-95-92-0d08 u-fs-11d5px u-d-inline-flex u-items-center u-gap-6px">
                  <span class="u-cur-pointer" title="Редактировать смерть" data-action="death-edit" data-slug="${esc(detSlug)}" data-event-id="${esc(d.event_id)}">${esc(titleText)}</span>
                  <span class="u-cur-pointer u-op-0d75 u-fw-700" title="Удалить смерть" data-action="death-delete" data-slug="${esc(detSlug)}" data-event-id="${esc(d.event_id)}">✕</span>
                </span>`;
              }
              return `<span class="badge-chip u-bdc-rgba-242-95-92-0d4 u-c-red u-bg-rgba-242-95-92-0d08 u-fs-11d5px">${esc(titleText)}</span>`;
            }).join("")}
          </div>` : `<div class="u-fs-12px u-c-text-muted">Смертей не зафиксировано.</div>`}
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
            <div class="kpi-val u-c-green">${fmtDur(s.real_play_sec)}</div>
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
            <div class="kpi-val ${s.deaths ? "u-c-red" : "u-c-text"}">${s.deaths || 0}</div>
            <div class="kpi-sub">${(s.death_events && s.death_events.length) ? "Последняя: " + esc(s.death_events[s.death_events.length - 1].time) : "Без смертей"}</div>
          </div>
        </div>

        <div class="card u-p-12px-14px u-bg-bg-input">
          <div class="card-title u-mb-8px u-fs-13px">Лента сессии</div>
          ${stripHtml}
        </div>

        <div class="card u-p-12px-14px u-bg-bg-input">
          <div class="card-title u-mb-8px u-fs-13px">Распределение по состояниям</div>
          ${breakdownRows || `<div class="u-fs-12px u-c-text-muted">Нет данных</div>`}
        </div>

        ${deathsHtml}

        <div class="card u-p-12px-14px u-bg-bg-input">
          <div class="u-d-flex u-justify-space-between u-items-center u-gap-8px u-flex-wrap u-mb-8px">
            <div class="card-title u-m-0 u-fs-13px">Хронология сессии</div>
            <span class="u-fs-11d5px u-c-text-muted" id="sessDetIvCount">Записей: ${ivs.length}</span>
          </div>
          <div class="u-d-flex u-gap-8px u-items-center u-flex-wrap u-mb-8px">
            <input class="u-flex-1 u-minw-180px u-bg-bg u-c-text u-bd-1px-solid-border u-br-7px u-p-6px-10px u-fs-12d5px u-ff-inherit" id="sessDetSearch" type="text" placeholder="Поиск по времени, состоянию, деталям..." data-input="sess-det-filter" />
            <select class="u-bg-bg u-c-text u-bd-1px-solid-border u-br-7px u-p-6px-10px u-fs-12d5px u-ff-inherit" id="sessDetStateSel" data-change="sess-det-filter">
              <option value="all">Все состояния</option>
              ${ivStates.map((st) => `<option value="${esc(st)}">${esc(getStateLabel(st, cs))}</option>`).join("")}
            </select>
            <button id="sessDetResetBtn" class="is-hidden btn u-h-30px u-p-0-9px u-fs-11d5px" data-action="sess-det-reset">Сбросить</button>
          </div>
          <div class="u-maxh-260px u-ovy-auto">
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
    if (body) body.innerHTML = renderErrorBanner("Ошибка загрузки сессии.");
  }
}

let _detailModalReqId = 0;

async function openAnnotationDetailModal(slug = "", annId = "", processName = "") {
  if (!annId) return;
  const reqId = ++_detailModalReqId;
  const titleEl = document.getElementById("sessDetTitle");
  const rangeEl = document.getElementById("sessDetRange");
  const openBtn = document.getElementById("sessDetOpenGameBtn");
  const body = document.getElementById("sessDetBody");
  _sessDetTargetSlug = slug || "";
  if (titleEl) titleEl.textContent = "Детали метки";
  if (rangeEl) rangeEl.textContent = "";
  setHidden(openBtn, true);
  setHidden(document.getElementById("sessDetDeleteBtn"), true);
  setHidden(document.getElementById("sessDetEditBtn"), true);
  if (body) body.innerHTML = renderLoadingState("Загрузка деталей метки...", { compact: true });
  openModal("sessionDetailModal");

  const res = await callApi("get_annotation_detail", [slug || "", annId, processName || ""], { silent: true });
  if (reqId !== _detailModalReqId) return;
  if (!res.ok || !res.session) {
    if (body) body.innerHTML = renderErrorBanner(res.error || "Не удалось загрузить метку.");
    return;
  }
  _renderSessionDetailPayload(res.session, true);
}

async function openSessionDetailModal(sessionId, processName = "", slug = "") {
  if (!sessionId) return;
  const reqId = ++_detailModalReqId;
  const titleEl = document.getElementById("sessDetTitle");
  const rangeEl = document.getElementById("sessDetRange");
  const openBtn = document.getElementById("sessDetOpenGameBtn");
  const body = document.getElementById("sessDetBody");
  _sessDetTargetSlug = slug || "";
  if (titleEl) titleEl.textContent = "Детали сессии";
  if (rangeEl) rangeEl.textContent = "";
  setHidden(openBtn, true);
  setHidden(document.getElementById("sessDetDeleteBtn"), true);
  setHidden(document.getElementById("sessDetEditBtn"), true);
  if (body) body.innerHTML = renderLoadingState("Загрузка деталей сессии...", { compact: true });
  openModal("sessionDetailModal");

  const res = await callApi("get_session_detail", [sessionId, processName || "", slug || ""], { silent: true });
  if (reqId !== _detailModalReqId) return;
  if (!res.ok || !res.session) {
    if (body) body.innerHTML = renderErrorBanner(res.error || "Не удалось загрузить сессию.");
    return;
  }
  _renderSessionDetailPayload(res.session, false);
}


async function deleteCurrentDetailSession(btnEl) {
  const ctx = _sessDetContext;
  if (!ctx || ctx.isAnnotation || !ctx.slug || !ctx.sessionId) return;
  const ok = await appConfirm({
    title: "Удаление сессии",
    message: "Удалить выбранную сессию из журнала игры?",
    detail: "Все интервалы и события этой сессии будут удалены. Пользовательские метки периодов останутся без изменений.",
    confirmText: "Удалить",
    danger: true,
  });
  if (!ok) return;
  await withBusyButton(btnEl, "Удаление…", async () => {
    const res = await callApi("delete_session", [ctx.slug, ctx.sessionId], {
      onError: showToast,
      fallbackError: "Не удалось удалить сессию",
    });
    if (!res.ok) return;
    closeModal("sessionDetailModal");
    showToast(res.message || "Сессия удалена");
    await refreshAfterDeathChange(ctx.slug, res.totals || null);
  });
}

function _setSessionsMergeMode(scope, active) {
  const listEl = document.getElementById(`sessionsFeedList_${scope}`);
  const barEl = document.getElementById(`sessionsMergeBar_${scope}`);
  const toggleBtn = document.getElementById(`sessionsMergeToggle_${scope}`);
  if (!listEl || !barEl) return;
  setHidden(barEl, !active);
  if (toggleBtn) toggleBtn.textContent = active ? "Скрыть выбор" : "Объединить";
  listEl.querySelectorAll(".sess-merge-chk-wrap").forEach((el) => setHidden(el, !active));
  if (!active) {
    listEl.querySelectorAll(".sess-merge-chk").forEach((cb) => {
      cb.checked = false;
    });
  } else {
    const extraEl = document.getElementById(`moreSessions_${scope}`);
    if (extraEl && extraEl.classList.contains("is-hidden")) {
      setHidden(extraEl, false);
    }
  }
  updateSessionsMergeCount(scope);
}

function toggleSessionsMergeMode(scope) {
  const barEl = document.getElementById(`sessionsMergeBar_${scope}`);
  if (!barEl) return;
  _setSessionsMergeMode(scope, barEl.classList.contains("is-hidden"));
}

function updateSessionsMergeCount(scope) {
  const listEl = document.getElementById(`sessionsFeedList_${scope}`);
  const cntEl = document.getElementById(`sessionsMergeCount_${scope}`);
  if (!listEl || !cntEl) return;
  const checked = [...listEl.querySelectorAll(".sess-merge-chk:checked")];
  cntEl.textContent = checked.length
    ? `Выбрано сессий: ${checked.length}`
    : "Выберите 2+ сессии для объединения";
}

async function confirmSessionsMerge(scope, slug, btnEl) {
  const listEl = document.getElementById(`sessionsFeedList_${scope}`);
  if (!listEl || !slug) return;
  const ids = [...listEl.querySelectorAll(".sess-merge-chk:checked")]
    .map((cb) => cb.value)
    .filter(Boolean);
  if (ids.length < 2) {
    showToast("Выберите минимум 2 сессии для объединения");
    return;
  }
  const gapSel = document.getElementById(`sessionsMergeGap_${scope}`);
  const gapState = gapSel ? String(gapSel.value || "") : "";
  const ok = await appConfirm({
    title: "Объединение сессий",
    message: `Объединить выбранные сессии (${ids.length} шт.) в одну?`,
    detail: gapState
      ? `Паузы между сессиями будут заполнены состоянием «${getStateLabel(gapState)}».`
      : "Паузы между сессиями останутся пустыми, реальное время игры не изменится.",
    confirmText: "Объединить",
  });
  if (!ok) return;
  await withBusyButton(btnEl, "Объединение…", async () => {
    const res = await callApi("merge_sessions", [slug, ids, gapState || null], {
      onError: showToast,
      fallbackError: "Не удалось объединить сессии",
    });
    if (!res.ok) return;
    _setSessionsMergeMode(scope, false);
    showToast(res.message || "Сессии объединены");
    await refreshAfterDeathChange(slug, res.totals || null);
  });
}

function registerTimelineModalActions(reg) {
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
  reg.onClick("tl-annotate-sel", () => openAnnotateFromSelection());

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
  reg.onClick("sess-detail-delete", (el) => deleteCurrentDetailSession(el));
  reg.onClick("sess-detail-edit", () => { if (_sessDetRawPayload) APP_HOOKS.openSessionEditorModal(_sessDetRawPayload); });
  reg.onClick("sessions-merge-toggle", (el) => toggleSessionsMergeMode(el.dataset.scope || "game"));
  reg.onClick("sessions-merge-cancel", (el) => _setSessionsMergeMode(el.dataset.scope || "game", false));
  reg.onClick("sessions-merge-stop", () => {});
  reg.onChange("sessions-merge-check", (el) => updateSessionsMergeCount(el.dataset.scope || "game"));
  reg.onClick("sessions-merge-confirm", (el) => confirmSessionsMerge(el.dataset.scope || "game", el.dataset.slug || "", el));
  reg.onInput("sess-det-filter", () => renderSessionDetailIntervals());
  reg.onChange("sess-det-filter", () => renderSessionDetailIntervals());
  reg.onClick("sess-det-reset", () => resetSessionDetailFilter());
}

export {
  openDeathModal,
  openSessionDetailModal,
  prefillChildLabelInSession,
  refreshAfterDeathChange as refreshAfterTimelineChange,
  registerTimelineModalActions,
  startLiveAnnotationFromSession,
  stopLiveAnnotation,
};

/**
 * Слой 3 (Feature): вкладка «Ачивки», фильтры, ручные ачивки, метаданные/счётчики,
 * импорт (JSON/CSV/TSV/HTML/текст) и поиск веб-источников (Steam / Epic / RetroAchievements).
 */

import { callApi } from "./api.js";
import { debounce, esc, isSafeUiUrl, storeIconSvg } from "./utils.js";
import { ACH_CACHE, ACH_UI, APP_HOOKS, STATE, currentGame } from "./state.js";
import {
  closeModal,
  openModal,
  renderErrorBanner,
  renderLoadingState,
  setElStyle,
  setHidden,
  showToast,
  withBusyButton,
} from "./ui_primitives.js";

let _achSearchReqId = 0;

const _ACH_SORT_DEFAULT_DIR = {
  default: "asc",
  name: "asc",
  rarity: "asc",
  unlocked_at: "desc",
  status: "desc",
  progress: "desc",
};

const _persistAchPrefs = debounce(() => {
  callApi("set_ui_prefs", [{
    ach_sort: ACH_UI.sort,
    ach_sort_dir: ACH_UI.sortDir,
  }], { silent: true });
}, 180);

function _finiteNumberOrNull(v) {
  if (v === null || v === undefined || v === "") return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

function sortAchievementsList(items, sortKey = "default", sortDir = "asc") {
  if (!Array.isArray(items)) return [];
  const key = String(sortKey || "default");
  if (key === "default") return items.slice();
  const dir = sortDir === "desc" ? -1 : 1;
  const indexed = items.map((item, idx) => ({ item, idx }));

  indexed.sort((a, b) => {
    const ia = a.item || {};
    const ib = b.item || {};
    let cmp = 0;

    if (key === "name") {
      cmp = String(ia.name || "").localeCompare(String(ib.name || ""), "ru", { sensitivity: "base" }) * dir;
    } else if (key === "rarity") {
      const pa = _finiteNumberOrNull(ia.percent);
      const pb = _finiteNumberOrNull(ib.percent);
      if (pa === null && pb === null) cmp = 0;
      else if (pa === null) return 1;
      else if (pb === null) return -1;
      else cmp = (pa - pb) * dir;
    } else if (key === "unlocked_at") {
      const da = String(ia.unlocked_at || "").trim();
      const db = String(ib.unlocked_at || "").trim();
      if (!da && !db) cmp = 0;
      else if (!da) return 1;
      else if (!db) return -1;
      else cmp = da.localeCompare(db) * dir;
    } else if (key === "status") {
      const sa = ia.unlocked ? 1 : 0;
      const sb = ib.unlocked ? 1 : 0;
      cmp = (sa - sb) * dir;
    } else if (key === "progress") {
      const ta = Number(ia.progress_target || 0);
      const tb = Number(ib.progress_target || 0);
      const ra = ta > 0 ? Math.max(0, Number(ia.progress_current || 0)) / ta : null;
      const rb = tb > 0 ? Math.max(0, Number(ib.progress_current || 0)) / tb : null;
      if (ra === null && rb === null) cmp = 0;
      else if (ra === null) return 1;
      else if (rb === null) return -1;
      else cmp = (ra - rb) * dir;
    }

    return cmp !== 0 ? cmp : (a.idx - b.idx);
  });

  return indexed.map((entry) => entry.item);
}

function _updateGameAchSummary(slug, doc) {
  const g = (STATE.games || []).find((x) => x.meta && x.meta.slug === slug);
  if (!g || !doc) return;
  const items = doc.items || [];
  const u = items.filter((it) => it.unlocked).length;
  g.achievements_summary = {
    unlocked: u,
    total: items.length,
    auto_progress: !!doc.auto_progress,
    active_source_label: doc.active_source_label || "",
  };
  if (STATE.selectedSlug === slug) {
    const cntEl = document.getElementById("achSubtabCount");
    if (cntEl) cntEl.textContent = `${u}/${items.length}`;
  }
}

function _achFallbackSvg(kind) {
  if (kind === "hidden") {
    return `<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/></svg>`;
  }
  if (kind === "rare") {
    return `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/></svg>`;
  }
  if (kind === "custom") {
    return `<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M19 21l-7-5-7 5V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z"/></svg>`;
  }
  return `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M6 9H4.5a2.5 2.5 0 0 1 0-5H6"/><path d="M18 9h1.5a2.5 2.5 0 0 0 0-5H18"/><path d="M4 22h16"/><path d="M10 14.66V17c0 .55-.47.98-.97 1.21C7.85 18.75 7 20.24 7 22"/><path d="M14 14.66V17c0 .55.47.98.97 1.21C16.15 18.75 17 20.24 17 22"/><path d="M18 2H6v7a6 6 0 0 0 12 0V2Z"/></svg>`;
}

function onAchImgError(imgEl) {
  const box = imgEl && imgEl.parentElement;
  if (!box) return;
  const kind = box.getAttribute("data-fb") || "locked";
  if (kind !== "locked") box.classList.add("fb-" + kind);
  box.innerHTML = _achFallbackSvg(kind);
}

function _paintAchievementsSubtab(container, g, doc) {
  const slug = g.meta.slug;
  const items = Array.isArray(doc && doc.items) ? doc.items : [];
  const total = items.length;
  const unlockedCount = items.filter((it) => it.unlocked).length;
  const pct = total > 0 ? Math.round((unlockedCount / total) * 100) : 0;
  const q = (ACH_UI.query || "").trim().toLowerCase();

  const typeLabels = { event: "Разовая", cumulative: "Накопительная", constraint: "Ограничение" };
  const confLabels = { certain: "Точно", likely: "Вероятно", unsure: "Не уверен" };
  const countByType = { event: 0, cumulative: 0, constraint: 0 };
  const countByConf = { certain: 0, likely: 0, unsure: 0 };
  for (const it of items) {
    if (it.ach_type && countByType[it.ach_type] !== undefined) countByType[it.ach_type]++;
    if (it.confidence && countByConf[it.confidence] !== undefined) countByConf[it.confidence]++;
  }

  const filtered = items.filter((it) => {
    if (ACH_UI.filter === "unlocked" && !it.unlocked) return false;
    if (ACH_UI.filter === "locked" && it.unlocked) return false;
    if (ACH_UI.typeFilter !== "all" && (it.ach_type || "") !== ACH_UI.typeFilter) return false;
    if (ACH_UI.confFilter !== "all" && (it.confidence || "") !== ACH_UI.confFilter) return false;
    if (q) {
      const hay = `${it.name || ""} ${it.description || ""} ${it.user_note || ""}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  const srcLbl = doc && doc.active_source_label
    ? (doc.auto_progress ? `Автопрогресс · ${doc.active_source_label}` : `Каталог · ${doc.active_source_label}`)
    : "Источник не загружен";

  const refInfo = doc && doc.source_ref && (doc.source_ref.slug || doc.source_ref.app_id)
    ? `Привязка: ${doc.source_ref.slug || doc.source_ref.app_id}`
    : "";

  container.innerHTML = `
    <div class="ach-head-card">
      <div class="u-d-flex u-justify-space-between u-items-center u-gap-12px u-flex-wrap">
        <div class="u-d-flex u-items-center u-gap-10px u-flex-wrap">
          <span class="u-fs-16px u-fw-700 u-c-text-strong">${unlockedCount} / ${total} (${pct}%)</span>
          <span class="ach-src-pill ${doc && doc.auto_progress ? "auto" : ""}" title="${esc(refInfo)}">${esc(srcLbl)}</span>
        </div>
        <div class="u-d-flex u-gap-8px u-flex-wrap">
          <button class="btn btn-primary u-h-32px u-fs-12d5px" ${ACH_UI.syncing ? "disabled" : ""} data-action="ach-sync">
            ${ACH_UI.syncing ? "Загрузка..." : (total > 0 ? "Обновить" : "Загрузить ачивки")}
          </button>
          <button class="btn u-h-32px u-fs-12d5px" data-action="ach-source-open">Выбрать источник</button>
          <button class="btn u-h-32px u-fs-12d5px" data-action="ach-import-open">Импорт</button>
          <button class="btn u-h-32px u-fs-12d5px" data-action="ach-custom-toggle">+ Своя</button>
        </div>
      </div>
      <div class="ach-prog-bar"><div class="ach-prog-fill" data-dyn-w="${pct}%"></div></div>
      <div class="u-d-flex u-justify-space-between u-gap-10px u-flex-wrap u-fs-12px u-c-text-muted">
        <span>${esc((doc && doc.note) || "Нажмите «Загрузить ачивки» для автопоиска или выберите источник вручную.")}</span>
        ${doc && doc.synced_at ? `<span>Обновлено: ${esc(doc.synced_at.replace("T", " "))}</span>` : ""}
      </div>
      ${ACH_UI.showAddForm ? `
        <div class="u-mt-12px u-pt-12px u-bdt-1px-solid-border u-d-flex u-gap-8px u-flex-wrap u-items-center">
          <input class="u-flex-1 u-minw-160px u-bg-bg-input u-bd-1px-solid-border u-br-7px u-c-text u-h-32px u-p-0-10px u-fs-12d5px u-outline-none" id="achCustomName" type="text" placeholder="Название ачивки..." />
          <input class="u-flex-1d3 u-minw-180px u-bg-bg-input u-bd-1px-solid-border u-br-7px u-c-text u-h-32px u-p-0-10px u-fs-12d5px u-outline-none" id="achCustomDesc" type="text" placeholder="Описание (необязательно)..." data-keydown="ach-custom-submit" data-key="Enter" />
          <select id="achCustomType" class="ach-filter-sel" title="Тип ачивки">
            <option value="">Тип: не задан</option>
            <option value="event">Разовая</option>
            <option value="cumulative">Накопительная</option>
            <option value="constraint">Ограничение</option>
          </select>
          <input class="u-w-86px u-bg-bg-input u-bd-1px-solid-border u-br-7px u-c-text u-h-32px u-p-0-8px u-fs-12px u-outline-none" id="achCustomTarget" type="number" min="0" max="1000000" placeholder="Цель (N)" title="Целевое значение счётчика (для накопительных)" />
          <button class="btn btn-primary u-h-32px u-fs-12d5px" data-action="ach-custom-submit">Добавить</button>
          <button class="btn u-h-32px u-fs-12d5px" data-action="ach-custom-toggle">Отмена</button>
        </div>` : ""}
    </div>

    ${total > 0 ? `
      <div class="ach-toolbar">
        <div class="ach-seg">
          <button class="${ACH_UI.filter === "all" ? "active" : ""}" data-action="ach-filter" data-filter="all">Все (${total})</button>
          <button class="${ACH_UI.filter === "unlocked" ? "active" : ""}" data-action="ach-filter" data-filter="unlocked">Полученные (${unlockedCount})</button>
          <button class="${ACH_UI.filter === "locked" ? "active" : ""}" data-action="ach-filter" data-filter="locked">Неполученные (${total - unlockedCount})</button>
        </div>
        <div class="u-d-flex u-items-center u-gap-8px u-flex-wrap">
          <select class="ach-filter-sel" data-change="ach-type-filter" title="Фильтр по типу ачивки">
            <option value="all" ${ACH_UI.typeFilter === "all" ? "selected" : ""}>Все типы</option>
            <option value="event" ${ACH_UI.typeFilter === "event" ? "selected" : ""}>Разовые (${countByType.event})</option>
            <option value="cumulative" ${ACH_UI.typeFilter === "cumulative" ? "selected" : ""}>Накопительные (${countByType.cumulative})</option>
            <option value="constraint" ${ACH_UI.typeFilter === "constraint" ? "selected" : ""}>Ограничения (${countByType.constraint})</option>
          </select>
          <select class="ach-filter-sel" data-change="ach-conf-filter" title="Фильтр по уверенности">
            <option value="all" ${ACH_UI.confFilter === "all" ? "selected" : ""}>Любая уверенность</option>
            <option value="certain" ${ACH_UI.confFilter === "certain" ? "selected" : ""}>Точно (${countByConf.certain})</option>
            <option value="likely" ${ACH_UI.confFilter === "likely" ? "selected" : ""}>Вероятно (${countByConf.likely})</option>
            <option value="unsure" ${ACH_UI.confFilter === "unsure" ? "selected" : ""}>Не уверен (${countByConf.unsure})</option>
          </select>
          <div class="ach-sort-wrap">
            <select class="ach-filter-sel" data-change="ach-sort" title="Сортировка ачивок">
              <option value="default" ${ACH_UI.sort === "default" ? "selected" : ""}>Сорт.: по умолчанию</option>
              <option value="name" ${ACH_UI.sort === "name" ? "selected" : ""}>По названию</option>
              <option value="rarity" ${ACH_UI.sort === "rarity" ? "selected" : ""}>По редкости (%)</option>
              <option value="unlocked_at" ${ACH_UI.sort === "unlocked_at" ? "selected" : ""}>По дате получения</option>
              <option value="status" ${ACH_UI.sort === "status" ? "selected" : ""}>По статусу</option>
              <option value="progress" ${ACH_UI.sort === "progress" ? "selected" : ""}>По прогрессу</option>
            </select>
            <button type="button" class="ach-sort-dir-btn${ACH_UI.sortDir === "desc" ? " is-desc" : ""}" data-action="ach-sort-dir" ${ACH_UI.sort === "default" ? "disabled" : ""} title="${ACH_UI.sort === "default" ? "Выберите поле сортировки" : (ACH_UI.sortDir === "desc" ? "По убыванию (нажмите для смены)" : "По возрастанию (нажмите для смены)")}"><svg class="sort-dir-svg" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="12" y1="19" x2="12" y2="5"/><polyline points="6 11 12 5 18 11"/></svg></button>
          </div>
          <label class="u-d-inline-flex u-items-center u-gap-6px u-fs-12d5px u-c-text-dim u-cur-pointer u-us-none">
            <input type="checkbox" ${ACH_UI.showHidden ? "checked" : ""} data-change="ach-show-hidden" />
            <span>Скрытые</span>
          </label>
          <input class="u-bg-bg-input u-bd-1px-solid-border u-br-7px u-c-text u-h-32px u-p-0-10px u-fs-12d5px u-outline-none u-w-190px" type="text" value="${esc(ACH_UI.query)}" placeholder="Поиск ачивки..." data-input="ach-query" />
        </div>
      </div>

      <div class="ach-list">
        ${(() => {
          const sorted = sortAchievementsList(filtered, ACH_UI.sort, ACH_UI.sortDir);
          return sorted.length ? sorted.map((it) => {
          const isHidMasked = !!(it.hidden && !it.unlocked && !ACH_UI.showHidden);
          const rawIconSrc = it.icon_url || "";
          const iconSrc = isSafeUiUrl(rawIconSrc) ? rawIconSrc : "";
          const descText = isHidMasked ? "Скрытая ачивка" : (it.description || "Без описания");
          const pctVal = (it.percent !== null && it.percent !== undefined && it.percent !== "") ? Number(it.percent) : null;
          const isRare = pctVal !== null && pctVal < 10;
          const fbKind = isHidMasked ? "hidden" : (it.custom ? "custom" : (it.unlocked ? (isRare ? "rare" : "unlocked") : "locked"));
          const fbCls = fbKind !== "locked" ? `fb-${fbKind}` : "";
          const aType = it.ach_type || "";
          const aConf = it.confidence || "";
          const pCur = Number(it.progress_current || 0);
          const pTgt = Number(it.progress_target || 0);
          const showCounter = (pTgt > 0 || aType === "cumulative");
          const isEditing = (ACH_UI.editingId === String(it.id || ""));
          return `
            <div class="ach-row-wrap ${isEditing ? "editing" : ""}">
              <div class="ach-row ${it.unlocked ? "unlocked" : ""}">
                <input class="ach-check" type="checkbox" ${it.unlocked ? "checked" : ""} title="${it.auto_unlocked ? "Получена автоматически (можно изменить вручную)" : "Отметить полученной"}" data-change="ach-toggle" data-slug="${esc(slug)}" data-id="${esc(it.id)}" />
                <div class="ach-icon ${!iconSrc ? fbCls : ""}" data-fb="${fbKind}">${iconSrc ? `<img src="${esc(iconSrc)}" alt="" loading="lazy" data-img-fallback="ach" />` : _achFallbackSvg(fbKind)}</div>
                <div class="ach-body">
                  <div class="ach-title">
                    <span>${esc(it.name)}</span>
                    ${aType && typeLabels[aType] ? `<span class="ach-pill type-${esc(aType)}">${esc(typeLabels[aType])}</span>` : ""}
                    ${aConf && confLabels[aConf] ? `<span class="ach-pill conf-${esc(aConf)}">${esc(confLabels[aConf])}</span>` : ""}
                    ${it.custom ? `<span class="badge-chip u-fs-10d5px u-p-1px-6px">Своя</span>` : ""}
                    ${it.hidden ? `<span class="badge-chip u-fs-10d5px u-p-1px-6px">Скрытая</span>` : ""}
                  </div>
                  <div class="ach-desc${isHidMasked ? " ach-desc-masked" : ""}">${esc(descText)}</div>
                  ${it.user_note ? `<div class="ach-note">Заметка: ${esc(it.user_note)}</div>` : ""}
                </div>
                <div class="ach-right">
                  ${showCounter ? `
                    <div class="ach-counter" title="Счётчик прогресса">
                      <button type="button" data-action="ach-counter-step" data-slug="${esc(slug)}" data-id="${esc(it.id)}" data-delta="-1">−</button>
                      <span class="ach-counter-val">${pCur}${pTgt > 0 ? " / " + pTgt : ""}</span>
                      <button type="button" data-action="ach-counter-step" data-slug="${esc(slug)}" data-id="${esc(it.id)}" data-delta="1">+</button>
                    </div>` : ""}
                  ${pctVal !== null ? `<span class="ach-pct ${isRare ? "rare" : ""}" title="Процент игроков">${pctVal.toFixed(1)}%</span>` : ""}
                  ${it.unlocked_at ? `<span class="ach-date">${esc(it.unlocked_at.replace("T", " ").slice(0, 16))}</span>` : ""}
                  <button class="btn btn-ach-mini${isEditing ? " is-editing" : ""}" title="Тип, счётчик, уверенность и заметка" data-action="ach-meta-toggle" data-id="${esc(it.id)}">⚙</button>
                  ${it.custom ? `<button class="btn u-h-24px u-p-0-7px u-fs-11px u-c-red" title="Удалить пользовательскую ачивку" data-action="ach-custom-delete" data-slug="${esc(slug)}" data-id="${esc(it.id)}">✕</button>` : ""}
                </div>
              </div>
              ${isEditing ? `
                <div class="ach-meta-editor">
                  <label>Тип
                    <select id="achEditType">
                      <option value="" ${aType === "" ? "selected" : ""}>Не задан</option>
                      <option value="event" ${aType === "event" ? "selected" : ""}>Разовая</option>
                      <option value="cumulative" ${aType === "cumulative" ? "selected" : ""}>Накопительная</option>
                      <option value="constraint" ${aType === "constraint" ? "selected" : ""}>Ограничение</option>
                    </select>
                  </label>
                  <label>Уверенность
                    <select id="achEditConf">
                      <option value="" ${aConf === "" ? "selected" : ""}>Не задана</option>
                      <option value="certain" ${aConf === "certain" ? "selected" : ""}>Точно</option>
                      <option value="likely" ${aConf === "likely" ? "selected" : ""}>Вероятно</option>
                      <option value="unsure" ${aConf === "unsure" ? "selected" : ""}>Не уверен</option>
                    </select>
                  </label>
                  <label>Счётчик
                    <input class="u-w-62px" id="achEditCur" type="number" min="0" max="1000000" value="${pCur}" />
                    <span>/</span>
                    <input class="u-w-62px" id="achEditTgt" type="number" min="0" max="1000000" value="${pTgt}" placeholder="0" />
                  </label>
                  <input class="u-flex-1 u-minw-180px" id="achEditNote" type="text" maxlength="300" value="${esc(it.user_note || "")}" placeholder="Заметка (например: проверено без радио)..." data-keydown="ach-meta-save" data-key="Enter" data-slug="${esc(slug)}" data-id="${esc(it.id)}" />
                  <button class="btn btn-primary u-h-28px u-fs-12px" data-action="ach-meta-save" data-slug="${esc(slug)}" data-id="${esc(it.id)}">Сохранить</button>
                  <button class="btn u-h-28px u-fs-12px" data-action="ach-meta-toggle" data-id="">Закрыть</button>
                </div>` : ""}
            </div>`;
          }).join("") : `<div class="u-p-28px u-ta-center u-c-text-muted u-fs-13px">По фильтру ничего не найдено.</div>`;
        })()}
      </div>
    ` : `
      <div class="card u-ta-center u-p-34px-20px">
        <div class="u-fs-15px u-fw-700 u-c-text-strong u-mb-6px">Ачивки ещё не загружены</div>
        <div class="u-fs-13px u-c-text-dim u-maxw-460px u-m-0-auto-14px">
          Для Steam и GOG Galaxy прогресс подтянется автоматически из локальных файлов без авторизации. Для остальных игр можно загрузить каталог из Steam Community и отмечать вручную.
        </div>
        <div class="u-d-flex u-gap-8px u-justify-center u-flex-wrap">
          <button class="btn btn-primary" data-action="ach-sync">Загрузить автоматически</button>
          <button class="btn" data-action="ach-source-open">Выбрать источник вручную</button>
          <button class="btn" data-action="ach-import-open">Импорт (CSV / JSON / HTML)</button>
        </div>
      </div>
    `}
  `;
}

async function renderAchievementsSubtab(container, g) {
  const reqId = ++STATE._renderReqId;
  const slug = g.meta.slug;
  if (!ACH_CACHE.has(slug)) {
    container.innerHTML = renderLoadingState("Загрузка ачивок...");
    const res = await callApi("get_game_achievements", [slug], { silent: true });
    if (res.ok && res.data) {
      ACH_CACHE.set(slug, res.data);
      _updateGameAchSummary(slug, res.data);
    }
    if (reqId !== STATE._renderReqId) return;
  }
  _paintAchievementsSubtab(container, g, ACH_CACHE.get(slug) || { items: [] });
}

function _rerenderAchTab() {
  const g = currentGame();
  const body = document.getElementById("subtabBody");
  if (g && body && STATE.subtab === "achievements") {
    _paintAchievementsSubtab(body, g, ACH_CACHE.get(g.meta.slug) || { items: [] });
  }
}

function setAchFilter(f) { ACH_UI.filter = f; _rerenderAchTab(); }
function setAchQuery(q) { ACH_UI.query = q; _rerenderAchTab(); }
function toggleAchShowHidden(v) { ACH_UI.showHidden = !!v; _rerenderAchTab(); }
function toggleAddCustomAchForm() { ACH_UI.showAddForm = !ACH_UI.showAddForm; _rerenderAchTab(); }
function setAchTypeFilter(v) { ACH_UI.typeFilter = v || "all"; _rerenderAchTab(); }
function setAchConfFilter(v) { ACH_UI.confFilter = v || "all"; _rerenderAchTab(); }
function setAchSort(v) {
  const next = _ACH_SORT_DEFAULT_DIR[v] ? v : "default";
  ACH_UI.sort = next;
  ACH_UI.sortDir = _ACH_SORT_DEFAULT_DIR[next] || "asc";
  _persistAchPrefs();
  _rerenderAchTab();
}
function toggleAchSortDir() {
  if (ACH_UI.sort === "default") return;
  ACH_UI.sortDir = ACH_UI.sortDir === "desc" ? "asc" : "desc";
  _persistAchPrefs();
  _rerenderAchTab();
}

function toggleAchMetaEditor(achId) {
  const sid = String(achId || "");
  ACH_UI.editingId = (ACH_UI.editingId === sid) ? "" : sid;
  _rerenderAchTab();
}

async function stepAchievementCounter(slug, achId, delta) {
  const doc = ACH_CACHE.get(slug);
  if (!doc || !Array.isArray(doc.items)) return;
  const it = doc.items.find((x) => String(x.id || "") === String(achId));
  if (!it) return;
  const nextVal = Math.max(0, Number(it.progress_current || 0) + Number(delta || 0));
  const res = await callApi(
    "update_achievement_meta",
    [slug, achId, null, null, nextVal, null, null, delta > 0],
    { onError: showToast }
  );
  if (res.ok && res.data) {
    ACH_CACHE.set(slug, res.data);
    _updateGameAchSummary(slug, res.data);
    _rerenderAchTab();
  }
}

async function saveAchMetaEditor(slug, achId) {
  const tEl = document.getElementById("achEditType");
  const cEl = document.getElementById("achEditConf");
  const curEl = document.getElementById("achEditCur");
  const tgtEl = document.getElementById("achEditTgt");
  const noteEl = document.getElementById("achEditNote");
  const aType = tEl ? tEl.value : "";
  const aConf = cEl ? cEl.value : "";
  const pCur = curEl ? Math.max(0, parseInt(curEl.value || "0", 10) || 0) : 0;
  const pTgt = tgtEl ? Math.max(0, parseInt(tgtEl.value || "0", 10) || 0) : 0;
  const note = noteEl ? noteEl.value.trim() : "";
  const res = await callApi(
    "update_achievement_meta",
    [slug, achId, aType, aConf, pCur, pTgt, note, true],
    { onError: showToast, fallbackError: "Ошибка сохранения" }
  );
  if (res.ok && res.data) {
    ACH_CACHE.set(slug, res.data);
    _updateGameAchSummary(slug, res.data);
    ACH_UI.editingId = "";
    _rerenderAchTab();
    showToast("Сохранено");
  }
}

async function syncCurrentGameAchievements(sourceMode = null, sourceRef = null) {
  const g = currentGame();
  if (!g || ACH_UI.syncing) return;
  const slug = g.meta.slug;
  ACH_UI.syncing = true;
  _rerenderAchTab();
  try {
    const res = await callApi("sync_game_achievements", [slug, sourceMode, sourceRef], { onError: showToast });
    if (res.data) {
      ACH_CACHE.set(slug, res.data);
      _updateGameAchSummary(slug, res.data);
    }
    if (res.ok) showToast(res.message || "Готово");
    await APP_HOOKS.checkNewIntegrationErrors("Ачивки");
  } finally {
    ACH_UI.syncing = false;
    if (STATE.subtab === "achievements") APP_HOOKS.renderMain();
  }
}

async function toggleAchievementItem(slug, achId, checked) {
  const res = await callApi("toggle_achievement", [slug, achId, !!checked], { onError: showToast });
  if (res.ok && res.data) {
    ACH_CACHE.set(slug, res.data);
    _updateGameAchSummary(slug, res.data);
    _rerenderAchTab();
  }
}

async function submitCustomAchievement() {
  const g = currentGame();
  if (!g) return;
  const nameEl = document.getElementById("achCustomName");
  const descEl = document.getElementById("achCustomDesc");
  const name = (nameEl && nameEl.value || "").trim();
  const desc = (descEl && descEl.value || "").trim();
  if (!name) {
    showToast("Введите название ачивки");
    return;
  }
  const typeEl = document.getElementById("achCustomType");
  const tgtEl = document.getElementById("achCustomTarget");
  const aType = typeEl ? typeEl.value : "";
  const pTgt = tgtEl ? Math.max(0, parseInt(tgtEl.value || "0", 10) || 0) : 0;
  const res = await callApi("add_custom_achievement", [g.meta.slug, name, desc, aType, pTgt], {
    onError: showToast,
    fallbackError: "Ошибка добавления",
  });
  if (res.ok && res.data) {
    ACH_CACHE.set(g.meta.slug, res.data);
    _updateGameAchSummary(g.meta.slug, res.data);
    ACH_UI.showAddForm = false;
    APP_HOOKS.renderMain();
  }
}

async function deleteCustomAchievementItem(slug, achId) {
  const res = await callApi("delete_custom_achievement", [slug, achId], { onError: showToast });
  if (res.ok && res.data) {
    ACH_CACHE.set(slug, res.data);
    _updateGameAchSummary(slug, res.data);
    APP_HOOKS.renderMain();
  }
}

function setAchImportFeedback(kind, msg, warnings) {
  const box = document.getElementById("achImportFeedback");
  if (!box) return;
  if (!msg && (!warnings || !warnings.length)) {
    setHidden(box, true);
    box.innerHTML = "";
    return;
  }
  const colors = {
    error: { bg: "rgba(255,107,107,0.12)", bd: "rgba(255,107,107,0.45)", fg: "var(--red-soft)" },
    warn: { bg: "rgba(246,185,91,0.12)", bd: "rgba(246,185,91,0.45)", fg: "var(--amber-soft)" },
    ok: { bg: "rgba(56,211,159,0.12)", bd: "rgba(56,211,159,0.45)", fg: "var(--green)" },
  };
  const st = colors[kind] || colors.error;
  setHidden(box, false);
  setElStyle(box, "background", st.bg);
  setElStyle(box, "border", `1px solid ${st.bd}`);
  setElStyle(box, "color", st.fg);
  let htmlOut = `<div>${esc(msg || "")}</div>`;
  if (Array.isArray(warnings) && warnings.length) {
    htmlOut += `<ul class="u-m-6px-0-0-18px u-p-0 u-c-amber-soft">${warnings.map((w) => `<li>${esc(w)}</li>`).join("")}</ul>`;
  }
  box.innerHTML = htmlOut;
}

function openAchImportModal() {
  const g = currentGame();
  if (!g) return;
  const ta = document.getElementById("achImportText");
  if (ta) ta.value = "";
  setAchImportFeedback("", "");
  openModal("achImportModal");
}

function _applyAchImportResult(slug, res) {
  if (!res) {
    setAchImportFeedback("error", "Импорт не вернул ответ.");
    showToast("Ошибка импорта ачивок");
    return;
  }
  if (res.cancelled) return;
  const warns = Array.isArray(res.warnings) ? res.warnings : [];
  if (!res.ok) {
    const errMsg = res.error || "Не удалось импортировать ачивки.";
    setAchImportFeedback("error", errMsg, warns);
    showToast(errMsg);
    return;
  }
  if (res.data) {
    ACH_CACHE.set(slug, res.data);
    _updateGameAchSummary(slug, res.data);
  }
  if (warns.length) {
    setAchImportFeedback("warn", res.message || "Импортировано с предупреждениями.", warns);
    showToast(res.message || "Импортировано с предупреждениями");
  } else {
    setAchImportFeedback("ok", res.message || "Ачивки импортированы.");
    showToast(res.message || "Ачивки импортированы");
    closeModal("achImportModal");
  }
  if (STATE.subtab === "achievements") APP_HOOKS.renderMain();
}

async function runAchImportFromFile(btnEl = null) {
  const g = currentGame();
  if (!g) return;
  const modeEl = document.getElementById("achImportMode");
  const mode = modeEl ? modeEl.value : "merge";
  await withBusyButton(btnEl, "Импорт...", async () => {
    setAchImportFeedback("warn", "Чтение и разбор файла...");
    const res = await callApi("import_achievements_file", [g.meta.slug, mode], { silent: true });
    _applyAchImportResult(g.meta.slug, res);
  });
}

async function runAchImportFromText(btnEl = null) {
  const g = currentGame();
  if (!g) return;
  const ta = document.getElementById("achImportText");
  const modeEl = document.getElementById("achImportMode");
  const raw = ta ? ta.value : "";
  const mode = modeEl ? modeEl.value : "merge";
  if (!raw.trim()) {
    setAchImportFeedback("error", "Вставьте CSV, JSON, HTML или список ачивок в поле выше.");
    return;
  }
  await withBusyButton(btnEl, "Импорт...", async () => {
    const res = await callApi("import_achievements_text", [g.meta.slug, raw, "", mode], { silent: true });
    _applyAchImportResult(g.meta.slug, res);
  });
}

async function openAchSourceModal() {
  const g = currentGame();
  if (!g) return;
  const hint = document.getElementById("achSourceHint");
  const inp = document.getElementById("achSourceSearchInput");
  const doc = ACH_CACHE.get(g.meta.slug) || {};
  if (hint) {
    hint.textContent = doc.active_source_label
      ? `Текущий источник: ${doc.active_source_label}${doc.auto_progress ? " (автопрогресс)" : " (ручные отметки)"}`
      : "Выберите, откуда загружать ачивки для этой игры.";
  }
  if (inp) inp.value = g.meta.title || "";
  openModal("achSourceModal");
  await searchAchWebSources();
}

const _achSearchCache = new Map();
const _ACH_SEARCH_CACHE_MAX = 24;

function _putAchSearchCache(key, value) {
  if (_achSearchCache.has(key)) _achSearchCache.delete(key);
  _achSearchCache.set(key, value);
  while (_achSearchCache.size > _ACH_SEARCH_CACHE_MAX) {
    const oldest = _achSearchCache.keys().next().value;
    if (oldest === undefined) break;
    _achSearchCache.delete(oldest);
  }
}

function setAchSearchProvider(prov) {
  const nextProv = prov || "steam_web";
  if (ACH_UI.searchProvider === nextProv) return;
  ACH_UI.searchProvider = nextProv;
  const sb = document.getElementById("achProvSteamBtn");
  const eb = document.getElementById("achProvEpicBtn");
  const rb = document.getElementById("achProvRaBtn");
  if (sb) sb.classList.toggle("active", ACH_UI.searchProvider === "steam_web");
  if (eb) eb.classList.toggle("active", ACH_UI.searchProvider === "epic_web");
  if (rb) rb.classList.toggle("active", ACH_UI.searchProvider === "retroachievements");
  const inp = document.getElementById("achSourceSearchInput");
  if (inp) {
    if (ACH_UI.searchProvider === "retroachievements") {
      inp.placeholder = "Название ретро-игры, ID или ссылка retroachievements.org/game/...";
    } else if (ACH_UI.searchProvider === "epic_web") {
      inp.placeholder = "Название игры или ссылка store.epicgames.com/achievements/...";
    } else {
      inp.placeholder = "Название игры или числовой Steam AppID...";
    }
  }
  searchAchWebSources(null, { force: false });
}

async function searchAchWebSources(btnEl = null, { force = false } = {}) {
  const g = currentGame();
  if (!g) return;
  const slug = g.meta.slug;
  const inp = document.getElementById("achSourceSearchInput");
  const locBox = document.getElementById("achLocalSourcesBox");
  const webBox = document.getElementById("achWebCandidatesBox");
  const q = (inp && inp.value || "").trim();
  const prov = ACH_UI.searchProvider || "steam_web";
  const cacheKey = `${slug}|${prov}|${q.toLowerCase()}`;

  let res = null;
  if (!force && _achSearchCache.has(cacheKey)) {
    ++_achSearchReqId;
    res = _achSearchCache.get(cacheKey);
  } else {
    const reqId = ++_achSearchReqId;
    if (webBox) webBox.innerHTML = renderLoadingState("Поиск источников...", { compact: true });
    res = await withBusyButton(btnEl, "Поиск...", () =>
      callApi("search_achievement_sources", [slug, q, prov], { silent: true }),
    );
    await APP_HOOKS.checkNewIntegrationErrors("Поиск ачивок");
    if (reqId !== _achSearchReqId || STATE.selectedSlug !== slug) return;
    if (!res.ok) {
      if (webBox) webBox.innerHTML = renderErrorBanner(res.error || "Ошибка поиска источников");
      return;
    }
    _putAchSearchCache(cacheKey, res);
  }

  const locals = res.local_sources || [];
  const cands = res.web_candidates || [];
  ACH_UI.localSources = locals;
  ACH_UI.searchCandidates = cands;

  if (locBox) {
    locBox.innerHTML = `
      <div class="ach-src-opt">
        <div>
          <div class="u-fs-13px u-fw-700 u-c-text-strong">Автовыбор</div>
          <div class="u-fs-12px u-c-text-muted">Сначала локальный автопрогресс (Steam / GOG Galaxy), иначе каталог Steam Community</div>
        </div>
        <button class="btn btn-primary u-h-30px u-fs-12px" data-action="ach-pick-mode" data-mode="auto">Выбрать</button>
      </div>
      ${locals.map((ls, idx) => `
        <div class="ach-src-opt ${ls.available ? "" : "disabled"}">
          <div>
            <div class="u-fs-13px u-fw-700 u-c-text-strong">${esc(ls.label)} <span class="badge-chip u-c-green u-fs-10d5px">Автопрогресс</span></div>
            <div class="u-fs-12px u-c-text-muted">${esc(ls.hint)}</div>
          </div>
          <button class="btn u-h-30px u-fs-12px" data-action="ach-pick-local" data-idx="${idx}">Выбрать</button>
        </div>
      `).join("")}
      <div class="ach-src-opt">
        <div>
          <div class="u-fs-13px u-fw-700 u-c-text-strong">Ручной список</div>
          <div class="u-fs-12px u-c-text-muted">Без загрузки из сети — только ваши отметки и пользовательские ачивки</div>
        </div>
        <button class="btn u-h-30px u-fs-12px" data-action="ach-pick-mode" data-mode="manual">Выбрать</button>
      </div>
    `;
  }

  if (webBox) {
    webBox.innerHTML = cands.length ? cands.map((c, idx) => {
      const safeIcon = isSafeUiUrl(c.icon) ? c.icon : "";
      const fallbackSvg = prov === "retroachievements"
        ? _achFallbackSvg("unlocked")
        : storeIconSvg(prov === "epic_web" ? "epic" : "steam");
      return `
        <div class="ach-src-opt">
          <div class="u-d-flex u-items-center u-gap-10px u-minw-0">
            <div class="ach-src-thumb">${safeIcon ? `<img src="${esc(safeIcon)}" alt="" />` : fallbackSvg}</div>
            <div class="u-minw-0">
              <div class="u-fs-13px u-fw-600 u-c-text-strong u-ov-hidden u-to-ellipsis u-ws-nowrap">${esc(c.title)}</div>
              <div class="u-fs-11d5px u-c-text-muted">${esc(c.hint)}</div>
            </div>
          </div>
          <button type="button" class="btn u-h-30px u-fs-12px u-shrink-0" data-action="ach-pick-web" data-idx="${idx}">Выбрать</button>
        </div>
      `;
    }).join("") : (res.web_error
      ? `<div class="u-fs-12d5px u-c-amber-soft u-bg-rgba-245-158-11-d08 u-bd-1px-solid-rgba-245-1-af2e8 u-br-8px u-p-10px-12px u-lh-1d45">${esc(res.web_error)}</div>`
      : `<div class="u-fs-12d5px u-c-text-muted u-p-8px-0">${prov === "retroachievements" ? "Ничего не найдено на RetroAchievements. Попробуйте английское название, числовой ID или вставьте ссылку retroachievements.org/game/..." : (prov === "epic_web" ? "Ничего не найдено в Epic Games Store. Попробуйте другое название или вставьте прямую ссылку store.epicgames.com/achievements/..." : "Ничего не найдено в Steam Store. Попробуйте другое название или введите числовой AppID.")}</div>`);
  }
}

async function pickAchSource(mode, ref) {
  closeModal("achSourceModal");
  await syncCurrentGameAchievements(mode, ref);
}

function registerAchievementsActions(reg) {
  reg.onClick("ach-sync", () => syncCurrentGameAchievements());
  reg.onClick("ach-source-open", () => openAchSourceModal());
  reg.onClick("ach-import-open", () => openAchImportModal());
  reg.onClick("ach-custom-toggle", () => toggleAddCustomAchForm());
  reg.onClick("ach-custom-submit", () => submitCustomAchievement());
  reg.onKeydown("ach-custom-submit", () => submitCustomAchievement());
  reg.onClick("ach-filter", (el) => setAchFilter(el.dataset.filter));
  reg.onChange("ach-type-filter", (el) => setAchTypeFilter(el.value));
  reg.onChange("ach-conf-filter", (el) => setAchConfFilter(el.value));
  reg.onChange("ach-sort", (el) => setAchSort(el.value));
  reg.onClick("ach-sort-dir", () => toggleAchSortDir());
  reg.onChange("ach-show-hidden", (el) => toggleAchShowHidden(el.checked));
  reg.onInput("ach-query", (el) => setAchQuery(el.value));
  reg.onChange("ach-toggle", (el) => toggleAchievementItem(el.dataset.slug, el.dataset.id, el.checked));
  reg.onClick("ach-counter-step", (el) => stepAchievementCounter(el.dataset.slug, el.dataset.id, Number(el.dataset.delta || 0)));
  reg.onClick("ach-meta-toggle", (el) => toggleAchMetaEditor(el.dataset.id || ""));
  reg.onClick("ach-custom-delete", (el) => deleteCustomAchievementItem(el.dataset.slug, el.dataset.id));
  reg.onClick("ach-meta-save", (el) => saveAchMetaEditor(el.dataset.slug, el.dataset.id));
  reg.onKeydown("ach-meta-save", (el) => saveAchMetaEditor(el.dataset.slug, el.dataset.id));
  reg.onClick("ach-provider", (el) => setAchSearchProvider(el.dataset.provider));
  reg.onClick("ach-search-web", (el) => searchAchWebSources(el, { force: true }));
  reg.onKeydown("ach-search-web", () => searchAchWebSources(null, { force: true }));
  reg.onClick("ach-import-file", (el) => runAchImportFromFile(el));
  reg.onClick("ach-import-text", (el) => runAchImportFromText(el));
  reg.onClick("ach-import-clear", () => {
    const ta = document.getElementById("achImportText");
    if (ta) ta.value = "";
    setAchImportFeedback("", "");
  });
  reg.onClick("ach-pick-mode", (el) => pickAchSource(el.dataset.mode, null));
  reg.onClick("ach-pick-local", (el) => {
    const ls = ACH_UI.localSources[Number(el.dataset.idx)];
    if (!ls) return;
    const ref = ls.app_id ? { source: ls.source, app_id: String(ls.app_id) } : null;
    pickAchSource(ls.source, ref);
  });
  reg.onClick("ach-pick-web", (el) => {
    const c = ACH_UI.searchCandidates[Number(el.dataset.idx)];
    if (!c) return;
    const prov = c.source || ACH_UI.searchProvider || "steam_web";
    pickAchSource(prov, {
      source: prov,
      app_id: String(c.app_id || ""),
      slug: String(c.slug || ""),
      title: String(c.title || ""),
    });
  });
}

export {
  onAchImgError,
  registerAchievementsActions,
  renderAchievementsSubtab,
  sortAchievementsList,
};

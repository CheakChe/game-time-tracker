/**
 * Слой 3 (Feature): вкладка «Настройки OCR и словари», пользовательские состояния,
 * сканер Steam/Epic/GOG, ручное добавление .exe, выбор источника/HLTB,
 * сетевая политика, резервное копирование .zip и импорт/экспорт профилей JSON.
 */

import { callApi, hasApiMethod, isApiReady } from "./api.js";
import { esc, fmtDur, formatBackupBytes, storeLabel } from "./utils.js";
import { APP_HOOKS, NET_SOURCE_META, STATE, currentGame } from "./state.js";
import {
  appConfirm,
  closeModal,
  hideBgJob,
  openModal,
  renderCandidateList,
  showBgJob,
  showToast,
} from "./ui_primitives.js";

let _scanPollTimer = null;
let _manCandidates = [];
let _manSelectedCandIdx = -1;
let _refCandidates = [];
let _refSelectedCandIdx = -1;
let _refCandMode = "main";
let _pendingBackupInspect = null;

function renderSettingsSubtab(container, g) {
  const m = g.meta;
  const p = g.profile;
  const states = ["DEATH", "LOADING", "PAUSE", "MENU", "SETTINGS", "INVENTORY", "CUTSCENE", "GAMEPLAY"];
  const kwRules = (p.keywords && p.keywords[STATE.kwState]) || { strong: [], weak: [] };
  const langVal = !p.ocr_languages
    ? "auto"
    : (p.ocr_languages.length === 1 && p.ocr_languages[0].startsWith("ru")
      ? "ru"
      : (p.ocr_languages.length === 1 && p.ocr_languages[0].startsWith("en") ? "en" : "auto"));

  container.innerHTML = `
    <div class="card csp-u179">
      <div class="csp-u247">
        <div class="card-title csp-u24">Основные настройки и OCR</div>
        <div class="csp-u20">
          <button class="btn" data-action="import-open">Импорт JSON</button>
          <button class="btn btn-primary" data-action="settings-save">Сохранить профиль</button>
        </div>
      </div>

      <div class="form-grid csp-u204">
        <div class="field"><label>Название игры</label><input id="setTitle" type="text" value="${esc(m.title)}" /></div>
        <div class="field"><label>Процесс для трекера (.exe)</label><input id="setProc" type="text" value="${esc(p.process_name)}" /></div>
        <div class="field"><label>Путь к .exe (для кнопки Играть)</label><input id="setExePath" type="text" value="${esc(m.executable_path)}" /></div>
        <div class="field"><label>URI запуска (Steam / Epic)</label><input id="setLaunchUri" type="text" value="${esc(m.launch_uri)}" /></div>
      </div>

      <details class="csp-u248">
        <summary class="csp-u249">Метаданные и время прохождения (ручная правка)</summary>
        <div class="form-grid csp-u250">
          <div class="field"><label>Разработчик</label><input id="setMetaDev" type="text" value="${esc(m.developer || "")}" placeholder="Напр. Team Silent" /></div>
          <div class="field"><label>Издатель</label><input id="setMetaPub" type="text" value="${esc(m.publisher || "")}" placeholder="Напр. Konami" /></div>
          <div class="field"><label>Дата релиза</label><input id="setMetaRel" type="text" value="${esc(m.release_date || "")}" placeholder="YYYY-MM-DD или YYYY" /></div>
          <div class="field"><label>Версия</label><input id="setMetaVer" type="text" value="${esc(m.version || "")}" placeholder="Напр. 1.04" /></div>
          <div class="field csp-u251"><label>Жанры (через запятую)</label><input id="setMetaGenres" type="text" value="${esc((m.genres || []).join(", "))}" placeholder="Survival horror, Action" /></div>
          <div class="field"><label>HLTB: Сюжет (часы)</label><input id="setHltbMain" type="number" step="0.5" min="0" max="2000" value="${m.hltb_main_hours || 0}" /></div>
          <div class="field"><label>HLTB: Сюжет + Доп. (часы)</label><input id="setHltbExtra" type="number" step="0.5" min="0" max="2000" value="${m.hltb_extra_hours || 0}" /></div>
          <div class="field"><label>HLTB: 100% (часы)</label><input id="setHltbComp" type="number" step="0.5" min="0" max="2000" value="${m.hltb_complete_hours || 0}" /></div>
          <div class="field csp-u251"><label>Описание</label><textarea class="csp-u252" id="setMetaDesc" rows="3">${esc(m.description || "")}</textarea></div>
        </div>
      </details>

      <div class="csp-u253">
        <label class="check-row"><input id="setEnabled" type="checkbox" ${p.enabled ? "checked" : ""} /> Отслеживать игру</label>
        <label class="check-row"><input id="setOcrEnabled" type="checkbox" ${p.ocr_enabled ? "checked" : ""} /> Включить OCR (WinRT)</label>
        <label class="check-row"><input id="setCursorOnly" type="checkbox" ${p.ocr_only_when_cursor_visible ? "checked" : ""} /> OCR только при видимом курсоре</label>
        <label class="check-row"><input id="setCountInv" type="checkbox" ${p.count_inventory_as_play ? "checked" : ""} /> Считать инвентарь / карту частью игры</label>
        <label class="check-row"><input id="setCountCut" type="checkbox" ${p.count_cutscenes_as_play ? "checked" : ""} /> Считать катсцены частью игры</label>
        <label class="check-row"><input id="setDeathOn" type="checkbox" ${p.death_tracking_enabled ? "checked" : ""} /> Вести счётчик смертей</label>
      </div>

      <div class="form-grid">
        <div class="field">
          <label>Язык OCR</label>
          <select id="setOcrLang">
            <option value="auto" ${langVal === "auto" ? "selected" : ""}>Авто (ru + en)</option>
            <option value="ru" ${langVal === "ru" ? "selected" : ""}>Только русский (ru)</option>
            <option value="en" ${langVal === "en" ? "selected" : ""}>Только английский (en)</option>
          </select>
        </div>
        <div class="field"><label>Интервал OCR (сек)</label><input id="setOcrInt" type="number" step="0.5" min="0.5" max="15" value="${p.ocr_interval_sec}" /></div>
        <div class="field"><label>Таймаут AFK (сек)</label><input id="setIdle" type="number" step="5" min="5" max="3600" value="${p.idle_timeout_sec}" /></div>
        <div class="field"><label>Антидребезг (тики OCR)</label><input id="setDebounce" type="number" step="1" min="1" max="5" value="${p.debounce_ticks}" /></div>
        <div class="field"><label>Cooldown смерти (сек)</label><input id="setDeathCd" type="number" step="1" min="1" max="120" value="${p.death_cooldown_sec}" /></div>
        <div class="field"><label>Опрос при затемнении (сек)</label><input id="setDeathProbe" type="number" step="0.05" min="0.1" max="1.0" value="${p.death_probe_interval_sec}" /></div>
        <div class="field"><label>Порог чёрного экрана (std, ниже для тёмных игр)</label><input id="setBlackStd" type="number" step="0.5" min="0.5" max="25" value="${p.black_screen_std_threshold}" /></div>
        <div class="field"><label>Стартовые заставки (сек)</label><input id="setStartup" type="number" step="5" min="0" max="300" value="${p.startup_grace_sec}" /></div>
      </div>
    </div>

    <div class="card">
      <div class="csp-u254">
        <div class="csp-u94">
          <div class="card-title csp-u24">Ключевые слова состояния:</div>
          <select class="csp-u255" id="kwStateSel" data-change="settings-kw-state">
            ${states.map((s) => `<option value="${s}" ${STATE.kwState === s ? "selected" : ""}>${s}</option>`).join("")}
          </select>
        </div>
        <button class="btn btn-primary" data-action="settings-save">Сохранить слова</button>
      </div>
      <div class="field csp-u166">
        <label>Сильные слова (strong — 3 балла, достаточно 1 совпадения, через запятую)</label>
        <textarea id="kwStrong" rows="3">${esc((kwRules.strong || []).join(", "))}</textarea>
      </div>
      <div class="field">
        <label>Слабые слова (weak — 1 балл, нужно 2+ совпадения, через запятую)</label>
        <textarea id="kwWeak" rows="3">${esc((kwRules.weak || []).join(", "))}</textarea>
      </div>
    </div>

    <div class="card csp-u256">
      <div class="csp-u254">
        <div>
          <div class="card-title csp-u24">Кастомные состояния и ключевые слова (${(p.custom_states || []).length})</div>
          <div class="csp-u200">Задайте свои состояния (например, Диалоги, Карта, Крафт) и слова OCR, по которым трекер будет их определять</div>
        </div>
      </div>

      ${(p.custom_states || []).length ? (p.custom_states || []).map((cs, idx) => `
        <div class="cs-list-item">
          <div class="csp-u257">
            <div class="csp-u122">
              <span class="cs-swatch" data-dyn-bg="${esc(cs.color || "var(--purple)")}"></span>
              <b>${esc(cs.label || cs.name)}</b>
              <span class="ann-pill ${cs.count_as_play ? "ann-pill-active" : "ann-pill-seg"}">${cs.count_as_play ? "Чистая игра" : "Не считается в чистую"}</span>
            </div>
            <div class="csp-u258">
              Сильные: ${esc((cs.strong || []).join(", ") || "—")}${(cs.weak && cs.weak.length) ? " · Слабые: " + esc(cs.weak.join(", ")) : ""}
            </div>
          </div>
          <div class="csp-u259">
            <button class="btn csp-u156" data-action="cs-edit" data-idx="${idx}">Изменить</button>
            <button class="btn btn-danger csp-u156" data-action="cs-delete" data-idx="${idx}">Удалить</button>
          </div>
        </div>
      `).join("") : `<div class="csp-u260">Кастомных состояний пока нет.</div>`}

      <div class="csp-u261">
        <div class="csp-u262" id="csFormTitle">${STATE.editingCsIdx >= 0 ? "Редактировать состояние" : "Новое кастомное состояние"}</div>
        <div class="form-grid csp-u166">
          <div class="field">
            <label>Название состояния</label>
            <input id="csName" type="text" placeholder="Например: Диалоги, Карта, Крафт" />
          </div>
          <div class="field">
            <label>Цвет на графиках и лентах</label>
            <div class="csp-u263">
              <input class="csp-u264" id="csColor" type="color" value="#a855f7" />
              <label class="check-row csp-u79"><input id="csCountPlay" type="checkbox" checked /> Считать за чистую игру</label>
            </div>
          </div>
        </div>
        <div class="field csp-u265">
          <label>Сильные ключевые слова (1 совпадение, через запятую)</label>
          <input id="csStrong" type="text" placeholder="пропустить диалог, ответить, выбор реплики" />
        </div>
        <div class="field csp-u166">
          <label>Слабые ключевые слова (нужно 2+ совпадения, необязательно)</label>
          <input id="csWeak" type="text" placeholder="далее, назад" />
        </div>
        <div class="csp-u20">
          <button class="btn btn-primary csp-u229" data-action="cs-save">${STATE.editingCsIdx >= 0 ? "Сохранить состояние" : "Добавить состояние"}</button>
          ${STATE.editingCsIdx >= 0 ? `<button class="btn csp-u266" data-action="cs-cancel">Отмена</button>` : ""}
        </div>
      </div>
    </div>`;
}

function switchKwState(newState) {
  const g = currentGame();
  if (g) {
    const sEl = document.getElementById("kwStrong");
    const wEl = document.getElementById("kwWeak");
    if (sEl && wEl) {
      g.profile.keywords = g.profile.keywords || {};
      g.profile.keywords[STATE.kwState] = {
        strong: sEl.value.split(",").map((x) => x.trim().toLowerCase()).filter(Boolean),
        weak: wEl.value.split(",").map((x) => x.trim().toLowerCase()).filter(Boolean),
      };
    }
  }
  STATE.kwState = newState;
  APP_HOOKS.renderMain();
}

async function saveCurrentSettings() {
  const g = currentGame();
  if (!g) return;
  const kwStrong = (document.getElementById("kwStrong")?.value || "").split(",").map((x) => x.trim().toLowerCase()).filter(Boolean);
  const kwWeak = (document.getElementById("kwWeak")?.value || "").split(",").map((x) => x.trim().toLowerCase()).filter(Boolean);
  const keywords = Object.assign({}, g.profile.keywords || {});
  keywords[STATE.kwState] = { strong: kwStrong, weak: kwWeak };

  const langChoice = document.getElementById("setOcrLang")?.value || "auto";
  const payload = {
    slug: g.meta.slug,
    meta: {
      title: (document.getElementById("setTitle")?.value || "").trim(),
      executable_path: (document.getElementById("setExePath")?.value || "").trim(),
      launch_uri: (document.getElementById("setLaunchUri")?.value || "").trim(),
      developer: (document.getElementById("setMetaDev")?.value || "").trim(),
      publisher: (document.getElementById("setMetaPub")?.value || "").trim(),
      release_date: (document.getElementById("setMetaRel")?.value || "").trim(),
      version: (document.getElementById("setMetaVer")?.value || "").trim(),
      genres: (document.getElementById("setMetaGenres")?.value || "").trim(),
      description: (document.getElementById("setMetaDesc")?.value || "").trim(),
      hltb_main_hours: parseFloat(document.getElementById("setHltbMain")?.value || "0") || 0,
      hltb_extra_hours: parseFloat(document.getElementById("setHltbExtra")?.value || "0") || 0,
      hltb_complete_hours: parseFloat(document.getElementById("setHltbComp")?.value || "0") || 0,
    },
    profile: {
      process_name: (document.getElementById("setProc")?.value || "").trim(),
      enabled: !!document.getElementById("setEnabled")?.checked,
      ocr_enabled: !!document.getElementById("setOcrEnabled")?.checked,
      ocr_only_when_cursor_visible: !!document.getElementById("setCursorOnly")?.checked,
      count_inventory_as_play: !!document.getElementById("setCountInv")?.checked,
      count_cutscenes_as_play: !!document.getElementById("setCountCut")?.checked,
      death_tracking_enabled: !!document.getElementById("setDeathOn")?.checked,
      ocr_languages: langChoice === "auto" ? null : [langChoice],
      ocr_interval_sec: parseFloat(document.getElementById("setOcrInt")?.value) || 1.5,
      idle_timeout_sec: parseFloat(document.getElementById("setIdle")?.value) || 30.0,
      debounce_ticks: parseInt(document.getElementById("setDebounce")?.value, 10) || 2,
      death_cooldown_sec: parseFloat(document.getElementById("setDeathCd")?.value) || 15.0,
      death_probe_interval_sec: parseFloat(document.getElementById("setDeathProbe")?.value) || 0.2,
      black_screen_std_threshold: parseFloat(document.getElementById("setBlackStd")?.value) || 8.0,
      startup_grace_sec: parseFloat(document.getElementById("setStartup")?.value) || 45.0,
      keywords,
      custom_states: g.profile.custom_states || [],
    },
  };
  const res = await callApi("save_game_settings", [payload]);
  showToast((res && res.message) || "Сохранено");
  await APP_HOOKS.bootstrap();
}

function editCustomState(idx) {
  const g = currentGame();
  if (!g) return;
  const list = g.profile.custom_states || [];
  const cs = list[idx];
  if (!cs) return;
  STATE.editingCsIdx = idx;
  APP_HOOKS.renderMain();
  setTimeout(() => {
    const n = document.getElementById("csName");
    const c = document.getElementById("csColor");
    const p = document.getElementById("csCountPlay");
    const s = document.getElementById("csStrong");
    const w = document.getElementById("csWeak");
    if (n) n.value = cs.label || cs.name || "";
    if (c) c.value = cs.color || "#a855f7";
    if (p) p.checked = !!cs.count_as_play;
    if (s) s.value = (cs.strong || []).join(", ");
    if (w) w.value = (cs.weak || []).join(", ");
    if (n) n.focus();
  }, 30);
}

function cancelEditCustomState() {
  STATE.editingCsIdx = -1;
  APP_HOOKS.renderMain();
}

async function saveCustomStateForm() {
  const g = currentGame();
  if (!g) return;
  const nameVal = (document.getElementById("csName")?.value || "").trim();
  if (!nameVal) { showToast("Введите название состояния"); return; }
  const colorVal = (document.getElementById("csColor")?.value || "#a855f7").trim();
  const countPlay = !!document.getElementById("csCountPlay")?.checked;
  const strong = (document.getElementById("csStrong")?.value || "").split(",").map((x) => x.trim().toLowerCase()).filter(Boolean);
  const weak = (document.getElementById("csWeak")?.value || "").split(",").map((x) => x.trim().toLowerCase()).filter(Boolean);
  if (!strong.length && !weak.length) {
    showToast("Добавьте хотя бы одно ключевое слово");
    return;
  }
  const entry = { name: nameVal, label: nameVal, color: colorVal, count_as_play: countPlay, strong, weak };
  g.profile.custom_states = Array.isArray(g.profile.custom_states) ? [...g.profile.custom_states] : [];
  if (STATE.editingCsIdx >= 0 && STATE.editingCsIdx < g.profile.custom_states.length) {
    g.profile.custom_states[STATE.editingCsIdx] = entry;
  } else {
    g.profile.custom_states.push(entry);
  }
  STATE.editingCsIdx = -1;
  await saveCurrentSettings();
}

async function deleteCustomState(idx) {
  const g = currentGame();
  if (!g || !Array.isArray(g.profile.custom_states)) return;
  g.profile.custom_states.splice(idx, 1);
  if (STATE.editingCsIdx === idx) STATE.editingCsIdx = -1;
  await saveCurrentSettings();
}

/* Scan Modal & Live Progress */
function renderScannedList(games) {
  STATE.scanned = games || [];
  const progBox = document.getElementById("scanProgBox");
  if (progBox) progBox.style.display = "none";
  const stEl = document.getElementById("scanStatus");
  if (stEl) {
    if (STATE.scanned.length) {
      stEl.innerHTML = `<div class="csp-u267">
        <span>Найдено игр: <b>${STATE.scanned.length}</b></span>
        <div class="csp-u52">
          <button class="btn csp-u156" data-action="scan-select" data-mode="all">Выбрать все (обновить мета)</button>
          <button class="btn csp-u156" data-action="scan-select" data-mode="new">Только новые</button>
        </div>
      </div>`;
    } else {
      stEl.textContent = "Установленные игры в Steam / Epic / GOG не найдены.";
    }
  }
  const listEl = document.getElementById("scanList");
  if (!listEl) return;
  listEl.innerHTML = STATE.scanned.map((g, i) => {
    const checked = !g.already_added || !!g.needs_relink;
    const badge = g.already_added
      ? (g.needs_relink
        ? `<span class="csp-u268">Обновить привязку и метаданные</span>`
        : `<span class="csp-u269">В библиотеке (можно обновить мета)</span>`)
      : `<span class="csp-u270">Новая</span>`;
    return `
      <label class="check-row csp-u271">
        <div class="csp-u272">
          <input type="checkbox" class="scan-chk" data-idx="${i}" ${checked ? "checked" : ""} />
          <div class="csp-u144">
            <div class="csp-u273">${esc(g.title)}</div>
            <div class="csp-u176">${esc(storeLabel(g.store))} · ${esc(g.process_name)}${g.store_playtime_sec > 0 ? ` · ${fmtDur(g.store_playtime_sec)}` : ""}</div>
          </div>
        </div>
        ${badge}
      </label>`;
  }).join("");
}

async function openScanModal() {
  openModal("scanModal");
  const stEl = document.getElementById("scanStatus");
  const listEl = document.getElementById("scanList");
  if (stEl) stEl.textContent = "Сканирую Steam, Epic Games и GOG...";
  if (listEl) listEl.innerHTML = "";
  const progBox = document.getElementById("scanProgBox");
  if (progBox) {
    progBox.style.display = "block";
    document.getElementById("scanProgDetail").textContent = "Подготовка сканера...";
    document.getElementById("scanProgPct").textContent = "5%";
    document.getElementById("scanProgFill").style.width = "5%";
  }

  if (hasApiMethod("start_scan_installed_games")) {
    const st = await callApi("start_scan_installed_games");
    if (!st || !st.ok) {
      showToast((st && st.message) || "Сканирование уже идёт");
      return;
    }
    clearInterval(_scanPollTimer);
    _scanPollTimer = setInterval(async () => {
      try {
        const p = await callApi("get_scan_progress", [], { silent: true });
        if (!p) return;
        document.getElementById("scanStatus").textContent = p.message || "Сканирование...";
        document.getElementById("scanProgDetail").textContent = p.detail || "";
        document.getElementById("scanProgPct").textContent = `${p.percent || 0}%`;
        document.getElementById("scanProgFill").style.width = `${Math.max(4, p.percent || 0)}%`;
        if (!p.active) {
          clearInterval(_scanPollTimer);
          _scanPollTimer = null;
          if (p.phase === "scan_done" && p.result) {
            renderScannedList(p.result.games || []);
            await APP_HOOKS.checkNewIntegrationErrors("Сканирование ПК");
          } else if (p.phase === "error") {
            if (progBox) progBox.style.display = "none";
            document.getElementById("scanStatus").textContent = p.message || "Ошибка сканирования";
          }
        }
      } catch (_) { /* ignore polling hiccup */ }
    }, 220);
  } else {
    const res = await callApi("scan_installed_games");
    renderScannedList((res && res.games) || []);
    await APP_HOOKS.checkNewIntegrationErrors("Сканирование ПК");
  }
}

function setScanSelection(mode) {
  document.querySelectorAll(".scan-chk").forEach((el) => {
    const g = STATE.scanned[Number(el.dataset.idx)];
    el.checked = (mode === "all") ? true : (!g.already_added);
  });
}

async function confirmAddScanned() {
  const indices = [...document.querySelectorAll(".scan-chk:checked")].map((el) => Number(el.dataset.idx));
  const chosen = indices.map((i) => STATE.scanned[i]);
  if (!chosen.length) { closeModal("scanModal"); return; }
  const fetchCovers = !!document.getElementById("scanFetchCovers")?.checked;
  closeModal("scanModal");

  if (hasApiMethod("start_add_scanned_games")) {
    showBgJob(`Добавление игр (0/${chosen.length})...`, "Запуск фоновой загрузки...", 4, false);
    const st = await callApi("start_add_scanned_games", [chosen, fetchCovers]);
    if (!st || !st.ok) {
      hideBgJob();
      showToast((st && st.message) || "Не удалось запустить импорт");
      return;
    }
    clearInterval(_scanPollTimer);
    _scanPollTimer = setInterval(async () => {
      try {
        const p = await callApi("get_scan_progress", [], { silent: true });
        if (!p) return;
        showBgJob(p.message || "Обработка...", p.detail || "", p.percent || 0, false);
        if (!p.active) {
          clearInterval(_scanPollTimer);
          _scanPollTimer = null;
          setTimeout(hideBgJob, 900);
          showToast(p.message || "Готово");
          await APP_HOOKS.bootstrap();
        }
      } catch (_) { /* ignore polling hiccup */ }
    }, 250);
  } else {
    showBgJob(`Добавляю ${chosen.length} игр...`, "Загружаю обложки и описания...", 50, true);
    const res = await callApi("add_scanned_games", [chosen, fetchCovers]);
    hideBgJob();
    showToast((res && res.message) || "Игры добавлены");
    await APP_HOOKS.bootstrap();
  }
}

/* Network Policy Modal */
function updateNetPolicyButton() {
  const btn = document.getElementById("netPolicyBtn");
  if (!btn) return;
  const pol = STATE.networkPolicy || {};
  if (pol.offline_mode) {
    btn.textContent = "Офлайн";
    btn.style.color = "var(--amber)";
    btn.style.borderColor = "rgba(245,158,11,0.45)";
    btn.style.background = "rgba(245,158,11,0.10)";
    btn.title = "Офлайн-режим: все внешние запросы отключены";
  } else {
    const srcs = pol.enabled_sources || {};
    const total = NET_SOURCE_META.length;
    const active = NET_SOURCE_META.filter((s) => srcs[s.key] !== false).length;
    btn.textContent = active < total ? `Сеть (${active}/${total})` : "Сеть";
    btn.style.color = "";
    btn.style.borderColor = "";
    btn.style.background = "";
    btn.title = `Приватность и сетевые источники (активно ${active} из ${total})`;
  }
}

function openNetPolicyModal() {
  const pol = STATE.networkPolicy || { offline_mode: false, enabled_sources: {} };
  const srcs = pol.enabled_sources || {};
  const offCb = document.getElementById("netOfflineCb");
  if (offCb) offCb.checked = !!pol.offline_mode;
  const raInp = document.getElementById("netRaApiKeyInput");
  if (raInp) raInp.value = String(pol.ra_api_key || "");
  const list = document.getElementById("netSourcesList");
  if (list) {
    list.innerHTML = NET_SOURCE_META.map((s) => `
      <label class="check-row csp-u79">
        <input type="checkbox" class="net-src-cb" data-src="${s.key}" ${srcs[s.key] !== false ? "checked" : ""} />
        <span>${esc(s.label)}</span>
      </label>`).join("");
  }
  onNetOfflineToggle();
  openModal("netPolicyModal");
}

function onNetOfflineToggle() {
  const off = !!document.getElementById("netOfflineCb")?.checked;
  const wrap = document.getElementById("netSourcesWrap");
  if (wrap) {
    wrap.style.opacity = off ? "0.45" : "1";
    wrap.style.pointerEvents = off ? "none" : "auto";
  }
}

function toggleAllNetSources(val) {
  document.querySelectorAll(".net-src-cb").forEach((cb) => { cb.checked = !!val; });
}

async function saveNetPolicyModal() {
  const offline = !!document.getElementById("netOfflineCb")?.checked;
  const enabled_sources = {};
  document.querySelectorAll(".net-src-cb").forEach((cb) => {
    enabled_sources[cb.getAttribute("data-src")] = !!cb.checked;
  });
  closeModal("netPolicyModal");
  const raInp = document.getElementById("netRaApiKeyInput");
  const ra_api_key = raInp ? raInp.value.trim() : "";
  const res = await callApi("set_network_policy", [{ offline_mode: offline, enabled_sources, ra_api_key }]);
  if (res && res.policy) {
    STATE.networkPolicy = res.policy;
    updateNetPolicyButton();
  }
  showToast((res && res.message) || "Настройки сети сохранены");
}

/* Backup Modal */
function cancelBackupRestorePreview() {
  _pendingBackupInspect = null;
  const box = document.getElementById("backupInspectBox");
  const cancelBtn = document.getElementById("backupConfirmCancelBtn");
  const confirmBtn = document.getElementById("backupConfirmRestoreBtn");
  if (box) { box.style.display = "none"; box.innerHTML = ""; }
  if (cancelBtn) cancelBtn.style.display = "none";
  if (confirmBtn) confirmBtn.style.display = "none";
}

async function openBackupModal() {
  cancelBackupRestorePreview();
  const cb = document.getElementById("backupAllCoversCb");
  if (cb) cb.checked = false;
  const mergeRadio = document.querySelector('input[name="backupRestoreMode"][value="merge"]');
  if (mergeRadio) mergeRadio.checked = true;
  openModal("backupModal");
  await refreshBackupStats();
}

async function refreshBackupStats() {
  const el = document.getElementById("backupStatsText");
  const cb = document.getElementById("backupAllCoversCb");
  if (!el || !isApiReady()) return;
  el.textContent = "Подсчёт данных…";
  try {
    const res = await callApi("get_backup_stats", [!!(cb && cb.checked)]);
    if (res && res.ok) {
      el.textContent = `Игр: ${res.games_count} · Файлов: ${res.files_count} · ~${formatBackupBytes(res.raw_bytes)} до сжатия`;
    } else {
      el.textContent = (res && res.message) || "Не удалось подсчитать данные";
    }
  } catch (_) {
    el.textContent = "Ошибка подсчёта данных";
  }
}

async function runExportBackupZip() {
  if (!isApiReady()) return;
  const btn = document.getElementById("backupExportBtn");
  const cb = document.getElementById("backupAllCoversCb");
  if (btn) { btn.disabled = true; btn.textContent = "Сохранение…"; }
  try {
    const res = await callApi("export_backup_zip", [!!(cb && cb.checked)]);
    if (res && res.cancelled) return;
    showToast((res && res.message) || (res && res.ok ? "Бэкап сохранён" : "Не удалось создать бэкап"));
  } catch (e) {
    showToast("Ошибка создания бэкапа: " + (e && e.message ? e.message : String(e)));
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "Сохранить .zip"; }
  }
}

async function pickBackupZipForRestore() {
  if (!isApiReady()) return;
  const btn = document.getElementById("backupPickBtn");
  if (btn) btn.disabled = true;
  try {
    const res = await callApi("pick_backup_zip");
    if (!res || res.cancelled) return;
    if (!res.ok) {
      cancelBackupRestorePreview();
      showToast(res.message || "Некорректный файл бэкапа");
      return;
    }
    _pendingBackupInspect = res;
    const box = document.getElementById("backupInspectBox");
    const cancelBtn = document.getElementById("backupConfirmCancelBtn");
    const confirmBtn = document.getElementById("backupConfirmRestoreBtn");
    const dt = res.created_at ? res.created_at.replace("T", " ").replace("Z", " UTC") : "неизвестно";
    if (box) {
      box.innerHTML =
        `<div class="csp-u274">${esc(res.filename)}</div>`
        + `<div class="csp-u173">Создан: ${esc(dt)} · Игр: <strong class="csp-u83">${res.games_count}</strong> · Файлов: ${res.files_count} · ${formatBackupBytes(res.archive_bytes)}</div>`
        + `<div class="csp-u275">✓ Целостность архива и SHA-256 подтверждены</div>`;
      box.style.display = "block";
    }
    if (cancelBtn) cancelBtn.style.display = "";
    if (confirmBtn) confirmBtn.style.display = "";
  } catch (e) {
    showToast("Ошибка чтения архива: " + (e && e.message ? e.message : String(e)));
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function confirmRestoreBackupZip() {
  if (!isApiReady() || !_pendingBackupInspect || !_pendingBackupInspect.path) return;
  const modeEl = document.querySelector('input[name="backupRestoreMode"]:checked');
  const mode = modeEl ? modeEl.value : "merge";
  const btn = document.getElementById("backupConfirmRestoreBtn");
  if (btn) { btn.disabled = true; btn.textContent = "Восстановление…"; }
  try {
    const res = await callApi("restore_backup_zip", [_pendingBackupInspect.path, mode]);
    if (!res || !res.ok) {
      showToast((res && res.message) || "Не удалось восстановить бэкап");
      return;
    }
    closeModal("backupModal");
    cancelBackupRestorePreview();
    if (mode === "replace") {
      STATE._uiPrefsLoaded = false;
    }
    await APP_HOOKS.bootstrap();
    showToast(res.message || "Бэкап восстановлен");
  } catch (e) {
    showToast("Ошибка восстановления: " + (e && e.message ? e.message : String(e)));
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "Восстановить"; }
  }
}

/* Manual Add Game Modal */
function openAddManualModal() {
  document.getElementById("manTitle").value = "";
  document.getElementById("manExePath").value = "";
  document.getElementById("manProc").value = "";
  document.getElementById("manArgs").value = "";
  document.getElementById("manFetchCover").checked = !(STATE.networkPolicy && STATE.networkPolicy.offline_mode);
  _manCandidates = [];
  _manSelectedCandIdx = -1;
  const box = document.getElementById("manCandidatesBox");
  if (box) { box.style.display = "none"; box.innerHTML = ""; }
  const btn = document.getElementById("manSearchCandsBtn");
  if (btn) btn.style.display = "";
  openModal("manualModal");
}

function onManFetchToggle(checked) {
  const btn = document.getElementById("manSearchCandsBtn");
  const box = document.getElementById("manCandidatesBox");
  if (btn) btn.style.display = checked ? "" : "none";
  if (!checked && box) box.style.display = "none";
}

function renderManualCandidates() {
  const box = document.getElementById("manCandidatesBox");
  if (!box) return;
  box.style.display = "flex";
  renderCandidateList(box, {
    items: _manCandidates,
    selectedIdx: _manSelectedCandIdx,
    radioName: "manCand",
    changeAction: "manual-cand-select",
    autoTitle: "Автовыбор (по умолчанию)",
    autoSub: "Автоматически подобрать лучший источник",
    emptyText: "Ничего не найдено — попробуйте уточнить название (например, добавить год выхода).",
    showAutoWhenEmpty: false,
  });
}

async function searchManualCandidates() {
  const title = (document.getElementById("manTitle")?.value || "").trim();
  if (!title) { showToast("Сначала введите название игры"); return; }
  const box = document.getElementById("manCandidatesBox");
  if (box) {
    box.style.display = "flex";
    box.innerHTML = `<div class="cand-empty">Поиск вариантов в Steam, GOG, HLTB и Wikipedia...</div>`;
  }
  const res = await callApi("search_game_candidates", [title]);
  _manCandidates = (res && Array.isArray(res.candidates)) ? res.candidates : [];
  _manSelectedCandIdx = _manCandidates.length ? 0 : -1;
  renderManualCandidates();
}

async function pickManualExe() {
  const res = await callApi("pick_exe_file");
  if (res && res.path) {
    document.getElementById("manExePath").value = res.path;
    document.getElementById("manProc").value = res.process_name;
    if (!document.getElementById("manTitle").value.trim()) {
      document.getElementById("manTitle").value = res.stem;
    }
  }
}

async function confirmAddManual() {
  const title = document.getElementById("manTitle").value.trim();
  const exePath = document.getElementById("manExePath").value.trim();
  const proc = document.getElementById("manProc").value.trim();
  const args = document.getElementById("manArgs").value.trim();
  const fetchCover = document.getElementById("manFetchCover").checked;
  if (!title && !proc) { showToast("Укажите название или .exe"); return; }
  closeModal("manualModal");
  const chosen = (fetchCover && _manSelectedCandIdx >= 0 && _manCandidates[_manSelectedCandIdx])
    ? _manCandidates[_manSelectedCandIdx]
    : null;
  showBgJob(
    `Добавление «${title || proc}»...`,
    fetchCover ? "Загружаю метаданные, обложку, HLTB и данные с диска..." : "Сканирую локальные данные с диска...",
    0,
    true,
  );
  try {
    const res = await callApi("add_manual_game", [title, exePath, proc, args, fetchCover, chosen]);
    showToast((res && res.message) || "Добавлено");
    await APP_HOOKS.checkNewIntegrationErrors("Добавление игры");
    if (res && res.slug) STATE.selectedSlug = res.slug;
    await APP_HOOKS.bootstrap();
  } catch (_) {
    showToast("Ошибка при добавлении игры");
  } finally {
    hideBgJob();
  }
}

/* Refresh Source / HLTB Candidate Modal */
function updateRefreshCandHeader(m) {
  const bMain = document.getElementById("refModeMainBtn");
  const bHltb = document.getElementById("refModeHltbBtn");
  if (bMain) bMain.className = _refCandMode === "main" ? "btn btn-primary" : "btn";
  if (bHltb) bHltb.className = _refCandMode === "hltb" ? "btn btn-primary" : "btn";
  const hint = document.getElementById("refCandHint");
  if (hint) {
    if (_refCandMode === "hltb") {
      const href = m && m.hltb_source_ref;
      if (href && href.id) {
        hint.textContent = `Сейчас закреплён HLTB: «${href.title || m.title}»${href.year ? " (" + href.year + ")" : ""}. Обновятся только часы прохождения — обложка и описание не изменятся.`;
      } else if (m && (m.hltb_main_hours > 0 || m.hltb_extra_hours > 0 || m.hltb_completionist_hours > 0)) {
        const hMain = m.hltb_main_hours > 0 ? `${m.hltb_main_hours} ч` : "—";
        hint.textContent = `Сейчас: Автоподбор HLTB (основная: ${hMain}). Выберите конкретную запись, чтобы закрепить её — обложка и описание не изменятся.`;
      } else {
        hint.textContent = "Сейчас: HLTB не привязан. Выберите конкретную запись на HowLongToBeat — обновятся только часы прохождения, не затрагивая обложку и основной источник.";
      }
    } else {
      const ref = m && m.metadata_source_ref;
      const actualSrcs = Array.isArray(m && m.metadata_sources) ? m.metadata_sources.filter(Boolean) : [];
      if (ref && ref.source) {
        hint.textContent = `Сейчас закреплён источник: ${ref.source.toUpperCase()} — «${ref.title || m.title}»${ref.year ? " (" + ref.year + ")" : ""}. Выберите другой вариант или «Автовыбор».`;
      } else if (actualSrcs.length) {
        hint.textContent = `Сейчас: Авто (${actualSrcs.join(", ")}). Выберите нужную версию, чтобы закрепить источник для будущих нажатий «Обновить данные».`;
      } else if (m && m.store && m.store !== "manual") {
        hint.textContent = `Сейчас: Авто (магазин ${String(m.store).toUpperCase()}). Выберите нужную версию, чтобы закрепить источник для будущих нажатий «Обновить данные».`;
      } else {
        hint.textContent = "Сейчас: Авто (источник ещё не обновлялся). Выберите нужную версию — выбор сохранится для будущих нажатий «Обновить данные».";
      }
    }
  }
  const fcWrap = document.getElementById("refForceCoverWrap");
  const fcCb = document.getElementById("refForceCover");
  if (fcWrap && fcCb) {
    const showFc = (_refCandMode === "main") && !!(m && m.custom_cover);
    fcWrap.style.display = showFc ? "flex" : "none";
    if (!showFc) fcCb.checked = false;
  }
}

async function openRefreshCandidateModal() {
  const g = currentGame();
  if (!g) return;
  const dd = document.getElementById("moreDropdown");
  if (dd) dd.classList.remove("open");
  const m = g.meta || {};
  const qInp = document.getElementById("refCandQuery");
  if (qInp) qInp.value = m.title || "";
  _refCandMode = "main";
  _refCandidates = [];
  _refSelectedCandIdx = -1;
  updateRefreshCandHeader(m);
  openModal("refreshCandModal");
  await searchRefreshCandidates();
}

async function setRefreshCandMode(mode) {
  if (_refCandMode === mode) return;
  _refCandMode = mode;
  const g = currentGame();
  updateRefreshCandHeader(g ? (g.meta || {}) : {});
  await searchRefreshCandidates();
}

function renderRefreshCandidates() {
  const box = document.getElementById("refCandBox");
  renderCandidateList(box, {
    items: _refCandidates,
    selectedIdx: _refSelectedCandIdx,
    radioName: "refCand",
    changeAction: "refresh-cand-select",
    autoTitle: _refCandMode === "hltb" ? "Автоподбор HLTB (сбросить закрепление)" : "Автовыбор (сбросить закрепление)",
    autoSub: _refCandMode === "hltb" ? "Искать время прохождения автоматически по названию и году" : "Искать автоматически по всем источникам",
    emptyText: "Ничего не найдено — попробуйте уточнить запрос (например, убрать лишние слова или добавить год).",
    showAutoWhenEmpty: true,
  });
}

async function searchRefreshCandidates() {
  const q = (document.getElementById("refCandQuery")?.value || "").trim();
  if (!q) { showToast("Введите название для поиска"); return; }
  const box = document.getElementById("refCandBox");
  if (box) {
    box.innerHTML = `<div class="cand-empty">${_refCandMode === "hltb" ? "Поиск вариантов на HowLongToBeat..." : "Поиск вариантов в Steam, GOG, HLTB и Wikipedia..."}</div>`;
  }
  const res = _refCandMode === "hltb"
    ? await callApi("search_hltb_candidates", [q])
    : await callApi("search_game_candidates", [q]);
  _refCandidates = (res && Array.isArray(res.candidates)) ? res.candidates : [];
  _refSelectedCandIdx = _refCandidates.length ? 0 : -1;
  renderRefreshCandidates();
}

async function confirmRefreshCandidate() {
  const g = currentGame();
  if (!g) return;
  const chosen = (_refSelectedCandIdx >= 0 && _refCandidates[_refSelectedCandIdx])
    ? Object.assign({}, _refCandidates[_refSelectedCandIdx])
    : { source: "__auto__" };
  if (_refCandMode === "hltb") {
    chosen.mode = "hltb_only";
  } else {
    const fcCb = document.getElementById("refForceCover");
    if (fcCb && fcCb.checked) chosen.force_cover = true;
  }
  closeModal("refreshCandModal");
  showBgJob(
    _refCandMode === "hltb" ? `Обновление HLTB: ${g.meta.title}` : `Обновление данных: ${g.meta.title}`,
    _refCandMode === "hltb" ? "Загружаю время прохождения с HowLongToBeat..." : "Загружаю метаданные, обложку и локальные данные...",
    0,
    true,
  );
  try {
    const res = await callApi("fetch_game_metadata", [g.meta.slug, chosen]);
    showToast((res && res.message) || "Готово");
    await APP_HOOKS.checkNewIntegrationErrors("Обновление данных");
    await APP_HOOKS.bootstrap();
  } catch (_) {
    showToast("Ошибка при обновлении данных");
  } finally {
    hideBgJob();
  }
}

/* Import / Export & Game More-Menu Actions */
function openImportModal() {
  const txt = document.getElementById("importJsonText");
  if (txt) txt.value = "";
  openModal("importModal");
}

async function loadImportFile() {
  const res = await callApi("read_json_file_dialog");
  if (res && res.content) document.getElementById("importJsonText").value = res.content;
}

async function confirmImportJson() {
  const raw = (document.getElementById("importJsonText")?.value || "").trim();
  if (!raw) { showToast("Вставьте JSON перед импортом"); return; }
  const g = currentGame();
  const applySel = !!document.getElementById("importApplySelected")?.checked;
  const mergeDef = !!document.getElementById("importMergeDefaults")?.checked;
  const res = await callApi("import_profile_json", [raw, applySel && g ? g.meta.slug : "", mergeDef]);
  if (!res || !res.ok) { showToast("Ошибка: " + ((res && res.message) || "импорт не удался")); return; }
  closeModal("importModal");
  if (res.slug) STATE.selectedSlug = res.slug;
  showToast(res.message);
  await APP_HOOKS.bootstrap();
}

async function exportCurrentProfile() {
  const g = currentGame();
  if (!g) return;
  const res = await callApi("export_profile_json", [g.meta.slug]);
  if (res && res.message) showToast(res.message);
}

async function refreshMetadata() {
  const g = currentGame();
  if (!g) return;
  showBgJob(`Обновляю данные: ${g.meta.title}`, "Версия, размер, дата, время в магазине, обложки и HLTB...", 0, true);
  try {
    const res = await callApi("fetch_game_metadata", [g.meta.slug]);
    showToast((res && res.message) || "Готово");
    await APP_HOOKS.checkNewIntegrationErrors("Обновление данных");
    await APP_HOOKS.bootstrap();
  } finally {
    hideBgJob();
  }
}

async function resetCustomCover() {
  const g = currentGame();
  if (!g) return;
  const dd = document.getElementById("moreDropdown");
  if (dd) dd.classList.remove("open");
  const ok = await appConfirm({
    title: "Сбросить свою обложку?",
    message: `Заменить ручную обложку «${g.meta.title}» на обложку из сети?`,
    confirmText: "Загрузить из сети",
    danger: false,
  });
  if (!ok) return;
  showBgJob(`Загрузка обложки: ${g.meta.title}`, "Скачиваю обложку из выбранного источника...", 0, true);
  try {
    const res = await callApi("reset_custom_cover", [g.meta.slug]);
    showToast((res && res.message) || "Обложка обновлена");
    await APP_HOOKS.bootstrap();
  } catch (_) {
    showToast("Ошибка при загрузке обложки");
  } finally {
    hideBgJob();
  }
}

async function pickCustomCover() {
  const g = currentGame();
  if (!g) return;
  const res = await callApi("pick_cover_image", [g.meta.slug]);
  if (res && res.message) showToast(res.message);
  await APP_HOOKS.bootstrap();
}

async function openGameFolder() {
  const g = currentGame();
  if (!g) return;
  const dd = document.getElementById("moreDropdown");
  if (dd) dd.classList.remove("open");
  await callApi("open_game_folder", [g.meta.slug]);
}

async function openInstallFolder() {
  const g = currentGame();
  if (!g) return;
  const dd = document.getElementById("moreDropdown");
  if (dd) dd.classList.remove("open");
  const res = await callApi("open_install_folder", [g.meta.slug]);
  if (res && !res.ok && res.message) showToast(res.message);
}

async function deleteCurrentGame() {
  const g = currentGame();
  if (!g) return;
  if (!(await appConfirm({
    title: "Удалить игру из библиотеки",
    message: `Удалить «${g.meta.title}»?`,
    detail: `Будет удалена папка профиля games/${g.meta.slug}/ со всеми логами, метками и настройками трекера. Файлы самой игры в магазине не затрагиваются.`,
    confirmText: "Удалить",
    danger: true,
  }))) return;
  const res = await callApi("delete_game", [g.meta.slug]);
  showToast((res && res.message) || "Удалено");
  STATE.selectedSlug = null;
  await APP_HOOKS.bootstrap();
}

function registerSettingsActions(reg) {
  reg.onClick("settings-save", () => saveCurrentSettings());
  reg.onChange("settings-kw-state", (el) => switchKwState(el.value));
  reg.onClick("cs-edit", (el) => editCustomState(Number(el.dataset.idx)));
  reg.onClick("cs-delete", (el) => deleteCustomState(Number(el.dataset.idx)));
  reg.onClick("cs-save", () => saveCustomStateForm());
  reg.onClick("cs-cancel", () => cancelEditCustomState());

  reg.onClick("scan-open", () => openScanModal());
  reg.onClick("scan-select", (el) => setScanSelection(el.dataset.mode));
  reg.onClick("scan-confirm", () => confirmAddScanned());

  reg.onClick("net-policy-open", () => openNetPolicyModal());
  reg.onChange("net-offline-toggle", () => onNetOfflineToggle());
  reg.onClick("net-sources-all", (el) => toggleAllNetSources(el.dataset.val === "1"));
  reg.onClick("net-policy-save", () => saveNetPolicyModal());
  reg.onClick("net-open-dev", () => {
    closeModal("netPolicyModal");
    APP_HOOKS.toggleDevSection();
  });

  reg.onClick("backup-open", () => openBackupModal());
  reg.onChange("backup-stats-refresh", () => refreshBackupStats());
  reg.onClick("backup-export", () => runExportBackupZip());
  reg.onClick("backup-pick-zip", () => pickBackupZipForRestore());
  reg.onClick("backup-restore-cancel", () => cancelBackupRestorePreview());
  reg.onClick("backup-restore-confirm", () => confirmRestoreBackupZip());

  reg.onClick("manual-open", () => openAddManualModal());
  reg.onChange("manual-fetch-toggle", (el) => onManFetchToggle(el.checked));
  reg.onClick("manual-search-cand", () => searchManualCandidates());
  reg.onChange("manual-cand-select", (el) => {
    _manSelectedCandIdx = Number(el.dataset.idx);
    renderManualCandidates();
  });
  reg.onClick("manual-pick-exe", () => pickManualExe());
  reg.onClick("manual-confirm", () => confirmAddManual());

  reg.onClick("refresh-cand-open", () => openRefreshCandidateModal());
  reg.onClick("refresh-cand-mode", (el) => setRefreshCandMode(el.dataset.mode));
  reg.onClick("refresh-cand-search", () => searchRefreshCandidates());
  reg.onKeydown("refresh-cand-search", () => searchRefreshCandidates());
  reg.onChange("refresh-cand-select", (el) => {
    _refSelectedCandIdx = Number(el.dataset.idx);
    renderRefreshCandidates();
  });
  reg.onClick("refresh-cand-confirm", () => confirmRefreshCandidate());

  reg.onClick("import-open", () => openImportModal());
  reg.onClick("import-load-file", () => loadImportFile());
  reg.onClick("import-clear-text", () => {
    const el = document.getElementById("importJsonText");
    if (el) el.value = "";
  });
  reg.onClick("import-confirm", () => confirmImportJson());

  reg.onClick("game-export-profile", () => exportCurrentProfile());
  reg.onClick("game-refresh-meta", () => refreshMetadata());
  reg.onClick("game-pick-cover", () => pickCustomCover());
  reg.onClick("game-reset-cover", () => resetCustomCover());
  reg.onClick("game-open-folder", () => openGameFolder());
  reg.onClick("game-open-install", () => openInstallFolder());
  reg.onClick("game-delete", () => deleteCurrentGame());
}

export {
  openAddManualModal,
  openBackupModal,
  openImportModal,
  openNetPolicyModal,
  openRefreshCandidateModal,
  openScanModal,
  registerSettingsActions,
  renderSettingsSubtab,
  saveCurrentSettings,
  updateNetPolicyButton,
};

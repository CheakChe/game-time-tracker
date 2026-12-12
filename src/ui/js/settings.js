/**
 * Слой 3 (Feature): вкладка «Настройки OCR и словари», пользовательские состояния,
 * экспорт профиля, обложка и действия меню конкретной игры.
 */

import { callApi } from "./api.js";
import { esc } from "./utils.js";
import { APP_HOOKS, PLAY_STATUS_LABELS, STATE, currentGame, gameBySlug } from "./state.js";
import {
  appConfirm,
  closeGameContextMenu,
  hideBgJob,
  showBgJob,
  openModal,
  setHidden,
  copyTextToClipboard,
  showToast,
  withBusyButton,
} from "./ui_primitives.js";

const INPUT_ROLE_META = [
  { key: "move", label: "Движение", placeholder: "W, A, S, D, GP_LSTICK" },
  { key: "action_combat", label: "Бой / Действия", placeholder: "LMB, RMB, SPACE, LSHIFT, R" },
  { key: "pause_toggle", label: "Пауза / Меню", placeholder: "ESC, GP_START" },
  { key: "inventory_toggle", label: "Инвентарь / Снаряжение", placeholder: "I, TAB, B, GP_BACK" },
  { key: "map_toggle", label: "Карта", placeholder: "M" },
  { key: "interact_dialogue", label: "Взаимодействие / Диалог", placeholder: "E, F, ENTER, GP_A" },
  { key: "skip_cutscene", label: "Пропуск катсцены", placeholder: "ESC, SPACE, GP_B" },
];

const INPUT_SOURCE_LABELS = {
  auto_config: "Автоподхват из конфига игры",
  genre_preset: "Жанровый пресет",
  manual: "Ручная настройка",
};

function browserKeyToToken(ev) {
  if (!ev) return "";
  const code = String(ev.code || "");
  if (code.startsWith("Key") && code.length === 4) return code.slice(3).toUpperCase();
  if (code.startsWith("Digit") && code.length === 6) return code.slice(5);
  if (/^F([1-9]|1[0-2])$/.test(code)) return code;
  const map = {
    Escape: "ESC",
    Tab: "TAB",
    Space: "SPACE",
    Enter: "ENTER",
    Backspace: "BACKSPACE",
    ShiftLeft: "LSHIFT",
    ShiftRight: "RSHIFT",
    ControlLeft: "LCTRL",
    ControlRight: "RCTRL",
    AltLeft: "LALT",
    AltRight: "RALT",
    ArrowUp: "UP",
    ArrowDown: "DOWN",
    ArrowLeft: "LEFT",
    ArrowRight: "RIGHT",
    Backquote: "OEM_TILDE",
  };
  return map[code] || "";
}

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
    <div class="card u-mb-16px">
      <div class="u-d-flex u-justify-space-between u-items-center u-mb-14px">
        <div class="card-title u-m-0">Основные настройки и OCR</div>
        <div class="u-d-flex u-gap-8px">
          <button type="button" class="btn" data-action="ocr-sandbox-open">Песочница OCR</button>
          <button type="button" class="btn" data-action="game-copy-llm-prompt" data-slug="${esc(m.slug)}" title="Скопировать готовый промпт для LLM с данными этой игры">Промпт для LLM</button>
          <button type="button" class="btn" data-action="import-open">Импорт JSON</button>
          <button class="btn btn-primary" data-action="settings-save">Сохранить профиль</button>
        </div>
      </div>

      <div class="form-grid u-mb-14px">
        <div class="field"><label>Название игры</label><input id="setTitle" type="text" value="${esc(m.title)}" /></div>
        <div class="field"><label>Процесс для трекера (.exe)</label><input id="setProc" type="text" value="${esc(p.process_name)}" /></div>
        <div class="field"><label>Путь к .exe (для кнопки Играть)</label><input id="setExePath" type="text" value="${esc(m.executable_path)}" /></div>
        <div class="field"><label>URI запуска (Steam / Epic / Xbox / Ubisoft / EA)</label><input id="setLaunchUri" type="text" value="${esc(m.launch_uri)}" /></div>
        <div class="field"><label>Доп. процессы (.exe через запятую)</label><input id="setProcNames" type="text" value="${esc((p.process_names || []).join(", "))}" placeholder="launcher.exe, game_dx12.exe" /></div>
        <div class="field"><label>Фильтр заголовка окна (необязательно)</label><input id="setWinTitleFilter" type="text" value="${esc(p.window_title_filter || "")}" placeholder="Например: Final Fantasy" /></div>
        <div class="field">
          <label>Статус прохождения</label>
          <select id="setPlayStatus">
            ${Object.entries(PLAY_STATUS_LABELS).map(([k, lbl]) => `<option value="${esc(k)}" ${(m.play_status || (m.completed ? "completed" : "")) === k ? "selected" : ""}>${esc(lbl)}</option>`).join("")}
          </select>
        </div>
        <div class="field"><label>Теги / коллекции (через запятую)</label><input id="setMetaTags" type="text" value="${esc((m.tags || []).join(", "))}" placeholder="soulslike, кооп, 2026" /></div>
      </div>

      <details class="u-mb-14px u-bg-bg-input u-bd-1px-solid-border u-br-8px u-p-10px-12px">
        <summary class="u-cur-pointer u-fs-13px u-fw-700 u-c-text-strong u-us-none">Метаданные и время прохождения (ручная правка)</summary>
        <div class="form-grid u-mt-12px">
          <div class="field"><label>Разработчик</label><input id="setMetaDev" type="text" value="${esc(m.developer || "")}" placeholder="Напр. Team Silent" /></div>
          <div class="field"><label>Издатель</label><input id="setMetaPub" type="text" value="${esc(m.publisher || "")}" placeholder="Напр. Konami" /></div>
          <div class="field"><label>Дата релиза</label><input id="setMetaRel" type="text" value="${esc(m.release_date || "")}" placeholder="YYYY-MM-DD или YYYY" /></div>
          <div class="field"><label>Версия</label><input id="setMetaVer" type="text" value="${esc(m.version || "")}" placeholder="Напр. 1.04" /></div>
          <div class="field u-grid-column-1--1"><label>Жанры (через запятую)</label><input id="setMetaGenres" type="text" value="${esc((m.genres || []).join(", "))}" placeholder="Survival horror, Action" /></div>
          <div class="field"><label>HLTB: Сюжет (часы)</label><input id="setHltbMain" type="number" step="0.5" min="0" max="2000" value="${m.hltb_main_hours || 0}" /></div>
          <div class="field"><label>HLTB: Сюжет + Доп. (часы)</label><input id="setHltbExtra" type="number" step="0.5" min="0" max="2000" value="${m.hltb_extra_hours || 0}" /></div>
          <div class="field"><label>HLTB: 100% (часы)</label><input id="setHltbComp" type="number" step="0.5" min="0" max="2000" value="${m.hltb_complete_hours || 0}" /></div>
          <div class="field u-grid-column-1--1"><label>Описание</label><textarea class="u-w-100pct u-bg-bg-deep u-c-text u-bd-1px-solid-border u-br-7px u-p-7px-10px u-fs-13px u-ff-inherit u-resize-vertical" id="setMetaDesc" rows="3">${esc(m.description || "")}</textarea></div>
        </div>
      </details>

      <div class="u-d-grid u-grid-cols-repeat-2-1fr u-gap-8px-18px u-mb-16px">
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

    <div class="card u-mb-16px">
      <div class="u-d-flex u-justify-space-between u-items-center u-mb-12px u-gap-10px u-flex-wrap">
        <div>
          <div class="card-title u-m-0">Управление и умные сигналы (Tier 0–3)</div>
          <div class="u-fs-12px u-c-text-dim u-mt-2px">Безопасный allowlist-анализ ввода без глобальных хуков + оптимизация OCR (dHash, WASAPI, Disk I/O)</div>
        </div>
        <div class="u-d-flex u-items-center u-gap-8px">
          <span class="ann-pill ann-pill-seg">${esc(INPUT_SOURCE_LABELS[(p.input_profile && p.input_profile.source) || "manual"] || "Ручная настройка")}</span>
          <button class="btn" id="btnDetectControls" data-action="controls-detect">Подхватить управление</button>
          <button class="btn btn-primary" data-action="settings-save">Сохранить</button>
        </div>
      </div>

      <div class="u-d-grid u-grid-cols-repeat-2-1fr u-gap-8px-18px u-mb-14px">
        <label class="check-row"><input id="setInputEnabled" type="checkbox" ${(p.input_profile && p.input_profile.enabled) ? "checked" : ""} /> Анализ паттернов ввода (клавиатура / мышь / геймпад)</label>
        <label class="check-row"><input id="setPhashSkip" type="checkbox" ${p.phash_skip_ocr_enabled !== false ? "checked" : ""} /> Пропускать повторный OCR на статичном кадре (dHash)</label>
        <label class="check-row"><input id="setInputOcrTrig" type="checkbox" ${(!p.input_profile || p.input_profile.use_as_ocr_trigger !== false) ? "checked" : ""} /> Ускорять OCR при нажатии паузы / инвентаря / карты</label>
        <label class="check-row"><input id="setAudioSig" type="checkbox" ${p.audio_signal_enabled !== false ? "checked" : ""} /> Учитывать аудио-сигнал WASAPI (катсцены / пауза)</label>
        <label class="check-row"><input id="setInputFallback" type="checkbox" ${(!p.input_profile || p.input_profile.use_as_state_fallback !== false) ? "checked" : ""} /> Определять состояние по вводу без OCR (fallback)</label>
        <label class="check-row"><input id="setIoLoading" type="checkbox" ${p.io_loading_signal_enabled !== false ? "checked" : ""} /> Детектор загрузки по Disk Read I/O</label>
      </div>

      <details class="u-bg-bg-input u-bd-1px-solid-border u-br-8px u-p-10px-12px">
        <summary class="u-cur-pointer u-fs-13px u-fw-700 u-c-text-strong u-us-none">Раскладка ролей клавиш (нажмите на поле захвата или введите через запятую)</summary>
        <div class="form-grid u-mt-12px">
          ${INPUT_ROLE_META.map((r) => {
            const vals = (p.input_profile && p.input_profile.bindings && Array.isArray(p.input_profile.bindings[r.key]))
              ? p.input_profile.bindings[r.key]
              : [];
            return `
              <div class="field">
                <label>${esc(r.label)}</label>
                <div class="u-d-flex u-gap-6px">
                  <input class="u-flex-1" id="setBind_${esc(r.key)}" type="text" value="${esc(vals.join(", "))}" placeholder="${esc(r.placeholder)}" />
                  <button class="btn u-shrink-0 u-fs-11d5px" type="button" data-action="controls-capture" data-keydown="controls-capture-key" data-role="${esc(r.key)}" title="Кликните и нажмите нужную клавишу">+ Клавиша</button>
                </div>
              </div>`;
          }).join("")}
        </div>
      </details>
    </div>

    <div class="card">
      <div class="u-d-flex u-justify-space-between u-items-center u-mb-12px u-gap-10px u-flex-wrap">
        <div class="u-d-flex u-items-center u-gap-10px">
          <div class="card-title u-m-0">Ключевые слова состояния:</div>
          <select class="u-bg-bg-input u-c-text u-bd-1px-solid-border u-br-7px u-p-5px-10px" id="kwStateSel" data-change="settings-kw-state">
            ${states.map((s) => `<option value="${s}" ${STATE.kwState === s ? "selected" : ""}>${s}</option>`).join("")}
          </select>
        </div>
        <button class="btn btn-primary" data-action="settings-save">Сохранить слова</button>
      </div>
      <div class="field u-mb-10px">
        <label>Сильные слова (strong — 3 балла, достаточно 1 совпадения, через запятую)</label>
        <textarea id="kwStrong" rows="3">${esc((kwRules.strong || []).join(", "))}</textarea>
      </div>
      <div class="field">
        <label>Слабые слова (weak — 1 балл, нужно 2+ совпадения, через запятую)</label>
        <textarea id="kwWeak" rows="3">${esc((kwRules.weak || []).join(", "))}</textarea>
      </div>
    </div>

    <div class="card u-mt-16px">
      <div class="u-d-flex u-justify-space-between u-items-center u-mb-12px u-gap-10px u-flex-wrap">
        <div>
          <div class="card-title u-m-0">Кастомные состояния и ключевые слова (${(p.custom_states || []).length})</div>
          <div class="u-fs-12px u-c-text-dim u-mt-2px">Задайте свои состояния (например, Диалоги, Карта, Крафт) и слова OCR, по которым трекер будет их определять</div>
        </div>
      </div>

      ${(p.custom_states || []).length ? (p.custom_states || []).map((cs, idx) => `
        <div class="cs-list-item">
          <div class="u-minw-0 u-flex-1">
            <div class="u-d-flex u-items-center u-gap-8px u-flex-wrap">
              <span class="cs-swatch" data-dyn-bg="${esc(cs.color || "var(--purple)")}"></span>
              <b>${esc(cs.label || cs.name)}</b>
              <span class="ann-pill ${cs.count_as_play ? "ann-pill-active" : "ann-pill-seg"}">${cs.count_as_play ? "Чистая игра" : "Не считается в чистую"}</span>
            </div>
            <div class="u-fs-12px u-c-text-dim u-mt-4px u-ov-hidden u-to-ellipsis">
              Сильные: ${esc((cs.strong || []).join(", ") || "—")}${(cs.weak && cs.weak.length) ? " · Слабые: " + esc(cs.weak.join(", ")) : ""}
            </div>
          </div>
          <div class="u-d-flex u-gap-6px u-shrink-0">
            <button class="btn u-h-26px u-p-0-9px u-fs-11d5px" data-action="cs-edit" data-idx="${idx}">Изменить</button>
            <button class="btn btn-danger u-h-26px u-p-0-9px u-fs-11d5px" data-action="cs-delete" data-idx="${idx}">Удалить</button>
          </div>
        </div>
      `).join("") : `<div class="u-c-text-muted u-fs-12d5px u-mb-12px">Кастомных состояний пока нет.</div>`}

      <div class="u-p-12px u-bg-bg-subtle u-bd-1px-solid-border u-br-radius-sm u-mt-10px">
        <div class="u-fs-12d5px u-fw-600 u-mb-10px" id="csFormTitle">${STATE.editingCsIdx >= 0 ? "Редактировать состояние" : "Новое кастомное состояние"}</div>
        <div class="form-grid u-mb-10px">
          <div class="field">
            <label>Название состояния</label>
            <input id="csName" type="text" placeholder="Например: Диалоги, Карта, Крафт" />
          </div>
          <div class="field">
            <label>Цвет на графиках и лентах</label>
            <div class="u-d-flex u-items-center u-gap-8px">
              <input class="u-w-42px u-h-32px u-p-2px u-bg-bg-deep u-bd-1px-solid-border u-br-6px u-cur-pointer" id="csColor" type="color" value="#a855f7" />
              <label class="check-row u-fs-12d5px"><input id="csCountPlay" type="checkbox" checked /> Считать за чистую игру</label>
            </div>
          </div>
        </div>
        <div class="field u-mb-8px">
          <label>Сильные ключевые слова (1 совпадение, через запятую)</label>
          <input id="csStrong" type="text" placeholder="пропустить диалог, ответить, выбор реплики" />
        </div>
        <div class="field u-mb-10px">
          <label>Слабые ключевые слова (нужно 2+ совпадения, необязательно)</label>
          <input id="csWeak" type="text" placeholder="далее, назад" />
        </div>
        <div class="u-d-flex u-gap-8px">
          <button class="btn btn-primary u-h-30px u-p-0-12px u-fs-12d5px" data-action="cs-save">${STATE.editingCsIdx >= 0 ? "Сохранить состояние" : "Добавить состояние"}</button>
          ${STATE.editingCsIdx >= 0 ? `<button class="btn u-h-30px u-p-0-10px u-fs-12d5px" data-action="cs-cancel">Отмена</button>` : ""}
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
      play_status: (document.getElementById("setPlayStatus")?.value || "").trim(),
      tags: (document.getElementById("setMetaTags")?.value || "").trim(),
      hltb_main_hours: parseFloat(document.getElementById("setHltbMain")?.value || "0") || 0,
      hltb_extra_hours: parseFloat(document.getElementById("setHltbExtra")?.value || "0") || 0,
      hltb_complete_hours: parseFloat(document.getElementById("setHltbComp")?.value || "0") || 0,
    },
    profile: {
      process_name: (document.getElementById("setProc")?.value || "").trim(),
      process_names: (document.getElementById("setProcNames")?.value || "").split(",").map((x) => x.trim()).filter(Boolean),
      window_title_filter: (document.getElementById("setWinTitleFilter")?.value || "").trim(),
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
      phash_skip_ocr_enabled: !!document.getElementById("setPhashSkip")?.checked,
      audio_signal_enabled: !!document.getElementById("setAudioSig")?.checked,
      io_loading_signal_enabled: !!document.getElementById("setIoLoading")?.checked,
      input_profile: {
        enabled: !!document.getElementById("setInputEnabled")?.checked,
        source: (g.profile.input_profile && g.profile.input_profile.source) || "manual",
        use_as_ocr_trigger: !!document.getElementById("setInputOcrTrig")?.checked,
        use_as_state_fallback: !!document.getElementById("setInputFallback")?.checked,
        bindings: Object.fromEntries(
          INPUT_ROLE_META.map((r) => [
            r.key,
            (document.getElementById(`setBind_${r.key}`)?.value || "")
              .split(",")
              .map((x) => x.trim().toUpperCase())
              .filter(Boolean),
          ])
        ),
      },
      keywords,
      custom_states: g.profile.custom_states || [],
    },
  };
  const res = await callApi("save_game_settings", [payload], { onError: showToast });
  if (!res.ok) return;
  showToast(res.message || "Сохранено");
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


async function exportCurrentProfile(slug = "") {
  const g = gameBySlug(slug);
  if (!g) return;
  const res = await callApi("export_profile_json", [g.meta.slug], { onError: showToast });
  if (res.ok && res.message) showToast(res.message);
}

async function refreshMetadata(slug = "") {
  const g = gameBySlug(slug);
  if (!g) return;
  showBgJob(`Обновляю данные: ${g.meta.title}`, "Версия, размер, дата, время в магазине, обложки и HLTB...", 0, true);
  try {
    const res = await callApi("fetch_game_metadata", [g.meta.slug], { onError: showToast });
    if (res.ok) showToast(res.message || "Готово");
    await APP_HOOKS.checkNewIntegrationErrors("Обновление данных");
    await APP_HOOKS.bootstrap();
  } finally {
    hideBgJob();
  }
}

async function openGameFolder(slug = "") {
  const g = gameBySlug(slug);
  if (!g) return;
  await callApi("open_game_folder", [g.meta.slug], { onError: showToast });
}

async function openInstallFolder(slug = "") {
  const g = gameBySlug(slug);
  if (!g) return;
  await callApi("open_install_folder", [g.meta.slug], { onError: showToast });
}

async function toggleGameHidden(slug = "") {
  const g = gameBySlug(slug);
  if (!g) return;
  const nextHidden = !g.meta.hidden;
  const res = await callApi("set_game_hidden", [g.meta.slug, nextHidden], { onError: showToast });
  if (!res.ok) return;
  g.meta.hidden = !!res.hidden;
  if (res.message) showToast(res.message);
  await APP_HOOKS.bootstrap();
}

async function deleteCurrentGame(slug = "") {
  const g = gameBySlug(slug);
  if (!g) return;
  if (!(await appConfirm({
    title: "Удалить игру из библиотеки",
    message: `Удалить «${g.meta.title}»?`,
    detail: `Будет удалена папка профиля games/${g.meta.slug}/ со всеми логами, метками и настройками трекера. Файлы самой игры в магазине не затрагиваются.`,
    confirmText: "Удалить",
    danger: true,
  }))) return;
  const res = await callApi("delete_game", [g.meta.slug], { onError: showToast });
  if (!res.ok) return;
  showToast(res.message || "Удалено");
  if (STATE.selectedSlug === g.meta.slug) STATE.selectedSlug = null;
  await APP_HOOKS.bootstrap();
}


async function detectCurrentControls(btn) {
  const g = currentGame();
  if (!g) return;
  await withBusyButton(btn, "Ищу конфиг...", async () => {
    const res = await callApi("detect_game_controls", [g.meta.slug], { onError: showToast });
    if (!res.ok) return;
    if (res.input_profile) {
      g.profile.input_profile = res.input_profile;
    }
    showToast(res.message || "Управление подхвачено");
    APP_HOOKS.renderMain();
  });
}

function handleControlsCaptureFocus(el) {
  if (el && typeof el.focus === "function") el.focus();
  showToast("Нажмите нужную клавишу на клавиатуре (добавится в роль)");
}

function handleControlsCaptureKey(el, ev) {
  const role = el?.dataset?.role || "";
  if (!role || !ev) return;
  const tok = browserKeyToToken(ev);
  if (!tok) return;
  ev.preventDefault();
  ev.stopPropagation();
  const inp = document.getElementById(`setBind_${role}`);
  if (!inp) return;
  const cur = inp.value.split(",").map((x) => x.trim().toUpperCase()).filter(Boolean);
  if (!cur.includes(tok)) {
    cur.push(tok);
    inp.value = cur.join(", ");
    const g = currentGame();
    if (g && g.profile && g.profile.input_profile) {
      g.profile.input_profile.source = "manual";
    }
    showToast(`Добавлена клавиша ${tok}`);
  } else {
    showToast(`Клавиша ${tok} уже есть в этой роли`);
  }
}


function openOcrSandboxModal() {
  const g = currentGame();
  if (!g) { showToast("Сначала выберите игру"); return; }
  const resEl = document.getElementById("ocrSandboxResult");
  if (resEl) {
    resEl.innerHTML = "";
    setHidden(resEl, true);
  }
  openModal("ocrSandboxModal");
}

async function pickOcrSandboxImage() {
  const res = await callApi("pick_ocr_sample_image", []);
  if (res && res.ok && res.path) {
    const inp = document.getElementById("ocrSandboxImagePath");
    if (inp) inp.value = res.path;
    const modeSel = document.getElementById("ocrSandboxMode");
    if (modeSel) modeSel.value = "image";
  }
}

async function runOcrSandboxTest() {
  const g = currentGame();
  if (!g) return;
  const mode = document.getElementById("ocrSandboxMode")?.value || "text";
  const sampleText = document.getElementById("ocrSandboxText")?.value || "";
  const imagePath = document.getElementById("ocrSandboxImagePath")?.value || "";
  await withBusyButton("ocrSandboxRunBtn", "Проверяю…", async () => {
    const res = await callApi("test_ocr_profile", [g.meta.slug, mode, sampleText, imagePath], {
      onError: showToast,
      fallbackError: "Ошибка песочницы OCR",
    });
    if (!res || !res.ok) return;
    const box = document.getElementById("ocrSandboxResult");
    if (!box) return;
    const strongHtml = (res.matched_strong || []).map((w) => `<span class="ocr-chip-strong">strong: ${esc(w)}</span>`).join("");
    const weakHtml = (res.matched_weak || []).map((w) => `<span class="ocr-chip-weak">weak: ${esc(w)}</span>`).join("");
    const candHtml = (res.candidates || []).map((c) =>
      `<div><strong>${esc(c.state)}</strong>: ${c.score} балл(ов)${c.matched ? " ✓" : ""}</div>`
    ).join("");
    box.innerHTML = `
      <div><strong>Итоговое состояние:</strong> ${esc(res.state || "НЕ ОПРЕДЕЛЕНО (GAMEPLAY)")} (баллы: ${Number(res.score || 0)})</div>
      ${(strongHtml || weakHtml) ? `<div class="ocr-sandbox-chips">${strongHtml}${weakHtml}</div>` : `<div class="u-c-text-dim">Совпадений по словарям не найдено</div>`}
      <div><strong>Распознанный текст:</strong> <code>${esc(res.ocr_text || "—")}</code></div>
      ${candHtml ? `<div><strong>Кандидаты:</strong>${candHtml}</div>` : ""}
    `;
    setHidden(box, false);
  });
}

async function copyLlmProfilePrompt(slug) {
  const sl = slug || STATE.selectedSlug;
  if (!sl) return;
  closeGameContextMenu();
  const res = await callApi("get_llm_profile_prompt", [sl], { onError: showToast });
  if (!res || !res.ok || !res.prompt) return;
  const ok = res.copied ? true : await copyTextToClipboard(res.prompt);
  if (ok) {
    showToast(`Промпт для «${res.title || sl}» скопирован — вставьте в LLM и импортируйте JSON`);
  } else {
    showToast("Не удалось скопировать в буфер обмена");
  }
}

function registerSettingsActions(reg) {
  reg.onClick("settings-save", () => saveCurrentSettings());
  reg.onClick("controls-detect", (el) => detectCurrentControls(el));
  reg.onClick("controls-capture", (el) => handleControlsCaptureFocus(el));
  reg.onKeydown("controls-capture-key", (el, ev) => handleControlsCaptureKey(el, ev));
  reg.onChange("settings-kw-state", (el) => switchKwState(el.value));
  reg.onClick("cs-edit", (el) => editCustomState(Number(el.dataset.idx)));
  reg.onClick("cs-delete", (el) => deleteCustomState(Number(el.dataset.idx)));
  reg.onClick("cs-save", () => saveCustomStateForm());
  reg.onClick("cs-cancel", () => cancelEditCustomState());

  reg.onClick("ocr-sandbox-open", () => openOcrSandboxModal());
  reg.onClick("ocr-sandbox-pick-image", () => pickOcrSandboxImage());
  reg.onClick("ocr-sandbox-run", () => runOcrSandboxTest());
  reg.onClick("game-copy-llm-prompt", (el) => copyLlmProfilePrompt(el.dataset.slug || ""));
  reg.onClick("game-export-profile", (el) => exportCurrentProfile(el.dataset.slug || ""));
  reg.onClick("game-refresh-meta", (el) => refreshMetadata(el.dataset.slug || ""));
  reg.onClick("game-open-folder", (el) => openGameFolder(el.dataset.slug || ""));
  reg.onClick("game-open-install", (el) => openInstallFolder(el.dataset.slug || ""));
  reg.onClick("game-toggle-hidden", (el) => toggleGameHidden(el.dataset.slug || ""));
  reg.onClick("game-delete", (el) => deleteCurrentGame(el.dataset.slug || ""));
}

export {
  registerSettingsActions,
  renderSettingsSubtab,
};

/**
 * Слой 3 (Feature — Визуальный редактор-дорожка сессии):
 * Интерактивная шкала интервалов сессии с масштабированием, перетягиванием границ
 * без сдвига чужих таймстемпов, вставкой состояний в пустые (UNFOCUSED) промежутки,
 * разрезанием/удалением блоков и стеком Undo (Ctrl+Z).
 */

import { callApi } from "./api.js";
import { esc, fmtDur, toLocalIsoNoTz } from "./utils.js";
import {
  APP_HOOKS,
  getStateColor,
  getStateLabel,
} from "./state.js";
import {
  closeModal,
  openModal,
  setElStyle,
  setHidden,
  showToast,
  withBusyButton,
} from "./ui_primitives.js";

const _BUILTIN_EDIT_STATES = [
  "GAMEPLAY",
  "MENU",
  "INVENTORY",
  "CUTSCENE",
  "LOADING",
  "PAUSE",
  "SETTINGS",
  "AFK",
  "DEATH",
];

const _MIN_SEG_MS = 1000;
const _MAX_UNDO = 40;
const _MAX_ZOOM = 40;

const _ed = {
  slug: "",
  sessionId: "",
  processName: "",
  customStates: [],
  viewStartMs: 0,
  viewEndMs: 0,
  segments: [],
  undoStack: [],
  zoom: 1,
  selectedIdx: -1,
  selectedGap: null,
  drag: null,
};

function _parseIsoMs(iso) {
  if (!iso) return NaN;
  const ms = Date.parse(String(iso));
  return Number.isFinite(ms) ? ms : NaN;
}

function _msToIso(ms) {
  return toLocalIsoNoTz(new Date(Math.round(ms)));
}

function _fmtClock(ms, withSec = true) {
  const iso = _msToIso(ms);
  return withSec ? iso.slice(11, 19) : iso.slice(11, 16);
}

function _cloneSegs(list) {
  return list.map((s) => ({ startMs: s.startMs, endMs: s.endMs, state: s.state }));
}

function _pushUndo() {
  _ed.undoStack.push({
    segments: _cloneSegs(_ed.segments),
    viewStartMs: _ed.viewStartMs,
    viewEndMs: _ed.viewEndMs,
  });
  if (_ed.undoStack.length > _MAX_UNDO) _ed.undoStack.shift();
}

function _normalizeSegments(list, { mergeAdjacent = true } = {}) {
  const sorted = list
    .filter((s) => s && s.state && s.state !== "UNFOCUSED" && s.endMs - s.startMs >= _MIN_SEG_MS)
    .sort((a, b) => a.startMs - b.startMs);
  const out = [];
  for (const s of sorted) {
    const startMs = Math.round(s.startMs / 1000) * 1000;
    const endMs = Math.round(s.endMs / 1000) * 1000;
    if (endMs - startMs < _MIN_SEG_MS) continue;
    if (out.length) {
      const prev = out[out.length - 1];
      const clampedStart = Math.max(startMs, prev.endMs);
      if (endMs - clampedStart < _MIN_SEG_MS) continue;
      if (mergeAdjacent && clampedStart === prev.endMs && prev.state === s.state) {
        prev.endMs = endMs;
        continue;
      }
      out.push({ startMs: clampedStart, endMs, state: s.state });
    } else {
      out.push({ startMs, endMs, state: s.state });
    }
  }
  return out;
}

function _allStateOptions() {
  const seenLow = new Set(_BUILTIN_EDIT_STATES.map((s) => s.toLowerCase()));
  const list = [..._BUILTIN_EDIT_STATES];
  for (const cs of (_ed.customStates || [])) {
    const name = String(cs && cs.name ? cs.name : "").trim();
    const low = name.toLowerCase();
    if (name && !seenLow.has(low)) {
      seenLow.add(low);
      list.push(name);
    }
  }
  for (const seg of (_ed.segments || [])) {
    const name = String(seg && seg.state ? seg.state : "").trim();
    const low = name.toLowerCase();
    if (name && low !== "unfocused" && low !== "focused" && !seenLow.has(low)) {
      seenLow.add(low);
      list.push(name);
    }
  }
  return list;
}

function _buildSavePayload() {
  const segs = _normalizeSegments(_ed.segments);
  if (!segs.length) return [];
  const out = [];
  const viewStart = Math.round(_ed.viewStartMs / 1000) * 1000;
  const viewEnd = Math.round(_ed.viewEndMs / 1000) * 1000;
  if (segs[0].startMs - viewStart >= _MIN_SEG_MS) {
    out.push({
      start: _msToIso(viewStart),
      end: _msToIso(segs[0].startMs),
      state: "UNFOCUSED",
    });
  }
  for (let i = 0; i < segs.length; i++) {
    const cur = segs[i];
    if (i > 0) {
      const prev = segs[i - 1];
      if (cur.startMs - prev.endMs >= _MIN_SEG_MS) {
        out.push({
          start: _msToIso(prev.endMs),
          end: _msToIso(cur.startMs),
          state: "UNFOCUSED",
        });
      }
    }
    out.push({
      start: _msToIso(cur.startMs),
      end: _msToIso(cur.endMs),
      state: cur.state,
    });
  }
  const last = segs[segs.length - 1];
  if (viewEnd - last.endMs >= _MIN_SEG_MS) {
    out.push({
      start: _msToIso(last.endMs),
      end: _msToIso(viewEnd),
      state: "UNFOCUSED",
    });
  }
  return out;
}

function _renderRuler(spanMs) {
  const rulerEl = document.getElementById("seRuler");
  if (!rulerEl || spanMs <= 0) return;
  const tickCount = Math.max(4, Math.min(24, Math.round(6 * _ed.zoom)));
  const withSec = (spanMs / tickCount) < 120000;
  const ticks = [];
  for (let i = 0; i <= tickCount; i++) {
    const pct = (i / tickCount) * 100;
    const ts = _ed.viewStartMs + (spanMs * i) / tickCount;
    ticks.push(`<span class="se-ruler-tick" data-dyn-left="${pct.toFixed(3)}%">${esc(_fmtClock(ts, withSec))}</span>`);
  }
  rulerEl.innerHTML = ticks.join("");
}

function _isGameplayState(state) {
  const st = String(state || "").trim();
  if (!st) return false;
  if (st === "GAMEPLAY" || st === "FOCUSED") return true;
  const low = st.toLowerCase();
  const match = (_ed.customStates || []).find(
    (cs) => cs && String(cs.name || "").trim().toLowerCase() === low,
  );
  return Boolean(match && match.count_as_play !== false);
}

function _renderSummary() {
  const el = document.getElementById("seSummary");
  const undoBtn = document.getElementById("seUndoBtn");
  const zoomLbl = document.getElementById("seZoomLabel");
  if (undoBtn) undoBtn.disabled = _ed.undoStack.length === 0;
  if (zoomLbl) zoomLbl.textContent = `${Math.round(_ed.zoom * 100)}%`;
  if (!el) return;
  if (!_ed.segments.length) {
    el.textContent = "Нет сегментов";
    return;
  }
  const firstMs = Math.min(_ed.viewStartMs, _ed.segments[0].startMs);
  const lastMs = Math.max(_ed.viewEndMs, _ed.segments[_ed.segments.length - 1].endMs);
  const totalSec = Math.max(0, (lastMs - firstMs) / 1000);
  const playSec = _ed.segments
    .filter((s) => _isGameplayState(s.state))
    .reduce((acc, s) => acc + (s.endMs - s.startMs) / 1000, 0);
  el.textContent = `Диапазон: ${_fmtClock(firstMs)}–${_fmtClock(lastMs)} · Запущено: ${fmtDur(totalSec)} · Геймплей: ${fmtDur(playSec)} · Блоков: ${_ed.segments.length}`;
}

function _renderTrack() {
  const wrapEl = document.getElementById("seTrackWrap");
  const laneEl = document.getElementById("seLane");
  if (!wrapEl || !laneEl) return;
  const spanMs = Math.max(_MIN_SEG_MS, _ed.viewEndMs - _ed.viewStartMs);
  setElStyle(wrapEl, "width", `${Math.round(_ed.zoom * 100)}%`);
  _renderRuler(spanMs);

  const blocksHtml = _ed.segments.map((seg, idx) => {
    const leftPct = ((seg.startMs - _ed.viewStartMs) / spanMs) * 100;
    const widthPct = Math.max(0.25, ((seg.endMs - seg.startMs) / spanMs) * 100);
    const col = getStateColor(seg.state, _ed.customStates);
    const lbl = getStateLabel(seg.state, _ed.customStates);
    const durSec = (seg.endMs - seg.startMs) / 1000;
    const isSel = idx === _ed.selectedIdx;
    return `
      <div class="se-seg${isSel ? " is-selected" : ""}" data-seg-idx="${idx}" data-dyn-left="${leftPct.toFixed(4)}%" data-dyn-w="${widthPct.toFixed(4)}%" data-dyn-bg="${esc(col)}" title="${esc(lbl)} (${_fmtClock(seg.startMs)}–${_fmtClock(seg.endMs)}, ${fmtDur(durSec)})">
        <div class="se-handle se-handle-l" data-seg-idx="${idx}" data-handle="left"></div>
        <span class="se-seg-label">${esc(lbl)}</span>
        <div class="se-handle se-handle-r" data-seg-idx="${idx}" data-handle="right"></div>
      </div>`;
  }).join("");

  let gapHtml = "";
  if (_ed.selectedGap) {
    const gLeft = ((_ed.selectedGap.startMs - _ed.viewStartMs) / spanMs) * 100;
    const gWidth = Math.max(0.4, ((_ed.selectedGap.endMs - _ed.selectedGap.startMs) / spanMs) * 100);
    gapHtml = `<div class="se-gap-marker" data-dyn-left="${gLeft.toFixed(4)}%" data-dyn-w="${gWidth.toFixed(4)}%"></div>`;
  }

  laneEl.innerHTML = gapHtml + blocksHtml;
  _renderInspector();
  _renderSummary();
}

function _renderInspector() {
  const segBox = document.getElementById("seSegInspector");
  const gapBox = document.getElementById("seGapInspector");
  const hintBox = document.getElementById("seEmptyInspector");
  const opts = _allStateOptions();

  if (_ed.selectedIdx >= 0 && _ed.selectedIdx < _ed.segments.length) {
    const seg = _ed.segments[_ed.selectedIdx];
    setHidden(segBox, false);
    setHidden(gapBox, true);
    setHidden(hintBox, true);
    const stSel = document.getElementById("seSegStateSel");
    if (stSel) {
      const segLow = String(seg.state || "").toLowerCase();
      stSel.innerHTML = opts.map((st) => (
        `<option value="${esc(st)}" ${st.toLowerCase() === segLow ? "selected" : ""}>${esc(getStateLabel(st, _ed.customStates))}</option>`
      )).join("");
    }
    const stInp = document.getElementById("seSegStartInp");
    const enInp = document.getElementById("seSegEndInp");
    const durEl = document.getElementById("seSegDurLabel");
    if (stInp) stInp.value = _msToIso(seg.startMs);
    if (enInp) enInp.value = _msToIso(seg.endMs);
    if (durEl) durEl.textContent = fmtDur((seg.endMs - seg.startMs) / 1000);
    return;
  }

  if (_ed.selectedGap) {
    setHidden(segBox, true);
    setHidden(gapBox, false);
    setHidden(hintBox, true);
    const rangeEl = document.getElementById("seGapRangeLabel");
    const stSel = document.getElementById("seGapStateSel");
    if (rangeEl) {
      const durSec = (_ed.selectedGap.endMs - _ed.selectedGap.startMs) / 1000;
      rangeEl.textContent = `Пустой участок (Не в фокусе): ${_fmtClock(_ed.selectedGap.startMs)}–${_fmtClock(_ed.selectedGap.endMs)} (${fmtDur(durSec)})`;
    }
    if (stSel) {
      stSel.innerHTML = opts.map((st) => (
        `<option value="${esc(st)}">${esc(getStateLabel(st, _ed.customStates))}</option>`
      )).join("");
    }
    return;
  }

  setHidden(segBox, true);
  setHidden(gapBox, true);
  setHidden(hintBox, false);
}

function _setZoom(nextZoom) {
  _ed.zoom = Math.max(1, Math.min(_MAX_ZOOM, Number(nextZoom) || 1));
  _renderTrack();
}

function _undo() {
  if (!_ed.undoStack.length) return;
  const snap = _ed.undoStack.pop();
  if (Array.isArray(snap)) {
    _ed.segments = snap;
  } else if (snap) {
    _ed.segments = _cloneSegs(snap.segments || []);
    if (Number.isFinite(snap.viewStartMs)) _ed.viewStartMs = snap.viewStartMs;
    if (Number.isFinite(snap.viewEndMs)) _ed.viewEndMs = snap.viewEndMs;
  }
  _ed.selectedIdx = Math.min(_ed.selectedIdx, _ed.segments.length - 1);
  _ed.selectedGap = null;
  _renderTrack();
}

function _onSegStateChange(newState) {
  if (_ed.selectedIdx < 0 || _ed.selectedIdx >= _ed.segments.length) return;
  const st = String(newState || "").trim();
  if (!st) return;
  _pushUndo();
  _ed.segments[_ed.selectedIdx].state = st;
  _ed.segments = _normalizeSegments(_ed.segments);
  _ed.selectedIdx = Math.min(_ed.selectedIdx, _ed.segments.length - 1);
  _renderTrack();
}

function _applySegTimes() {
  if (_ed.selectedIdx < 0 || _ed.selectedIdx >= _ed.segments.length) return;
  const stInp = document.getElementById("seSegStartInp");
  const enInp = document.getElementById("seSegEndInp");
  const sMs = _parseIsoMs(stInp ? stInp.value : "");
  const eMs = _parseIsoMs(enInp ? enInp.value : "");
  if (!Number.isFinite(sMs) || !Number.isFinite(eMs) || eMs - sMs < _MIN_SEG_MS) {
    showToast("Конец сегмента должен быть позже начала минимум на 1 сек.");
    return;
  }
  const prev = _ed.selectedIdx > 0 ? _ed.segments[_ed.selectedIdx - 1] : null;
  const next = _ed.selectedIdx < _ed.segments.length - 1 ? _ed.segments[_ed.selectedIdx + 1] : null;
  if (prev && sMs < prev.endMs) {
    showToast("Начало пересекается с предыдущим блоком.");
    return;
  }
  if (next && eMs > next.startMs) {
    showToast("Конец пересекается со следующим блоком.");
    return;
  }
  _pushUndo();
  _ed.segments[_ed.selectedIdx].startMs = sMs;
  _ed.segments[_ed.selectedIdx].endMs = eMs;
  if (sMs < _ed.viewStartMs) _ed.viewStartMs = sMs;
  if (eMs > _ed.viewEndMs) _ed.viewEndMs = eMs;
  _ed.segments = _normalizeSegments(_ed.segments, { mergeAdjacent: false });
  _renderTrack();
}

function _splitSelectedSeg() {
  if (_ed.selectedIdx < 0 || _ed.selectedIdx >= _ed.segments.length) return;
  const seg = _ed.segments[_ed.selectedIdx];
  const dur = seg.endMs - seg.startMs;
  if (dur < 2 * _MIN_SEG_MS) {
    showToast("Слишком короткий блок для разрезания.");
    return;
  }
  const mid = Math.round((seg.startMs + dur / 2) / 1000) * 1000;
  if (mid <= seg.startMs || mid >= seg.endMs) return;
  _pushUndo();
  const right = { startMs: mid, endMs: seg.endMs, state: seg.state };
  seg.endMs = mid;
  _ed.segments.splice(_ed.selectedIdx + 1, 0, right);
  _renderTrack();
}

function _deleteSelectedSeg() {
  if (_ed.selectedIdx < 0 || _ed.selectedIdx >= _ed.segments.length) return;
  if (_ed.segments.length <= 1) {
    showToast("Должен остаться минимум один сегмент. Для полного удаления используйте «Удалить сессию».");
    return;
  }
  _pushUndo();
  _ed.segments.splice(_ed.selectedIdx, 1);
  _ed.selectedIdx = -1;
  _ed.selectedGap = null;
  _renderTrack();
}

function _insertStateInGap() {
  if (!_ed.selectedGap) return;
  const stSel = document.getElementById("seGapStateSel");
  const st = stSel ? String(stSel.value || "GAMEPLAY") : "GAMEPLAY";
  if (_ed.selectedGap.endMs - _ed.selectedGap.startMs < _MIN_SEG_MS) return;
  _pushUndo();
  _ed.segments.push({
    startMs: _ed.selectedGap.startMs,
    endMs: _ed.selectedGap.endMs,
    state: st,
  });
  _ed.segments = _normalizeSegments(_ed.segments);
  _ed.selectedGap = null;
  _ed.selectedIdx = -1;
  _renderTrack();
}

function _selectGapAtMs(clickMs) {
  let gStart = _ed.viewStartMs;
  let gEnd = _ed.viewEndMs;
  for (const seg of _ed.segments) {
    if (seg.endMs <= clickMs) {
      gStart = Math.max(gStart, seg.endMs);
    } else if (seg.startMs >= clickMs) {
      gEnd = Math.min(gEnd, seg.startMs);
      break;
    }
  }
  if (gEnd - gStart < _MIN_SEG_MS) return;
  _ed.selectedIdx = -1;
  _ed.selectedGap = { startMs: gStart, endMs: gEnd };
  _renderTrack();
}

function _onLaneMouseDown(e) {
  const laneEl = document.getElementById("seLane");
  if (!laneEl || e.button !== 0) return;
  const rect = laneEl.getBoundingClientRect();
  if (rect.width <= 0) return;

  const handleEl = e.target.closest(".se-handle");
  const segEl = e.target.closest(".se-seg");
  if (!segEl) {
    const ratio = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
    const clickMs = _ed.viewStartMs + ratio * (_ed.viewEndMs - _ed.viewStartMs);
    _selectGapAtMs(Math.round(clickMs / 1000) * 1000);
    return;
  }

  const idx = Number(segEl.dataset.segIdx);
  if (!Number.isInteger(idx) || idx < 0 || idx >= _ed.segments.length) return;
  _ed.selectedIdx = idx;
  _ed.selectedGap = null;
  _renderTrack();

  const mode = handleEl ? handleEl.dataset.handle : "move";
  const seg = _ed.segments[idx];
  const prev = idx > 0 ? _ed.segments[idx - 1] : null;
  const next = idx < _ed.segments.length - 1 ? _ed.segments[idx + 1] : null;

  _ed.drag = {
    mode,
    idx,
    startX: e.clientX,
    laneWidth: rect.width,
    origStartMs: seg.startMs,
    origEndMs: seg.endMs,
    sharedLeft: mode === "left" && !!prev && Math.abs(seg.startMs - prev.endMs) <= _MIN_SEG_MS,
    sharedRight: mode === "right" && !!next && Math.abs(next.startMs - seg.endMs) <= _MIN_SEG_MS,
    origPrevEndMs: prev ? prev.endMs : 0,
    origNextStartMs: next ? next.startMs : 0,
    moved: false,
  };
  e.preventDefault();
}

function _onWindowMouseMove(e) {
  const d = _ed.drag;
  if (!d) return;
  const dx = e.clientX - d.startX;
  if (!d.moved && Math.abs(dx) < 3) return;
  if (!d.moved) {
    _pushUndo();
    d.moved = true;
  }

  const spanMs = _ed.viewEndMs - _ed.viewStartMs;
  const deltaMs = Math.round(((dx / d.laneWidth) * spanMs) / 1000) * 1000;
  const seg = _ed.segments[d.idx];
  const prev = d.idx > 0 ? _ed.segments[d.idx - 1] : null;
  const next = d.idx < _ed.segments.length - 1 ? _ed.segments[d.idx + 1] : null;

  if (d.mode === "move") {
    const minStart = prev ? prev.endMs : _ed.viewStartMs;
    const maxEnd = next ? next.startMs : _ed.viewEndMs;
    const dur = d.origEndMs - d.origStartMs;
    const nextStart = Math.max(minStart, Math.min(maxEnd - dur, d.origStartMs + deltaMs));
    seg.startMs = nextStart;
    seg.endMs = nextStart + dur;
  } else if (d.mode === "left") {
    const minStart = d.sharedLeft && prev ? prev.startMs + _MIN_SEG_MS : (prev ? prev.endMs : _ed.viewStartMs);
    const maxStart = d.origEndMs - _MIN_SEG_MS;
    const nextStart = Math.max(minStart, Math.min(maxStart, d.origStartMs + deltaMs));
    seg.startMs = nextStart;
    if (d.sharedLeft && prev) prev.endMs = nextStart;
  } else if (d.mode === "right") {
    const minEnd = d.origStartMs + _MIN_SEG_MS;
    const maxEnd = d.sharedRight && next ? next.endMs - _MIN_SEG_MS : (next ? next.startMs : _ed.viewEndMs);
    const nextEnd = Math.max(minEnd, Math.min(maxEnd, d.origEndMs + deltaMs));
    seg.endMs = nextEnd;
    if (d.sharedRight && next) next.startMs = nextEnd;
  }
  _renderTrack();
}

function _onWindowMouseUp() {
  if (!_ed.drag) return;
  const moved = _ed.drag.moved;
  _ed.drag = null;
  if (moved) {
    _ed.segments = _normalizeSegments(_ed.segments, { mergeAdjacent: false });
    _ed.selectedIdx = Math.min(_ed.selectedIdx, _ed.segments.length - 1);
    _renderTrack();
  }
}

async function _saveSessionEdits(btnEl) {
  const payload = _buildSavePayload();
  if (!payload.length) {
    showToast("В сессии должен остаться хотя бы один сегмент.");
    return;
  }
  await withBusyButton(btnEl, "Сохранение…", async () => {
    const res = await callApi("update_session_segments", [_ed.slug, _ed.sessionId, payload], {
      onError: showToast,
      fallbackError: "Не удалось сохранить изменения сессии",
    });
    if (!res.ok) return;
    closeModal("sessionEditorModal");
    showToast(res.message || "Сессия обновлена");
    await APP_HOOKS.refreshAfterTimelineChange(_ed.slug, res.totals || null);
  });
}

function openSessionEditorModal(sessionPayload) {
  if (!sessionPayload || !sessionPayload.slug || !sessionPayload.session_id) return;
  if (sessionPayload.is_active_live) {
    showToast("Нельзя редактировать активную сессию во время работы игры.");
    return;
  }

  const rawIntervals = (sessionPayload.intervals || []).filter((r) => r && r.type === "interval");
  const parsed = [];
  let minMs = Infinity;
  let maxMs = -Infinity;
  for (const iv of rawIntervals) {
    const sMs = _parseIsoMs(iv.start);
    const eMs = _parseIsoMs(iv.end);
    if (!Number.isFinite(sMs) || !Number.isFinite(eMs) || eMs <= sMs) continue;
    if (sMs < minMs) minMs = sMs;
    if (eMs > maxMs) maxMs = eMs;
    if (iv.state && iv.state !== "UNFOCUSED") {
      const normState = iv.state === "FOCUSED" ? "GAMEPLAY" : String(iv.state);
      parsed.push({ startMs: sMs, endMs: eMs, state: normState });
    }
  }
  if (!Number.isFinite(minMs) || !Number.isFinite(maxMs) || maxMs <= minMs) {
    showToast("В этой сессии нет интервалов для редактирования.");
    return;
  }

  _ed.slug = sessionPayload.slug;
  _ed.sessionId = sessionPayload.session_id;
  _ed.processName = sessionPayload.process || "";
  _ed.customStates = sessionPayload.custom_states || [];
  _ed.viewStartMs = minMs;
  _ed.viewEndMs = maxMs;
  _ed.segments = _normalizeSegments(parsed);
  _ed.undoStack = [];
  _ed.zoom = 1;
  if (_ed.segments.length) {
    _ed.selectedIdx = 0;
    _ed.selectedGap = null;
  } else {
    _ed.selectedIdx = -1;
    _ed.selectedGap = { startMs: minMs, endMs: maxMs };
  }
  _ed.drag = null;

  const titleEl = document.getElementById("sessEditTitle");
  if (titleEl) {
    titleEl.textContent = `Редактор дорожки · ${sessionPayload.game_title || sessionPayload.process || "Сессия"}`;
  }
  openModal("sessionEditorModal");
  _renderTrack();
}

let _eventsBound = false;
function _bindEditorPointerEvents() {
  if (_eventsBound || typeof document === "undefined") return;
  _eventsBound = true;
  document.addEventListener("mousedown", (e) => {
    if (e.target && e.target.closest && e.target.closest("#seLane")) {
      _onLaneMouseDown(e);
    }
  });
  window.addEventListener("mousemove", _onWindowMouseMove);
  window.addEventListener("mouseup", _onWindowMouseUp);
  document.addEventListener("wheel", (e) => {
    const vp = e.target && e.target.closest && e.target.closest("#seViewport");
    if (!vp || !e.ctrlKey) return;
    e.preventDefault();
    const factor = e.deltaY < 0 ? 1.35 : 1 / 1.35;
    _setZoom(_ed.zoom * factor);
  }, { passive: false });
  window.addEventListener("keydown", (e) => {
    const modal = document.getElementById("sessionEditorModal");
    if (!modal || !modal.classList.contains("open")) return;
    if (e.target && e.target.closest && e.target.closest("input, textarea, select")) return;
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "z") {
      e.preventDefault();
      _undo();
    }
  });
}

function registerSessionEditorActions(reg) {
  _bindEditorPointerEvents();
  reg.onClick("se-zoom-out", () => _setZoom(_ed.zoom / 1.5));
  reg.onClick("se-zoom-in", () => _setZoom(_ed.zoom * 1.5));
  reg.onClick("se-zoom-reset", () => _setZoom(1));
  reg.onClick("se-undo", () => _undo());
  reg.onChange("se-seg-state", (el) => _onSegStateChange(el.value));
  reg.onClick("se-seg-apply-time", () => _applySegTimes());
  reg.onClick("se-split", () => _splitSelectedSeg());
  reg.onClick("se-delete-seg", () => _deleteSelectedSeg());
  reg.onClick("se-insert-gap", () => _insertStateInGap());
  reg.onClick("se-save", (el) => _saveSessionEdits(el));
}

export {
  openSessionEditorModal,
  registerSessionEditorActions,
};

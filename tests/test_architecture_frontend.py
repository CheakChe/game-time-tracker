"""
Архитектурные проверки модульного фронтенда src/ui/ (DAG L0->L4, синтаксис ES-модулей, CSS-токены, безопасность, API-контракт).

Запуск:
    python -W error::SyntaxWarning -m unittest tests.test_architecture_frontend -v
"""

from __future__ import annotations

import ast
import re
import shutil
import subprocess
import unittest
from typing import Dict, List, Set

from tests.helpers import BASE_DIR, SRC_DIR

UI_DIR = SRC_DIR / "ui"
UI_CSS_DIR = UI_DIR / "css"
UI_JS_DIR = UI_DIR / "js"
UI_CSS_FILES = ("tokens.css", "base.css", "components.css", "views.css", "modals.css", "utilities.css")

UI_JS_LAYER: Dict[str, int] = {
    "api.js": 0,
    "utils.js": 0,
    "state.js": 1,
    "ui_primitives.js": 2,
    "ui_controls.js": 3,
    "sidebar.js": 3,
    "session.js": 3,
    "timeline.js": 3,
    "timeline_modals.js": 3,
    "session_editor.js": 3,
    "achievements.js": 3,
    "analytics.js": 3,
    "settings.js": 3,
    "library_modals.js": 3,
    "library_scan_modal.js": 3,
    "storage_modal.js": 3,
    "dev_health.js": 3,
    "app.js": 4,
}


def _strip_js_comments(src: str) -> str:
    """Удаляет блочные /* ... */ и однострочные // ... комментарии для статических проверок."""
    no_block = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    return re.sub(r"(^|[^:\\])//[^\n]*", r"\1", no_block)


class TestFrontendArchitectureInvariants(unittest.TestCase):
    def test_legacy_monolith_removed_and_modular_ui_present(self):
        """Старый монолит game_launcher_ui.html удалён; модульный UI (src/ui/index.html, styles.css, js/*.js) на месте."""
        self.assertFalse((BASE_DIR / "game_launcher_ui.html").exists(), "Устаревший game_launcher_ui.html должен быть удалён")
        self.assertFalse((BASE_DIR / "ui").exists(), "Папка ui/ должна быть перенесена в src/ui/")
        self.assertTrue((UI_DIR / "index.html").is_file(), "Отсутствует src/ui/index.html")
        self.assertFalse((UI_DIR / "styles.css").exists(), "Устаревший монолитный src/ui/styles.css должен быть разбит на src/ui/css/*.css")
        for css_name in UI_CSS_FILES:
            self.assertTrue((UI_CSS_DIR / css_name).is_file(), f"Отсутствует src/ui/css/{css_name}")
        actual_js = {p.name for p in UI_JS_DIR.glob("*.js")}
        self.assertEqual(actual_js, set(UI_JS_LAYER.keys()), f"Неожиданный состав src/ui/js/: {sorted(actual_js)}")

    def test_frontend_js_esm_syntax_with_node(self):
        """Каждый ES-модуль src/ui/js/*.js проходит синтаксическую проверку node --input-type=module --check."""
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node не установлен в окружении")
        for js_file in sorted(UI_JS_DIR.glob("*.js")):
            proc = subprocess.run(
                [node_bin, "--input-type=module", "--check"],
                input=js_file.read_bytes(),
                capture_output=True,
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"Синтаксическая ошибка в {js_file.name}:\n{proc.stderr.decode('utf-8', errors='replace')}",
            )

    def test_frontend_esm_layer_dag_and_exports(self):
        """Проверка строгой слоистой архитектуры src/ui/js/ (L0 -> L1 -> L2 -> L3 -> L4), отсутствия циклов и валидности импортов."""
        all_js = {p.name: p.read_text(encoding="utf-8") for p in sorted(UI_JS_DIR.glob("*.js"))}
        exports_by_file: Dict[str, Set[str]] = {}
        for name, src in all_js.items():
            syms: Set[str] = set()
            for m in re.finditer(r"export\s*\{([^}]+)\}", src, re.S):
                for raw in m.group(1).split(","):
                    raw = raw.strip()
                    if not raw:
                        continue
                    syms.add(raw.split(" as ")[-1].strip())
            exports_by_file[name] = syms

        violations: List[str] = []
        for name, src in sorted(all_js.items()):
            src_layer = UI_JS_LAYER[name]
            for m in re.finditer(r"import\s*\{([^}]+)\}\s*from\s*['\"]([^'\"]+)['\"]", src, re.S):
                spec = m.group(2)
                if not spec.startswith("./"):
                    violations.append(f"{name}: запрещённый внешний/неотносительный импорт '{spec}'")
                    continue
                target = spec[2:]
                if target not in UI_JS_LAYER:
                    violations.append(f"{name}: импорт неизвестного модуля '{target}'")
                    continue
                dst_layer = UI_JS_LAYER[target]
                if dst_layer >= src_layer:
                    violations.append(
                        f"{name} (L{src_layer}) -> {target} (L{dst_layer}): нарушение направления слоёв фронтенда"
                    )
                for raw in m.group(1).split(","):
                    raw = raw.strip()
                    if not raw:
                        continue
                    sym = raw.split(" as ")[0].strip()
                    if sym not in exports_by_file[target]:
                        violations.append(f"{name}: символ '{sym}' не экспортируется из {target}")

        self.assertEqual(violations, [], "Нарушения архитектуры фронтенда:\n" + "\n".join(violations))

    def test_frontend_no_inline_handlers_or_forbidden_apis(self):
        """Запрет inline on*= обработчиков, localStorage/sessionStorage, alert/confirm/prompt, eval/Function и CDN."""
        html = (UI_DIR / "index.html").read_text(encoding="utf-8")
        html_inline = re.findall(r"\bon[a-z]+\s*=", html, flags=re.I)
        self.assertEqual(html_inline, [], f"В src/ui/index.html найдены inline-обработчики: {html_inline}")
        self.assertFalse(re.search(r"https?://", html, flags=re.I), "В src/ui/index.html запрещены внешние URL/CDN")
        for css_file in sorted(UI_CSS_DIR.glob("*.css")):
            css = css_file.read_text(encoding="utf-8")
            self.assertFalse(re.search(r"https?://", css, flags=re.I), f"В {css_file.name} запрещены внешние URL/шрифты")

        violations: List[str] = []
        inline_attr_re = re.compile(r"<[^>]+\bon(?:click|change|input|keydown|keyup|submit|error|load)\s*=", re.I)
        forbidden_call_re = re.compile(r"\b(?:localStorage|sessionStorage|alert|confirm|prompt|eval)\s*[.(]|\bnew\s+Function\s*\(")
        for js_file in sorted(UI_JS_DIR.glob("*.js")):
            clean = _strip_js_comments(js_file.read_text(encoding="utf-8"))
            if inline_attr_re.search(clean):
                violations.append(f"{js_file.name}: найден inline HTML-обработчик on*=")
            for m in forbidden_call_re.finditer(clean):
                violations.append(f"{js_file.name}: запрещённый API '{m.group(0).strip()}'")
        self.assertEqual(violations, [], "Нарушения безопасности/офлайн-контракта фронтенда:\n" + "\n".join(violations))

    def test_frontend_css_no_hardcoded_hex_outside_root(self):
        """Во всех src/ui/css/*.css вне блока :root в tokens.css не должно быть хардкодных hex-цветов."""
        violations: List[str] = []
        for css_file in sorted(UI_CSS_DIR.glob("*.css")):
            css = css_file.read_text(encoding="utf-8")
            css_no_comments = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
            body = re.sub(r":root\s*\{[^}]*\}", "", css_no_comments, flags=re.S) if css_file.name == "tokens.css" else css_no_comments
            for hx in re.findall(r"#[0-9a-fA-F]{3,8}\b", body):
                violations.append(f"{css_file.name}: {hx}")
        self.assertEqual(violations, [], f"Найдены хардкодные hex-цвета вне tokens.css:root: {violations[:15]}")

    def test_frontend_css_no_hardcoded_z_index_outside_root(self):
        """Во всех src/ui/css/*.css вне tokens.css:root все z-index должны использовать var(--z-*)."""
        violations: List[str] = []
        for css_file in sorted(UI_CSS_DIR.glob("*.css")):
            css = css_file.read_text(encoding="utf-8")
            css_no_comments = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
            body = re.sub(r":root\s*\{[^}]*\}", "", css_no_comments, flags=re.S) if css_file.name == "tokens.css" else css_no_comments
            for z in re.findall(r"z-index\s*:\s*\d+", body):
                violations.append(f"{css_file.name}: {z}")
        self.assertEqual(violations, [], f"Найдены хардкодные z-index вне tokens.css:root: {violations}")

    def test_frontend_delegated_actions_100_percent_registered(self):
        """Все data-action/change/input/keydown из src/ui/index.html и src/ui/js/*.js должны быть зарегистрированы."""
        html = (UI_DIR / "index.html").read_text(encoding="utf-8")
        all_js = {p.name: p.read_text(encoding="utf-8") for p in sorted(UI_JS_DIR.glob("*.js"))}

        reg_map: Dict[str, Set[str]] = {
            "action": set(), "change": set(), "input": set(), "keydown": set(), "contextmenu": set(),
        }
        for src in all_js.values():
            for kind, method in [
                ("action", "onClick"), ("change", "onChange"), ("input", "onInput"),
                ("keydown", "onKeydown"), ("contextmenu", "onContextMenu"),
            ]:
                reg_map[kind].update(re.findall(rf"\.{method}\(\s*['\"]([^'\"]+)['\"]", src))

        used_map: Dict[str, Set[str]] = {
            "action": set(), "change": set(), "input": set(), "keydown": set(), "contextmenu": set(),
        }
        for text in [html, *all_js.values()]:
            for kind in used_map:
                used_map[kind].update(re.findall(rf'data-{kind}="([^"${{}}]+)"', text))

        missing = {k: sorted(used_map[k] - reg_map[k]) for k in used_map if used_map[k] - reg_map[k]}
        self.assertEqual(missing, {}, f"Незарегистрированные делегированные события: {missing}")

    def test_frontend_uses_call_api_and_matches_launcher_api(self):
        """Вне src/ui/js/api.js запрещены прямые вызовы api(); все callApi('<method>') должны существовать в LauncherApi."""
        api_files = [SRC_DIR / "launcher" / "api.py"] + sorted(
            f for f in (SRC_DIR / "launcher").glob("api_*.py") if f.name != "api_helpers.py"
        )
        py_methods: Set[str] = set()
        for api_path in api_files:
            tree = ast.parse(api_path.read_text(encoding="utf-8"), filename=str(api_path))
            for cls_node in (n for n in tree.body if isinstance(n, ast.ClassDef)):
                for item in cls_node.body:
                    if isinstance(item, ast.FunctionDef) and not item.name.startswith("_"):
                        py_methods.add(item.name)

        direct_api_violations: List[str] = []
        missing_api_methods: List[str] = []
        for js_file in sorted(UI_JS_DIR.glob("*.js")):
            clean = _strip_js_comments(js_file.read_text(encoding="utf-8"))
            if js_file.name != "api.js" and re.search(r"\bapi\s*\(", clean):
                direct_api_violations.append(f"{js_file.name}: прямой вызов api() вместо callApi()/isApiReady()/hasApiMethod()")
            for m in re.finditer(r"callApi\(\s*['\"]([a-zA-Z0-9_]+)['\"]", clean):
                if m.group(1) not in py_methods:
                    missing_api_methods.append(f"{js_file.name}: неизвестный метод LauncherApi '{m.group(1)}'")
        self.assertEqual(direct_api_violations, [], "Нарушения единого моста api.js:\n" + "\n".join(direct_api_violations))
        self.assertEqual(missing_api_methods, [], "Несоответствие callApi() и LauncherApi:\n" + "\n".join(missing_api_methods))


    def test_frontend_no_inline_style_attributes(self):
        """В src/ui/index.html и src/ui/js/*.js запрещены inline style=, <style>, setAttribute('style') и .cssText (строгий CSP style-src 'self')."""
        violations: List[str] = []
        pattern = re.compile(r"\bstyle\s*=|<style\b|setAttribute\s*\(\s*['\"]style|\bcssText\b", re.IGNORECASE)
        for p in [UI_DIR / "index.html"] + sorted(UI_JS_DIR.glob("*.js")):
            raw = p.read_text(encoding="utf-8")
            clean = _strip_js_comments(raw) if p.suffix == ".js" else raw
            for m in pattern.finditer(clean):
                lineno = clean.count("\n", 0, m.start()) + 1
                violations.append(f"{p.name}:{lineno}: {m.group(0)}")
        self.assertEqual(
            violations,
            [],
            "Найдены запрещённые inline-стили (нарушают CSP style-src 'self'):\n" + "\n".join(violations[:20]),
        )


    def test_frontend_data_dyn_attributes_contract(self):
        """Каждый data-dyn-* атрибут в UI обязан быть зарегистрирован в _DYN_STYLE_SELECTOR в ui_primitives.js."""
        prim_src = (UI_JS_DIR / "ui_primitives.js").read_text(encoding="utf-8")
        m_sel = re.search(r'_DYN_STYLE_SELECTOR\s*=\s*"([^"]+)"', prim_src)
        self.assertIsNotNone(m_sel, "Не найден _DYN_STYLE_SELECTOR в ui_primitives.js")
        supported = set(re.findall(r"data-dyn-[a-z-]+", m_sel.group(1)))
        self.assertGreater(len(supported), 0)

        unknown: List[str] = []
        for p in [UI_DIR / "index.html"] + sorted(UI_JS_DIR.glob("*.js")):
            txt = p.read_text(encoding="utf-8")
            for attr in set(re.findall(r"data-dyn-[a-z-]+", txt)):
                if attr not in supported:
                    unknown.append(f"{p.name}: неизвестный атрибут {attr}")
        self.assertEqual(unknown, [], "Неподдерживаемые data-dyn-* атрибуты:\n" + "\n".join(unknown))

    def test_canonical_windows_copy_is_static_html(self):
        """Подписи заданы в index.html и не переписываются из JS под конкретную ОС."""
        html = (UI_DIR / "index.html").read_text(encoding="utf-8")
        for phrase in (
            "Запуск и фоновая работа",
            "Автозапуск при входе в систему",
            "Исполняемый файл",
            "Имя процесса для трекера",
        ):
            self.assertIn(phrase, html)
        js = "\n".join(
            _strip_js_comments(p.read_text(encoding="utf-8"))
            for p in UI_JS_DIR.glob("*.js")
        )
        for marker in (
            "manualAddCopy",
            "_applyPlatformSettingsCopy",
            "appSettingsPlatformTitle",
            "manExeLabel",
            "manExeHint",
            "manProcLabel",
            "appSettingCloseToTrayText",
            "appSettingStartMinText",
            "appSettingAutostartText",
            "secretStore",
        ):
            self.assertNotIn(marker, js)
            self.assertNotIn(marker, html)
        from launcher.status_controller import tracking_action_label

        start_label = tracking_action_label(False)
        stop_label = tracking_action_label(True)
        self.assertIn(f">{start_label}</button>", html)
        self.assertNotIn(stop_label, html)
        self.assertNotIn(start_label, js)
        self.assertNotIn(stop_label, js)
        self.assertNotIn("#6ea8fe", js)
        ui = html + "\n" + js
        for marker in (
            "HKCU",
            "Windows DPAPI",
            "DPAPI-ключ",
            "(.exe)",
            "Game.exe",
            "только в Windows",
            "текущей ОС",
        ):
            self.assertNotIn(marker, ui)

    def test_frontend_js_unit_helpers_via_node(self):
        """Юнит-проверка ключевых JS-хелперов (utils.js, state.js, applyDynamicStyles) через Node.js."""
        from pathlib import Path
        import tempfile
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node не установлен в окружении")
        with tempfile.TemporaryDirectory() as td:
            js_copy = Path(td) / "js"
            shutil.copytree(UI_JS_DIR, js_copy)
            (Path(td) / "package.json").write_text('{"type": "module"}', encoding="utf-8")
            runner = Path(td) / "run_tests.mjs"
            runner.write_text(
                """import assert from "node:assert/strict";
import { esc, fmtDur, fmtBytes, storeIconSvg, storeLabel, trackingToggleState } from "./js/utils.js";
import { ANALYTICS_CACHE, STATE, gameBySlug, getStateColor, getStateLabel, invalidateAnalyticsCache } from "./js/state.js";
globalThis.window = { addEventListener() {} };
const { applyDynamicStyles, buildGameContextMenuHtml, renderEmptyState, renderErrorBanner, setHidden, withBusyButton } = await import("./js/ui_primitives.js");

assert.equal(esc('<script>"&'), "&lt;script&gt;&quot;&amp;");
assert.equal(storeLabel("minecraft"), "Minecraft");
assert.equal(storeLabel("horizon"), "Horizon");
const manualIcon = storeIconSvg("manual");
const minecraftIcon = storeIconSvg("minecraft");
const horizonIcon = storeIconSvg("Horizon");
assert.notEqual(minecraftIcon, manualIcon);
assert.notEqual(horizonIcon, manualIcon);
assert.notEqual(minecraftIcon, horizonIcon);
assert.equal(storeIconSvg("MINECRAFT"), minecraftIcon);
assert.ok(minecraftIcon.startsWith("<svg") && horizonIcon.includes("aria-hidden"));
assert.equal(fmtDur(3665), "1ч 1м");
assert.equal(fmtBytes(1536), "1.5 КБ");
const macSnap = {
  os: "macos",
  live_tracking: false,
  launched_tracking: true,
  dxgi_capture: false,
  winrt_ocr: false,
};
const macOff = trackingToggleState(macSnap, "Запустить трекинг");
assert.equal(macOff.canTrack, true);
assert.equal(macOff.fullTrack, false);
assert.equal(macOff.label, "Запустить трекинг");
assert.equal(macOff.title, "Захват экрана, OCR и опрос окна недоступны.");
const macOn = trackingToggleState(macSnap, "Остановить трекинг");
assert.equal(macOn.label, "Остановить трекинг");
assert.equal(macOn.title, macOff.title);
const macAuto = trackingToggleState(macSnap, "Остановить трекинг (авто)");
assert.equal(macAuto.label, "Остановить трекинг (авто)");
assert.equal(macAuto.canTrack, true);
const winAuto = trackingToggleState({
  os: "windows",
  live_tracking: true,
  launched_tracking: true,
  dxgi_capture: true,
  winrt_ocr: true,
}, "Остановить трекинг (авто)");
assert.equal(winAuto.fullTrack, true);
assert.equal(winAuto.canTrack, true);
assert.equal(winAuto.label, "Остановить трекинг (авто)");
assert.equal(winAuto.title, "");
const blocked = trackingToggleState({
  os: "linux",
  live_tracking: false,
  launched_tracking: false,
  dxgi_capture: false,
  winrt_ocr: false,
}, "Запустить трекинг");
assert.equal(blocked.canTrack, false);
assert.equal(blocked.fullTrack, false);
assert.equal(blocked.label, "Запустить трекинг");
assert.equal(blocked.title, "Захват экрана, OCR и опрос окна недоступны.");
assert.equal(blocked.title.includes("Windows"), false);
assert.equal(trackingToggleState(null, "Запустить трекинг").label, "Запустить трекинг");
assert.equal(trackingToggleState(null, "Запустить трекинг").fullTrack, true);
assert.equal(getStateLabel("FOCUSED"), "GAMEPLAY");
assert.equal(getStateLabel("GAMEPLAY"), "GAMEPLAY");
assert.equal(getStateColor("FOCUSED"), getStateColor("GAMEPLAY"));
assert.equal(getStateColor("FOCUSED"), "#38d39f");
assert.equal(STATE.platform.launched_tracking, true);
assert.equal(STATE.platform.menu_bar, false);
assert.equal(STATE.platform.login_item, false);
assert.equal(STATE.platform.keychain, false);

// Точечная инвалидация ANALYTICS_CACHE: сбрасывает только нужный slug и global, не трогая другие игры
ANALYTICS_CACHE.clear();
ANALYTICS_CACHE.set("game|doom|all|0", { a: 1 });
ANALYTICS_CACHE.set("game|elden|all|0", { b: 2 });
ANALYTICS_CACHE.set("global|all|all|0", { c: 3 });
invalidateAnalyticsCache("doom");
assert.equal(ANALYTICS_CACHE.has("game|doom|all|0"), false);
assert.equal(ANALYTICS_CACHE.has("global|all|all|0"), false);
assert.equal(ANALYTICS_CACHE.has("game|elden|all|0"), true);

// applyDynamicStyles корректно применяет data-dyn-* через CSSOM
class FakeEl {
  constructor(ds) {
    this.dataset = ds;
    this.style = {};
  }
  matches() { return true; }
  querySelectorAll() { return []; }
}
globalThis.HTMLElement = FakeEl;
const el = new FakeEl({
  dynDisplay: "none",
  dynW: "42%",
  dynBg: "var(--green)",
  dynBottomPct: "30",
  dynFlex: "2.5",
});
applyDynamicStyles(el);
assert.equal(el.style.display, "none");
assert.equal(el.style.width, "42%");
assert.equal(el.style.background, "var(--green)");
assert.equal(el.style.bottom, "calc(30% + 5px)");
assert.equal(el.style.flex, "2.5 0 0");
// callApi(): единый контракт ошибок (error/message) и подавление onError при cancelled=true
const { callApi } = await import("./js/api.js");
const toasts = [];
globalThis.window.pywebview = {
  api: {
    fail_msg: async () => ({ ok: false, message: "Legacy error" }),
    fail_err: async () => ({ ok: false, error: "Unified error", message: "Unified error", code: "invalid_slug" }),
    cancel_dlg: async () => ({ ok: false, cancelled: true }),
    ok_call: async () => ({ ok: true, value: 42 }),
  },
};
const r1 = await callApi("fail_msg", [], { onError: (m) => toasts.push(m) });
assert.equal(r1.ok, false);
assert.equal(r1.error, "Legacy error");
assert.equal(toasts[0], "Legacy error");

const r2 = await callApi("fail_err", [], { onError: (m) => toasts.push(m) });
assert.equal(r2.ok, false);
assert.equal(r2.code, "invalid_slug");
assert.equal(toasts[1], "Unified error");

const r3 = await callApi("cancel_dlg", [], { onError: (m) => toasts.push(m) });
assert.equal(r3.ok, false);
assert.equal(r3.cancelled, true);
assert.equal(toasts.length, 2); // отмена диалога не должна вызывать onError

const r4 = await callApi("ok_call", [], { onError: (m) => toasts.push(m) });
assert.equal(r4.ok, true);
assert.equal(r4.value, 42);
// v3.3 UI primitives: setHidden, withBusyButton, renderEmptyState, renderErrorBanner
const fakeClassSet = new Set();
const fakeBtn = {
  disabled: false,
  textContent: "Сохранить",
  classList: {
    toggle(c, f) { if (f) fakeClassSet.add(c); else fakeClassSet.delete(c); },
  },
};
setHidden(fakeBtn, true);
assert.equal(fakeClassSet.has("is-hidden"), true);
setHidden(fakeBtn, false);
assert.equal(fakeClassSet.has("is-hidden"), false);

let seenBusy = false;
await withBusyButton(fakeBtn, "Сохранение...", async () => {
  seenBusy = fakeBtn.disabled && fakeBtn.textContent === "Сохранение...";
});
assert.equal(seenBusy, true);
assert.equal(fakeBtn.disabled, false);
assert.equal(fakeBtn.textContent, "Сохранить");

const emp = renderEmptyState({ title: "Пусто", subtitle: "Нет записей" });
assert.ok(emp.includes("empty-state__title") && emp.includes("Пусто"));
const errB = renderErrorBanner("Сбой <x>", { retryAction: "reload" });
assert.ok(errB.includes('role="alert"') && errB.includes("Сбой &lt;x&gt;") && errB.includes('data-action="reload"'));
// gameBySlug & buildGameContextMenuHtml (единое меню действий игры)
STATE.games = [{ meta: { slug: "demo_1", title: "Demo", favorite: false, hidden: false, custom_cover: false } }];
STATE.selectedSlug = "demo_1";
assert.equal(gameBySlug("demo_1").meta.slug, "demo_1");
assert.equal(gameBySlug("").meta.slug, "demo_1");
const menuHtml1 = buildGameContextMenuHtml(STATE.games[0]);
assert.ok(menuHtml1.includes('data-action="game-toggle-hidden"') && menuHtml1.includes("Скрыть из списка") && menuHtml1.includes('data-slug="demo_1"'));
STATE.games[0].meta.hidden = true;
STATE.games[0].meta.custom_cover = true;
const menuHtml2 = buildGameContextMenuHtml(STATE.games[0]);
assert.ok(menuHtml2.includes("Показать в списке") && menuHtml2.includes('data-action="game-media-open"'));
console.log("JS_UNIT_OK");
""",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [node_bin, str(runner)],
                capture_output=True,
                text=True,
                timeout=15,
            )
        self.assertEqual(proc.returncode, 0, f"Ошибка JS-юнит теста:\n{proc.stderr}\n{proc.stdout}")
        self.assertIn("JS_UNIT_OK", proc.stdout)

    def test_frontend_no_legacy_message_or_error_chains(self):
        """Вне api.js запрещены разнобойные цепочки `res.message || res.error` / `res.error || res.message`."""
        pattern = re.compile(r"\b\w+\.(?:message\s*\|\|\s*\w+\.error|error\s*\|\|\s*\w+\.message)\b")
        violations: List[str] = []
        for js_file in sorted(UI_JS_DIR.glob("*.js")):
            if js_file.name == "api.js":
                continue
            clean = _strip_js_comments(js_file.read_text(encoding="utf-8"))
            for m in pattern.finditer(clean):
                lineno = clean.count("\n", 0, m.start()) + 1
                violations.append(f"{js_file.name}:{lineno}: {m.group(0)}")
        self.assertEqual(
            violations,
            [],
            "Найдены устаревшие цепочки обработки ошибок вместо callApi(..., { onError }):\n" + "\n".join(violations),
        )



    def test_no_csp_u_classes_and_no_direct_style_mutations(self):
        """v3.3: в UI нет сгенерированных .csp-u* классов и прямых присваиваний .style.* = вне ui_primitives.js."""
        csp_hits: List[str] = []
        for p in [UI_DIR / "index.html", *sorted(UI_CSS_DIR.glob("*.css")), *sorted(UI_JS_DIR.glob("*.js"))]:
            txt = p.read_text(encoding="utf-8")
            if re.search(r"\bcsp-u\d+\b", txt):
                csp_hits.append(p.name)
        self.assertEqual(csp_hits, [], f"Обнаружены устаревшие .csp-u* классы: {csp_hits}")

        style_hits: List[str] = []
        for js_file in sorted(UI_JS_DIR.glob("*.js")):
            if js_file.name == "ui_primitives.js":
                continue
            clean = _strip_js_comments(js_file.read_text(encoding="utf-8"))
            for m in re.finditer(r"\.style\.[a-zA-Z]+\s*=", clean):
                lineno = clean.count("\n", 0, m.start()) + 1
                style_hits.append(f"{js_file.name}:{lineno}: {m.group(0)}")
        self.assertEqual(style_hits, [], "Прямые .style.* = вне ui_primitives.js запрещены:\n" + "\n".join(style_hits))

    def test_all_modals_have_dialog_a11y_attributes(self):
        """v3.3/v4.1: все модалки в index.html (>=17) имеют role='dialog', aria-modal='true' и aria-labelledby/aria-label."""
        html = (UI_DIR / "index.html").read_text(encoding="utf-8")
        lines = html.splitlines()
        backdrops = [i for i, line in enumerate(lines) if 'class="modal-backdrop' in line]
        self.assertGreaterEqual(len(backdrops), 17, f"Ожидалось >=17 модалок, найдено {len(backdrops)}")
        missing_a11y: List[str] = []
        for idx in backdrops:
            snippet = "\n".join(lines[idx:idx + 4])
            mid = re.search(r'id="([^"]+)"', lines[idx])
            name = mid.group(1) if mid else f"L{idx + 1}"
            if 'role="dialog"' not in snippet or 'aria-modal="true"' not in snippet:
                missing_a11y.append(f"{name}: нет role=dialog/aria-modal=true")
            if 'aria-labelledby=' not in snippet and 'aria-label=' not in snippet:
                missing_a11y.append(f"{name}: нет aria-labelledby/aria-label")
        self.assertEqual(missing_a11y, [], "Нарушения a11y модалок:\n" + "\n".join(missing_a11y))

    def test_ui_primitives_adopted_across_l3_modules(self):
        """v3.5: общие UI-примитивы (renderErrorBanner, renderEmptyState, renderLoadingState, withBusyButton) реально используются вне ui_primitives.js."""
        other_js = "\n".join(
            f.read_text(encoding="utf-8")
            for f in sorted(UI_JS_DIR.glob("*.js"))
            if f.name != "ui_primitives.js"
        )
        for prim in ("renderErrorBanner", "renderEmptyState", "renderLoadingState", "withBusyButton"):
            self.assertIn(
                f"{prim}(",
                other_js,
                f"UI-примитив {prim}() определён в ui_primitives.js, но не используется ни в одном L3/L4 модуле.",
            )

    def test_views_css_no_important_and_no_legacy_overrides(self):
        """v4.2: в views.css и modals.css нет !important и дублирующихся базовых селекторов."""
        for fname in ("views.css", "modals.css"):
            css = (UI_CSS_DIR / fname).read_text(encoding="utf-8")
            self.assertNotIn("!important", css, f"В {fname} не должно быть !important")
        views_css = (UI_CSS_DIR / "views.css").read_text(encoding="utf-8")
        for forbidden_sel in (".nav-tab {", ".subtab {", ".hero-title {", ".card-title {", ".empty-state {"):
            self.assertNotIn(forbidden_sel, views_css, f"В views.css остался дубль базового селектора {forbidden_sel}")


    def test_css_vars_defined_no_cross_file_selector_dups_and_button_types(self):
        """v4.3: все var(--*) определены в tokens.css, нет дублей селекторов между слоями CSS, все <button> с type=."""
        tokens_clean = re.sub(r"/\*.*?\*/", "", (UI_CSS_DIR / "tokens.css").read_text(encoding="utf-8"), flags=re.S)
        defined_vars = set(re.findall(r"(--[a-zA-Z0-9_-]+)\s*:", tokens_clean))

        undef_vars: List[str] = []
        selectors_by_file: Dict[str, List[str]] = {}
        for css_file in sorted(UI_CSS_DIR.glob("*.css")):
            clean = re.sub(r"/\*.*?\*/", "", css_file.read_text(encoding="utf-8"), flags=re.S)
            for v in sorted(set(re.findall(r"var\(\s*(--[a-zA-Z0-9_-]+)", clean))):
                if v not in defined_vars:
                    undef_vars.append(f"{css_file.name}: {v}")
            if css_file.name in ("components.css", "views.css", "modals.css"):
                no_kf = re.sub(r"@keyframes\s+[^{]+\{(?:[^{}]|\{[^}]*\})*\}", "", clean, flags=re.S)
                no_media = re.sub(r"@media[^{]+\{(?:[^{}]|\{[^}]*\})*\}", "", no_kf, flags=re.S)
                for m in re.finditer(r"([^{}@;]+)\{", no_media):
                    sel = re.sub(r"\s+", " ", m.group(1)).strip()
                    if sel and sel != ":root":
                        selectors_by_file.setdefault(sel, []).append(css_file.name)

        self.assertEqual(undef_vars, [], f"Неопределённые CSS-переменные: {undef_vars}")
        cross_dups = {k: v for k, v in selectors_by_file.items() if len(set(v)) > 1}
        self.assertEqual(cross_dups, {}, f"Дублирующиеся селекторы между слоями CSS: {cross_dups}")

        html = (UI_DIR / "index.html").read_text(encoding="utf-8")
        btns_no_type = re.findall(r"<button(?![^>]*\btype=)[^>]*>", html)
        self.assertEqual(btns_no_type, [], f"Найдены <button> без явного type=: {btns_no_type[:5]}")



    def test_is_safe_ui_url_csp_offline_and_no_unused_tokens(self):
        """v4.4: isSafeUiUrl разрешает только локальный loopback/relative/data:image и блокирует внешние HTTPS; нет неиспользуемых токенов."""
        node_bin = shutil.which("node")
        if node_bin:
            utils_src = re.sub(r"export\s*\{[^}]+\};?", "", (UI_JS_DIR / "utils.js").read_text(encoding="utf-8"), flags=re.S)
            script = (
                utils_src + "\n"
                "const ok = ['/ui/a.png', 'http://127.0.0.1:8080/games/demo/assets/a.png', 'http://localhost:9000/a.png', 'data:image/svg+xml;utf8,<svg/>'];\n"
                "const bad = ['', '//evil.com/a.png', 'https://cdn.example.com/a.png', 'http://10.0.0.1/a.png', 'javascript:alert(1)', 'data:text/html,<h1>x</h1>'];\n"
                "for (const u of ok) if (!isSafeUiUrl(u)) throw new Error('expected safe: ' + u);\n"
                "for (const u of bad) if (isSafeUiUrl(u)) throw new Error('expected unsafe: ' + u);\n"
            )
            proc = subprocess.run([node_bin, "--input-type=module", "-e", script], capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)

        tokens_txt = (UI_CSS_DIR / "tokens.css").read_text(encoding="utf-8")
        defined_vars = set(re.findall(r"(--[a-zA-Z0-9_-]+)\s*:", tokens_txt))
        used_vars: Set[str] = set()
        for f in list(UI_CSS_DIR.glob("*.css")) + list(UI_JS_DIR.glob("*.js")):
            used_vars.update(re.findall(r"var\(\s*(--[a-zA-Z0-9_-]+)", f.read_text(encoding="utf-8")))
        self.assertEqual(sorted(defined_vars - used_vars), [], "Найдены неиспользуемые CSS-переменные в tokens.css")



    def test_timeline_clear_selection_button_toggles_is_hidden_dynamically(self):
        """Кнопка clearSelIntervalsBtn в timeline.js динамически переключает is-hidden по STATE.selectedIntervals.size."""
        src = (UI_JS_DIR / "timeline.js").read_text(encoding="utf-8")
        self.assertIn('id="clearSelIntervalsBtn"', src)
        self.assertNotIn('class="is-hidden btn btn-tl-clear"${STATE.selectedIntervals.size', src)
        self.assertRegex(src, r'id="clearSelIntervalsBtn"[^>]*STATE\.selectedIntervals\.size\s*\?\s*""\s*:\s*"is-hidden\s*"')


    def test_css_live_dot_mini_isolated_stale_render_guards_and_no_dead_live_mark(self):
        """Проверка изоляции .live-dot-mini в views.css, stale-render guard в JS и отсутствия мёртвого liveMark."""
        views_css = (UI_CSS_DIR / "views.css").read_text(encoding="utf-8")
        self.assertNotRegex(views_css, r"\.kpi-val[^{]*\.live-dot-mini")
        self.assertNotRegex(views_css, r"table\s+td[^{]*\.live-dot-mini")
        self.assertRegex(views_css, r"(?m)^\.live-dot-mini\s*\{")

        ach_js = (UI_JS_DIR / "achievements.js").read_text(encoding="utf-8")
        self.assertIn("STATE._renderReqId", ach_js)

        an_js = (UI_JS_DIR / "analytics.js").read_text(encoding="utf-8")
        self.assertIn("renderPeriodSummaryCard", an_js)
        self.assertIn("_nestedCompReqId", an_js)

        tm_js = (UI_JS_DIR / "timeline_modals.js").read_text(encoding="utf-8")
        self.assertIn("_detailModalReqId", tm_js)

        for fname in ("state.js", "app.js"):
            js_src = (UI_JS_DIR / fname).read_text(encoding="utf-8")
            self.assertNotIn("liveMark", js_src)
            self.assertNotIn("live_mark", js_src)


    def test_timeline_subtab_renders_error_banner_on_api_failure(self):
        """timeline.js использует renderErrorBanner при ошибке ответа get_analytics (единообразно с analytics.js)."""
        tl_js = (UI_JS_DIR / "timeline.js").read_text(encoding="utf-8")
        self.assertIn("renderErrorBanner", tl_js)
        self.assertRegex(tl_js, r"if\s*\(\s*!data\s*\|\|\s*!data\.ok\s*\)")

    def test_storage_modal_decouples_auto_backup_covers_and_guards_stale_stats(self):
        """storage_modal.js использует отдельный #autoBackupAllCoversCb и reqId-защиту для stats."""
        html = (UI_DIR / "index.html").read_text(encoding="utf-8")
        sm_js = (UI_JS_DIR / "storage_modal.js").read_text(encoding="utf-8")
        self.assertIn('id="autoBackupAllCoversCb"', html)
        self.assertIn("autoBackupAllCoversCb", sm_js)
        self.assertIn("cfg.include_all_covers", sm_js)
        self.assertIn("_backupStatsReqId", sm_js)
        self.assertIn("_storageStatsReqId", sm_js)

    def test_modal_mousedown_backdrop_unified_context_menu_and_sidebar_polish(self):
        """Закрытие модалок по mousedown, единое контекстное меню, удаление вкладки favorites и секция скрытых игр."""
        html = (UI_DIR / "index.html").read_text(encoding="utf-8")
        prim_js = (UI_JS_DIR / "ui_primitives.js").read_text(encoding="utf-8")
        sb_js = (UI_JS_DIR / "sidebar.js").read_text(encoding="utf-8")
        app_js = (UI_JS_DIR / "app.js").read_text(encoding="utf-8")
        views_css = (UI_CSS_DIR / "views.css").read_text(encoding="utf-8")

        # 1. Закрытие модалок по mousedown (ЛКМ), а не click
        self.assertRegex(prim_js, r'addEventListener\("mousedown"[^}]+e\.button !== 0')
        self.assertIn("buildGameContextMenuHtml", prim_js)
        self.assertIn("openGameContextMenu", prim_js)
        self.assertIn("onContextMenu(", prim_js)

        # 2. Вкладка favorites и #ocrStatusLabel удалены; быстрый фильтр ♥ и секция скрытых на месте
        self.assertNotIn('data-nav="favorites"', html)
        self.assertNotIn("ocrStatusLabel", html)
        self.assertNotIn("ocrStatusLabel", app_js)
        self.assertIn('id="sbFavoriteQuickBtn"', html)
        self.assertIn('id="sidebarHiddenSection"', html)
        self.assertIn('id="gameContextMenu"', html)

        # 3. Нет мёртвых веток STATE.nav === "favorites" и старого #moreDropdown во всех JS-модулях
        for js_file in sorted(UI_JS_DIR.glob("*.js")):
            clean = _strip_js_comments(js_file.read_text(encoding="utf-8"))
            self.assertNotIn('"favorites"', clean, f"Осталось упоминание вкладки favorites в {js_file.name}")
            self.assertNotIn("moreDropdown", clean, f"Остался устаревший moreDropdown в {js_file.name}")

        # 4. Равновысокие колонки фильтров (.lfp-col / .lfp-col-list) и ПКМ-меню в сайдбаре
        self.assertIn(".lfp-col {", views_css)
        self.assertIn(".lfp-col-list {", views_css)
        self.assertNotIn(".lfp-genres-list", views_css)
        self.assertIn('data-contextmenu="game-context-menu"', sb_js)
        self.assertIn("renderGameRowHtml", sb_js)

    def test_sessions_feed_card_and_achievements_sorting_via_node(self):
        """Проверка renderSessionsFeedCard, sortAchievementsList, недельной сетки heatmap и скролла ленты сессий."""
        an_js = (UI_JS_DIR / "analytics.js").read_text(encoding="utf-8")
        tl_js = (UI_JS_DIR / "timeline.js").read_text(encoding="utf-8")
        tm_js = (UI_JS_DIR / "timeline_modals.js").read_text(encoding="utf-8")
        comp_css = (UI_CSS_DIR / "components.css").read_text(encoding="utf-8")

        # 1. Единый компонент ленты сессий без дублирования #moreSessions_ в L3
        self.assertIn("renderSessionsFeedCard", an_js)
        self.assertIn("renderSessionsFeedCard", tl_js)
        self.assertNotIn("moreSessions_", an_js)
        self.assertNotIn("moreSessions_", tl_js)
        self.assertIn("sessionsFeedList_", tm_js)
        self.assertIn("is-expanded", tm_js)

        # 2. CSS-контракт недельного календаря и прокрутки ленты
        self.assertIn("grid-template-rows: repeat(7, 13px);", comp_css)
        self.assertIn("grid-auto-flow: column;", comp_css)
        self.assertIn(".sessions-feed-list.is-expanded {", comp_css)
        self.assertIn("max-height: 420px;", comp_css)

        # 3. Юнит-проверка JS-функций через Node.js
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node не установлен в PATH")

        import tempfile
        from pathlib import Path as _Path

        script = """
import assert from "node:assert/strict";
globalThis.window = { addEventListener() {} };
const { renderSessionsFeedCard } = await import("./js/ui_primitives.js");
const { sortAchievementsList } = await import("./js/achievements.js");

// renderSessionsFeedCard
assert.equal(renderSessionsFeedCard({ sessions: [] }), "");
const mkSess = (i) => ({
  session_id: "s" + i,
  day: "2026-12-10",
  start: "2026-12-10T10:00:00",
  end: "2026-12-10T10:30:00",
  real_play_sec: 1200,
  launched_sec: 1500,
  deaths: 0,
  segments: [],
  death_offsets_pct: [],
});
const shortHtml = renderSessionsFeedCard({ sessions: [mkSess(1), mkSess(2)], scope: "game", initialLimit: 6 });
assert.ok(shortHtml.includes('id="sessionsFeedList_game"'));
assert.ok(!shortHtml.includes("moreSessions_game"));

const longHtml = renderSessionsFeedCard({
  sessions: Array.from({ length: 8 }, (_, i) => mkSess(i)),
  scope: "game",
  initialLimit: 6,
});
assert.ok(longHtml.includes('id="sessionsFeedList_game"'));
assert.ok(longHtml.includes('id="moreSessions_game"'));
assert.ok(longHtml.includes('data-total="8"'));

// sortAchievementsList
const sample = [
  { id: "a", name: "Beta", percent: null, unlocked: false, unlocked_at: "", progress_current: 0, progress_target: 0 },
  { id: "b", name: "Alpha", percent: 5.2, unlocked: true, unlocked_at: "2026-12-01T10:00:00", progress_current: 3, progress_target: 10 },
  { id: "c", name: "Gamma", percent: 42.0, unlocked: true, unlocked_at: "2026-12-10T15:00:00", progress_current: 8, progress_target: 10 },
  { id: "d", name: "Delta", percent: "", unlocked: false, unlocked_at: "", progress_current: 1, progress_target: 2 },
];

assert.deepEqual(sortAchievementsList(sample, "default", "asc").map((x) => x.id), ["a", "b", "c", "d"]);
assert.deepEqual(sortAchievementsList(sample, "name", "asc").map((x) => x.id), ["b", "a", "d", "c"]);
assert.deepEqual(sortAchievementsList(sample, "name", "desc").map((x) => x.id), ["c", "d", "a", "b"]);

// Редкость: без percent всегда внизу при asc и desc
assert.deepEqual(sortAchievementsList(sample, "rarity", "asc").map((x) => x.id), ["b", "c", "a", "d"]);
assert.deepEqual(sortAchievementsList(sample, "rarity", "desc").map((x) => x.id), ["c", "b", "a", "d"]);

// Дата получения: без unlocked_at всегда внизу при asc и desc
assert.deepEqual(sortAchievementsList(sample, "unlocked_at", "desc").map((x) => x.id), ["c", "b", "a", "d"]);
assert.deepEqual(sortAchievementsList(sample, "unlocked_at", "asc").map((x) => x.id), ["b", "c", "a", "d"]);

// Статус
assert.deepEqual(sortAchievementsList(sample, "status", "desc").map((x) => x.id), ["b", "c", "a", "d"]);
assert.deepEqual(sortAchievementsList(sample, "status", "asc").map((x) => x.id), ["a", "d", "b", "c"]);

// Прогресс: без progress_target > 0 всегда внизу при asc и desc
assert.deepEqual(sortAchievementsList(sample, "progress", "desc").map((x) => x.id), ["c", "d", "b", "a"]);
assert.deepEqual(sortAchievementsList(sample, "progress", "asc").map((x) => x.id), ["b", "d", "c", "a"]);
"""
        with tempfile.TemporaryDirectory() as td:
            shutil.copytree(UI_JS_DIR, _Path(td) / "js")
            (_Path(td) / "package.json").write_text('{"type": "module"}', encoding="utf-8")
            runner = _Path(td) / "run_stage_tests.mjs"
            runner.write_text(script, encoding="utf-8")
            proc = subprocess.run(
                [node_bin, str(runner)],
                cwd=td,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
            )
        self.assertEqual(proc.returncode, 0, f"Node test failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}")

    def test_ui_prefs_filters_sync_and_portable_settings_controls(self):
        """bootstrap() восстанавливает statuses/tags, а #backupModal поддерживает apply_app_config и экспорт/импорт настроек."""
        app_js = (UI_JS_DIR / "app.js").read_text(encoding="utf-8")
        storage_js = (UI_JS_DIR / "storage_modal.js").read_text(encoding="utf-8")
        index_html = (UI_DIR / "index.html").read_text(encoding="utf-8")

        self.assertIn("statuses: Array.isArray(lf.statuses)", app_js)
        self.assertIn("tags: Array.isArray(lf.tags)", app_js)
        self.assertIn("createDefaultLibFilters", app_js)
        self.assertIn('res.config_restored || mode === "replace"', storage_js)
        self.assertIn('res.code === "restore_rollback_incomplete"', storage_js)
        self.assertRegex(
            storage_js,
            r'restore_rollback_incomplete[\s\S]{0,240}cancelBackupRestorePreview\(\)[\s\S]{0,160}closeModal\("backupModal"\)',
        )
        self.assertIn("export_app_settings_json", storage_js)
        self.assertIn("import_app_settings_json", storage_js)
        self.assertIn('id="backupMergeApplyConfigCb"', index_html)
        self.assertIn('data-action="app-settings-export"', index_html)
        self.assertIn('data-action="app-settings-import"', index_html)


    def test_app_settings_modal_controls_unique_ids_and_pr_workflow(self):
        """#appSettingsModal корректно подключён, все HTML id уникальны, а PR-workflow и шаблон PR настроены."""
        index_html = (UI_DIR / "index.html").read_text(encoding="utf-8")
        storage_js = (UI_JS_DIR / "storage_modal.js").read_text(encoding="utf-8")

        ids = re.findall(r'\bid="([^"]+)"', index_html)
        dups = sorted({x for x in ids if ids.count(x) > 1})
        self.assertEqual(dups, [], f"Найдены дублирующиеся id в src/ui/index.html: {dups}")

        for token in (
            'id="appSettingsBtn"',
            'id="appSettingsModal"',
            'id="appSettingCloseToTrayCb"',
            'id="appSettingStartMinCb"',
            'id="appSettingAutostartCb"',
            'data-action="app-settings-open"',
            'data-action="app-settings-save"',
        ):
            self.assertIn(token, index_html)
        self.assertIn("get_app_settings", storage_js)
        self.assertIn("set_app_settings", storage_js)
        self.assertIn("openAppSettingsModal", storage_js)

        pr_tpl = BASE_DIR / ".github" / "pull_request_template.md"
        ci_yml = BASE_DIR / ".github" / "workflows" / "ci.yml"
        self.assertTrue(pr_tpl.is_file(), "Отсутствует .github/pull_request_template.md")
        ci_text = ci_yml.read_text(encoding="utf-8")
        self.assertIn('cache: "pip"', ci_text)
        self.assertIn("node --input-type=module --check", ci_text)
        self.assertIn("GITHUB_STEP_SUMMARY", ci_text)
        self.assertIn("build-check", ci_text)

    def test_media_modal_empty_state_busy_card_and_no_dead_cover_handlers(self):
        """Все вызовы renderEmptyState принимают объект опций, карточка кандидата не затирается withBusyButton, а мёртвые обработчики обложки удалены."""
        violations: List[str] = []
        for js_file in sorted(UI_JS_DIR.glob("*.js")):
            clean = _strip_js_comments(js_file.read_text(encoding="utf-8"))
            for m in re.finditer(r"renderEmptyState\(\s*([^\s)])", clean):
                if m.group(1) != "{":
                    violations.append(f"{js_file.name}: renderEmptyState вызван не с объектом опций ({m.group(0)!r})")
        self.assertEqual(violations, [], "Неверные вызовы renderEmptyState:\n" + "\n".join(violations))

        lm_js = (UI_JS_DIR / "library_modals.js").read_text(encoding="utf-8")
        self.assertIn('withBusyButton(btnEl, "", () =>', lm_js)
        self.assertNotIn('withBusyButton(btnEl, "Сохранение...", () =>\n    callApi("apply_game_media_candidate"', lm_js)

        modals_css = (UI_CSS_DIR / "modals.css").read_text(encoding="utf-8")
        self.assertIn(".media-cand-card:disabled", modals_css)

        settings_js = (UI_JS_DIR / "settings.js").read_text(encoding="utf-8")
        self.assertNotIn("game-pick-cover", settings_js)
        self.assertNotIn("game-reset-cover", settings_js)
        self.assertNotIn("function resetCustomCover", settings_js)
        self.assertNotIn("function pickCustomCover", settings_js)

    def test_all_utility_classes_defined_in_css_and_no_legacy_aliases(self):
        """Каждый утилитарный класс u-* из HTML/JS определён в CSS, а устаревшие алиасы u-text-* и u-hidden запрещены."""
        css_text = "\n".join(p.read_text(encoding="utf-8") for p in sorted(UI_CSS_DIR.glob("*.css")))
        defined_u = set(re.findall(r"\.(u-[a-zA-Z0-9_-]+)", css_text))

        missing: List[str] = []
        legacy_aliases: List[str] = []
        forbidden_re = re.compile(r"\b(u-text-[a-zA-Z0-9_-]+|u-hidden)\b")

        targets = [UI_DIR / "index.html"] + sorted(UI_JS_DIR.glob("*.js"))
        for fpath in targets:
            raw = fpath.read_text(encoding="utf-8")
            content = _strip_js_comments(raw) if fpath.suffix == ".js" else raw
            rel = fpath.relative_to(BASE_DIR).as_posix()
            for lineno, line in enumerate(content.splitlines(), 1):
                for m in re.finditer(r"\b(u-[a-zA-Z0-9_-]+)\b", line):
                    cls = m.group(1)
                    if forbidden_re.fullmatch(cls):
                        legacy_aliases.append(f"{rel}:{lineno}: {cls} (используйте u-c-* / is-hidden)")
                    elif cls not in defined_u:
                        missing.append(f"{rel}:{lineno}: {cls}")

        for cls in sorted(defined_u):
            if forbidden_re.fullmatch(cls):
                legacy_aliases.append(f"src/ui/css: .{cls} (запрещённый дублирующий алиас)")

        self.assertEqual(legacy_aliases, [], "Найдены запрещённые алиасы u-text-*/u-hidden:\n" + "\n".join(legacy_aliases))
        self.assertEqual(missing, [], "Найдены неопределённые в CSS классы u-*:\n" + "\n".join(missing))

    def test_utilities_layer_last_custom_select_period_summary_and_settings_save(self):
        """utilities.css подключён последним, все <select> имеют кастомный компонент, Ctrl+K удалён, Итоги периода оформлены, а saveCurrentSettings сохраняет play_status/tags/process_names/window_title_filter."""
        html = (UI_DIR / "index.html").read_text(encoding="utf-8")
        self.assertIn('/ui/css/utilities.css', html)
        self.assertLess(
            html.index('/ui/css/modals.css'),
            html.index('/ui/css/utilities.css'),
            "utilities.css должен подключаться после modals.css, чтобы атомы u-* побеждали базовые стили компонентов",
        )
        util_css = (UI_CSS_DIR / "utilities.css").read_text(encoding="utf-8")
        self.assertIn(".u-c-green", util_css)
        self.assertIn(".is-hidden", util_css)

        # Командная палитра (Ctrl+K) полностью удалена
        self.assertNotIn("cmdPaletteModal", html)
        self.assertNotIn("cmdPaletteBtn", html)
        app_js = (UI_JS_DIR / "app.js").read_text(encoding="utf-8")
        self.assertNotIn("openCmdPalette", app_js)
        self.assertIn("closeCustomSelect", app_js)

        # Кастомный select
        ctrl_js = (UI_JS_DIR / "ui_controls.js").read_text(encoding="utf-8")
        comp_css = (UI_CSS_DIR / "components.css").read_text(encoding="utf-8")
        self.assertIn("enhanceCustomSelects", ctrl_js)
        self.assertIn("gtt-select-menu", ctrl_js)
        self.assertIn(".gtt-select-trigger", comp_css)
        self.assertIn(".gtt-select-menu", comp_css)

        # Быстрые кнопки сайдбара (минималистичные SVG-иконки) и Итоги периода
        self.assertIn('id="sbRecentQuickBtn" class="sb-mini-btn"', html)
        self.assertIn('id="sbInstalledQuickBtn" class="sb-mini-btn"', html)
        views_css = (UI_CSS_DIR / "views.css").read_text(encoding="utf-8")
        an_js = (UI_JS_DIR / "analytics.js").read_text(encoding="utf-8")
        self.assertIn(".sort-dir-svg", views_css)
        self.assertIn(".period-kpi-grid", views_css)
        self.assertIn("period-kpi-grid", an_js)
        self.assertIn("period-top-bar", an_js)

        # Сохранение статуса прохождения и сопутствующих полей формы настроек
        settings_js = (UI_JS_DIR / "settings.js").read_text(encoding="utf-8")
        m_save = re.search(r"async function saveCurrentSettings\(\)\s*\{(.*?)\n\}", settings_js, re.S)
        self.assertIsNotNone(m_save)
        save_body = m_save.group(1)
        for field_id in ("setPlayStatus", "setMetaTags", "setProcNames", "setWinTitleFilter"):
            self.assertIn(field_id, save_body, f"saveCurrentSettings() не читает поле #{field_id}")

    def test_static_js_classes_defined_in_css_review_status_and_select_guard(self):
        """Все статические CSS-классы из JS определены в CSS, модалка отзыва использует play_status, а кастомный select закрывается при откреплении."""
        all_css = "\n".join(
            (UI_CSS_DIR / name).read_text(encoding="utf-8")
            for name in UI_CSS_FILES
        )
        defined_classes = set(re.findall(r"\.([a-zA-Z_-][a-zA-Z0-9_-]*)", all_css))
        for cls in ("state-dot-7", "state-dot-8", "live-state-badge", "bar-fill-purple", "bar-fill-accent", "btn-sm", "error-banner__body"):
            self.assertIn(cls, defined_classes, f"CSS-класс .{cls} должен быть определён в src/ui/css/")

        # Все статические классы из class="..." в JS (кроме чистых JS-хуков для querySelectorAll) определены в CSS
        js_hook_allowlist = {"net-src-cb", "scan-chk"}
        missing: List[str] = []
        for js_file in sorted(UI_JS_DIR.glob("*.js")):
            clean = _strip_js_comments(js_file.read_text(encoding="utf-8"))
            no_interp = re.sub(r"[a-zA-Z0-9_-]*\$\{[^{}]*\}[a-zA-Z0-9_-]*", " ", clean)
            for m in re.finditer(r'class="([^"]+)"', no_interp):
                for tok in m.group(1).split():
                    if not re.fullmatch(r"[a-zA-Z_-][a-zA-Z0-9_-]*", tok):
                        continue
                    if tok in js_hook_allowlist or tok in defined_classes:
                        continue
                    missing.append(f"{js_file.name}: .{tok}")
        self.assertEqual(sorted(set(missing)), [], f"Найдены неопределённые в CSS классы из JS: {sorted(set(missing))}")

        # Разбивка состояний в timeline_modals.js использует стандартный .bar-head + .bar-track
        tm_js = (UI_JS_DIR / "timeline_modals.js").read_text(encoding="utf-8")
        self.assertIn('class="bar-head"', tm_js)
        self.assertNotIn("bar-label", tm_js)
        self.assertNotIn("bar-val", tm_js)

        # Защита от откреплённого кастомного select при фоновом innerHTML-перерендере
        ctrl_js = (UI_JS_DIR / "ui_controls.js").read_text(encoding="utf-8")
        self.assertIn("_openSelectState.selectEl.isConnected", ctrl_js)

        # Модалка отзыва использует #reviewPlayStatusSelect вместо legacy-чекбокса #reviewCompletedInput
        html = (UI_DIR / "index.html").read_text(encoding="utf-8")
        sess_js = (UI_JS_DIR / "session.js").read_text(encoding="utf-8")
        self.assertIn('id="reviewPlayStatusSelect"', html)
        self.assertNotIn("reviewCompletedInput", html)
        self.assertIn("reviewPlayStatusSelect", sess_js)
        self.assertNotIn("reviewCompletedInput", sess_js)
        self.assertIn("[g.meta.slug, ratingVal, review, completed, playStatus]", sess_js)

    def test_modal_active_tabs_text_inputs_and_search_caches(self):
        """Стиль .btn.active и .text-input определены, поля поиска не белые, а поисковые модалки кэшируют результаты при смене вкладок."""
        base_css = (UI_CSS_DIR / "base.css").read_text(encoding="utf-8")
        comp_css = (UI_CSS_DIR / "components.css").read_text(encoding="utf-8")
        html = (UI_DIR / "index.html").read_text(encoding="utf-8")
        lm_js = (UI_JS_DIR / "library_modals.js").read_text(encoding="utf-8")
        ach_js = (UI_JS_DIR / "achievements.js").read_text(encoding="utf-8")

        self.assertIn(".btn.active {", base_css)
        self.assertIn(".text-input {", comp_css)
        self.assertIn('id="gameMediaSearchInput" class="text-input u-flex-1"', html)
        self.assertIn('class="text-input u-flex-1" id="autoBackupDirInput"', html)

        # updateRefreshCandHeader сохраняет утилитарные классы кнопок
        self.assertIn('bMain.classList.toggle("btn-primary"', lm_js)
        self.assertIn('bHltb.classList.toggle("btn-primary"', lm_js)

        # Кэширование переключения вкладок без повторной загрузки во всех 3 поисковых модалках
        self.assertIn("_mediaSearchCache", lm_js)
        self.assertIn("_refSearchCache", lm_js)
        self.assertIn("_achSearchCache", ach_js)
        self.assertIn("if (ACH_UI.searchProvider === nextProv) return;", ach_js)



    def test_release_date_format_custom_datepicker_select_width_and_unified_analytics_period(self):
        """Регрессия UI/UX: единая дата выхода, убран экспорт CSV/MD, ширина select, SVG-иконки, DatePicker и общий период итогов."""
        import subprocess

        # 1. Единый формат даты выхода через fmtReleaseDate (проверяем живой JS через Node)
        sess_js = (UI_JS_DIR / "session.js").read_text(encoding="utf-8")
        self.assertIn("fmtReleaseDate(m.release_date)", sess_js)
        utils_src = (UI_JS_DIR / "utils.js").read_text(encoding="utf-8")
        node_check = (
            utils_src.split("export {")[0]
            + "\nconst cases = ["
            "  ['2001-09-25', '25.09.2001'],"
            "  ['1 апр. 2015 г.', '01.04.2015'],"
            "  ['Apr 1, 2015', '01.04.2015'],"
            "  ['13-Nov-2026', '13.11.2026'],"
            "  ['2020-05', '05.2020'],"
            "  ['2001', '2001'],"
            "  ['', '—'],"
            "];"
            "for (const [inp, exp] of cases) {"
            "  const got = fmtReleaseDate(inp);"
            "  if (got !== exp) { console.error(inp, '=>', got, '!==', exp); process.exit(1); }"
            "}"
        )
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", node_check],
            cwd=str(UI_DIR.parent.parent),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"fmtReleaseDate check failed: {proc.stderr}")

        # 2. Кнопки «Экспорт CSV» и «Карточка MD» удалены из настроек игры
        settings_js = (UI_JS_DIR / "settings.js").read_text(encoding="utf-8")
        self.assertNotIn("game-export-csv", settings_js)
        self.assertNotIn("game-export-md", settings_js)
        self.assertNotIn("Экспорт CSV", settings_js)
        self.assertNotIn("Карточка MD", settings_js)

        # 3. Ширина триггера .gtt-select выравнивается по самой длинной опции
        ctrl_js = (UI_JS_DIR / "ui_controls.js").read_text(encoding="utf-8")
        self.assertIn("_computeSelectIdealWidth", ctrl_js)
        self.assertIn("_shouldAutoSizeSelect", ctrl_js)

        # 4. Минималистичные SVG-иконки вместо текстовых меток/Unicode в сайдбаре и модалке
        html = (UI_DIR / "index.html").read_text(encoding="utf-8")
        self.assertNotIn(">Нед.</button>", html)
        self.assertNotIn(">Уст.</button>", html)
        self.assertNotIn(">♥</button>", html)
        self.assertIn('id="sbSortDirBtn"', html)
        self.assertIn('class="sort-dir-svg"', html)

        # 5. Просторная шапка аналитики
        views_css = (UI_CSS_DIR / "views.css").read_text(encoding="utf-8")
        self.assertIn(".analytics-header-row", views_css)
        self.assertIn(".analytics-header-controls", views_css)

        # 6. Кастомный тёмный русский DatePicker (.gtt-date)
        comp_css = (UI_CSS_DIR / "components.css").read_text(encoding="utf-8")
        app_js = (UI_JS_DIR / "app.js").read_text(encoding="utf-8")
        self.assertIn("enhanceCustomDateInputs", ctrl_js)
        self.assertIn("closeCustomDatePicker", ctrl_js)
        self.assertIn("closeCustomDatePicker", app_js)
        self.assertIn(".gtt-date-pop", comp_css)
        self.assertIn(".gtt-date-day.is-selected", comp_css)

        # 7. Итоги периода синхронизированы с общим периодом аналитики (без отдельных селектов)
        an_js = (UI_JS_DIR / "analytics.js").read_text(encoding="utf-8")
        self.assertIn("renderPeriodSummaryCard", an_js)
        self.assertNotIn("periodSumType", an_js)
        self.assertNotIn("periodSumYear", an_js)
        self.assertNotIn("period-summary-change", an_js)



    def test_select_native_hidden_textarea_limits_primary_gradient_and_scan_details(self):
        """Регрессия: скрытый нативный select/date, лимиты textarea, основной градиент и детали сканирования."""
        tokens_css = (UI_CSS_DIR / "tokens.css").read_text(encoding="utf-8")
        base_css = (UI_CSS_DIR / "base.css").read_text(encoding="utf-8")
        comp_css = (UI_CSS_DIR / "components.css").read_text(encoding="utf-8")
        ctrl_js = (UI_JS_DIR / "ui_controls.js").read_text(encoding="utf-8")
        scan_js = (UI_JS_DIR / "library_scan_modal.js").read_text(encoding="utf-8")
        html = (UI_DIR / "index.html").read_text(encoding="utf-8")

        # 1. Нативные select и date полностью скрыты через display: none + перехват label[for]
        self.assertRegex(comp_css, r"\.gtt-select-native\s*\{\s*display:\s*none;\s*\}")
        self.assertRegex(comp_css, r"\.gtt-date-native\s*\{\s*display:\s*none;\s*\}")
        self.assertIn('closest("label[for]")', ctrl_js)

        # 2. Глобальный лимит расширения/сужения textarea
        self.assertRegex(base_css, r"textarea\s*\{[^}]*min-height:\s*76px[^}]*max-height:\s*360px")

        # 3. Основной акцентный градиент в tokens.css и btn-primary / прогресс-барах
        self.assertIn("--accent-gradient: linear-gradient(90deg, var(--accent), var(--green));", tokens_css)
        self.assertIn("--accent-gradient-hover:", tokens_css)
        self.assertIn("background: var(--accent-gradient);", base_css)
        self.assertIn("background: var(--accent-gradient);", comp_css)

        # 4. Сканер игр: счётчик выбранных, кнопка «Снять все», детали update_reasons и статус «Актуальна»
        self.assertIn('id="scanConfirmBtn"', html)
        self.assertIn("updateScanSelectionSummary", scan_js)
        self.assertIn('data-mode="none"', scan_js)
        self.assertIn("Актуальна · обновлять нечего", scan_js)
        self.assertIn("g.update_reasons", scan_js)

        # Проверка backend annotate_scanned_games -> update_reasons
        from launcher.api_helpers import annotate_scanned_games
        from library.models import GameMeta, ScannedGame

        class _StubLib:
            def __init__(self, meta):
                self._meta = meta
            def find_matching_game(self, *_args):
                return (self._meta, None) if self._meta is not None else None

        sg = ScannedGame(
            title="Test Game",
            store="steam",
            app_id="123",
            process_name="Test.exe",
            install_dir="C:/Games/Test",
            executable_path="C:/Games/Test/Test.exe",
            launch_uri="steam://rungameid/123",
            size_bytes=1024,
            last_updated="2026-01-01",
            store_playtime_sec=3600.0,
        )
        # Полностью актуальная игра -> update_reasons пуст, needs_relink=False
        up_to_date = GameMeta(
            slug="test_game",
            title="Test Game",
            store="steam",
            app_id="123",
            process_name="Test.exe",
            install_dir="C:/Games/Test",
            executable_path="C:/Games/Test/Test.exe",
            launch_uri="steam://rungameid/123",
            size_bytes=1024,
            last_updated="2026-01-01",
            store_playtime_sec=3600.0,
            hero_image="cover.jpg",
            description="Some description",
        )
        res_ok = annotate_scanned_games(_StubLib(up_to_date), [sg])
        self.assertFalse(res_ok[0]["needs_relink"])
        self.assertEqual(res_ok[0]["update_reasons"], [])

        # Не хватает обложки и описания, выросло время в магазине -> конкретные причины
        stale = GameMeta(
            slug="test_game",
            title="Test Game",
            store="steam",
            app_id="123",
            process_name="Test.exe",
            install_dir="C:/Games/Test",
            executable_path="C:/Games/Test/Test.exe",
            launch_uri="steam://rungameid/123",
            size_bytes=1024,
            last_updated="2026-01-01",
            store_playtime_sec=1200.0,
            hero_image="",
            description="",
        )
        res_stale = annotate_scanned_games(_StubLib(stale), [sg])
        self.assertTrue(res_stale[0]["needs_relink"])
        self.assertIn("время в магазине", res_stale[0]["update_reasons"])
        self.assertIn("поиск обложки", res_stale[0]["update_reasons"])
        self.assertIn("поиск описания", res_stale[0]["update_reasons"])

        # Если онлайн-метаданные уже проверялись (metadata_checked_at или metadata_sources),
        # но описание/обложка в онлайн-источниках отсутствуют — повторно не помечаем к обновлению
        checked_empty = GameMeta(
            slug="test_game",
            title="Test Game",
            store="steam",
            app_id="123",
            process_name="Test.exe",
            install_dir="C:/Games/Test",
            executable_path="C:/Games/Test/Test.exe",
            launch_uri="steam://rungameid/123",
            size_bytes=1024,
            last_updated="2026-01-01",
            store_playtime_sec=3600.0,
            hero_image="",
            description="",
            metadata_checked_at="2026-12-12T15:30:00",
        )
        res_checked = annotate_scanned_games(_StubLib(checked_empty), [sg])
        self.assertFalse(res_checked[0]["needs_relink"])
        self.assertEqual(res_checked[0]["update_reasons"], [])



    def test_llm_profile_prompt_builder_and_card_copy_action(self):
        """Регрессия: генерация готового промпта LLM по карточке игры и кнопка копирования в UI."""
        from launcher.api_helpers import build_llm_profile_prompt
        from library.models import GameMeta
        from tracker.models import GameProfile

        meta = GameMeta(
            slug="dark_souls_2",
            title="DARK SOULS II",
            store="steam",
            app_id="335300",
            process_name="DarkSoulsII.exe",
            developer="FromSoftware, Inc.",
            release_date="2015-04-01",
            version="1.02",
        )
        prof = GameProfile(
            process_name="DarkSoulsII.exe",
            process_names=["DarkSoulsII.exe", "ds2_launcher.exe"],
            ocr_languages=["ru-RU", "en-US"],
            ocr_only_when_cursor_visible=False,
        )
        prompt = build_llm_profile_prompt(meta, prof)
        self.assertNotIn("[НАЗВАНИЕ ИГРЫ]", prompt)
        self.assertNotIn("[ru / en / ru+en]", prompt)
        self.assertNotIn("[клавиатура+мышь / геймпад / смешанное]", prompt)
        self.assertIn("- **Игра:** DARK SOULS II (2015) — FromSoftware, Inc.", prompt)
        self.assertIn("- **Язык интерфейса в игре:** ru+en", prompt)
        self.assertIn("Steam", prompt)
        self.assertIn("AppID: 335300", prompt)
        self.assertIn("DarkSoulsII.exe", prompt)
        self.assertIn("ds2_launcher.exe", prompt)

        # UI: действие в контекстном меню карточки, кнопка в настройках и copyTextToClipboard
        prim_js = (UI_JS_DIR / "ui_primitives.js").read_text(encoding="utf-8")
        set_js = (UI_JS_DIR / "settings.js").read_text(encoding="utf-8")
        self.assertIn('data-action="game-copy-llm-prompt"', prim_js)
        self.assertIn("copyTextToClipboard", prim_js)
        self.assertIn('data-action="game-copy-llm-prompt"', set_js)
        self.assertIn("get_llm_profile_prompt", set_js)
        self.assertIn("closeGameContextMenu,", set_js)
        self.assertIn("res.copied", set_js)


    def test_scroll_performance_invariants_in_game_card(self):
        """Оптимизации скролла: без backdrop-filter на .pill, без will-change: scroll-position, точечный patchOverviewLiveTotals и целевой withPreservedScroll."""
        comp_css = (UI_DIR / "css" / "components.css").read_text(encoding="utf-8")
        base_css = (UI_DIR / "css" / "base.css").read_text(encoding="utf-8")
        views_css = (UI_DIR / "css" / "views.css").read_text(encoding="utf-8")
        prim_js = (UI_JS_DIR / "ui_primitives.js").read_text(encoding="utf-8")
        sess_js = (UI_JS_DIR / "session.js").read_text(encoding="utf-8")
        app_js = (UI_JS_DIR / "app.js").read_text(encoding="utf-8")

        self.assertNotIn("backdrop-filter:", comp_css)
        self.assertNotIn("will-change: scroll-position", base_css)
        self.assertNotIn("will-change: scroll-position", views_css)
        self.assertNotIn('querySelectorAll("div")', prim_js)
        self.assertIn("_INNER_SCROLL_SELECTOR", prim_js)
        self.assertIn("patchOverviewLiveTotals", sess_js)
        self.assertIn("patchOverviewLiveTotals(body, g)", app_js)


    def test_scan_modal_lifecycle_handles_busy_codes_and_resets_confirm_button(self):
        """Регрессия зависания #scanModal: раздельные таймеры, сброс #scanConfirmBtn, обработка scan_in_progress и renderErrorBanner."""
        lm_js = (UI_JS_DIR / "library_scan_modal.js").read_text(encoding="utf-8")
        self.assertIn("_scanModalPollTimer", lm_js)
        self.assertIn("_importBgPollTimer", lm_js)
        self.assertNotIn("_scanPollTimer", lm_js)
        self.assertIn('st.code === "scan_in_progress"', lm_js)
        self.assertIn("_showScanModalError", lm_js)
        self.assertIn("renderErrorBanner(", lm_js)
        self.assertIn('modal.classList.contains("open")', lm_js)

    def test_frontend_js_module_and_function_size_limits(self):
        """Контроль порогов декомпозиции (AGENTS.md): ES-модули src/ui/js/*.js <= 1000 строк, функции <= 250 строк."""
        max_mod_lines = 1000
        max_fn_lines = 250
        violations: List[str] = []
        fn_decl_re = re.compile(r"^(?:export\s+)?(?:async\s+)?function\s+([A-Za-z0-9_$]+)\s*\(")

        for js_file in sorted(UI_JS_DIR.glob("*.js")):
            src = js_file.read_text(encoding="utf-8")
            lines = src.splitlines()
            rel = js_file.relative_to(BASE_DIR)
            if len(lines) > max_mod_lines:
                violations.append(f"{rel}: {len(lines)} строк (лимит {max_mod_lines})")

            for i, line in enumerate(lines):
                m = fn_decl_re.match(line)
                if not m:
                    continue
                fn_name = m.group(1)
                depth = 0
                started = False
                end = i
                in_str = ""
                escaped = False
                in_block_comment = False
                for j in range(i, len(lines)):
                    cur = lines[j]
                    k = 0
                    n_cur = len(cur)
                    while k < n_cur:
                        ch = cur[k]
                        nxt = cur[k + 1] if k + 1 < n_cur else ""
                        if in_block_comment:
                            if ch == "*" and nxt == "/":
                                in_block_comment = False
                                k += 2
                                continue
                            k += 1
                            continue
                        if in_str:
                            if escaped:
                                escaped = False
                            elif ch == "\\":
                                escaped = True
                            elif ch == in_str:
                                in_str = ""
                            k += 1
                            continue
                        if ch == "/" and nxt == "/":
                            break
                        if ch == "/" and nxt == "*":
                            in_block_comment = True
                            k += 2
                            continue
                        if ch in ("'", '"', "`"):
                            in_str = ch
                            k += 1
                            continue
                        if ch == "{":
                            depth += 1
                            started = True
                        elif ch == "}":
                            depth -= 1
                            if started and depth == 0:
                                end = j
                                break
                        k += 1
                    if started and depth == 0:
                        end = j
                        break
                fn_len = end - i + 1
                if fn_len > max_fn_lines:
                    violations.append(f"{rel}:{i + 1} {fn_name}(): {fn_len} строк (лимит {max_fn_lines})")

        self.assertEqual(violations, [], "Превышены пороги размера ES-модулей/функций UI:\n" + "\n".join(violations))


    def test_session_editor_uses_unified_refresh_and_normalizes_legacy_focused(self):
        se_src = (UI_JS_DIR / "session_editor.js").read_text(encoding="utf-8")
        app_src = (UI_JS_DIR / "app.js").read_text(encoding="utf-8")
        html_src = (UI_DIR / "index.html").read_text(encoding="utf-8")

        self.assertIn("APP_HOOKS.refreshAfterTimelineChange(_ed.slug, res.totals || null)", se_src)
        self.assertNotIn("APP_HOOKS.refreshTimelineOnly", se_src)
        self.assertIn("refreshAfterTimelineChange", app_src)
        self.assertIn('iv.state === "FOCUSED" ? "GAMEPLAY"', se_src)
        self.assertNotIn('[{ startMs: minMs, endMs: maxMs, state: "GAMEPLAY" }]', se_src)
        self.assertIn('id="sessionEditorModal" class="modal-backdrop modal-nested"', html_src)


if __name__ == "__main__":
    unittest.main()

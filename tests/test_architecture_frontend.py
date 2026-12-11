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
UI_JS_DIR = UI_DIR / "js"

UI_JS_LAYER: Dict[str, int] = {
    "api.js": 0,
    "utils.js": 0,
    "state.js": 1,
    "ui_primitives.js": 2,
    "sidebar.js": 3,
    "session.js": 3,
    "timeline.js": 3,
    "achievements.js": 3,
    "analytics.js": 3,
    "settings.js": 3,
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
        self.assertTrue((UI_DIR / "styles.css").is_file(), "Отсутствует src/ui/styles.css")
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
        css = (UI_DIR / "styles.css").read_text(encoding="utf-8")

        html_inline = re.findall(r"\bon[a-z]+\s*=", html, flags=re.I)
        self.assertEqual(html_inline, [], f"В src/ui/index.html найдены inline-обработчики: {html_inline}")
        self.assertFalse(re.search(r"https?://", html, flags=re.I), "В src/ui/index.html запрещены внешние URL/CDN")
        self.assertFalse(re.search(r"https?://", css, flags=re.I), "В src/ui/styles.css запрещены внешние URL/шрифты")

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
        """В src/ui/styles.css вне блока :root не должно быть хардкодных hex-цветов."""
        css = (UI_DIR / "styles.css").read_text(encoding="utf-8")
        css_no_comments = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
        css_no_root = re.sub(r":root\s*\{[^}]*\}", "", css_no_comments, flags=re.S)
        hex_colors = re.findall(r"#[0-9a-fA-F]{3,8}\b", css_no_root)
        self.assertEqual(hex_colors, [], f"Найдены хардкодные hex-цвета вне :root: {hex_colors[:15]}")

    def test_frontend_css_no_hardcoded_z_index_outside_root(self):
        """В src/ui/styles.css вне блока :root все z-index должны использовать CSS-переменные var(--z-*)."""
        css = (UI_DIR / "styles.css").read_text(encoding="utf-8")
        css_no_comments = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
        css_no_root = re.sub(r":root\s*\{[^}]*\}", "", css_no_comments, flags=re.S)
        hardcoded_z = re.findall(r"z-index\s*:\s*\d+", css_no_root)
        self.assertEqual(hardcoded_z, [], f"Найдены хардкодные z-index вне :root: {hardcoded_z}")

    def test_frontend_delegated_actions_100_percent_registered(self):
        """Все data-action/change/input/keydown из src/ui/index.html и src/ui/js/*.js должны быть зарегистрированы."""
        html = (UI_DIR / "index.html").read_text(encoding="utf-8")
        all_js = {p.name: p.read_text(encoding="utf-8") for p in sorted(UI_JS_DIR.glob("*.js"))}

        reg_map: Dict[str, Set[str]] = {"action": set(), "change": set(), "input": set(), "keydown": set()}
        for src in all_js.values():
            for kind, method in [("action", "onClick"), ("change", "onChange"), ("input", "onInput"), ("keydown", "onKeydown")]:
                reg_map[kind].update(re.findall(rf"\.{method}\(\s*['\"]([^'\"]+)['\"]", src))

        used_map: Dict[str, Set[str]] = {"action": set(), "change": set(), "input": set(), "keydown": set()}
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
import { esc, fmtDur, fmtBytes } from "./js/utils.js";
import { ANALYTICS_CACHE, invalidateAnalyticsCache } from "./js/state.js";
globalThis.window = { addEventListener() {} };
const { applyDynamicStyles } = await import("./js/ui_primitives.js");

assert.equal(esc('<script>"&'), "&lt;script&gt;&quot;&amp;");
assert.equal(fmtDur(3665), "1ч 1м");
assert.equal(fmtBytes(1536), "1.5 КБ");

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

if __name__ == "__main__":
    unittest.main()

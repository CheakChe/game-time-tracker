"""
Архитектурные проверки Python-слоёв, запрещённых импортов, безопасности и ацикличности (stdlib ast + unittest).

Запуск:
    python -W error::SyntaxWarning -m unittest tests.test_architecture_python -v
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from tests.helpers import BASE_DIR, SRC_DIR

LAYER_RANK: Dict[str, int] = {
    "tracker": 0,
    "library": 1,
    "launcher": 2,
}

ROOT_ENTRY_LAYER: Dict[str, str] = {
    "launcher_entry": "launcher",
}

FORBIDDEN_IMPORTS_BY_LAYER: Dict[str, Set[str]] = {
    "tracker": {"webview", "urllib", "http", "http.server", "game_library", "game_launcher", "library", "launcher"},
    "library": {"webview", "game_launcher", "launcher"},
    "launcher": set(),
}


def _discover_project_modules() -> Dict[str, Path]:
    """Собирает все .py/.pyw-модули проекта (launcher.pyw + пакеты src/tracker, src/library, src/launcher)."""
    modules: Dict[str, Path] = {}
    entry = BASE_DIR / "launcher.pyw"
    if entry.is_file():
        modules["launcher_entry"] = entry

    for pkg in ("tracker", "library", "launcher"):
        pkg_dir = SRC_DIR / pkg
        if not pkg_dir.is_dir():
            continue
        for py_file in sorted(pkg_dir.rglob("*.py")):
            if "__pycache__" in py_file.parts:
                continue
            rel = py_file.relative_to(SRC_DIR).with_suffix("")
            parts = list(rel.parts)
            mod_name = ".".join(parts[:-1]) if parts[-1] == "__init__" else ".".join(parts)
            modules[mod_name] = py_file
    return modules


def _module_layer(mod_name: str) -> Optional[str]:
    top = mod_name.split(".", 1)[0]
    if top in LAYER_RANK:
        return top
    return ROOT_ENTRY_LAYER.get(top)


def _is_type_checking_guard(test: ast.expr) -> bool:
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    if isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING":
        return True
    return False


def _resolve_relative_module(current_mod: str, is_pkg_init: bool, level: int, module: Optional[str]) -> str:
    """Разрешает относительный импорт (node.level > 0) в абсолютное имя модуля."""
    parts = current_mod.split(".")
    pkg_parts = parts if is_pkg_init else parts[:-1]
    up = level - 1
    if up > len(pkg_parts):
        base: List[str] = []
    elif up > 0:
        base = pkg_parts[:-up]
    else:
        base = list(pkg_parts)
    if module:
        base.extend(module.split("."))
    return ".".join(p for p in base if p)


def _extract_runtime_imports(
    mod_name: str,
    file_path: Path,
    known_modules: Set[str],
) -> List[Tuple[str, int, bool]]:
    """Возвращает (target_module, lineno, is_lazy) для всех runtime-импортов модуля (без if TYPE_CHECKING:)."""
    src = file_path.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(file_path))
    is_pkg_init = file_path.name == "__init__.py"
    imports: List[Tuple[str, int, bool]] = []

    def _visit(node: ast.AST, in_function: bool) -> None:
        if isinstance(node, ast.If) and _is_type_checking_guard(node.test):
            for child in node.orelse:
                _visit(child, in_function)
            return

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for child in ast.iter_child_nodes(node):
                _visit(child, True)
            return

        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append((alias.name, node.lineno, in_function))
            return

        if isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                base_mod = _resolve_relative_module(mod_name, is_pkg_init, node.level, node.module)
                if base_mod:
                    imports.append((base_mod, node.lineno, in_function))
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    sub_candidate = f"{base_mod}.{alias.name}" if base_mod else alias.name
                    if sub_candidate in known_modules:
                        imports.append((sub_candidate, node.lineno, in_function))
            elif node.module:
                imports.append((node.module, node.lineno, in_function))
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    sub_candidate = f"{node.module}.{alias.name}"
                    if sub_candidate in known_modules:
                        imports.append((sub_candidate, node.lineno, in_function))
            return

        for child in ast.iter_child_nodes(node):
            _visit(child, in_function)

    _visit(tree, False)
    return imports


class TestPythonArchitectureInvariants(unittest.TestCase):
    def setUp(self):
        self.modules = _discover_project_modules()
        self.known = set(self.modules.keys())

    def test_clean_root_layout_and_no_legacy_facades(self):
        """В корне нет устаревших фасадов/монолитов; код находится в src/, точка входа — launcher.pyw."""
        self.assertTrue((BASE_DIR / "launcher.pyw").is_file(), "Отсутствует точка входа launcher.pyw")
        self.assertTrue((BASE_DIR / "master_prompt.md").is_file(), "Отсутствует master_prompt.md")
        for legacy in ("game_time_tracker.py", "game_library.py", "game_launcher.pyw", "game_launcher.py", "game_launcher_ui.html", "test_tracker.py"):
            self.assertFalse((BASE_DIR / legacy).exists(), f"Устаревший корневой файл не удалён: {legacy}")

    def test_layer_direction_and_forbidden_imports(self):
        """Проверка направления слоёв (launcher -> library -> tracker) и запрещённых зависимостей."""
        violations: List[str] = []
        for mod_name, fpath in sorted(self.modules.items()):
            src_layer = _module_layer(mod_name)
            if not src_layer:
                continue
            src_rank = LAYER_RANK[src_layer]
            forbidden = FORBIDDEN_IMPORTS_BY_LAYER[src_layer]
            for target, lineno, is_lazy in _extract_runtime_imports(mod_name, fpath, self.known):
                top = target.split(".", 1)[0]
                if target in forbidden or top in forbidden:
                    kind = "lazy import" if is_lazy else "import"
                    violations.append(f"{fpath.relative_to(BASE_DIR)}:{lineno} ({src_layer}) запрещённый {kind} '{target}'")
                    continue
                dst_layer = _module_layer(target)
                if dst_layer is not None and LAYER_RANK[dst_layer] > src_rank:
                    kind = "lazy import" if is_lazy else "import"
                    violations.append(
                        f"{fpath.relative_to(BASE_DIR)}:{lineno} ({src_layer} -> {dst_layer}) "
                        f"нарушение направления слоёв ({kind} '{target}')"
                    )
        self.assertEqual(violations, [], "Обнаружены нарушения архитектуры:\n" + "\n".join(violations))

    def test_no_import_cycles(self):
        """В графе runtime-импортов между модулями проекта не должно быть циклов (DFS)."""
        graph: Dict[str, Set[str]] = {m: set() for m in self.known}
        for mod_name, fpath in self.modules.items():
            for target, _lineno, _is_lazy in _extract_runtime_imports(mod_name, fpath, self.known):
                if target in self.known and target != mod_name:
                    graph[mod_name].add(target)

        state: Dict[str, int] = {}
        stack: List[str] = []
        cycles: List[str] = []

        def dfs(node: str) -> None:
            state[node] = 1
            stack.append(node)
            for nxt in sorted(graph.get(node, ())):
                st = state.get(nxt, 0)
                if st == 1:
                    idx = stack.index(nxt)
                    cycles.append(" -> ".join(stack[idx:] + [nxt]))
                elif st == 0:
                    dfs(nxt)
            stack.pop()
            state[node] = 2

        for mod in sorted(self.known):
            if state.get(mod, 0) == 0:
                dfs(mod)

        self.assertEqual(cycles, [], "Обнаружены циклы импортов:\n" + "\n".join(cycles))

    def test_tracker_uses_module_time_not_from_time_import_monotonic(self):
        """В слое tracker запрещён `from time import monotonic` (ломает мок времени в регрессионных тестах)."""
        violations: List[str] = []
        for mod_name, fpath in sorted(self.modules.items()):
            if _module_layer(mod_name) != "tracker":
                continue
            tree = ast.parse(fpath.read_text(encoding="utf-8"), filename=str(fpath))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module == "time":
                    names = [a.name for a in node.names]
                    if "monotonic" in names or "*" in names:
                        violations.append(f"{fpath.relative_to(BASE_DIR)}:{node.lineno}: from time import {', '.join(names)}")
        self.assertEqual(violations, [], "Найдены запрещённые импорты time.monotonic:\n" + "\n".join(violations))

    def test_launcher_pyw_has_no_linux_shebang(self):
        """В первой строке launcher.pyw не должно быть Linux-shebang (#!)."""
        pyw = BASE_DIR / "launcher.pyw"
        self.assertTrue(pyw.is_file(), "Отсутствует launcher.pyw")
        text = pyw.read_text(encoding="utf-8")
        first_line = text.splitlines()[0] if text else ""
        self.assertFalse(first_line.startswith("#!"), f"launcher.pyw начинается с shebang: {first_line!r}")

    def test_package_modules_uniformity(self):
        """Все модули пакетов (src/tracker/, src/library/, src/launcher/) обязаны иметь from __future__ import annotations и __all__."""
        violations: List[str] = []
        for mod_name, fpath in sorted(self.modules.items()):
            top = mod_name.split(".", 1)[0]
            if top not in LAYER_RANK:
                continue
            tree = ast.parse(fpath.read_text(encoding="utf-8"), filename=str(fpath))
            has_future_annotations = False
            has_all = False
            for node in tree.body:
                if (
                    isinstance(node, ast.ImportFrom)
                    and node.module == "__future__"
                    and any(a.name == "annotations" for a in node.names)
                ):
                    has_future_annotations = True
                if isinstance(node, ast.Assign):
                    for target in node.targets:
                        if isinstance(target, ast.Name) and target.id == "__all__":
                            has_all = True
                elif isinstance(node, ast.AnnAssign):
                    if isinstance(node.target, ast.Name) and node.target.id == "__all__":
                        has_all = True
            rel = fpath.relative_to(BASE_DIR)
            if not has_future_annotations:
                violations.append(f"{rel}: отсутствует `from __future__ import annotations`")
            if not has_all:
                violations.append(f"{rel}: отсутствует явный `__all__`")
        self.assertEqual(violations, [], "Нарушения единообразия модулей пакетов:\n" + "\n".join(violations))

    def test_library_uses_module_urllib_not_from_urlopen(self):
        """В слое library запрещён `from urllib.request import urlopen` (ломает мок urllib.request.urlopen в тестах)."""
        violations: List[str] = []
        for mod_name, fpath in sorted(self.modules.items()):
            if _module_layer(mod_name) != "library":
                continue
            tree = ast.parse(fpath.read_text(encoding="utf-8"), filename=str(fpath))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module == "urllib.request":
                    names = [a.name for a in node.names]
                    if "urlopen" in names or "*" in names:
                        violations.append(
                            f"{fpath.relative_to(BASE_DIR)}:{node.lineno}: from urllib.request import {', '.join(names)}"
                        )
        self.assertEqual(violations, [], "Найдены запрещённые импорты urllib.request.urlopen:\n" + "\n".join(violations))

    def test_packages_use_atomic_writes_not_raw_write_text_or_bytes(self):
        """Во всех пакетах (src/tracker/, src/library/, src/launcher/) запрещены неатомарные Path.write_text() / Path.write_bytes()."""
        violations: List[str] = []
        for mod_name, fpath in sorted(self.modules.items()):
            top = mod_name.split(".", 1)[0]
            if top not in LAYER_RANK:
                continue
            tree = ast.parse(fpath.read_text(encoding="utf-8"), filename=str(fpath))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    if node.func.attr in ("write_text", "write_bytes"):
                        if (
                            mod_name == "tracker.capture"
                            and node.func.attr == "write_bytes"
                            and isinstance(node.func.value, ast.Name)
                            and node.func.value.id == "writer"
                        ):
                            continue
                        violations.append(f"{fpath.relative_to(BASE_DIR)}:{node.lineno}: .{node.func.attr}()")
        self.assertEqual(violations, [], "Найдены неатомарные записи в пакетах проекта:\n" + "\n".join(violations))

    def test_no_silent_broad_except_in_library_and_launcher(self):
        """В пакетах src/library/ и src/launcher/ запрещены тихие `except Exception: pass/continue`."""
        violations: List[str] = []
        for mod_name, fpath in sorted(self.modules.items()):
            top = mod_name.split(".", 1)[0]
            if top not in ("library", "launcher"):
                continue
            tree = ast.parse(fpath.read_text(encoding="utf-8"), filename=str(fpath))
            for node in ast.walk(tree):
                if isinstance(node, ast.ExceptHandler):
                    is_broad = node.type is None or (
                        isinstance(node.type, ast.Name) and node.type.id in ("Exception", "BaseException")
                    )
                    is_silent = len(node.body) == 1 and isinstance(node.body[0], (ast.Pass, ast.Continue))
                    if is_broad and is_silent:
                        violations.append(f"{fpath.relative_to(BASE_DIR)}:{node.lineno}: silent broad except")
        self.assertEqual(violations, [], "Найдены тихие broad except:\n" + "\n".join(violations))

    def test_no_unsafe_eval_exec_or_shell_true(self):
        """В кодовой базе запрещены eval(), exec() и subprocess(..., shell=True)."""
        violations: List[str] = []
        for _mod_name, fpath in sorted(self.modules.items()):
            tree = ast.parse(fpath.read_text(encoding="utf-8"), filename=str(fpath))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    if isinstance(node.func, ast.Name) and node.func.id in ("eval", "exec"):
                        violations.append(f"{fpath.relative_to(BASE_DIR)}:{node.lineno}: вызов {node.func.id}()")
                    for kw in node.keywords:
                        if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                            violations.append(f"{fpath.relative_to(BASE_DIR)}:{node.lineno}: shell=True")
        self.assertEqual(violations, [], "Найдены небезопасные конструкции:\n" + "\n".join(violations))

    def test_launcher_api_public_methods_are_js_api_only(self):
        """Публичные методы LauncherApi и всех его миксинов (без _) обязаны возвращать dict (не None)."""
        api_files = [SRC_DIR / "launcher" / "api.py"] + sorted(
            f for f in (SRC_DIR / "launcher").glob("api_*.py") if f.name != "api_helpers.py"
        )
        violations: List[str] = []
        found_launcher_api = False
        for api_path in api_files:
            rel = api_path.relative_to(BASE_DIR)
            tree = ast.parse(api_path.read_text(encoding="utf-8"), filename=str(api_path))
            for cls_node in (n for n in tree.body if isinstance(n, ast.ClassDef)):
                if cls_node.name == "LauncherApi":
                    found_launcher_api = True
                for item in cls_node.body:
                    if not isinstance(item, ast.FunctionDef) or item.name.startswith("_"):
                        continue
                    if item.name == "shutdown":
                        violations.append(f"{rel}:{item.lineno}: служебный метод shutdown() должен быть приватным (_shutdown)")
                    has_return = False
                    for sub in ast.walk(item):
                        if isinstance(sub, ast.Return):
                            has_return = True
                            if sub.value is None or (isinstance(sub.value, ast.Constant) and sub.value.value is None):
                                violations.append(f"{rel}:{sub.lineno}: публичный метод {item.name}() возвращает None")
                    if not has_return:
                        violations.append(f"{rel}:{item.lineno}: публичный метод {item.name}() не возвращает dict")
        self.assertTrue(found_launcher_api, "Класс LauncherApi не найден в src/launcher/api.py")
        self.assertEqual(violations, [], "Нарушения контракта LauncherApi:\n" + "\n".join(violations))


if __name__ == "__main__":
    unittest.main()

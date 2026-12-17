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


    def test_launcher_api_uses_unified_response_helpers(self):
        """В src/launcher/api*.py (кроме api_helpers.py) публичные методы не возвращают сырой dict {'ok': ...} в обход api_ok/api_err/api_from_result."""
        api_files = [SRC_DIR / "launcher" / "api.py"] + sorted(
            f for f in (SRC_DIR / "launcher").glob("api_*.py") if f.name != "api_helpers.py"
        )
        violations: List[str] = []
        for api_path in api_files:
            rel = api_path.relative_to(BASE_DIR)
            tree = ast.parse(api_path.read_text(encoding="utf-8"), filename=str(api_path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Return) and isinstance(node.value, ast.Dict):
                    keys = {
                        k.value for k in node.value.keys
                        if isinstance(k, ast.Constant) and isinstance(k.value, str)
                    }
                    if "ok" in keys:
                        violations.append(
                            f"{rel}:{node.lineno}: прямой return {{'ok': ...}} вместо api_ok()/api_err()/api_from_result()"
                        )
        self.assertEqual(violations, [], "Обходы единого контракта ответов LauncherApi:\n" + "\n".join(violations))



    def test_module_and_function_size_limits(self):
        """Контроль порогов декомпозиции (AGENTS.md): модули в src/ <= 1000 строк, функции/методы <= 250 строк."""
        max_mod_lines = 1000
        max_fn_lines = 250
        violations: List[str] = []
        for mod_name, fpath in sorted(self.modules.items()):
            top = mod_name.split(".", 1)[0]
            if top not in LAYER_RANK:
                continue
            src = fpath.read_text(encoding="utf-8")
            total_lines = len(src.splitlines())
            rel = fpath.relative_to(BASE_DIR)
            if total_lines > max_mod_lines:
                violations.append(f"{rel}: {total_lines} строк (лимит {max_mod_lines})")
            tree = ast.parse(src, filename=str(fpath))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    fn_len = (node.end_lineno or node.lineno) - node.lineno + 1
                    if fn_len > max_fn_lines:
                        violations.append(f"{rel}:{node.lineno} {node.name}(): {fn_len} строк (лимит {max_fn_lines})")
        self.assertEqual(violations, [], "Превышены пороги размера модулей/функций:\n" + "\n".join(violations))

    def test_no_undefined_runtime_names_in_src(self):
        """AST-проверка (аналог F821): в runtime-коде модулей src/ нет необъявленных имён (защита от забытых импортов при декомпозиции)."""
        import builtins

        builtin_names = set(dir(builtins)) | {
            "__name__", "__file__", "__all__", "__doc__", "__package__", "__spec__",
        }

        def _collect_bound_names(nodes) -> set[str]:
            bound: set[str] = set()
            for n in nodes:
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    bound.add(n.name)
                elif isinstance(n, ast.Import):
                    for a in n.names:
                        bound.add(a.asname or a.name.split(".")[0])
                elif isinstance(n, ast.ImportFrom):
                    for a in n.names:
                        bound.add(a.asname or a.name)
                elif isinstance(n, ast.Assign):
                    for t in n.targets:
                        for sub in ast.walk(t):
                            if isinstance(sub, ast.Name):
                                bound.add(sub.id)
                elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
                    bound.add(n.target.id)
                elif isinstance(n, (ast.If, ast.Try, ast.With, ast.For)):
                    for sub in ast.walk(n):
                        if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                            bound.add(sub.name)
                        elif isinstance(sub, ast.Import):
                            for a in sub.names:
                                bound.add(a.asname or a.name.split(".")[0])
                        elif isinstance(sub, ast.ImportFrom):
                            for a in sub.names:
                                bound.add(a.asname or a.name)
                        elif isinstance(sub, ast.Assign):
                            for t in sub.targets:
                                for s2 in ast.walk(t):
                                    if isinstance(s2, ast.Name):
                                        bound.add(s2.id)
                        elif isinstance(sub, ast.ExceptHandler) and sub.name:
                            bound.add(sub.name)
            return bound

        def _collect_fn_defs(fn) -> set[str]:
            defs: set[str] = set()
            for a in fn.args.posonlyargs + fn.args.args + fn.args.kwonlyargs:
                defs.add(a.arg)
            if fn.args.vararg:
                defs.add(fn.args.vararg.arg)
            if fn.args.kwarg:
                defs.add(fn.args.kwarg.arg)
            for sub in ast.walk(fn):
                if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                    defs.add(sub.id)
                elif isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    defs.add(sub.name)
                elif isinstance(sub, ast.ExceptHandler) and sub.name:
                    defs.add(sub.name)
                elif isinstance(sub, ast.Import):
                    for a in sub.names:
                        defs.add(a.asname or a.name.split(".")[0])
                elif isinstance(sub, ast.ImportFrom):
                    for a in sub.names:
                        defs.add(a.asname or a.name)
                elif isinstance(sub, ast.comprehension):
                    for t in ast.walk(sub.target):
                        if isinstance(t, ast.Name):
                            defs.add(t.id)
                elif isinstance(sub, ast.arg):
                    defs.add(sub.arg)
            return defs

        def _iter_runtime_loads(node):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for d in node.decorator_list:
                    yield from _iter_runtime_loads(d)
                for d in node.args.defaults + [x for x in node.args.kw_defaults if x is not None]:
                    yield from _iter_runtime_loads(d)
                for stmt in node.body:
                    yield from _iter_runtime_loads(stmt)
            elif isinstance(node, ast.AnnAssign):
                if node.value is not None:
                    yield from _iter_runtime_loads(node.value)
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                yield node
            else:
                for child in ast.iter_child_nodes(node):
                    yield from _iter_runtime_loads(child)

        violations: List[str] = []
        for mod_name, fpath in sorted(self.modules.items()):
            if mod_name.split(".", 1)[0] not in LAYER_RANK:
                continue
            rel = fpath.relative_to(BASE_DIR)
            tree = ast.parse(fpath.read_text(encoding="utf-8"), filename=str(fpath))
            mod_defs = set(builtin_names) | _collect_bound_names(tree.body)

            def _walk_scope(nodes, parent_defs, prefix=""):
                for n in nodes:
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        sc = parent_defs | _collect_fn_defs(n)
                        seen: set[tuple[str, str]] = set()
                        for ld in _iter_runtime_loads(n):
                            if ld.id not in sc and (n.name, ld.id) not in seen:
                                seen.add((n.name, ld.id))
                                violations.append(f"{rel}:{ld.lineno} {prefix}{n.name}(): неопределённое имя {ld.id!r}")
                    elif isinstance(n, ast.ClassDef):
                        _walk_scope(n.body, parent_defs, prefix=f"{prefix}{n.name}.")

            _walk_scope(tree.body, mod_defs)
        self.assertEqual(violations, [], "Обнаружены неопределённые runtime-имена (NameError):\n" + "\n".join(violations))

    def test_red_line_no_anticheat_invasive_apis_in_src(self):
        """Красная линия безопасности: в src/ и launcher.pyw запрещены инвазивные Win32 API и глобальные хуки."""
        forbidden_tokens = {
            "ReadProcessMemory",
            "WriteProcessMemory",
            "NtReadVirtualMemory",
            "NtWriteVirtualMemory",
            "VirtualAllocEx",
            "CreateRemoteThread",
            "SetWindowsHookEx",
            "SetWindowsHookExW",
            "SetWindowsHookExA",
            "WH_KEYBOARD_LL",
            "WH_MOUSE_LL",
            "PROCESS_VM_READ",
            "PROCESS_VM_WRITE",
            "PROCESS_VM_OPERATION",
            "PROCESS_ALL_ACCESS",
        }
        violations: List[str] = []
        for _mod_name, fpath in sorted(self.modules.items()):
            rel = fpath.relative_to(BASE_DIR)
            tree = ast.parse(fpath.read_text(encoding="utf-8"), filename=str(fpath))
            for node in ast.walk(tree):
                if isinstance(node, ast.Name) and node.id in forbidden_tokens:
                    violations.append(f"{rel}:{node.lineno}: запрещённый идентификатор {node.id}")
                elif isinstance(node, ast.Attribute) and node.attr in forbidden_tokens:
                    violations.append(f"{rel}:{node.lineno}: запрещённый атрибут .{node.attr}")
        self.assertEqual(
            violations,
            [],
            "Нарушение «Красной линии» безопасности (инвазивные API/хуки):\n"
            + "\n".join(violations),
        )


    def test_packages_use_bounded_reads_not_raw_read_text_or_bytes(self):
        """Во всех пакетах (src/tracker/, src/library/, src/launcher/) запрещены неограниченные .read_text() / .read_bytes()."""
        violations: List[str] = []
        for mod_name, fpath in sorted(self.modules.items()):
            top = mod_name.split(".", 1)[0]
            if top not in LAYER_RANK:
                continue
            tree = ast.parse(fpath.read_text(encoding="utf-8"), filename=str(fpath))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    if node.func.attr in ("read_text", "read_bytes"):
                        violations.append(f"{fpath.relative_to(BASE_DIR)}:{node.lineno}: .{node.func.attr}()")
        self.assertEqual(violations, [], "Найдены неограниченные чтения в пакетах проекта:\n" + "\n".join(violations))

    def test_provider_subpackages_have_uniform_orchestrators(self):
        """Все 4 подпакета провайдеров (scanners/metadata/achievements/controls) имеют orchestrator.py и реестр get_*()."""
        expected = {
            "scanners": "get_store_scanner",
            "metadata": "get_metadata_provider",
            "achievements": "get_achievement_source",
            "controls": "get_control_parser",
        }
        for sub, getter in expected.items():
            orch = SRC_DIR / "library" / sub / "orchestrator.py"
            self.assertTrue(orch.is_file(), f"Отсутствует src/library/{sub}/orchestrator.py")
            txt = orch.read_text(encoding="utf-8")
            self.assertIn(f"def {getter}(", txt, f"В {orch.name} отсутствует {getter}()")

    def test_record_error_signature_uniform_orchestrators_and_bounded_json(self):
        """v4.2: корректная сигнатура record_error, единые list_* в 4 оркестраторах и запрет сырого json.loads в library/."""
        bad_record_error: List[str] = []
        raw_json_loads: List[str] = []

        for py_path in sorted(SRC_DIR.rglob("*.py")):
            tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
            rel = str(py_path.relative_to(BASE_DIR))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    if node.func.attr == "record_error":
                        kw_names = {k.arg for k in node.keywords}
                        if len(node.args) < 3 and "message" not in kw_names:
                            bad_record_error.append(f"{rel}:{node.lineno}")
                    if (
                        rel.startswith("src/library/")
                        and node.func.attr == "loads"
                        and isinstance(node.func.value, ast.Name)
                        and node.func.value.id == "json"
                    ):
                        raw_json_loads.append(f"{rel}:{node.lineno}")

        self.assertEqual(bad_record_error, [], f"Вызовы record_error без обязательного message: {bad_record_error}")
        self.assertEqual(raw_json_loads, [], f"Сырой json.loads() в src/library/ (используйте loads_json_bounded): {raw_json_loads}")

        from library.achievements.orchestrator import list_achievement_sources
        from library.controls.orchestrator import list_control_parsers
        from library.metadata.orchestrator import list_metadata_providers
        from library.scanners.orchestrator import list_store_scanners

        for fn in (list_store_scanners, list_metadata_providers, list_achievement_sources, list_control_parsers):
            res = fn()
            self.assertIsInstance(res, tuple, f"{fn.__name__}() должен возвращать tuple провайдеров")
            self.assertGreaterEqual(len(res), 3, f"{fn.__name__}() вернул слишком мало провайдеров")


    def test_thin_orchestrators_http_and_sqlite_uniformity(self):
        """v4.3: оркестраторы без прямых HTTP-вызовов, провайдеры без сырого _monitored_urlopen, SQLite только через open_sqlite_readonly."""
        orch_http_violations: List[str] = []
        raw_urlopen_violations: List[str] = []
        raw_sqlite_violations: List[str] = []

        for py_file in sorted(SRC_DIR.rglob("*.py")):
            rel = py_file.relative_to(BASE_DIR).as_posix()
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            is_orch = rel.startswith("src/library/") and py_file.name == "orchestrator.py"
            is_provider_sub = rel.startswith(("src/library/scanners/", "src/library/metadata/", "src/library/achievements/", "src/library/controls/"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                fn = ast.unparse(node.func)
                if is_orch and fn in ("_http_get_json", "_http_get_text", "_monitored_urlopen"):
                    orch_http_violations.append(f"{rel}:{node.lineno}: {fn}")
                if is_provider_sub and fn == "_monitored_urlopen":
                    raw_urlopen_violations.append(f"{rel}:{node.lineno}: {fn}")
                if fn == "sqlite3.connect" and rel != "src/tracker/io_utils.py":
                    raw_sqlite_violations.append(f"{rel}:{node.lineno}: sqlite3.connect")

        self.assertEqual(orch_http_violations, [], f"Прямые HTTP-вызовы в orchestrator.py: {orch_http_violations}")
        self.assertEqual(raw_urlopen_violations, [], f"Сырой _monitored_urlopen в провайдерах: {raw_urlopen_violations}")
        self.assertEqual(raw_sqlite_violations, [], f"Сырой sqlite3.connect (используйте open_sqlite_readonly): {raw_sqlite_violations}")

    def test_store_scanners_import_only_shared_modules(self):
        """Сканеры магазинов не импортируют соседние сканеры и берут общий код из base.py / fs_probe.py."""
        shared = {"base", "fs_probe"}
        scanner_files = (
            "ea.py",
            "emulators.py",
            "epic.py",
            "gog.py",
            "horizon.py",
            "itch.py",
            "minecraft.py",
            "steam.py",
            "ubisoft.py",
            "xbox.py",
        )
        path_helpers = {"_safe_dir", "_safe_file", "_first_existing_file"}
        root = SRC_DIR / "library" / "scanners"
        violations: List[str] = []
        for name in scanner_files:
            tree = ast.parse((root / name).read_text(encoding="utf-8"), filename=name)
            defined = {
                node.name
                for node in tree.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
            owned = sorted(path_helpers & defined)
            if owned:
                violations.append(f"{name}: проверки пути должны жить в base.py ({', '.join(owned)})")
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.level == 1:
                    target = node.module or ""
                    if target not in shared:
                        violations.append(f"{name}:{node.lineno}: from .{target}")
        base_tree = ast.parse((root / "base.py").read_text(encoding="utf-8"), filename="base.py")
        base_defined = {
            node.name
            for node in base_tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        missing = sorted(path_helpers - base_defined)
        if missing:
            violations.append(f"base.py: нет {', '.join(missing)}")
        self.assertEqual(
            violations,
            [],
            "Горизонтальные импорты сканеров:\n" + "\n".join(violations),
        )



    def test_all_integration_health_keys_registered_in_specs(self):
        """v4.4: все строковые ключи INTEGRATION_HEALTH.record_ok/record_error обязаны быть в INTEGRATION_SPECS."""
        from library.network import INTEGRATION_SPECS

        unregistered: List[str] = []
        for fpath in sorted(SRC_DIR.rglob("*.py")):
            if "__pycache__" in fpath.parts:
                continue
            tree = ast.parse(fpath.read_text(encoding="utf-8"), filename=str(fpath))
            rel = str(fpath.relative_to(BASE_DIR)).replace("\\", "/")
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                if (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr in ("record_ok", "record_error")
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "INTEGRATION_HEALTH"
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                ):
                    key = node.args[0].value
                    if key not in INTEGRATION_SPECS:
                        unregistered.append(f"{rel}:{node.lineno}: {key!r}")
        self.assertEqual(unregistered, [], f"Незарегистрированные ключи INTEGRATION_HEALTH: {unregistered}")


    def test_no_version_or_stage_prefixes_in_identifiers(self):
        """В именах функций, методов, классов и модулей (src/ и tests/) запрещены префиксы версий/этапов (v48, backlog_v2, stage_1 и т. п.)."""
        import re

        pat = re.compile(
            r"(?:^|_)(?:v\d+(?:_\d+)?|backlog_v\d+|stage_?\d+|step_?\d+|phase_?\d+|etap_?\d+)(?:_|$)",
            re.IGNORECASE,
        )
        violations: List[str] = []
        for root_dir in (SRC_DIR, BASE_DIR / "tests"):
            if not root_dir.is_dir():
                continue
            for py_file in sorted(root_dir.rglob("*.py")):
                if "__pycache__" in py_file.parts:
                    continue
                rel = py_file.relative_to(BASE_DIR).as_posix()
                if pat.search(py_file.stem):
                    violations.append(f"{rel}: имя модуля содержит префикс версии/этапа")
                tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
                for node in ast.walk(tree):
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                        if pat.search(node.name):
                            violations.append(f"{rel}:{node.lineno}: {node.name}")
        self.assertEqual(
            violations,
            [],
            "Найдены имена с префиксами версий/этапов (используйте только смысловые имена):\n"
            + "\n".join(violations),
        )


    def test_no_undefined_annotation_names_and_no_unused_top_level_imports(self):
        """Все имена в аннотациях типов определены (защита от ruff F821), а верхнеуровневые импорты используются или входят в __all__ (защита от F401)."""
        import builtins

        builtin_names = set(dir(builtins))
        undef_ann: List[str] = []
        unused_imp: List[str] = []

        targets = (
            sorted(SRC_DIR.rglob("*.py"))
            + sorted((BASE_DIR / "packaging").rglob("*.py"))
            + [BASE_DIR / "launcher.pyw"]
        )
        for py_file in targets:
            if "__pycache__" in py_file.parts or not py_file.is_file():
                continue
            src_text = py_file.read_text(encoding="utf-8")
            lines = src_text.splitlines()
            tree = ast.parse(src_text, filename=str(py_file))
            rel = py_file.relative_to(BASE_DIR).as_posix()

            defined: Set[str] = set(builtin_names)
            used_names: Set[str] = set()
            all_names: Set[str] = set()

            for node in ast.walk(tree):
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                    used_names.add(node.id)
                elif isinstance(node, ast.Assign):
                    for t in node.targets:
                        if isinstance(t, ast.Name) and t.id == "__all__" and isinstance(node.value, (ast.List, ast.Tuple)):
                            for elt in node.value.elts:
                                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                                    all_names.add(elt.value)

            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    defined.add(node.name)
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        name = alias.asname or alias.name.split(".")[0]
                        defined.add(name)
                        if name not in used_names and name not in all_names and "noqa" not in lines[node.lineno - 1]:
                            unused_imp.append(f"{rel}:{node.lineno}: {name}")
                elif isinstance(node, ast.ImportFrom):
                    for alias in node.names:
                        name = alias.asname or alias.name
                        defined.add(name)
                        if (
                            node.module != "__future__"
                            and name != "*"
                            and name not in used_names
                            and name not in all_names
                            and "noqa" not in lines[node.lineno - 1]
                        ):
                            unused_imp.append(f"{rel}:{node.lineno}: {name}")
                elif isinstance(node, ast.Assign):
                    for t in node.targets:
                        if isinstance(t, ast.Name):
                            defined.add(t.id)
                elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                    defined.add(node.target.id)
                elif isinstance(node, (ast.If, ast.Try)):
                    for sub in ast.walk(node):
                        if isinstance(sub, ast.Import):
                            for alias in sub.names:
                                defined.add(alias.asname or alias.name.split(".")[0])
                        elif isinstance(sub, ast.ImportFrom):
                            for alias in sub.names:
                                defined.add(alias.asname or alias.name)
                        elif isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                            defined.add(sub.name)
                        elif isinstance(sub, ast.Assign):
                            for t in sub.targets:
                                if isinstance(t, ast.Name):
                                    defined.add(t.id)

            def _check_ann(expr: ast.AST | None, lineno: int, ctx: str) -> None:
                if expr is None:
                    return
                for sub in ast.walk(expr):
                    if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load):
                        if sub.id not in defined and sub.id != "Self":
                            undef_ann.append(f"{rel}:{lineno} ({ctx}): {sub.id}")

            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    _check_ann(node.returns, node.lineno, node.name)
                    for arg in list(node.args.args) + list(node.args.posonlyargs) + list(node.args.kwonlyargs):
                        _check_ann(arg.annotation, node.lineno, f"{node.name}.{arg.arg}")
                    if node.args.vararg:
                        _check_ann(node.args.vararg.annotation, node.lineno, f"{node.name}.*{node.args.vararg.arg}")
                    if node.args.kwarg:
                        _check_ann(node.args.kwarg.annotation, node.lineno, f"{node.name}.**{node.args.kwarg.arg}")
                elif isinstance(node, ast.AnnAssign):
                    _check_ann(node.annotation, node.lineno, getattr(node.target, "id", "?"))

        self.assertEqual(undef_ann, [], "Неопределённые имена в аннотациях типов (ruff F821):\n" + "\n".join(undef_ann))
        self.assertEqual(unused_imp, [], "Неиспользуемые верхнеуровневые импорты (ruff F401):\n" + "\n".join(unused_imp))

    def test_no_unused_or_duplicate_imports_in_tests(self):
        """В пакете tests/ нет неиспользуемых/дублирующихся импортов и неиспользуемых walrus-присваиваний (защита CI от ruff F401/F811/F841)."""
        issues: List[str] = []
        tests_dir = BASE_DIR / "tests"
        for py_file in sorted(tests_dir.glob("*.py")):
            src_text = py_file.read_text(encoding="utf-8")
            lines = src_text.splitlines()
            tree = ast.parse(src_text, filename=str(py_file))
            rel = py_file.relative_to(BASE_DIR).as_posix()

            top_loaded: Set[str] = {
                n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)
            }
            all_names: Set[str] = set()
            for st in tree.body:
                if isinstance(st, ast.Assign):
                    for t in st.targets:
                        if isinstance(t, ast.Name) and t.id == "__all__" and isinstance(st.value, (ast.List, ast.Tuple)):
                            for elt in st.value.elts:
                                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                                    all_names.add(elt.value)

            for st in tree.body:
                line_src = lines[st.lineno - 1] if st.lineno - 1 < len(lines) else ""
                if "noqa" in line_src:
                    continue
                if isinstance(st, ast.Import):
                    for alias in st.names:
                        bound = alias.asname or alias.name.split(".")[0]
                        if bound not in top_loaded and bound not in all_names:
                            issues.append(f"{rel}:{st.lineno}: неиспользуемый верхнеуровневый импорт {alias.name}")
                elif isinstance(st, ast.ImportFrom) and st.module != "__future__":
                    for alias in st.names:
                        if alias.name == "*":
                            continue
                        bound = alias.asname or alias.name
                        if bound not in top_loaded and bound not in all_names:
                            issues.append(f"{rel}:{st.lineno}: неиспользуемый верхнеуровневый импорт {alias.name}")

            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                loaded = {
                    sub.id for sub in ast.walk(node) if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load)
                }
                seen_imports: Dict[str, Tuple[int, str]] = {}

                def _scan_stmts(stmts: List[ast.stmt]) -> None:
                    for st in stmts:
                        line_src = lines[st.lineno - 1] if st.lineno - 1 < len(lines) else ""
                        if isinstance(st, ast.Import) and "noqa" not in line_src:
                            for alias in st.names:
                                bound = alias.asname or alias.name.split(".")[0]
                                full_key = alias.asname or alias.name
                                prev = seen_imports.get(bound)
                                if prev is not None and prev[1] == full_key:
                                    issues.append(f"{rel}:{st.lineno} ({node.name}): дублирующийся импорт {alias.name}")
                                seen_imports[bound] = (st.lineno, full_key)
                                if bound not in loaded:
                                    issues.append(f"{rel}:{st.lineno} ({node.name}): неиспользуемый импорт {alias.name}")
                        elif isinstance(st, ast.ImportFrom) and "noqa" not in line_src:
                            for alias in st.names:
                                if alias.name == "*":
                                    continue
                                bound = alias.asname or alias.name
                                prev = seen_imports.get(bound)
                                if prev is not None:
                                    issues.append(f"{rel}:{st.lineno} ({node.name}): дублирующийся импорт {bound}")
                                seen_imports[bound] = (st.lineno, bound)
                                if bound not in loaded:
                                    issues.append(f"{rel}:{st.lineno} ({node.name}): неиспользуемый импорт {alias.name}")
                        elif isinstance(st, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith, ast.Try)):
                            for attr in ("body", "orelse", "finalbody"):
                                sub_body = getattr(st, attr, None)
                                if isinstance(sub_body, list):
                                    _scan_stmts(sub_body)
                            if isinstance(st, ast.Try):
                                for handler in st.handlers:
                                    _scan_stmts(handler.body)
                        for sub in ast.walk(st):
                            if isinstance(sub, ast.NamedExpr) and isinstance(sub.target, ast.Name):
                                if sub.target.id not in loaded and not sub.target.id.startswith("_"):
                                    issues.append(
                                        f"{rel}:{sub.lineno} ({node.name}): неиспользуемое присваивание := {sub.target.id}"
                                    )

                _scan_stmts(node.body)

        self.assertEqual(issues, [], "Нарушения гигиены импортов в tests/ (ruff F401/F811/F841):\n" + "\n".join(issues))


_PLATFORM_NAMES = frozenset({"darwin", "win32"})


def _assigns_platform_name(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Constant)
        and node.value.value in _PLATFORM_NAMES
    )


def _compares_platform_name(node: ast.AST) -> bool:
    if not isinstance(node, ast.Compare):
        return False
    constants: List[ast.AST] = []
    if isinstance(node.left, ast.Constant):
        constants.append(node.left)
    constants.extend(item for item in node.comparators if isinstance(item, ast.Constant))
    for item in node.comparators:
        if isinstance(item, (ast.Tuple, ast.List, ast.Set)):
            constants.extend(elt for elt in item.elts if isinstance(elt, ast.Constant))
    return any(isinstance(item, ast.Constant) and item.value in _PLATFORM_NAMES for item in constants)


class PlatformGateTests(unittest.TestCase):
    def test_windows_only_modules_stay_unimported_off_windows(self) -> None:
        import sys

        from tracker.platform_gate import (
            IS_MACOS,
            IS_WINDOWS,
            SUPPORTS_FOCUS_POLLING,
            SUPPORTS_LIVE_TRACKING,
            SUPPORTS_NATIVE_WINDOW,
            activity_heatmap_color,
            import_windows_module,
            platform_capabilities,
        )

        caps = platform_capabilities()
        if sys.platform == "win32":
            self.assertTrue(IS_WINDOWS)
            self.assertTrue(SUPPORTS_LIVE_TRACKING)
            self.assertTrue(SUPPORTS_FOCUS_POLLING)
            self.assertEqual(activity_heatmap_color(), "real_play")
            self.assertTrue(caps["live_tracking"])
            self.assertTrue(caps["focus_polling"])
            self.assertTrue(caps["native_window"])
            self.assertEqual(caps["os"], "windows")
            return

        self.assertFalse(IS_WINDOWS)
        self.assertFalse(SUPPORTS_LIVE_TRACKING)
        self.assertIsNone(import_windows_module("dxcam"))
        self.assertIsNone(import_windows_module("winrt.windows.media.ocr"))
        self.assertFalse(caps["system_tray"])
        self.assertFalse(caps["autostart"])
        self.assertFalse(caps["dxgi_capture"])
        self.assertFalse(caps["winrt_ocr"])
        self.assertFalse(caps["dpapi"])
        if sys.platform == "darwin":
            self.assertTrue(IS_MACOS)
            self.assertTrue(SUPPORTS_FOCUS_POLLING)
            self.assertEqual(activity_heatmap_color(), "real_play")
            self.assertTrue(caps["focus_polling"])
            self.assertTrue(SUPPORTS_NATIVE_WINDOW)
            self.assertEqual(caps["os"], "macos")
        else:
            self.assertFalse(IS_MACOS)
            self.assertFalse(SUPPORTS_FOCUS_POLLING)
            self.assertEqual(activity_heatmap_color(), "launched")
            self.assertFalse(caps["focus_polling"])
            self.assertFalse(SUPPORTS_NATIVE_WINDOW)

    def test_os_checks_come_from_platform_gate(self) -> None:
        """src/ и packaging/ не сравнивают sys.platform и не импортируют IS_WINDOWS через capture или models."""
        issues: List[str] = []
        transitive = {"tracker.capture", ".capture", "library.models", ".models", "..models"}
        py_files = sorted(SRC_DIR.rglob("*.py")) + sorted((BASE_DIR / "packaging").rglob("*.py"))
        for py_file in py_files:
            rel = py_file.relative_to(BASE_DIR).as_posix()
            in_src = rel.startswith("src/")
            gate_rel = "src/tracker/platform_gate.py"
            tree = ast.parse(py_file.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if rel != gate_rel and isinstance(node, ast.Attribute) and node.attr == "platform":
                    value = node.value
                    if isinstance(value, ast.Name) and value.id == "sys":
                        issues.append(f"{rel}:{node.lineno}: sys.platform")
                if rel != gate_rel and _assigns_platform_name(node):
                    issues.append(f"{rel}:{node.lineno}: имя ОС записано строкой")
                if rel != gate_rel and _compares_platform_name(node):
                    issues.append(f"{rel}:{node.lineno}: имя ОС собрано сравнением")
                if not in_src:
                    continue
                if isinstance(node, ast.Compare) and isinstance(node.left, ast.Attribute):
                    left = node.left
                    if (
                        left.attr == "name"
                        and isinstance(left.value, ast.Name)
                        and left.value.id == "os"
                    ):
                        issues.append(f"{rel}:{node.lineno}: os.name")
                if isinstance(node, ast.ImportFrom) and node.module in transitive:
                    for alias in node.names:
                        if alias.name == "IS_WINDOWS":
                            issues.append(f"{rel}:{node.lineno}: IS_WINDOWS из {node.module}")
        api_system = (SRC_DIR / "launcher" / "api_system.py").read_text(encoding="utf-8")
        if "SUPPORTS_SYSTEM_TRAY or IS_MACOS" in api_system:
            issues.append("launcher/api_system.py: tray_supported должен использовать SUPPORTS_MENU_BAR")
        self.assertEqual(
            issues,
            [],
            "Проверки ОС должны идти через tracker.platform_gate:\n" + "\n".join(issues),
        )

    def test_macos_probe_stays_in_tracker_and_cocoa_geometry_leaves_runtime(self) -> None:
        """Низкоуровневый опрос macOS — в tracker, кадр Cocoa — не в runtime.py."""
        probe = (SRC_DIR / "tracker" / "macos_probe.py").read_text(encoding="utf-8")
        bridge = (SRC_DIR / "launcher" / "macos_presence.py").read_text(encoding="utf-8")
        runtime = (SRC_DIR / "launcher" / "runtime.py").read_text(encoding="utf-8")
        window = (SRC_DIR / "launcher" / "macos_window.py").read_text(encoding="utf-8")
        self.assertIn("IOHIDManagerCreate", probe)
        self.assertNotIn("import launcher", probe)
        self.assertNotIn("ctypes", bridge)
        self.assertIn("set_presence_log", bridge)
        self.assertNotIn("def _cocoa_rect_parts", runtime)
        self.assertIn("def probe_macos_window_maximized", window)
        self.assertIn("def is_macos_window_maximized", runtime)


    def test_get_analytics_impl_uses_api_ok_helper(self):
        """Регрессия единообразия ответов: _get_analytics_impl возвращает результат через api_ok(**data), без сырого data['ok'] = True."""
        src = (SRC_DIR / "launcher" / "api_timeline.py").read_text(encoding="utf-8")
        tree = ast.parse(src, filename="api_timeline.py")
        found = False
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "_get_analytics_impl":
                found = True
                body_src = ast.unparse(node)
                self.assertNotIn("data['ok'] = True", body_src)
                self.assertNotIn('data["ok"] = True', body_src)
                self.assertIn("api_ok(**data)", body_src)
        self.assertTrue(found, "Метод _get_analytics_impl не найден в src/launcher/api_timeline.py")


if __name__ == "__main__":
    unittest.main()

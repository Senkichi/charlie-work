from __future__ import annotations

import ast
import re
from pathlib import Path

import charlie_work
from _src_ast import parsed, source_files, source_text

HELPER_NAMES = {"no_console_window_kwargs", "hidden_console_kwargs"}
HELPER_MODULE_SUFFIXES = ("subprocess_runner", "attachment_contracts._windows")
ALLOWLIST_RE = re.compile(r"#\s*spawn-guard:\s*allow")


def _module_matches_helper_suffix(module: str) -> bool:
    return any(
        module == suffix or module.endswith("." + suffix) for suffix in HELPER_MODULE_SUFFIXES
    )


SPAWN_ATTRS: dict[str, set[str]] = {
    "subprocess": {"run", "Popen", "check_output", "check_call", "call"},
}

SPAWN_TOKENS = ("subprocess", "spawn", "system", "popen", "startfile")


def _is_os_spawn(name: str) -> bool:
    return name in {"system", "popen", "startfile"} or name.startswith(("spawn", "posix_spawn"))


def _is_target_attr(module: str, attr: str) -> bool:
    if module == "subprocess":
        return attr in SPAWN_ATTRS["subprocess"]
    if module == "os":
        return _is_os_spawn(attr)
    return False


def _dotted_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _dotted_name(node.value)
        if prefix is not None:
            return f"{prefix}.{node.attr}"
    return None


def _collect_aliases(
    tree: ast.AST,
) -> tuple[dict[str, str], dict[str, tuple[str, str]], set[str], set[str]]:
    module_aliases: dict[str, str] = {}
    func_aliases: dict[str, tuple[str, str]] = {}
    helper_names: set[str] = set()
    helper_modules: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname if alias.asname else alias.name
                if alias.name in ("subprocess", "os"):
                    module_aliases[bound] = alias.name
                if alias.name.split(".")[-1] == "subprocess_runner":
                    module_aliases[bound] = alias.name
                    helper_modules.add(bound)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            for alias in node.names:
                bound = alias.asname if alias.asname else alias.name
                if module in ("subprocess", "os") and _is_target_attr(module, alias.name):
                    func_aliases[bound] = (module, alias.name)
                if alias.name in HELPER_NAMES and _module_matches_helper_suffix(module):
                    helper_names.add(bound)
                if module == "charlie_work" and alias.name == "subprocess_runner":
                    module_aliases[bound] = "charlie_work.subprocess_runner"
                    helper_modules.add(bound)
        elif (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in HELPER_NAMES
        ):
            helper_names.add(node.name)

    return module_aliases, func_aliases, helper_names, helper_modules


def _resolve_spawn_call(
    node: ast.expr,
    module_aliases: dict[str, str],
    func_aliases: dict[str, tuple[str, str]],
) -> tuple[str, str] | None:
    if isinstance(node, ast.Name):
        resolved = func_aliases.get(node.id)
        if resolved and _is_target_attr(resolved[0], resolved[1]):
            return resolved
        return None
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        module = module_aliases.get(node.value.id)
        if module and _is_target_attr(module, node.attr):
            return (module, node.attr)
    return None


def _is_helper_reference(
    node: ast.expr,
    helper_names: set[str],
    helper_modules: set[str],
    module_aliases: dict[str, str],
) -> bool:
    if isinstance(node, ast.Name):
        return node.id in helper_names
    if isinstance(node, ast.Attribute) and node.attr in HELPER_NAMES:
        full = _dotted_name(node.value)
        if full is not None:
            if full in helper_modules:
                return True
            if (
                full in module_aliases
                and module_aliases[full].split(".")[-1] == "subprocess_runner"
            ):
                return True
        if isinstance(node.value, ast.Name) and node.value.id in helper_modules:
            return True
    return False


def _contains_helper(
    node: ast.AST,
    helper_names: set[str],
    helper_modules: set[str],
    module_aliases: dict[str, str],
) -> bool:
    return any(
        _is_helper_reference(child, helper_names, helper_modules, module_aliases)
        for child in ast.walk(node)
        if isinstance(child, (ast.Name, ast.Attribute))
    )


class _ParentMap(ast.NodeVisitor):
    def __init__(self) -> None:
        self.parents: dict[ast.AST, ast.AST] = {}

    def visit(self, node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            self.parents[child] = node
            self.visit(child)


def _enclosing_scope(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> ast.AST:
    while node is not None and not isinstance(
        node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    ):
        node = parents.get(node)
    return node


def _statement_uses_name_with_helper(
    stmt: ast.stmt,
    name: str,
    helper_names: set[str],
    helper_modules: set[str],
    module_aliases: dict[str, str],
) -> bool:
    if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
        target = stmt.target if isinstance(stmt, ast.AnnAssign) else stmt.targets[0]
        if isinstance(target, ast.Name) and target.id == name:
            return _contains_helper(stmt.value, helper_names, helper_modules, module_aliases)
    if (
        isinstance(stmt, ast.AugAssign)
        and isinstance(stmt.target, ast.Name)
        and stmt.target.id == name
    ):
        return _contains_helper(stmt.value, helper_names, helper_modules, module_aliases)
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
        call = stmt.value
        if (
            isinstance(call.func, ast.Attribute)
            and isinstance(call.func.value, ast.Name)
            and call.func.value.id == name
            and call.func.attr == "update"
        ):
            return any(
                _contains_helper(arg, helper_names, helper_modules, module_aliases)
                for arg in call.args
            )
    return False


def _dict_var_routes_through_helper(
    name: str,
    call: ast.Call,
    scope: ast.AST,
    parents: dict[ast.AST, ast.AST],
    helper_names: set[str],
    helper_modules: set[str],
    module_aliases: dict[str, str],
) -> bool:
    for stmt in ast.walk(scope):
        if not isinstance(stmt, ast.stmt):
            continue
        if stmt is call:
            continue
        if _enclosing_scope(stmt, parents) is not scope:
            continue
        stmt_line = getattr(stmt, "lineno", 0)
        call_line = getattr(call, "lineno", 0)
        if stmt_line >= call_line:
            continue
        if _statement_uses_name_with_helper(
            stmt, name, helper_names, helper_modules, module_aliases
        ):
            return True
    return False


def _call_has_spawn_kwargs(
    call: ast.Call,
    scope: ast.AST,
    parents: dict[ast.AST, ast.AST],
    helper_names: set[str],
    helper_modules: set[str],
    module_aliases: dict[str, str],
) -> bool:
    if _contains_helper(call, helper_names, helper_modules, module_aliases):
        return True

    for kw in call.keywords:
        if kw.arg is None and isinstance(kw.value, ast.Name):
            if _dict_var_routes_through_helper(
                kw.value.id,
                call,
                scope,
                parents,
                helper_names,
                helper_modules,
                module_aliases,
            ):
                return True
    return False


def _source_package_dir() -> Path:
    installed = Path(charlie_work.__file__).resolve().parent
    if (installed / "subprocess_runner.py").exists():
        return installed
    repo_src = Path(__file__).resolve().parents[1] / "src" / "charlie_work"
    if repo_src.is_dir():
        return repo_src
    raise RuntimeError("Cannot locate charlie_work source directory")


def find_spawn_guard_violations(root: Path) -> list[str]:
    violations: list[str] = []
    for path in source_files(root):
        source = source_text(path)
        if not any(token in source for token in SPAWN_TOKENS):
            continue
        try:
            tree = parsed(path)
        except SyntaxError as exc:
            violations.append(f"{path}:{exc.lineno}: syntax error while scanning")
            continue

        module_aliases, func_aliases, helper_names, helper_modules = _collect_aliases(tree)
        parents: dict[ast.AST, ast.AST] | None = None
        lines: list[str] | None = None

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            spawn = _resolve_spawn_call(node.func, module_aliases, func_aliases)
            if spawn is None:
                continue

            module, attr = spawn
            line_no = node.lineno
            if lines is None:
                lines = source.splitlines()
            if line_no and line_no <= len(lines):
                line_text = lines[line_no - 1]
                if ALLOWLIST_RE.search(line_text):
                    continue

            if parents is None:
                parent_map = _ParentMap()
                parent_map.visit(tree)
                parents = parent_map.parents
            scope = _enclosing_scope(node, parents)
            if _call_has_spawn_kwargs(
                node, scope, parents, helper_names, helper_modules, module_aliases
            ):
                continue

            violations.append(
                f"{path}:{line_no}: {module}.{attr}() call must route "
                f"creationflags/startupinfo through one of {sorted(HELPER_NAMES)}, or add "
                f"'# spawn-guard: allow' to the call line"
            )

    return violations


def test_all_source_spawn_sites_rout_through_helper() -> None:
    violations = find_spawn_guard_violations(_source_package_dir())
    assert not violations, "\n".join(violations)


def test_spawn_prefilter_never_skips_a_flaggable_spelling(tmp_path: Path) -> None:
    spellings = {
        "run.py": "import subprocess\nsubprocess.run(['echo'])\n",
        "run_alias.py": "import subprocess as sp\nsp.run(['echo'])\n",
        "run_from.py": "from subprocess import check_output\ncheck_output(['echo'])\n",
        "os_system.py": "import os\nos.system('echo')\n",
        "os_spawn.py": "from os import spawnl\nspawnl(0, 'x')\n",
        "os_posix_spawn.py": "import os as o\no.posix_spawn('x', [], None)\n",
        "os_startfile.py": "import os\nos.startfile('x')\n",
        "os_popen.py": "import os\nos.popen('x')\n",
    }
    source_dir = tmp_path / "pkg"
    source_dir.mkdir()
    for name, text in spellings.items():
        assert any(token in text for token in SPAWN_TOKENS), (
            f"{name}: no SPAWN_TOKENS literal in a spelling the guard must flag"
        )
        (source_dir / name).write_text(text, encoding="utf-8")
    violations = find_spawn_guard_violations(source_dir)
    assert len(violations) == len(spellings), (
        f"each spelling must produce one violation; got {len(violations)}: {violations}"
    )


def test_guard_flags_bare_subprocess_run(tmp_path: Path) -> None:
    source_dir = tmp_path / "pkg"
    source_dir.mkdir()
    (source_dir / "bad.py").write_text(
        "import subprocess\nsubprocess.run(['echo'])\n", encoding="utf-8"
    )
    (source_dir / "good.py").write_text(
        "import subprocess\n"
        "from charlie_work.subprocess_runner import no_console_window_kwargs\n"
        "subprocess.run(['echo'], **no_console_window_kwargs())\n",
        encoding="utf-8",
    )
    violations = find_spawn_guard_violations(source_dir)
    assert len(violations) == 1
    assert "bad.py" in violations[0]
    assert "subprocess.run" in violations[0]


def test_guard_flags_bare_os_spawn(tmp_path: Path) -> None:
    source_dir = tmp_path / "pkg"
    source_dir.mkdir()
    (source_dir / "bad.py").write_text(
        "import os\nos.spawnl(os.P_NOWAIT, 'foo')\n", encoding="utf-8"
    )
    violations = find_spawn_guard_violations(source_dir)
    assert len(violations) == 1
    assert "bad.py" in violations[0]
    assert "os.spawnl" in violations[0]


def test_guard_allowlist_comment(tmp_path: Path) -> None:
    source_dir = tmp_path / "pkg"
    source_dir.mkdir()
    (source_dir / "allowed.py").write_text(
        "import subprocess\nsubprocess.run(['echo'])  # spawn-guard: allow\n",
        encoding="utf-8",
    )
    violations = find_spawn_guard_violations(source_dir)
    assert violations == []


def test_guard_accepts_helper_from_attachment_contracts_windows(tmp_path: Path) -> None:
    source_dir = tmp_path / "pkg"
    source_dir.mkdir()
    (source_dir / "good.py").write_text(
        "import subprocess\n"
        "from charlie_work.attachment_contracts._windows import "
        "no_console_window_kwargs\n"
        "subprocess.run(['echo'], **no_console_window_kwargs())\n",
        encoding="utf-8",
    )
    violations = find_spawn_guard_violations(source_dir)
    assert violations == [], (
        f"helper from attachment_contracts._windows must be accepted: {violations}"
    )


def test_guard_rejects_helper_name_from_unrelated_module(tmp_path: Path) -> None:
    source_dir = tmp_path / "pkg"
    source_dir.mkdir()
    (source_dir / "sneaky.py").write_text(
        "import subprocess\n"
        "from some.unrelated.pkg import no_console_window_kwargs\n"
        "subprocess.run(['echo'], **no_console_window_kwargs())\n",
        encoding="utf-8",
    )
    violations = find_spawn_guard_violations(source_dir)
    assert len(violations) == 1, (
        f"helper name from an unrelated module must NOT satisfy the guard; "
        f"got {len(violations)} violation(s): {violations}"
    )
    assert "sneaky.py" in violations[0]
    assert "subprocess.run" in violations[0]


def test_guard_rejects_helper_name_from_suffix_colliding_module(tmp_path: Path) -> None:
    source_dir = tmp_path / "pkg"
    source_dir.mkdir()
    (source_dir / "evil.py").write_text(
        "import subprocess\n"
        "from evil_subprocess_runner import no_console_window_kwargs\n"
        "subprocess.run(['echo'], **no_console_window_kwargs())\n",
        encoding="utf-8",
    )
    violations = find_spawn_guard_violations(source_dir)
    assert len(violations) == 1, (
        f"helper name from a suffix-colliding module must NOT satisfy the guard; "
        f"got {len(violations)} violation(s): {violations}"
    )
    assert "evil.py" in violations[0]
    assert "subprocess.run" in violations[0]

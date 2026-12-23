from __future__ import annotations

import ast
import textwrap
from pathlib import Path
from _src_ast import parsed, source_files, source_text

_SRC_ROOT = Path(__file__).parents[1] / "src" / "charlie_work"

_APPLY_FIXES_NAMES = frozenset({"apply_fixes", "apply_drift_fixes"})


def _apply_fixes_call_name(
    node: ast.Call, *, names: frozenset[str] = _APPLY_FIXES_NAMES
) -> str | None:
    func = node.func
    if isinstance(func, ast.Name) and func.id in names:
        return func.id
    if isinstance(func, ast.Attribute) and func.attr in names:
        return func.attr
    return None


def _is_dry_run_ref(expr: ast.expr) -> bool:
    return (isinstance(expr, ast.Name) and expr.id == "dry_run") or (
        isinstance(expr, ast.Attribute) and expr.attr == "dry_run"
    )


def _truthy_test_excludes_dry_run(test: ast.expr) -> bool:
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
        return any(_truthy_test_excludes_dry_run(value) for value in test.values)
    return (
        isinstance(test, ast.UnaryOp)
        and isinstance(test.op, ast.Not)
        and _is_dry_run_ref(test.operand)
    )


def _falsy_test_excludes_dry_run(test: ast.expr) -> bool:
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.Or):
        return any(_falsy_test_excludes_dry_run(value) for value in test.values)
    return _is_dry_run_ref(test)


def _apply_fixes_call_sites(
    tree: ast.AST,
    *,
    names: frozenset[str] = _APPLY_FIXES_NAMES,
) -> list[tuple[ast.Call, tuple[tuple[ast.expr, bool], ...]]]:
    sites: list[tuple[ast.Call, tuple[tuple[ast.expr, bool], ...]]] = []

    def visit(node: ast.AST, guards: tuple[tuple[ast.expr, bool], ...]) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for decorator in node.decorator_list:
                visit(decorator, guards)
            visit(node.args, guards)
            if node.returns is not None:
                visit(node.returns, guards)
            for type_param in getattr(node, "type_params", ()):
                visit(type_param, ())
            for stmt in node.body:
                visit(stmt, ())
        elif isinstance(node, ast.Lambda):
            visit(node.args, guards)
            visit(node.body, ())
        elif isinstance(node, ast.If):
            visit(node.test, guards)
            for stmt in node.body:
                visit(stmt, (*guards, (node.test, True)))
            for stmt in node.orelse:
                visit(stmt, (*guards, (node.test, False)))
        elif isinstance(node, ast.IfExp):
            visit(node.test, guards)
            visit(node.body, (*guards, (node.test, True)))
            visit(node.orelse, (*guards, (node.test, False)))
        elif isinstance(node, ast.While):
            visit(node.test, guards)
            for stmt in node.body:
                visit(stmt, (*guards, (node.test, True)))
            for stmt in node.orelse:
                visit(stmt, guards)
        else:
            if isinstance(node, ast.Call) and _apply_fixes_call_name(node, names=names):
                sites.append((node, guards))
            for child in ast.iter_child_nodes(node):
                visit(child, guards)

    visit(tree, ())
    return sites


def _site_is_dry_run_gated(guards: tuple[tuple[ast.expr, bool], ...]) -> bool:
    return any(
        _truthy_test_excludes_dry_run(test) if held else _falsy_test_excludes_dry_run(test)
        for test, held in guards
    )


def _scan_source(source: str) -> list[bool]:
    return [
        _site_is_dry_run_gated(guards) for _, guards in _apply_fixes_call_sites(ast.parse(source))
    ]


def _scan(source: str) -> list[bool]:
    return _scan_source(textwrap.dedent(source))


def test_gate_and_conjunct() -> None:
    assert _scan(
        """\
        if fix and not dry_run:
            apply_fixes()
        """
    ) == [True]
    assert _scan(
        """\
        if fix:
            apply_fixes()
        """
    ) == [False]
    assert _scan(
        """\
        if fix and dry_run:
            apply_fixes()
        """
    ) == [False]


def test_gate_and_conjunct_inside_function_body() -> None:
    assert _scan(
        """\
        def run():
            if fix and not dry_run:
                apply_fixes()
        """
    ) == [True]
    assert _scan(
        """\
        def run():
            if fix:
                apply_fixes()
        """
    ) == [False]


def test_gate_or_disjunct_else_branch() -> None:
    assert _scan(
        """\
        if dry_run or skip:
            report_only()
        else:
            apply_fixes()
        """
    ) == [True]
    assert _scan(
        """\
        def run():
            if dry_run:
                report_only()
            else:
                apply_fixes()
        """
    ) == [True]
    assert _scan(
        """\
        if skip:
            report_only()
        else:
            apply_fixes()
        """
    ) == [False]


def test_gate_elif() -> None:
    assert _scan(
        """\
        if busy:
            wait()
        elif fix and not dry_run:
            apply_fixes()
        """
    ) == [True]
    assert _scan(
        """\
        if busy:
            wait()
        elif fix:
            apply_fixes()
        """
    ) == [False]


def test_gate_ifexp() -> None:
    assert _scan("x = apply_fixes() if not dry_run else None\n") == [True]
    assert _scan("x = apply_fixes() if fix else None\n") == [False]
    assert _scan("x = None if dry_run else apply_fixes()\n") == [True]


def test_gate_while_and_while_else() -> None:
    assert _scan(
        """\
        def run():
            while not dry_run and pending():
                apply_fixes()
        """
    ) == [True]
    assert _scan(
        """\
        while pending():
            apply_fixes()
        """
    ) == [False]
    assert _scan(
        """\
        while not dry_run:
            pass
        else:
            apply_fixes()
        """
    ) == [False]
    assert _scan(
        """\
        if not dry_run:
            while pending():
                pass
            else:
                apply_fixes()
        """
    ) == [True]


def test_nested_def_and_lambda_reset_guards() -> None:
    assert _scan(
        """\
        if not dry_run:
            def helper():
                apply_fixes()
        """
    ) == [False]
    assert _scan(
        """\
        while pending():
            def helper():
                apply_fixes()
        """
    ) == [False]
    assert _scan(
        """\
        if fix:
            def helper():
                if not dry_run:
                    apply_fixes()
        """
    ) == [True]
    assert _scan(
        """\
        if not dry_run:
            callback = lambda: apply_fixes()
        """
    ) == [False]
    assert _scan("callback = lambda: apply_fixes() if not dry_run else None\n") == [True]


def test_alias_and_attribute_names_match() -> None:
    assert _scan(
        """\
        def run():
            if fix and not dry_run:
                apply_drift_fixes()
        """
    ) == [True]
    assert _scan(
        """\
        def run():
            if fix and not dry_run:
                self.apply_fixes()
        """
    ) == [True]
    assert _scan("apply_drift_fixes()\n") == [False]
    assert _scan("self.apply_fixes()\n") == [False]
    assert _scan("self.apply_fixes_async()\n") == []


def test_call_in_test_or_decorator_is_a_site() -> None:
    assert _scan("if apply_fixes():\n    pass\n") == [False]
    assert _scan("while apply_fixes():\n    pass\n") == [False]
    assert _scan("@apply_fixes()\ndef f():\n    pass\n") == [False]
    assert _scan(
        """\
        if not dry_run:
            @apply_fixes()
            def f():
                pass
        """
    ) == [True]


def test_scan_reports_every_site_in_order() -> None:
    assert _scan(
        """\
        if not dry_run:
            apply_fixes()
        apply_drift_fixes()
        """
    ) == [True, False]


def test_every_apply_fixes_call_site_is_dry_run_gated() -> None:
    violations: list[str] = []
    site_count = 0
    for path in source_files(_SRC_ROOT):
        text = source_text(path)
        if not any(name in text for name in _APPLY_FIXES_NAMES):
            continue
        tree = parsed(path)
        for call, guards in _apply_fixes_call_sites(tree):
            site_count += 1
            if not _site_is_dry_run_gated(guards):
                rel = path.relative_to(_SRC_ROOT.parent)
                violations.append(f"{rel}:{call.lineno}")
    assert site_count > 0, (
        "scanner found no apply_fixes call sites -- the function was renamed "
        "or removed and this test must be updated, not silently vacated"
    )
    assert not violations, (
        "apply_fixes call site(s) not dominated by a `not dry_run` guard "
        f"(issue #1475): {violations}"
    )


def test_dead_worker_sweep_call_in_misc_reconcile_is_dry_run_gated() -> None:
    path = _SRC_ROOT / "orchestration" / "misc_reconcile.py"
    sites = _apply_fixes_call_sites(
        parsed(path), names=frozenset({"_classify_dead_sessions_and_update_throttle_state"})
    )

    assert len(sites) == 1
    assert _site_is_dry_run_gated(sites[0][1])

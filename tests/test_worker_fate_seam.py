from __future__ import annotations

import ast
from pathlib import Path

import charlie_work
from _src_ast import parsed, source_files, source_text

_ALLOWED_FILES = frozenset({"state.py", "worker_fate.py"})
_TARGET_KEY = "dead_worker_failure_kind"


def _src_root() -> Path:
    return Path(next(iter(charlie_work.__path__)))


def _raw_read_lines(tree: ast.AST) -> list[int]:
    lines: list[int] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value == _TARGET_KEY
        ):
            lines.append(node.lineno)
        elif (
            isinstance(node, ast.Subscript)
            and isinstance(node.ctx, ast.Load)
            and isinstance(node.slice, ast.Constant)
            and node.slice.value == _TARGET_KEY
        ):
            lines.append(node.lineno)
    return lines


def test_raw_dead_worker_failure_kind_key_is_confined_to_allowed_files() -> None:
    root = _src_root()
    offenders: dict[str, list[int]] = {}
    for path in source_files(root):
        if path.name in _ALLOWED_FILES:
            continue
        if _TARGET_KEY not in source_text(path):
            continue
        tree = parsed(path)
        lines = _raw_read_lines(tree)
        if lines:
            offenders[str(path.relative_to(root))] = lines

    assert offenders == {}, (
        "raw 'dead_worker_failure_kind' reads outside the allow-list -- route "
        f"through worker_fate.persisted_failure() instead: {offenders}"
    )


def test_the_guard_catches_get_and_subscript_reads() -> None:
    get_snippet = ast.parse('kind = entry.get("dead_worker_failure_kind")')
    subscript_snippet = ast.parse('kind = entry["dead_worker_failure_kind"]')

    assert _raw_read_lines(get_snippet) == [1]
    assert _raw_read_lines(subscript_snippet) == [1]


def test_the_guard_does_not_flag_writes_or_unrelated_comparisons() -> None:
    dict_literal = ast.parse('new_issues[key] = {**entry, "dead_worker_failure_kind": kind}')
    kwarg_value = ast.parse('DriftItem(kind="dead_worker_failure_kind", issue_number=n)')
    subscript_write = ast.parse('entry["dead_worker_failure_kind"] = kind')
    subscript_delete = ast.parse('del entry["dead_worker_failure_kind"]')
    unrelated_compare = ast.parse('x = item.kind == "dead_worker_failure_kind"')

    for snippet in (dict_literal, kwarg_value, subscript_write, subscript_delete):
        assert _raw_read_lines(snippet) == []
    assert _raw_read_lines(unrelated_compare) == []


def test_the_allow_listed_files_still_use_the_literal() -> None:
    root = _src_root()
    for name in _ALLOWED_FILES:
        path = root / name
        assert path.exists(), f"allow-listed file no longer exists: {name}"
        assert f'"{_TARGET_KEY}"' in path.read_text(encoding="utf-8"), (
            f"allow-listed file no longer references the literal key: {name}"
        )


_WRITE_PRIMITIVE = "record_dead_worker_failure_kind"


def _raw_write_lines(tree: ast.AST) -> list[int]:
    lines: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = (
                func.id
                if isinstance(func, ast.Name)
                else func.attr
                if isinstance(func, ast.Attribute)
                else None
            )
            if name == _WRITE_PRIMITIVE:
                lines.append(node.lineno)
        elif (
            isinstance(node, ast.Subscript)
            and isinstance(node.ctx, ast.Store)
            and isinstance(node.slice, ast.Constant)
            and node.slice.value == _TARGET_KEY
        ):
            lines.append(node.lineno)
        elif isinstance(node, ast.Dict):
            for key in node.keys:
                if isinstance(key, ast.Constant) and key.value == _TARGET_KEY:
                    lines.append(key.lineno)
    return lines


def test_dead_worker_failure_kind_writes_are_confined_to_persist_primitive() -> None:
    root = _src_root()
    offenders: dict[str, list[int]] = {}
    for path in source_files(root):
        if path.name in _ALLOWED_FILES:
            continue
        if _TARGET_KEY not in source_text(path):
            continue
        tree = parsed(path)
        lines = _raw_write_lines(tree)
        if lines:
            offenders[str(path.relative_to(root))] = lines

    assert offenders == {}, (
        "raw 'dead_worker_failure_kind' writes outside the allow-list -- route "
        f"through worker_fate.persist_failure() instead: {offenders}"
    )


def test_the_write_guard_catches_every_raw_write_shape() -> None:
    call = ast.parse("state = record_dead_worker_failure_kind(state, n, kind)")
    attr_call = ast.parse("state = st.record_dead_worker_failure_kind(state, n, kind)")
    subscript = ast.parse('entry["dead_worker_failure_kind"] = failure_kind')
    dict_literal = ast.parse('new[k] = {**existing, "dead_worker_failure_kind": kind}')

    for snippet in (call, attr_call, subscript, dict_literal):
        assert _raw_write_lines(snippet) == [1]


def test_the_write_guard_allows_clears_and_field_name_tuples() -> None:
    for source in (
        'entry.pop("dead_worker_failure_kind", None)',
        'del entry["dead_worker_failure_kind"]',
        "clear_dead_worker_failure_kind(entry)",
        'FIELDS = ("dead_worker_failure_kind", "other")',
        'DriftItem(kind="dead_worker_failure_kind", failure_kind=kind)',
        'x = entry.get("dead_worker_failure_kind")',
    ):
        assert _raw_write_lines(ast.parse(source)) == [], source


def _public_function_names(tree: ast.AST) -> set[str]:
    return {
        node.name
        for node in getattr(tree, "body", [])
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and not node.name.startswith("_")
    }


def _referenced_names(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.ImportFrom):
            names.update(alias.name for alias in node.names)
    return names


def _functions_without_production_caller(fate_source: str, other_sources: list[str]) -> set[str]:
    fate_tree = ast.parse(fate_source)
    defs = {
        node.name: _referenced_names(node)
        for node in fate_tree.body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
    }
    reachable: set[str] = set()
    for source in other_sources:
        reachable |= _referenced_names(ast.parse(source))
    frontier = [name for name in defs if name in reachable]
    reachable = set(frontier)
    while frontier:
        for ref in defs[frontier.pop()]:
            if ref in defs and ref not in reachable:
                reachable.add(ref)
                frontier.append(ref)
    return _public_function_names(fate_tree) - reachable


def _production_sources(root: Path) -> list[str]:
    return [
        path.read_text(encoding="utf-8")
        for path in source_files(root)
        if path.name != "worker_fate.py"
    ]


def test_every_public_worker_fate_function_has_a_production_caller() -> None:
    root = _src_root()
    fate_source = (root / "worker_fate.py").read_text(encoding="utf-8")

    orphans = _functions_without_production_caller(fate_source, _production_sources(root))

    assert orphans == set(), (
        "public worker_fate functions with no production caller -- wire them into "
        f"a consumer or delete them: {sorted(orphans)}"
    )


def test_the_caller_guard_flags_a_function_nobody_calls() -> None:
    fate_source = (
        "def emit_thing(x): ...\n"
        "def used_attr(x): ...\n"
        "def used_import(x): ...\n"
        "def helper(x): ...\n"
        "def _private(): ...\n"
        "def entry(x):\n    return helper(x)\n"
    )
    consumers = [
        "worker_fate.used_attr(1)\nworker_fate.entry(0)",
        "from .worker_fate import used_import\nused_import(2)",
    ]

    assert _functions_without_production_caller(fate_source, consumers) == {"emit_thing"}
    assert _functions_without_production_caller(fate_source, []) == {
        "emit_thing",
        "used_attr",
        "used_import",
        "helper",
        "entry",
    }

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import charlie_work
from charlie_work.fleet_registry import (
    FleetRegistry,
    RegisteredRepo,
    _iter_registered_repo_contexts,
    read_fleet_registry,
)
from _src_ast import parsed, source_files, source_text

PACKAGE_ROOT = Path(charlie_work.__file__).resolve().parent
SELECTORS = {
    _iter_registered_repo_contexts.__name__,
    FleetRegistry.select.__name__,
}
REGISTRY_READS = {"_load_registry", read_fleet_registry.__name__}

RETIREMENT_CALLS = {
    "retired_pass_disposition",
    "run_wind_down",
    "entry_is_retired",
    "config_is_retired",
    "touched_retired_flag",
    "active_registry_repos",
}

REQUIRED_EVIDENCE: dict[str, tuple[str, str]] = {
    "charlie_work.fleet_lanes:open_lane": ("call", "retired_pass_disposition"),
    "charlie_work.fleet_lanes:_run_fleet_reap_sweep": ("field", "retired"),
    "charlie_work.cli:run_fleet_review_queue": ("field", "retired"),
    "charlie_work.cli:run_fleet_operator_queue": ("field", "retired"),
    "charlie_work.fleet_status:run_fleet_status": ("field", "retired"),
    "charlie_work.config_retirement_sweep:_enumerate_layer_slots": ("field", "retired"),
}


def _module_name(path: Path) -> str:
    rel = path.relative_to(PACKAGE_ROOT.parent).with_suffix("")
    return ".".join(rel.parts)


def _direct_calls(node: ast.AST) -> set[str]:
    calls: set[str] = set()

    def visit(current: ast.AST) -> None:
        if current is not node and isinstance(
            current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ):
            return
        if isinstance(current, ast.Call):
            func = current.func
            if isinstance(func, ast.Name):
                calls.add(func.id)
            elif isinstance(func, ast.Attribute):
                calls.add(func.attr)
        for child in ast.iter_child_nodes(current):
            visit(child)

    visit(node)
    return calls


def _same_scope_nodes(node: ast.AST):
    yield node
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        yield from _same_scope_nodes(child)


def _is_retired_key(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value == "retired"


def _reads_retired_field(node: ast.AST) -> bool:
    read_retired = RegisteredRepo.read_retired.__name__
    for current in _same_scope_nodes(node):
        if isinstance(current, ast.Subscript) and _is_retired_key(current.slice):
            return True
        if not isinstance(current, ast.Call):
            continue
        func = current.func
        if (isinstance(func, ast.Attribute) and func.attr == read_retired) or (
            isinstance(func, ast.Name) and func.id == read_retired
        ):
            return True
        if (
            isinstance(func, ast.Attribute)
            and func.attr == "get"
            and current.args
            and _is_retired_key(current.args[0])
        ):
            return True
        if (
            isinstance(func, ast.Name)
            and func.id == "getattr"
            and len(current.args) >= 2
            and _is_retired_key(current.args[1])
        ):
            return True
    return False


def _branches_on_retired_field(node: ast.AST) -> bool:
    return any(
        isinstance(current, (ast.If, ast.While, ast.IfExp)) and _reads_retired_field(current.test)
        for current in _same_scope_nodes(node)
    )


def _has_retirement_evidence(node: ast.AST) -> bool:
    return bool(_direct_calls(node) & RETIREMENT_CALLS) or _branches_on_retired_field(node)


def _app_building_scopes(module: str, tree: ast.AST) -> list[tuple[str, str, ast.AST, int]]:
    found: list[tuple[str, str, ast.AST, int]] = []

    def visit(node: ast.AST, qualname: str, calls: set[str]) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            child_name = f"{qualname}.{node.name}" if qualname else node.name
            inner: set[str] = set()
            for child in ast.iter_child_nodes(node):
                visit(child, child_name, inner)
            if inner & REGISTRY_READS and "OrchestratorApp" in inner:
                found.append((module, child_name, node, node.lineno))
            return
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                calls.add(func.id)
            elif isinstance(func, ast.Attribute):
                calls.add(func.attr)
        elif isinstance(node, ast.ClassDef):
            for child in ast.iter_child_nodes(node):
                visit(child, qualname, set())
            return
        for child in ast.iter_child_nodes(node):
            visit(child, qualname, calls)

    visit(tree, "", set())
    return found


def test_app_building_scopes_flags_only_the_innermost_def_and_never_a_class_body() -> None:
    module = "unit_test_module"
    tree = ast.parse(
        "\n".join(
            [
                "def lane():",
                "    _load_registry()",
                "    OrchestratorApp(r)",
                "",
                "def owner():",
                "    _load_registry()",
                "    class Klass:",
                "        OrchestratorApp(r)",
                "",
                "def outsider():",
                "    def nested():",
                "        _load_registry()",
                "        OrchestratorApp(r)",
                "",
                "def host():",
                "    class Prod:",
                "        def build(self):",
                "            _load_registry()",
                "            OrchestratorApp(r)",
            ]
        )
    )

    found = _app_building_scopes(module, tree)

    scopes = {(found_module, qualname) for found_module, qualname, _node, _line in found}
    assert scopes == {
        (module, "lane"),
        (module, "outsider.nested"),
        (module, "host.build"),
    }, "call attribution leaked across a nested def or class boundary"


def _scan_lane_scopes() -> list[tuple[str, str, ast.AST, int]]:
    found: list[tuple[str, str, ast.AST, int]] = []
    for path in source_files(PACKAGE_ROOT):
        text = source_text(path)
        if not any(token in text for token in REGISTRY_READS) or "OrchestratorApp" not in text:
            continue
        tree = parsed(path)
        found.extend(_app_building_scopes(_module_name(path), tree))
    return found


_LANE_SCOPE_CACHE: list[tuple[str, str, ast.AST, int]] | None = None


def _lane_scopes() -> list[tuple[str, str, ast.AST, int]]:
    global _LANE_SCOPE_CACHE
    if _LANE_SCOPE_CACHE is None:
        _LANE_SCOPE_CACHE = _scan_lane_scopes()
    return _LANE_SCOPE_CACHE


def _scope_by_name(module: str, qualname: str) -> ast.AST:
    for path in source_files(PACKAGE_ROOT):
        if _module_name(path) != module:
            continue
        tree = parsed(path)

        def visit(node: ast.AST, scope: list[str]) -> ast.AST | None:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = ".".join([*scope, node.name])
                if name == qualname:
                    return node
                for child in ast.iter_child_nodes(node):
                    found = visit(child, [*scope, node.name])
                    if found is not None:
                        return found
            else:
                for child in ast.iter_child_nodes(node):
                    found = visit(child, scope)
                    if found is not None:
                        return found
            return None

        found = visit(tree, [])
        if found is not None:
            return found
    raise AssertionError(f"{module}:{qualname} not found -- update the guard's symbol")


@pytest.fixture(scope="module")
def lane_scopes() -> list[tuple[str, str, ast.AST, int]]:
    return _lane_scopes()


def test_scan_sees_the_known_lane(lane_scopes) -> None:
    scopes = {(module, scope) for module, scope, _node, _line in lane_scopes}
    assert ("charlie_work.fleet_lanes", "_run_fleet_reap_sweep") in scopes


def test_scan_sees_the_typed_registry_lanes(lane_scopes) -> None:
    scopes = {(module, scope) for module, scope, _node, _line in lane_scopes}
    assert ("charlie_work.cli", "run_fleet_review_queue") in scopes
    assert ("charlie_work.cli", "run_fleet_operator_queue") in scopes


def test_retired_field_reader_accepts_read_retired_call() -> None:
    branching = ast.parse("def lane(repo):\n    if repo.read_retired():\n        return\n").body[0]
    bare_call = ast.parse("def lane(repo):\n    repo.read_retired()\n").body[0]

    assert _branches_on_retired_field(branching)
    assert not _branches_on_retired_field(bare_call)


def test_every_per_repo_lane_uses_retirement_aware_selection(lane_scopes) -> None:
    offenders = [
        f"{module}:{line} {scope}"
        for module, scope, node, line in lane_scopes
        if not (_direct_calls(node) & SELECTORS)
    ]
    assert not offenders, (
        "per-repo lane(s) construct OrchestratorApp from the fleet registry "
        "without going through FleetRegistry.select/_iter_registered_repo_contexts, "
        "bypassing repo retirement (issue #2754):\n  " + "\n  ".join(offenders)
    )


def test_every_per_repo_lane_actually_checks_retirement(lane_scopes) -> None:
    offenders = [
        f"{module}:{line} {scope}"
        for module, scope, node, line in lane_scopes
        if not _has_retirement_evidence(node)
    ]
    assert not offenders, (
        "per-repo lane(s) build OrchestratorApp without calling a retirement "
        "helper or branching on the retired field, so removing retirement "
        "enforcement would be invisible (issue #2754):\n  " + "\n  ".join(offenders)
    )


def test_required_lanes_prove_their_retirement_evidence() -> None:
    failures: list[str] = []
    for symbol, (kind, expected) in REQUIRED_EVIDENCE.items():
        module, qualname = symbol.split(":", 1)
        node = _scope_by_name(module, qualname)
        if kind == "call":
            ok = expected in _direct_calls(node)
        else:
            ok = _branches_on_retired_field(node)
        if not ok:
            failures.append(f"{symbol} (expected {kind} evidence: {expected})")
    assert not failures, (
        "per-repo consumer(s) lost their retirement check (issue #2754):\n  "
        + "\n  ".join(failures)
    )

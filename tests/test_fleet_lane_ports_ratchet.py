"""Fleet Lane ports ratchet.

``LATE_BOUND_CALL_SITES`` is the exact number of calls to
``late_bound_ports`` in ``src/charlie_work/`` (an AST count of a Name or
Attribute call func). The late binding is removed; the count may leave zero
only if a later series deliberately reintroduces one.

``LANE_PATCH_ALLOWLIST`` is the exact set of test files that may still steer
a Lane through string patches on ``charlie_work.fleet_dispatch``. A test file
is lane-patching when one of its functions calls ``fleet_loop(...)`` without
a ``lane_opener=`` keyword and, in its body or decorators, holds a string
constant ``"charlie_work.fleet_dispatch.<name>"`` for one of the six
``LanePorts`` names or ``_load_registry``, or calls a module-level function
of the same file that holds one. A file may leave the allowlist when it is
converted; a file may never join it.
"""

from __future__ import annotations

import ast
from pathlib import Path

from _src_ast import parsed, parsed_source, source_files, source_text

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src" / "charlie_work"
TESTS_ROOT = REPO_ROOT / "tests"

LATE_BOUND_CALL_SITES = 0

PORT_NAMES = (
    "load_layered_config",
    "runtime_paths",
    "github_client_for",
    "GitHub",
    "OrchestratorApp",
    "try_acquire_supervisor_lock",
)
LANE_PATCH_NAMES = (*PORT_NAMES, "_load_registry")
PATCH_TARGETS = frozenset(f"charlie_work.fleet_dispatch.{name}" for name in LANE_PATCH_NAMES)

LANE_PATCH_ALLOWLIST = frozenset()


def _is_function(node: ast.AST) -> bool:
    return isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))


def _calls_fleet_loop_without_lane_opener(function: ast.AST) -> bool:
    for node in ast.walk(function):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        names_fleet_loop = (isinstance(func, ast.Name) and func.id == "fleet_loop") or (
            isinstance(func, ast.Attribute) and func.attr == "fleet_loop"
        )
        if names_fleet_loop and not any(keyword.arg == "lane_opener" for keyword in node.keywords):
            return True
    return False


def _holds_lane_patch_string(function: ast.AST) -> bool:
    return any(
        isinstance(node, ast.Constant) and node.value in PATCH_TARGETS
        for node in ast.walk(function)
    )


def _plain_called_names(function: ast.AST) -> set[str]:
    return {
        node.func.id
        for node in ast.walk(function)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }


def _lane_patching_functions(tree: ast.Module) -> tuple[str, ...]:
    """Names of functions in one test module that meet the lane-patching rule."""
    module_functions = {node.name: node for node in tree.body if _is_function(node)}
    patch_holding_helpers = frozenset(
        name for name, node in module_functions.items() if _holds_lane_patch_string(node)
    )
    flagged: list[str] = []
    for node in ast.walk(tree):
        if not _is_function(node) or not _calls_fleet_loop_without_lane_opener(node):
            continue
        if _holds_lane_patch_string(node) or (_plain_called_names(node) & patch_holding_helpers):
            flagged.append(node.name)
    return tuple(flagged)


def _late_bound_ports_call_count(tree: ast.AST) -> int:
    return sum(
        1
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id == "late_bound_ports")
            or (isinstance(node.func, ast.Attribute) and node.func.attr == "late_bound_ports")
        )
    )


def _live_late_bound_ports_call_sites() -> int:
    count = 0
    for path in source_files(SRC_ROOT):
        if "late_bound_ports" not in source_text(path):
            continue
        count += _late_bound_ports_call_count(parsed(path))
    return count


def _live_lane_patching_files() -> frozenset[str]:
    files: set[str] = set()
    for path in source_files(TESTS_ROOT):
        if not path.name.startswith("test_"):
            continue
        text = source_text(path)
        if "fleet_loop" not in text or "charlie_work.fleet_dispatch." not in text:
            continue
        if _lane_patching_functions(parsed(path)):
            files.add(path.relative_to(REPO_ROOT).as_posix())
    return frozenset(files)


def _unused_late_binding_host_imports() -> tuple[str, ...]:
    tree = parsed(SRC_ROOT / "fleet_dispatch.py")
    host_imports = {
        ("local_issues", "github_client_for"),
        ("workflow", "OrchestratorApp"),
    }
    bound: dict[str, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        for alias in node.names:
            if (node.module, alias.name) in host_imports:
                bound[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    used = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name) and node.id in bound}
    return tuple(sorted(label for binding, label in bound.items() if binding not in used))


def _fleet_loop_docstring() -> str:
    tree = parsed(SRC_ROOT / "fleet_dispatch.py")
    for node in tree.body:
        if _is_function(node) and node.name == "fleet_loop":
            return ast.get_docstring(node) or ""
    raise AssertionError("fleet_dispatch.fleet_loop not found")


def test_late_bound_ports_has_exactly_one_src_call_site() -> None:
    """Leaf name kept for the collect-only gate; covers late-binding residue."""
    assert _unused_late_binding_host_imports() == ()
    fleet_loop_docstring = _fleet_loop_docstring()
    assert "transitional late-bound" not in fleet_loop_docstring
    assert "``open_lane`` with ``REAL_LANE_PORTS``" in fleet_loop_docstring
    count = _live_late_bound_ports_call_sites()
    assert count == LATE_BOUND_CALL_SITES, (
        f"late_bound_ports call-site count is {count}, expected {LATE_BOUND_CALL_SITES}"
    )


def test_lane_patch_allowlist_matches_live_files_exactly() -> None:
    live = _live_lane_patching_files()
    assert live == LANE_PATCH_ALLOWLIST, (
        "lane-patching test-file set drifted; convert new files instead of adding them, "
        "and remove converted files from LANE_PATCH_ALLOWLIST.\n"
        f"unexpected: {sorted(live - LANE_PATCH_ALLOWLIST) or 'none'}\n"
        f"stale: {sorted(LANE_PATCH_ALLOWLIST - live) or 'none'}"
    )


def test_lane_patch_scan_positive_control() -> None:
    patched = parsed_source(
        """from unittest.mock import patch


@patch("charlie_work.fleet_dispatch.GitHub")
def test_lane():
    fleet_loop()
"""
    )
    converted = parsed_source(
        """from unittest.mock import patch


@patch("charlie_work.fleet_dispatch.GitHub")
def test_lane():
    fleet_loop(lane_opener=opener)
"""
    )

    assert _lane_patching_functions(patched) == ("test_lane",)
    assert _lane_patching_functions(converted) == ()


def test_lane_patch_scan_follows_a_module_level_patch_helper() -> None:
    tree = parsed_source(
        """from unittest.mock import patch


def _lane_stack():
    patch("charlie_work.fleet_dispatch.GitHub")


def test_lane():
    _lane_stack()
    fleet_loop()
"""
    )

    assert _lane_patching_functions(tree) == ("test_lane",)

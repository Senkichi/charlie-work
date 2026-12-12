"""AST guards for the shared adapter launch phases."""

from __future__ import annotations

import ast
from pathlib import Path

from _src_ast import parsed

from charlie_work import claude_code, devin_shell

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC = REPO_ROOT / "src" / "charlie_work"
REQUIRED_SCAN_FILES = {
    "adapter_launch/__init__.py",
    "adapter_launch/checkout.py",
    "launch_post_spawn.py",
}
ADAPTER_MODULES = {"claude_code", "devin_shell", "adapters", "workflow"}
WORKTREE_FUNCTIONS = {
    "create_worktree",
    "create_review_checkout",
    "remove_worktree",
    "remove_review_checkout",
}


def _scan_files() -> list[Path]:
    files = sorted((SRC / "adapter_launch").rglob("*.py")) + [SRC / "launch_post_spawn.py"]
    rels = {path.relative_to(SRC).as_posix() for path in files}
    assert REQUIRED_SCAN_FILES <= rels
    return files


def test_launch_phase_sources_never_wait_or_communicate() -> None:
    files = _scan_files()
    findings: list[str] = []
    for path in files:
        for node in ast.walk(parsed(path)):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"wait", "communicate"}
            ):
                findings.append(f"{path.relative_to(SRC)}:{node.lineno}")
    assert findings == []


def test_launch_phase_sources_never_emit_launch_failed() -> None:
    files = _scan_files()
    findings: list[str] = []
    for path in files:
        for node in ast.walk(parsed(path)):
            if (isinstance(node, ast.Name) and node.id == "emit_launch_failed") or (
                isinstance(node, ast.Attribute) and node.attr == "emit_launch_failed"
            ):
                findings.append(f"{path.relative_to(SRC)}:{node.lineno}")
    assert findings == []


def test_launch_phase_sources_import_no_adapter_module() -> None:
    files = _scan_files()
    findings: list[str] = []
    for path in files:
        for node in ast.walk(parsed(path)):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split(".")[-1] in ADAPTER_MODULES:
                        findings.append(f"{path.relative_to(SRC)}:{node.lineno}")
            elif isinstance(node, ast.ImportFrom):
                module_parts = (node.module or "").split(".")
                if module_parts[-1] in ADAPTER_MODULES or any(
                    alias.name in ADAPTER_MODULES for alias in node.names
                ):
                    findings.append(f"{path.relative_to(SRC)}:{node.lineno}")
    assert findings == []


def _worktree_function_imports(tree: ast.AST) -> set[str]:
    return {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
        if alias.name in WORKTREE_FUNCTIONS
    }


def test_worktree_functions_are_bound_in_one_place() -> None:
    imports_by_file = {
        path.relative_to(SRC).as_posix(): _worktree_function_imports(parsed(path))
        for path in _scan_files()
    }
    assert set(imports_by_file["adapter_launch/checkout.py"]) == WORKTREE_FUNCTIONS
    for rel, imported in imports_by_file.items():
        if rel != "adapter_launch/checkout.py":
            assert imported == set(), f"{rel} imports {sorted(imported)}"
    assert _worktree_function_imports(ast.parse("from ..worktree import create_worktree")) == {
        "create_worktree"
    }
    for module in (claude_code, devin_shell):
        for name in WORKTREE_FUNCTIONS:
            assert not hasattr(module, name)

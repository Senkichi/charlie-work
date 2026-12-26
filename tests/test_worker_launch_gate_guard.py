from __future__ import annotations

import ast
import inspect
from pathlib import Path

import charlie_work
import charlie_work.adapters as adapters
from charlie_work.host import RealWorkerLauncher
from charlie_work.worker_launch_gate import _launch_workers
from _src_ast import parsed, source_files, source_text

TARGET = adapters.dispatch_sessions.__name__
PACKAGE_ROOT = Path(charlie_work.__file__).resolve().parent


def _module_name(path: Path) -> str:
    rel = path.relative_to(PACKAGE_ROOT.parent).with_suffix("")
    return ".".join(rel.parts)


def _references(path: Path, target: str) -> list[tuple[str, str, int]]:
    tree = parsed(path)
    module = _module_name(path)
    found: list[tuple[str, str, int]] = []

    def visit(node: ast.AST, scope: list[str]) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            scope = [*scope, node.name]
        hit = (
            (isinstance(node, ast.Name) and node.id == target)
            or (isinstance(node, ast.Attribute) and node.attr == target)
            or (isinstance(node, ast.Constant) and node.value == target)
            or (
                isinstance(node, (ast.Import, ast.ImportFrom))
                and any(a.name.rsplit(".", 1)[-1] == target for a in node.names)
            )
        )
        if hit:
            found.append((module, ".".join(scope) or "<module>", node.lineno))
        for child in ast.iter_child_nodes(node):
            visit(child, scope)

    visit(tree, [])
    return found


def _attribute_reaches(path: Path, attr: str) -> list[tuple[str, str, int]]:
    tree = parsed(path)
    module = _module_name(path)
    found: list[tuple[str, str, int]] = []

    def visit(node: ast.AST, scope: list[str]) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            scope = [*scope, node.name]
        if (isinstance(node, ast.Attribute) and node.attr == attr) or (
            isinstance(node, ast.Constant) and node.value == attr
        ):
            found.append((module, ".".join(scope) or "<module>", node.lineno))
        for child in ast.iter_child_nodes(node):
            visit(child, scope)

    visit(tree, [])
    return found


def _all_references(target: str) -> list[tuple[str, str, int]]:
    refs: list[tuple[str, str, int]] = []
    for path in source_files(PACKAGE_ROOT):
        if target not in source_text(path):
            continue
        refs.extend(_references(path, target))
    return refs


def _all_attribute_reaches(attr: str) -> list[tuple[str, str, int]]:
    refs: list[tuple[str, str, int]] = []
    for path in source_files(PACKAGE_ROOT):
        if attr not in source_text(path):
            continue
        refs.extend(_attribute_reaches(path, attr))
    return refs


def _allowed() -> set[tuple[str, str]]:
    allowed = {(_launch_workers.__module__, _launch_workers.__qualname__)}
    real_launch = RealWorkerLauncher.launch
    allowed.add((inspect.getmodule(real_launch).__name__, real_launch.__qualname__))
    return allowed


def test_scan_sees_the_known_launch_point() -> None:
    scopes = {(module, scope) for module, scope, _line in _all_references(TARGET)}
    real_launch = RealWorkerLauncher.launch
    assert (inspect.getmodule(real_launch).__name__, real_launch.__qualname__) in scopes
    assert inspect.getmodule(adapters.dispatch_sessions) is adapters


def test_only_launch_workers_references_dispatch_sessions() -> None:
    allowed = _allowed()
    offenders = [
        f"{module}:{line} in {scope}"
        for module, scope, line in _all_references(TARGET)
        if (module, scope) not in allowed
    ]
    assert not offenders, (
        f"direct {TARGET} reference(s) bypass the worker launch permit "
        "(issue #2041) -- launch through worker_launch_gate._launch_workers "
        "with a permit from issue_worker_launch_permit instead:\n  " + "\n  ".join(offenders)
    )


def test_only_launch_workers_touches_the_worker_launch_port() -> None:
    allowed = {(_launch_workers.__module__, _launch_workers.__qualname__)}
    reaches = _all_attribute_reaches("worker_launch")
    assert (_launch_workers.__module__, _launch_workers.__qualname__) in {
        (module, scope) for module, scope, _line in reaches
    }
    offenders = [
        f"{module}:{line} in {scope}"
        for module, scope, line in reaches
        if (module, scope) not in allowed
    ]
    assert not offenders, (
        "worker_launch port reference(s) bypass the worker launch permit "
        "(issues #2041, #2229) -- launch through "
        "worker_launch_gate._launch_workers instead:\n  " + "\n  ".join(offenders)
    )

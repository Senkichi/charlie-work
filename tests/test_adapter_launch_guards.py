"""AST guards for the shared adapter launch phases."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest
from _src_ast import parsed, source_text

from charlie_work import adapter_fate_profile, claude_code, devin_shell
from charlie_work.adapter_launch import spawn_ops_for

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC = REPO_ROOT / "src" / "charlie_work"
REQUIRED_SCAN_FILES = {
    "adapter_launch/__init__.py",
    "adapter_launch/checkout.py",
    "adapter_launch/spawned.py",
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


def _function_tree(module_name: str, function_name: str) -> ast.FunctionDef:
    tree = parsed(SRC / f"{module_name}.py")
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == function_name:
            return node
    raise AssertionError(f"{module_name}.{function_name} not found")


def _called_names(tree: ast.AST) -> list[str]:
    names: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name):
            names.append(node.func.id)
        elif isinstance(node.func, ast.Attribute):
            names.append(node.func.attr)
    return names


@pytest.mark.parametrize(
    ("module_name", "function_name"),
    [
        pytest.param("claude_code", "launch_claude_worker", id="launch_claude_worker"),
        pytest.param("devin_shell", "launch_devin_session", id="launch_devin_session"),
        pytest.param(
            "devin_review_resume", "resume_exec_rejected_review", id="resume_exec_rejected_review"
        ),
    ],
)
def test_post_spawn_tail_goes_through_complete_launch(
    module_name: str, function_name: str
) -> None:
    calls = _called_names(_function_tree(module_name, function_name))
    assert calls.count("complete_launch") == 1
    for direct in ("write_worktree_marker", "start_watcher_best_effort", "abort_spawned_worker"):
        assert direct not in calls


@pytest.mark.parametrize("kind", ["devin", "claude-code", "api", "opencode"])
def test_spawn_ops_resolve_for_every_sidecar_kind(tmp_path: Path, kind: str) -> None:
    ops = spawn_ops_for(kind, tmp_path, 7)

    assert callable(ops.process_start_time)
    assert callable(ops.start_watcher)
    assert callable(ops.write_marker)
    assert callable(ops.write_sidecar)
    profile = adapter_fate_profile.profile_for(kind)
    assert profile is not None and profile.sidecar is not None
    payload = {"issue_number": 7, "kind": kind}
    ops.write_sidecar(payload)
    path = profile.sidecar.path(tmp_path, 7)
    assert json.loads(path.read_text(encoding="utf-8")) == payload


@pytest.mark.parametrize("kind", ["command", "manual", "bogus"])
def test_spawn_ops_refuse_a_kind_without_sidecar(tmp_path: Path, kind: str) -> None:
    with pytest.raises(ValueError, match=f"no Sidecar access for view kind {kind!r}"):
        spawn_ops_for(kind, tmp_path, 7)


_TAIL_PATCH_MODULES = frozenset({"claude_code", "devin_shell", "devin_review_resume"})
_TAIL_PATCH_NAMES = frozenset(
    {
        "start_terminal_status_watcher",
        "maybe_start_terminal_status_watcher",
        "_get_process_start_time",
        "write_worktree_marker",
    }
)


def _expr_dotted(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _expr_dotted(node.value)
        return f"{base}.{node.attr}" if base else None
    return None


def _direct_adapter_refs(node: ast.AST) -> set[str]:
    dotted = _expr_dotted(node)
    if not dotted:
        return set()
    parts = dotted.split(".")
    if parts[-1] in _TAIL_PATCH_MODULES:
        return {parts[-1]}
    return set()


def _adapter_refs_in_expr(node: ast.AST) -> set[str]:
    refs: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, (ast.Name, ast.Attribute)):
            refs.update(_direct_adapter_refs(child))
        elif isinstance(child, ast.Constant) and isinstance(child.value, str):
            parts = child.value.split(".")
            if len(parts) >= 2 and parts[-2] in _TAIL_PATCH_MODULES:
                refs.add(parts[-2])
    return refs


def _module_variables(tree: ast.AST) -> dict[str, set[str]]:
    variables: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        refs = _adapter_refs_in_expr(node.value)
        if not refs:
            continue
        for target in node.targets:
            if isinstance(target, ast.Name):
                variables.setdefault(target.id, set()).update(refs)
    for name in _TAIL_PATCH_MODULES:
        variables[name] = {name}
    return variables


def _object_adapter_refs(node: ast.AST, variables: dict[str, set[str]]) -> set[str]:
    refs = _direct_adapter_refs(node)
    if isinstance(node, ast.Name):
        refs.update(variables.get(node.id, set()))
    return refs


def _forbidden_tail_target(module_name: str, attr: str) -> bool:
    return attr in _TAIL_PATCH_NAMES or (
        module_name == "devin_review_resume" and attr == "_write_json"
    )


def _dotted_tail_target(target: str) -> tuple[str, str] | None:
    parts = target.split(".")
    if len(parts) < 2:
        return None
    module_name, attr = parts[-2], parts[-1]
    if module_name in _TAIL_PATCH_MODULES and _forbidden_tail_target(module_name, attr):
        return module_name, attr
    return None


def _tail_patch_findings(tree: ast.AST) -> list[int]:
    variables = _module_variables(tree)
    findings: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        call_name = _expr_dotted(node.func) or ""
        is_patch_object = call_name.endswith("patch.object")
        is_patch = not is_patch_object and call_name.split(".")[-1] == "patch"
        is_setattr = call_name == "setattr" or call_name.endswith(".setattr")
        if is_patch and node.args and isinstance(node.args[0], ast.Constant):
            if isinstance(node.args[0].value, str) and _dotted_tail_target(node.args[0].value):
                findings.append(node.lineno)
        elif (is_setattr or is_patch_object) and len(node.args) >= 2:
            first, second = node.args[0], node.args[1]
            if (
                is_setattr
                and isinstance(first, ast.Constant)
                and isinstance(first.value, str)
                and _dotted_tail_target(first.value)
            ):
                findings.append(node.lineno)
                continue
            if not isinstance(second, ast.Constant) or not isinstance(second.value, str):
                continue
            attr = second.value
            if any(
                _forbidden_tail_target(module_name, attr)
                for module_name in _object_adapter_refs(first, variables)
            ):
                findings.append(node.lineno)
    return findings


def _can_name_a_tail_module(path: Path) -> bool:
    """Whether ``path`` can spell a patch target this census resolves."""
    source = source_text(path)
    return any(module in source for module in _TAIL_PATCH_MODULES)


def _tail_patch_findings_in_tests() -> list[str]:
    tests_dir = REPO_ROOT / "tests"
    findings: list[str] = []
    for path in sorted(tests_dir.glob("*.py")):
        if path.name == Path(__file__).name or not _can_name_a_tail_module(path):
            continue
        findings.extend(f"{path.name}:{line}" for line in _tail_patch_findings(parsed(path)))
    return findings


def test_no_test_patches_tail_names_on_adapter_modules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_parsed = parsed
    parse_calls: list[Path] = []

    def counting_parsed(path: Path) -> ast.Module:
        parse_calls.append(path)
        return real_parsed(path)

    monkeypatch.setattr("test_adapter_launch_guards.parsed", counting_parsed)
    findings = _tail_patch_findings_in_tests()

    assert findings == []
    assert parse_calls, "the prefilter excluded every file -- the scan is vacuous"
    assert all(
        any(module in path.read_text(encoding="utf-8") for module in _TAIL_PATCH_MODULES)
        for path in parse_calls
    )
    positive_control = ast.parse(
        "def check(monkeypatch, patch):\n"
        "    module = claude_code\n"
        "    monkeypatch.setattr(claude_code, 'start_terminal_status_watcher', fake)\n"
        "    monkeypatch.setattr(module, '_get_process_start_time', fake)\n"
        "    monkeypatch.setattr('charlie_work.devin_review_resume.write_worktree_marker', fake)\n"
        "    patch.object(devin_review_resume, '_write_json', fake)\n"
    )
    assert len(_tail_patch_findings(positive_control)) == 4

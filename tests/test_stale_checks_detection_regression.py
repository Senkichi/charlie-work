from __future__ import annotations

import ast
import inspect
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

from charlie_work.config import AutoMergeConfig, OrchestratorConfig
from charlie_work.janitor import JanitorVerdict
from charlie_work.paths import runtime_paths
from charlie_work.workflow import OrchestratorApp

from _fakes_github import FakeGitHub
from _src_ast import parsed, source_files, source_text

_SRC_ROOT = Path(__file__).resolve().parent.parent / "src" / "charlie_work"


class _FakeGitHubWithRuns(FakeGitHub):
    def __init__(self, runs: list[dict[str, Any]] | None) -> None:
        super().__init__()
        self._runs = runs

    def workflow_runs_for_head(self, head_sha: str) -> list[dict[str, Any]] | None:
        return self._runs


def _app(tmp_path: Path, *, runs: list[dict[str, Any]] | None) -> OrchestratorApp:
    auto_merge = AutoMergeConfig(
        required_checks=("Tests passed",),
        enabled=True,
        ci_run_never_created_grace_minutes=5,
    )
    config = OrchestratorConfig(auto_merge=auto_merge)
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = _FakeGitHubWithRuns(runs)
    return OrchestratorApp(tmp_path, paths, config, fake_gh)


def _stale_pr(head_sha: str = "abc123abc123") -> dict[str, Any]:
    stale_updated_at = (
        (datetime.now(UTC) - timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
    )
    return {"headRefOid": head_sha, "updatedAt": stale_updated_at}


def _missing_checks_verdict(missing: tuple[str, ...] = ("Tests passed",)) -> JanitorVerdict:
    return JanitorVerdict(
        ok=False,
        failures=("Required check(s) missing: Tests passed",),
        warnings=(),
        missing_required_checks=missing,
    )


def test_zero_actions_runs_ever_created_triggers(tmp_path: Path) -> None:
    app = _app(tmp_path, runs=[])
    pr = _stale_pr()
    verdict = _missing_checks_verdict()

    result = app._detect_ci_run_never_created(pr, verdict, known_head=None)

    assert result == "abc123abc123"


def test_required_checks_failed_not_missing_does_not_trigger(tmp_path: Path) -> None:
    app = _app(tmp_path, runs=None)
    pr = _stale_pr()
    verdict = JanitorVerdict(
        ok=False,
        failures=("Required check(s) failed: Tests passed",),
        warnings=(),
        failed_required_checks=("Tests passed",),
        missing_required_checks=(),
    )

    result = app._detect_ci_run_never_created(pr, verdict, known_head=None)

    assert result is None


def test_runs_pending_not_missing_does_not_trigger(tmp_path: Path) -> None:
    app = _app(tmp_path, runs=[{"id": 1, "status": "queued"}])
    pr = _stale_pr()
    verdict = _missing_checks_verdict()

    result = app._detect_ci_run_never_created(pr, verdict, known_head=None)

    assert result is None


def _guard_member_modules() -> tuple[ModuleType, ...]:
    modules: list[ModuleType] = []
    for member in (
        OrchestratorApp._attempt_stale_checks_retrigger,
        OrchestratorApp._detect_ci_absence,
    ):
        module = inspect.getmodule(member)
        assert module is not None, f"could not locate module for {member!r}"
        if module not in modules:
            modules.append(module)
    return tuple(modules)


def _build_parent_map(tree: ast.AST) -> dict[int, ast.AST]:
    parents: dict[int, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[id(child)] = node
    return parents


def _enclosing_function_name(node: ast.AST, parents: dict[int, ast.AST]) -> str | None:
    current = parents.get(id(node))
    while current is not None:
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return current.name
        current = parents.get(id(current))
    return None


def test_stale_checks_grace_minutes_never_referenced_inside_the_detector() -> None:
    referencing_functions: set[str | None] = set()
    total_references = 0
    for module in _guard_member_modules():
        source = inspect.getsource(module)
        tree = ast.parse(source, filename=getattr(module, "__file__", module.__name__))
        parents = _build_parent_map(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "stale_checks_grace_minutes":
                total_references += 1
                referencing_functions.add(_enclosing_function_name(node, parents))

    assert total_references > 0, (
        "expected at least one reference to stale_checks_grace_minutes in the "
        "retrigger's module (the retrigger-wait logic) -- scan found none, "
        "which means this test isn't actually exercising the field"
    )
    assert "_detect_ci_absence" not in referencing_functions
    assert referencing_functions == {"_attempt_stale_checks_retrigger"}


def test_exactly_one_workflow_runs_for_head_call_site_and_it_is_inside_the_detector() -> None:
    call_sites: list[tuple[str, str | None]] = []
    for module in _guard_member_modules():
        module_file = getattr(module, "__file__", None)
        assert module_file is not None, f"could not locate source file for {module!r}"
        tree = ast.parse(inspect.getsource(module), filename=module_file)
        parents = _build_parent_map(tree)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "workflow_runs_for_head"
            ):
                enclosing = _enclosing_function_name(node, parents)
                call_sites.append((Path(module_file).name, enclosing))

    assert call_sites == [("reap_dispatch.py", "_detect_ci_absence")], (
        f"expected exactly one workflow_runs_for_head call site across the "
        f"stale-checks guard modules, inside _detect_ci_absence; "
        f"found {call_sites!r}"
    )


def test_workflow_runs_for_head_call_sites_are_the_registered_ones() -> None:
    call_sites: list[tuple[str, str | None]] = []
    for py_file in source_files(_SRC_ROOT):
        if "workflow_runs_for_head" not in source_text(py_file):
            continue
        tree = parsed(py_file)
        parents = _build_parent_map(tree)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "workflow_runs_for_head"
            ):
                enclosing = _enclosing_function_name(node, parents)
                call_sites.append((py_file.name, enclosing))

    assert call_sites == [
        ("collect_gate_exemption_rerun.py", "prepare_collect_gate_exemption_rerun"),
        ("misc_checks.py", "_drive_infra_rerun_or_escalate"),
        ("reap_dispatch.py", "_detect_ci_absence"),
        ("post_merge_attribution_scan.py", "probe_merged_main_ci"),
    ], f"unexpected workflow_runs_for_head call site(s); found {call_sites!r}"

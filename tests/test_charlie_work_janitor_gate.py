from __future__ import annotations

import dataclasses
from pathlib import Path
import pytest
from _src_ast import parsed
from _dispatch_fixtures import _fail_if_launched
from _fakes_github import FakeGitHubWithMissingRequired
from _review_fixtures import _required_checks_config
from charlie_work.config import ReviewDispatchConfig
from charlie_work.instrumentation import query_events
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state
from charlie_work.workflow import OrchestratorApp
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401


def test_co_occurring_ci_red_branch_stays_inside_janitor_ok_gate() -> None:
    import ast

    src_path = Path(__file__).parents[1] / "src" / "charlie_work" / "workflow.py"
    tree = parsed(src_path)

    review_fn = None
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "review":
            review_fn = node
            break
    assert review_fn is not None, "could not find review() -- a rename invalidated this probe"

    def is_outer_gate(stmt: ast.AST) -> bool:
        if not isinstance(stmt, ast.If):
            return False
        test = stmt.test
        return (
            isinstance(test, ast.UnaryOp)
            and isinstance(test.op, ast.Not)
            and isinstance(test.operand, ast.Attribute)
            and test.operand.attr == "ok"
            and isinstance(test.operand.value, ast.Name)
            and test.operand.value.id == "verdict"
        )

    outer_gates = [stmt for stmt in ast.walk(review_fn) if is_outer_gate(stmt)]
    assert len(outer_gates) == 1, (
        "expected exactly one `if not verdict.ok:` gate (no additional and/or "
        f"operand) in review(), found {len(outer_gates)} -- a rewrite changed "
        "the outer janitor-blocked gate's shape"
    )
    outer_gate = outer_gates[0]

    def has_co_occurring_guard(stmt: ast.AST) -> bool:
        if not isinstance(stmt, ast.If):
            return False
        names = {n.id for n in ast.walk(stmt.test) if isinstance(n, ast.Name)}
        return "is_co_occurring_check_failure_block" in names

    co_occurring_ifs = [stmt for stmt in ast.walk(review_fn) if has_co_occurring_guard(stmt)]
    assert len(co_occurring_ifs) == 1, (
        "expected exactly one `is_co_occurring_check_failure_block` guard in "
        f"review(), found {len(co_occurring_ifs)} -- a rename/duplication invalidated this probe"
    )
    co_occurring_if = co_occurring_ifs[0]

    nested_inside_outer_gate = any(
        stmt is co_occurring_if for stmt in ast.walk(outer_gate) if stmt is not outer_gate
    )
    assert nested_inside_outer_gate, (
        "the co-occurring CI-red branch must stay lexically nested inside "
        "`if not verdict.ok:`, not hoisted into the outer gate's own condition "
        "(e.g. `if not verdict.ok and not is_co_occurring_check_failure_block:`) "
        "or moved to be a sibling of it -- either change skips the fail-safe "
        "janitor_blocked default and is the one refactor mistake that makes "
        "launch_claude_worker reachable on red CI (confirmed by hand-mutation, "
        "see this test's docstring)"
    )


def test_scope_fence_no_verdict_source_added() -> None:
    from charlie_work.janitor import JanitorVerdict

    janitor_verdict_fields = {f.name for f in dataclasses.fields(JanitorVerdict)}
    assert "verdict_source" not in janitor_verdict_fields


def test_missing_checks_only_pr_falls_through_to_janitor_blocked_unchanged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = dataclasses.replace(
        _required_checks_config(), review_dispatch=ReviewDispatchConfig(enabled=True)
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithMissingRequired()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    launched = _fail_if_launched(monkeypatch)

    result = app.review(456)

    assert result.ok is False
    state = load_state(paths.state_file)
    pr_state = state["prs"]["456"]
    assert pr_state["status"] == "janitor_blocked"
    assert pr_state["is_missing_checks_only_block"] is True
    assert "decision" not in pr_state
    assert query_events(paths.state_file, kind="review_dispatch_skipped_ci_red") == []

    dispatch_result = app.dispatch_reviews()
    assert dispatch_result.ok is True
    assert dispatch_result.data["launched_count"] == 0
    assert dispatch_result.data["selected_count"] == 0
    assert launched == []

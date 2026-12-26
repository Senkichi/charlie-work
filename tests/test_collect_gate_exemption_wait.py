from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from _fakes_github import FakeGitHubWithChecks
from _review_fixtures import _required_checks_config
from _rework_dispatch_fixtures import _wg
from charlie_work.collect_only_gate import COLLECT_ONLY_GATE_CHECK_NAME
from charlie_work.command_result import CommandResult
from charlie_work.config import AutoMergeConfig, OrchestratorConfig
from charlie_work.instrumentation import query_events
from charlie_work.operator_gated_route import COLLECT_GATE_EXEMPTION_NEEDED_ESCALATION_REASON
from charlie_work.orphaned_worker_no_op_drain import NoOpReworkRoute, drain_no_op_rework_routes
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state
from charlie_work.workflow import OrchestratorApp

_DIFF = "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
_REQUIRED = (COLLECT_ONLY_GATE_CHECK_NAME, "Tests")
_GATE_FAILED = {"name": COLLECT_ONLY_GATE_CHECK_NAME, "state": "FAILURE"}
_SHARD_IN_PROGRESS = {"name": "Tests (shard 1)", "state": "IN_PROGRESS"}


def _config() -> OrchestratorConfig:
    base = _required_checks_config()
    auto_merge = dataclasses.replace(base.auto_merge, required_checks=_REQUIRED)
    return dataclasses.replace(base, auto_merge=auto_merge)


def _review_app(
    tmp_path: Path,
    *,
    checks: list[dict[str, Any]],
    issue_body: str | None = None,
) -> tuple[OrchestratorApp, FakeGitHubWithChecks, Any, OrchestratorConfig]:
    config = _config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithChecks(checks=list(checks))
    fake_gh.issues[0]["labels"] = []
    fake_gh.issues[0]["body"] = issue_body or (
        f"This PR intentionally retires tests and needs {config.labels.collect_gate_exempt}."
    )
    fake_gh.diffs[456] = _DIFF
    return OrchestratorApp(tmp_path, paths, config, fake_gh), fake_gh, paths, config


def _missing_tests_checks() -> list[dict[str, Any]]:
    return [dict(_GATE_FAILED), dict(_SHARD_IN_PROGRESS)]


def _assert_no_verdict_label_or_rework(paths, fake_gh) -> None:
    state = load_state(paths.state_file)
    pr_state = state["prs"].get("456", {})
    issue_state = state["issues"].get("123", {})
    assert "decision" not in pr_state
    assert issue_state.get("status") not in {"rework_requested", "escalated"}
    assert fake_gh.labels_added == []
    assert fake_gh.labels_removed == []
    assert fake_gh.pr_labels_added == []
    assert not (paths.prs / "pr-456" / "rework-prompt.md").exists()
    assert not (paths.prs / "pr-456" / "review-decision.json").exists()
    assert query_events(paths.state_file, kind="review_dispatch_skipped_ci_red") == []
    assert query_events(paths.state_file, kind="review_dispatch_escalated") == []


def _assert_waited(result, paths, fake_gh) -> None:
    assert result.ok is False
    assert result.data["collect_gate_exemption_wait"] is True
    _assert_no_verdict_label_or_rework(paths, fake_gh)


def _assert_reworked(paths, fake_gh, config) -> None:
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert state["prs"]["456"]["decision"] == "request_changes"
    assert (123, config.labels.needs_rework) in fake_gh.labels_added
    assert (123, config.labels.operator_queue) not in fake_gh.labels_added
    assert (paths.prs / "pr-456" / "rework-prompt.md").exists()


@pytest.mark.parametrize("active_state", ["IN_PROGRESS", "QUEUED"])
def test_missing_tests_with_an_active_shard_waits(tmp_path: Path, active_state: str) -> None:
    checks = [dict(_GATE_FAILED), {**_SHARD_IN_PROGRESS, "state": active_state}]
    app, fake_gh, paths, config = _review_app(tmp_path, checks=checks)

    result = app.review(456)

    _assert_waited(result, paths, fake_gh)


def test_pending_tests_waits(tmp_path: Path) -> None:
    checks = [dict(_GATE_FAILED), {"name": "Tests", "state": "IN_PROGRESS"}]
    app, fake_gh, paths, config = _review_app(tmp_path, checks=checks)

    result = app.review(456)

    _assert_waited(result, paths, fake_gh)


def test_pending_state_tests_waits(tmp_path: Path) -> None:
    checks = [dict(_GATE_FAILED), {"name": "Tests", "state": "PENDING"}]
    app, fake_gh, paths, config = _review_app(tmp_path, checks=checks)

    result = app.review(456)

    _assert_waited(result, paths, fake_gh)


def test_waited_pr_parks_once_tests_pass(tmp_path: Path) -> None:
    app, fake_gh, paths, config = _review_app(tmp_path, checks=_missing_tests_checks())
    first = app.review(456)
    _assert_waited(first, paths, fake_gh)
    fake_gh.checks = [dict(_GATE_FAILED), {"name": "Tests", "state": "SUCCESS"}]

    result = app.review(456)

    assert result.ok is False
    assert result.data["collect_gate_exemption_needed"] is True
    assert result.data["collect_gate_exemption_wait"] is not True
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert state["issues"]["123"]["reason_class"] == "mechanical"
    assert state["issues"]["123"]["escalation_reason"] == (
        COLLECT_GATE_EXEMPTION_NEEDED_ESCALATION_REASON
    )
    assert state["prs"]["456"]["status"] == "escalated"
    assert state["prs"]["456"].get("decision") != "request_changes"
    assert (123, config.labels.operator_queue) in fake_gh.labels_added
    assert (123, config.labels.needs_rework) not in fake_gh.labels_added
    (event,) = query_events(paths.state_file, kind="review_dispatch_escalated")
    assert event["payload"]["reason"] == COLLECT_GATE_EXEMPTION_NEEDED_ESCALATION_REASON


def test_waited_pr_reworks_once_tests_fail(tmp_path: Path) -> None:
    app, fake_gh, paths, config = _review_app(tmp_path, checks=_missing_tests_checks())
    first = app.review(456)
    _assert_waited(first, paths, fake_gh)
    fake_gh.checks = [dict(_GATE_FAILED), {"name": "Tests", "state": "FAILURE"}]

    result = app.review(456)

    assert result.ok is True
    _assert_reworked(paths, fake_gh, config)


def test_missing_tests_without_a_queued_or_in_progress_run_uses_the_existing_path(
    tmp_path: Path,
) -> None:
    app, fake_gh, paths, config = _review_app(tmp_path, checks=[dict(_GATE_FAILED)])

    result = app.review(456)

    assert result.ok is True
    _assert_reworked(paths, fake_gh, config)


def test_missing_tests_on_an_issue_not_naming_the_label_reworks(tmp_path: Path) -> None:
    app, fake_gh, paths, config = _review_app(
        tmp_path,
        checks=_missing_tests_checks(),
        issue_body="This PR accidentally lost a collected test.",
    )

    result = app.review(456)

    assert result.ok is True
    _assert_reworked(paths, fake_gh, config)


def test_missing_tests_with_a_body_failure_uses_the_existing_path(tmp_path: Path) -> None:
    app, fake_gh, paths, config = _review_app(tmp_path, checks=_missing_tests_checks())
    fake_gh.prs[0]["body"] = "Closes #123"

    result = app.review(456)

    assert result.ok is True
    _assert_reworked(paths, fake_gh, config)


@pytest.mark.parametrize(
    "checks",
    [
        pytest.param(_missing_tests_checks(), id="missing-tests-active-shard"),
        pytest.param(
            [dict(_GATE_FAILED), {"name": "Tests", "state": "PENDING"}],
            id="pending-state-tests",
        ),
    ],
)
def test_no_op_lane_waits_while_tests_are_unsettled(
    tmp_path: Path, checks: list[dict[str, Any]]
) -> None:
    config = OrchestratorConfig(auto_merge=AutoMergeConfig(required_checks=_REQUIRED))
    state_file = tmp_path / "state.json"
    state = load_state(state_file)
    dispatched_at = (datetime.now(UTC) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    state["issues"]["207"] = {"status": "dispatched", "dispatched_at": dispatched_at}
    save_state(state_file, state)
    label = config.labels.collect_gate_exempt
    gh = FakeGitHubWithChecks(checks=list(checks))
    gh.issues = [
        {
            "number": 207,
            "title": "Retire tests",
            "url": "https://example.test/issues/207",
            "body": f"This PR intentionally retires tests and needs {label}.",
            "labels": [],
            "state": "OPEN",
        }
    ]
    gh.prs = [
        {
            "number": 100,
            "title": "fix: retire tests",
            "url": "https://example.test/pull/100",
            "headRefName": "agent/issue-207",
            "headRefOid": "abc123",
            "body": "Closes #207",
            "labels": [],
            "state": "OPEN",
        }
    ]
    record_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def record_review(*args: Any, **kwargs: Any) -> CommandResult:
        record_calls.append((args, kwargs))
        return CommandResult(True, "recorded", {})

    drain_no_op_rework_routes(
        [NoOpReworkRoute(207, 100, "abc123", "dead_worker_clean_exit_no_op", "agent/issue-207")],
        gh=gh,
        config=config,
        state_file=state_file,
        write_gate=_wg(state_file),
        sessions_dir=tmp_path,
        repo_root=tmp_path,
        worktrees_dir=None,
        review_callback=None,
        record_review_callback=record_review,
        enrich_checks_callback=None,
    )

    entry = load_state(state_file)["issues"]["207"]
    assert entry["status"] == "dispatched"
    assert record_calls == []
    assert (207, config.labels.operator_queue) not in gh.labels_added
    assert (207, config.labels.needs_rework) not in gh.labels_added
    assert entry.get("escalation_reason") != COLLECT_GATE_EXEMPTION_NEEDED_ESCALATION_REASON

"""One-snapshot-per-round drift detection tests (issue #3528)."""

from __future__ import annotations

import dataclasses
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from _reconcile_fixtures import (
    _AVIATOR_FAILURE_OUTPUT,
    FakeGitHub,
    _aviator_check_run,
    _issue,
    _passing_check_run,
    _pr,
)

from charlie_work.config import OrchestratorConfig
from charlie_work.reconcile import (
    detect_all_drift,
    detect_aviator_stale_blocked,
    detect_drift,
    detect_mergequeue_not_approved,
    detect_mergequeue_wedged,
    gather_drift_snapshot,
)
from charlie_work.state import empty_state


def _snapshot_config() -> OrchestratorConfig:
    base = OrchestratorConfig()
    return replace(
        base,
        auto_merge=replace(
            base.auto_merge,
            mergequeue_label="mergequeue",
            mergequeue_wedge_hours=24.0,
        ),
    )


def _snapshot_fixture() -> tuple[OrchestratorConfig, FakeGitHub, dict[str, Any]]:
    config = _snapshot_config()
    mergequeue_label = config.auto_merge.mergequeue_label
    assert mergequeue_label is not None
    blocked_pr = {
        **_pr(106, "OPEN", head_ref="agent/issue-16-x"),
        "headRefOid": "sha-106",
        "labels": [{"name": "blocked"}, {"name": mergequeue_label}],
    }
    unblocked_pr = {
        **_pr(107, "OPEN", head_ref="agent/issue-17-x"),
        "headRefOid": "sha-107",
    }
    issues = [
        _issue(16, [config.labels.in_progress]),
        _issue(17, [config.labels.in_progress]),
    ]
    gh = FakeGitHub(prs=[blocked_pr, unblocked_pr], issues=issues)
    failing_tests_run = _passing_check_run("Tests passed", run_id=2)
    failing_tests_run["conclusion"] = "failure"
    gh.check_runs_by_sha["sha-106"] = [
        _aviator_check_run("failure", _AVIATOR_FAILURE_OUTPUT, run_id=1),
        failing_tests_run,
    ]
    return config, gh, empty_state()


def _api_calls(gh: FakeGitHub, endpoint: str) -> list[list[str]]:
    return [
        call for call in gh.run_calls if len(call) > 1 and call[0] == "api" and endpoint in call[1]
    ]


def test_detect_all_drift_walks_pr_and_issue_lists_once(tmp_path: Path) -> None:
    config, gh, state = _snapshot_fixture()

    detect_all_drift(gh, state, config, repo_root=tmp_path, now=datetime.now(UTC))

    pulls = _api_calls(gh, "pulls?state=all")
    issues = _api_calls(gh, "issues?state=all")
    assert len(pulls) == 1
    assert "page=1" in pulls[0][1]
    assert len(issues) == 1
    assert "page=1" in issues[0][1]


def test_detect_all_drift_equals_the_four_detectors_in_order(tmp_path: Path) -> None:
    config, gh, state = _snapshot_fixture()
    _config, direct_gh, direct_state = _snapshot_fixture()
    now = datetime.now(UTC)

    combined = detect_all_drift(
        gh,
        state,
        config,
        repo_root=tmp_path,
        now=now,
    )
    expected = (
        detect_drift(gh=direct_gh, state=direct_state, config=config, repo_root=tmp_path, now=now)
        + detect_aviator_stale_blocked(
            direct_gh,
            config,
            repo_root=tmp_path,
            state=direct_state,
        )
        + detect_mergequeue_not_approved(direct_gh, config, repo_root=tmp_path)
        + detect_mergequeue_wedged(
            direct_gh,
            config,
            direct_state,
            repo_root=tmp_path,
            now=now,
        )
    )

    assert combined == expected


def test_detectors_given_a_snapshot_make_no_list_call(tmp_path: Path) -> None:
    config, gh, state = _snapshot_fixture()
    snapshot = gather_drift_snapshot(
        gh,
        config,
        repo_root=tmp_path,
        now=datetime.now(UTC),
    )
    gh.run_calls.clear()

    detect_drift(gh, state, config, repo_root=tmp_path, snapshot=snapshot)
    detect_aviator_stale_blocked(gh, config, repo_root=tmp_path, state=state, snapshot=snapshot)
    detect_mergequeue_not_approved(gh, config, repo_root=tmp_path, snapshot=snapshot)
    detect_mergequeue_wedged(gh, config, state, repo_root=tmp_path, snapshot=snapshot)

    assert _api_calls(gh, "pulls?state=all") == []
    assert _api_calls(gh, "issues?state=all") == []


def test_gather_reads_check_runs_once_per_blocked_head(tmp_path: Path) -> None:
    config, gh, state = _snapshot_fixture()

    detect_all_drift(gh, state, config, repo_root=tmp_path, now=datetime.now(UTC))

    assert gh.commit_check_runs_calls == ["sha-106"]


class _NonPublishingGitHub(FakeGitHub):
    publishes_pull_requests = False

    def __init__(self, *, issues: list[dict[str, Any]]) -> None:
        super().__init__(prs=[], issues=issues)
        self.issue_list_states: list[Any] = []

    def issue_list(self, labels: Any = None, state: Any = None) -> list[dict[str, Any]]:
        self.issue_list_states.append(state)
        return list(self._issues)


def test_gather_on_a_backend_without_pull_requests() -> None:
    config = _snapshot_config()
    issues = [_issue(16, [config.labels.in_progress])]
    gh = _NonPublishingGitHub(issues=issues)

    snapshot = gather_drift_snapshot(gh, config, now=datetime.now(UTC))

    assert snapshot.prs == ()
    assert snapshot.issues == tuple(issues)
    assert dict(snapshot.check_runs_by_head) == {}
    assert gh.run_calls == []
    assert gh.issue_list_states == ["all"]


def test_drift_snapshot_is_frozen(tmp_path: Path) -> None:
    config, gh, _state = _snapshot_fixture()
    snapshot = gather_drift_snapshot(
        gh,
        config,
        repo_root=tmp_path,
        now=datetime.now(UTC),
    )

    with pytest.raises(dataclasses.FrozenInstanceError):
        snapshot.prs = ()

"""The Local path honours review_dispatch.max_local_review_processes."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from _local_lane_fixtures import (
    _git,
    _init_repo,
    _local_config,
    _make_branch,
    _parked_issue,
)
from _review_fixtures import _fake_claude_worker_record
from charlie_work.host.fakes import FakeSessionCounter
from charlie_work.local_issues import LocalFileGitHub
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state, state_lock, utc_now
from charlie_work.workflow import OrchestratorApp


@pytest.fixture
def launches(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    launched: list[int] = []

    def fake_launch(*args: Any, **kwargs: Any) -> Any:
        number = kwargs.get("issue_number") or args[0]
        launched.append(number)
        return _fake_claude_worker_record(number, kwargs.get("branch") or args[1])

    monkeypatch.setattr("charlie_work.workflow.launch_claude_worker", fake_launch)
    return launched


def _local_review_app(
    tmp_path: Path, numbers: tuple[int, ...], **review_dispatch: Any
) -> OrchestratorApp:
    repo = tmp_path / "localrepo"
    repo.mkdir()
    _init_repo(repo)
    issues_dir = repo / "docs" / "issues"
    config = _local_config(repo, issues_dir, review_dispatch=review_dispatch)
    gh = LocalFileGitHub(repo_root=repo, issues_dir=issues_dir)
    paths = runtime_paths(repo, config.runtime.state_dir)
    app = OrchestratorApp(repo, paths, config, gh, fleet_dir_override=str(tmp_path / "fleet"))
    for number in numbers:
        _make_branch(repo, f"agent/issue-{number}-x", f"f{number}.py", f"x = {number}\n")
        _git(repo, "checkout", "main")
        _parked_issue(app, issues_dir, number, f"agent/issue-{number}-x")
    app._local_review_packets()
    return app


def test_local_path_honours_max_local_review_processes(
    tmp_path: Path, launches: list[int]
) -> None:
    app = _local_review_app(
        tmp_path, (7, 8), max_local_review_processes=1, max_concurrent_reviews=3
    )

    result = app._local_dispatch_reviewers()

    assert [x["pr"] for x in result["launched"]] == [7]
    assert launches == [7]
    assert result["claimed"] == [7]
    assert result["skipped"] == [8]


def test_local_cap_counts_claims_already_in_flight(
    tmp_path: Path, launches: list[int], fake_host
) -> None:
    fake_host(sessions=FakeSessionCounter(reviews=1))
    app = _local_review_app(
        tmp_path, (7, 8, 9), max_local_review_processes=2, max_concurrent_reviews=3
    )
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["7"] = {
            **state["prs"]["7"],
            "review_dispatch_status": "review_dispatch_dispatched",
            "review_dispatched_at": utc_now(),
        }
        save_state(app.paths.state_file, state)

    result = app._local_dispatch_reviewers()

    assert [x["pr"] for x in result["launched"]] == [8]
    assert result["skipped"] == [9]


def test_local_cap_counts_live_reviewers(tmp_path: Path, launches: list[int], fake_host) -> None:
    fake_host(sessions=FakeSessionCounter(reviews=2))
    app = _local_review_app(tmp_path, (7, 8))

    result = app._local_dispatch_reviewers()

    assert result["launched"] == []
    assert result["skipped"] == [7, 8]


def test_local_path_max_local_review_processes_zero_is_unlimited(
    tmp_path: Path, launches: list[int]
) -> None:
    app = _local_review_app(
        tmp_path, (7, 8, 9), max_local_review_processes=0, max_concurrent_reviews=2
    )

    result = app._local_dispatch_reviewers()

    assert [x["pr"] for x in result["launched"]] == [7, 8]
    assert result["skipped"] == [9]


def test_local_path_both_caps_zero_is_unlimited(tmp_path: Path, launches: list[int]) -> None:
    app = _local_review_app(
        tmp_path, (7, 8, 9), max_local_review_processes=0, max_concurrent_reviews=0
    )

    result = app._local_dispatch_reviewers()

    assert [x["pr"] for x in result["launched"]] == [7, 8, 9]
    assert result["skipped"] == []

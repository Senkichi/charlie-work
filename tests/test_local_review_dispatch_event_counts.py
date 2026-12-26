"""The Local path's review_dispatch Event reports its launches to the rollup."""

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
from charlie_work.dashboard.rollup_derive import derive_event
from charlie_work.local_issues import LocalFileGitHub
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state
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


def _local_review_app(tmp_path: Path, **review_dispatch: Any) -> OrchestratorApp:
    repo = tmp_path / "localrepo"
    repo.mkdir()
    _init_repo(repo)
    issues_dir = repo / "docs" / "issues"
    config = _local_config(repo, issues_dir, review_dispatch=review_dispatch)
    gh = LocalFileGitHub(repo_root=repo, issues_dir=issues_dir)
    paths = runtime_paths(repo, config.runtime.state_dir)
    app = OrchestratorApp(repo, paths, config, gh, fleet_dir_override=str(tmp_path / "fleet"))
    for number in (7, 8):
        _make_branch(repo, f"agent/issue-{number}-x", f"f{number}.py", f"x = {number}\n")
        _git(repo, "checkout", "main")
        _parked_issue(app, issues_dir, number, f"agent/issue-{number}-x")
    app._local_review_packets()
    return app


def test_local_path_review_dispatch_event_carries_launch_counts(
    tmp_path: Path, launches: list[int]
) -> None:
    app = _local_review_app(tmp_path, max_local_review_processes=0)

    result = app._local_dispatch_reviewers()
    assert {x["pr"] for x in result["launched"]} == {7, 8}

    events = [
        e for e in load_state(app.paths.state_file)["events"] if e["kind"] == "review_dispatch"
    ]
    assert len(events) == 1
    payload = events[0]["payload"]
    # Existing keys stay as they are.
    assert payload["pr_numbers"] == [7, 8]
    assert payload["local"] is True
    # New keys, same shapes as the PR path's review_dispatch payload.
    assert payload["launched"] == [7, 8]
    assert payload["failed"] == []
    assert payload["quota_hit"] is False

    ev = {
        "id": 1,
        "ts": "2026-12-11T00:00:00Z",
        "kind": "review_dispatch",
        "issue_number": None,
        "pr_number": None,
        "payload": payload,
    }
    rows = [cols for table, cols in derive_event("localrepo", ev) if table == "review_samples"]
    assert len(rows) == 1
    assert rows[0]["launched"] == 2
    assert rows[0]["failed"] == 0
    assert rows[0]["quota_hit"] == 0

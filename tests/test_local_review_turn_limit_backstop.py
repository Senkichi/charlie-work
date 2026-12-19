"""The Local path honours the max_consecutive_turn_limit_misses backstop."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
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
from charlie_work.local_issues import LocalFileGitHub
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state, state_lock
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
    tmp_path: Path, *, numbers: tuple[int, ...] = (7, 8), **review_dispatch: Any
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


def _set_counters(app: OrchestratorApp, pr: int, *, streak: int, attempts: int) -> None:
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"][str(pr)] = {
            **state["prs"][str(pr)],
            "review_turn_limit_miss_streak": streak,
            "review_dispatch_attempt_count": attempts,
        }
        save_state(app.paths.state_file, state)


def _escalation_events(app: OrchestratorApp) -> list[dict[str, Any]]:
    events = load_state(app.paths.state_file)["events"]
    return [e["payload"] for e in events if e["kind"] == "review_dispatch_escalated"]


def test_local_path_escalates_at_turn_limit_miss_backstop(
    tmp_path: Path, launches: list[int]
) -> None:
    app = _local_review_app(
        tmp_path,
        max_review_dispatch_attempts=5,
        max_consecutive_turn_limit_misses=2,
        max_local_review_processes=0,
    )
    _set_counters(app, 7, streak=2, attempts=2)

    result = app._local_dispatch_reviewers()

    launched_prs = {x["pr"] for x in result["launched"]}
    assert 8 in launched_prs  # control: the healthy record is still dispatched
    assert 7 not in launched_prs
    assert 7 not in launches
    assert result["escalated"] == [7]
    record = load_state(app.paths.state_file)["prs"]["7"]
    assert record["status"] == "escalated"
    assert record["escalation_reason"] == "max_consecutive_turn_limit_misses_exceeded"
    payloads = _escalation_events(app)
    assert [p["pr_number"] for p in payloads] == [7]
    assert payloads[0]["reason"] == "max_consecutive_turn_limit_misses_exceeded"
    assert payloads[0]["local"] is True


def test_local_path_streak_reason_wins_over_attempt_cap(
    tmp_path: Path, launches: list[int]
) -> None:
    app = _local_review_app(
        tmp_path,
        max_review_dispatch_attempts=3,
        max_consecutive_turn_limit_misses=3,
        max_local_review_processes=0,
    )
    _set_counters(app, 7, streak=3, attempts=3)

    app._local_dispatch_reviewers()

    record = load_state(app.paths.state_file)["prs"]["7"]
    assert record["escalation_reason"] == "max_consecutive_turn_limit_misses_exceeded"


def test_local_path_backstop_zero_disables(tmp_path: Path, launches: list[int]) -> None:
    app = _local_review_app(
        tmp_path,
        max_review_dispatch_attempts=5,
        max_consecutive_turn_limit_misses=0,
        max_local_review_processes=0,
    )
    _set_counters(app, 7, streak=4, attempts=2)

    result = app._local_dispatch_reviewers()

    assert 7 in {x["pr"] for x in result["launched"]}
    assert result["escalated"] == []


def test_local_failed_claim_at_cap_still_escalates(tmp_path: Path, launches: list[int]) -> None:
    app = _local_review_app(
        tmp_path,
        numbers=(7,),
        max_review_dispatch_attempts=3,
        max_consecutive_turn_limit_misses=0,
        max_local_review_processes=0,
    )
    now = datetime.now(UTC)
    failed_at = (now - timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["7"] = {
            **state["prs"]["7"],
            "review_dispatch_status": "review_dispatch_failed",
            "review_dispatch_failed_at": failed_at,
            "review_dispatch_attempt_count": 3,
        }
        save_state(app.paths.state_file, state)

    result = app._local_dispatch_reviewers(now=now)

    assert 7 in result["escalated"]
    assert result["launched"] == []
    assert launches == []

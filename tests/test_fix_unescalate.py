from __future__ import annotations

import json
from pathlib import Path

import pytest

from _unescalate_fixtures import _app, _events
from charlie_work import cli
from charlie_work.config import OrchestratorConfig
from charlie_work.labels import TransitionOutcome, transition
from charlie_work.state import PASSIVE_OPEN_STATUS, load_state, save_state, state_lock

from _cli_fixtures import _FakeGitHub, _make_repo
from _fakes_github import FakeGitHub
from _review_fixtures import _write_review_packet


def test_unescalated_pr_open_edge_adds_pr_open_removes_the_rest() -> None:
    config = OrchestratorConfig()
    fake_gh = FakeGitHub()

    result = transition(fake_gh, config.labels, 123, "unescalated_pr_open", state_path=None)

    assert result.outcome == TransitionOutcome.APPLIED
    assert fake_gh.labels_added == [(123, config.labels.pr_open)]
    removed = {label for (_, label) in fake_gh.labels_removed}
    assert removed == config.labels.workflow_labels - {config.labels.pr_open}
    assert config.labels.human_needed in removed


def test_unescalated_requeued_edge_adds_nothing_removes_all_workflow_labels() -> None:
    config = OrchestratorConfig()
    fake_gh = FakeGitHub()

    result = transition(fake_gh, config.labels, 123, "unescalated_requeued", state_path=None)

    assert result.outcome == TransitionOutcome.APPLIED
    assert fake_gh.labels_added == []
    removed = {label for (_, label) in fake_gh.labels_removed}
    assert removed == config.labels.workflow_labels
    assert config.labels.queued in removed


def test_unescalate_escalated_open_pr_resets_and_relabels(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "escalated",
            "review_dispatch_attempt_count": 3,
            "request_changes_count": 2,
            "conflict_rework_attempts": 1,
            "no_op_rework_attempts": 1,
            "janitor_ok": False,
            "janitor_failures": ["some failure"],
            "janitor_warnings": ["some warning"],
            "review_dispatch_status": "review_dispatch_failed",
            "escalation_reason": "max_review_dispatch_attempts_exceeded",
            "ci_run_never_created_head": "abc123abc123",
            "workflow_no_jobs_head": "abc123abc123",
            "ci_absence_probed_attempts": 2,
        }
        state["issues"]["123"] = {
            "number": 123,
            "status": "escalated",
            "escalation_reason": "max_review_dispatch_attempts_exceeded",
            "label_error": {"edge": "escalated", "outcome": "partial_failure"},
            "worker_pid": 12345,
            "dispatched_at": "2024-01-01T00:00:00Z",
        }
        save_state(app.paths.state_file, state)

    result = app.unescalate(pr_number=456)

    assert result.ok is True
    assert result.data["changed"] is True
    state = load_state(app.paths.state_file)
    pr_entry = state["prs"]["456"]
    assert pr_entry["status"] == PASSIVE_OPEN_STATUS
    assert pr_entry["review_dispatch_attempt_count"] == 0
    assert pr_entry["request_changes_count"] == 0
    for stale_field in (
        "conflict_rework_attempts",
        "no_op_rework_attempts",
        "janitor_ok",
        "janitor_failures",
        "janitor_warnings",
        "review_dispatch_status",
        "escalation_reason",
        "ci_run_never_created_head",
        "workflow_no_jobs_head",
        "ci_absence_probed_attempts",
    ):
        assert stale_field not in pr_entry, stale_field

    issue_entry = state["issues"]["123"]
    assert issue_entry["status"] == PASSIVE_OPEN_STATUS
    for stale_field in ("escalation_reason", "label_error", "worker_pid", "dispatched_at"):
        assert stale_field not in issue_entry, stale_field

    assert (123, app.config.labels.pr_open) in app.gh.labels_added
    assert (123, app.config.labels.human_needed) in app.gh.labels_removed
    assert len(_events(state, "unescalate")) == 1


def test_unescalate_reset_covers_every_rework_lane_companion() -> None:
    from charlie_work.workflow import OrchestratorApp

    reset = set(OrchestratorApp._UNESCALATE_PR_RESET_FIELDS)
    missing: set[str] = set()
    for counters, companions in OrchestratorApp._REWORK_BUDGET_RESET_BY_ESCALATION_REASON.values():
        missing |= (set(counters) | set(companions)) - reset
    assert not missing, sorted(missing)


def test_unescalate_clears_rework_stall_clock_for_both_lanes(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "escalated",
            "escalation_reason": "conflict_rework_attempts_cap_exceeded",
            "conflict_rework_attempts": 3,
            "conflict_rework_attempts_last_head": "sha-old",
            "conflict_rework_attempts_stall_since": "2026-08-25T16:30:18Z",
            "conflict_rework_attempts_stall_head": "sha-old",
            "no_op_rework_attempts": 1,
            "no_op_rework_attempts_stall_since": "2026-08-25T16:30:18Z",
            "no_op_rework_attempts_stall_head": "sha-old",
        }
        state["issues"]["123"] = {"number": 123, "status": "escalated"}
        save_state(app.paths.state_file, state)

    result = app.unescalate(pr_number=456)

    assert result.ok is True and result.data["changed"] is True
    pr_entry = load_state(app.paths.state_file)["prs"]["456"]
    for stale_field in (
        "conflict_rework_attempts_stall_since",
        "conflict_rework_attempts_stall_head",
        "no_op_rework_attempts_stall_since",
        "no_op_rework_attempts_stall_head",
    ):
        assert stale_field not in pr_entry, stale_field


def test_unescalate_janitor_blocked_pr_uses_same_rearm_path(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "janitor_blocked",
            "janitor_failures": ["merge conflict"],
        }
        state["issues"]["123"] = {"number": 123, "status": "rework_requested"}
        save_state(app.paths.state_file, state)

    result = app.unescalate(pr_number=456)

    assert result.ok is True
    assert result.data["changed"] is True
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["status"] == PASSIVE_OPEN_STATUS
    assert "janitor_failures" not in state["prs"]["456"]
    assert state["issues"]["123"]["status"] == PASSIVE_OPEN_STATUS
    assert (123, app.config.labels.pr_open) in app.gh.labels_added


def test_unescalate_blocked_pr_resets_and_relabels(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "blocked",
            "review_dispatch_attempt_count": 2,
            "escalation_reason": "review_blocked",
        }
        state["issues"]["123"] = {
            "number": 123,
            "status": "blocked",
            "escalation_reason": "review_blocked",
            "reason_class": "judgment",
            "label_error": {"edge": "blocked", "outcome": "partial_failure"},
        }
        save_state(app.paths.state_file, state)

    result = app.unescalate(pr_number=456)

    assert result.ok is True
    assert result.data["changed"] is True
    state = load_state(app.paths.state_file)
    pr_entry = state["prs"]["456"]
    assert pr_entry["status"] == PASSIVE_OPEN_STATUS
    assert pr_entry["review_dispatch_attempt_count"] == 0
    assert "escalation_reason" not in pr_entry

    issue_entry = state["issues"]["123"]
    assert issue_entry["status"] == PASSIVE_OPEN_STATUS
    for stale_field in ("escalation_reason", "label_error"):
        assert stale_field not in issue_entry, stale_field

    assert (123, app.config.labels.pr_open) in app.gh.labels_added
    assert (123, app.config.labels.human_needed) in app.gh.labels_removed
    assert len(_events(state, "unescalate")) == 1


def test_unescalate_blocked_pr_voids_verdict_and_rejoins_review_queue(tmp_path: Path) -> None:
    app = _app(tmp_path)
    live_head = "sha-abc123"
    _write_review_packet(
        tmp_path,
        456,
        live_head,
        decision={
            "pr_number": 456,
            "issue_number": 123,
            "decision": "blocked",
            "summary": "security concern",
            "reviewed_head_sha": live_head,
            "reviewed_at": "2026-09-01T00:00:00Z",
            "verdict_provenance": "fresh_llm_review",
        },
    )
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "blocked",
            "escalation_reason": "review_blocked",
        }
        state["issues"]["123"] = {
            "number": 123,
            "status": "blocked",
            "escalation_reason": "review_blocked",
            "reason_class": "judgment",
        }
        save_state(app.paths.state_file, state)

    result = app.unescalate(pr_number=456)

    assert result.ok is True
    assert result.data["changed"] is True
    assert result.data["verdict_voided"] is True

    voided_decision = app._review_decision(456)
    assert voided_decision["decision"] == "pending"
    assert voided_decision["reviewed_head_sha"] == live_head

    queue_result = app.review_queue()
    assert queue_result.ok is True
    queued_prs = {c["pr"] for c in queue_result.data["queue"]}
    assert 456 in queued_prs, queue_result.data["queue"]


def test_unescalate_merged_pr_normalizes_status_without_label_edge(tmp_path: Path) -> None:
    app = _app(tmp_path)
    app.gh.prs[0]["state"] = "MERGED"
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "escalated",
            "review_dispatch_attempt_count": 3,
        }
        save_state(app.paths.state_file, state)

    result = app.unescalate(pr_number=456)

    assert result.ok is True
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["status"] == "merged"
    assert app.gh.labels_added == []
    assert app.gh.labels_removed == []


def test_unescalate_merged_pr_stamps_merged_at_on_transition(tmp_path: Path) -> None:
    app = _app(tmp_path)
    app.gh.prs[0]["state"] = "MERGED"
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "escalated",
            "review_dispatch_attempt_count": 3,
        }
        save_state(app.paths.state_file, state)

    result = app.unescalate(pr_number=456)

    assert result.ok is True
    state = load_state(app.paths.state_file)
    pr_entry = state["prs"]["456"]
    assert pr_entry["status"] == "merged"
    assert "merged_at" in pr_entry
    assert pr_entry["merged_at"]
    assert pr_entry["merged_at"].endswith("Z")


def test_unescalate_escalated_issue_with_no_pr_drops_status_and_requeues(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["issues"]["123"] = {"number": 123, "status": "escalated"}
        save_state(app.paths.state_file, state)

    result = app.unescalate(issue_number=123)

    assert result.ok is True
    assert result.data["pr"] is None
    state = load_state(app.paths.state_file)
    assert "status" not in state["issues"]["123"]
    assert app.gh.labels_added == []
    removed = {label for (num, label) in app.gh.labels_removed if num == 123}
    assert removed == app.config.labels.workflow_labels


def test_unescalate_blocked_issue_with_no_pr_drops_status_and_requeues(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "status": "blocked",
            "escalation_reason": "review_blocked",
            "reason_class": "judgment",
        }
        save_state(app.paths.state_file, state)

    result = app.unescalate(issue_number=123)

    assert result.ok is True
    assert result.data["changed"] is True
    assert result.data["pr"] is None
    state = load_state(app.paths.state_file)
    issue_entry = state["issues"]["123"]
    assert "status" not in issue_entry
    assert "escalation_reason" not in issue_entry
    assert "reason_class" not in issue_entry
    assert app.gh.labels_added == []
    removed = {label for (num, label) in app.gh.labels_removed if num == 123}
    assert removed == app.config.labels.workflow_labels


def test_unescalate_blocked_pr_merged_on_github_normalizes_and_drops_issue(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path)
    app.gh.prs[0]["state"] = "MERGED"
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "blocked",
            "escalation_reason": "review_blocked",
        }
        state["issues"]["123"] = {
            "number": 123,
            "status": "blocked",
            "escalation_reason": "review_blocked",
            "reason_class": "judgment",
        }
        save_state(app.paths.state_file, state)

    result = app.unescalate(pr_number=456)

    assert result.ok is True
    assert result.data["changed"] is True
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["status"] == "merged"
    issue_entry = state["issues"]["123"]
    assert "status" not in issue_entry
    assert "escalation_reason" not in issue_entry
    removed = {label for (num, label) in app.gh.labels_removed if num == 123}
    assert removed == app.config.labels.workflow_labels


def test_unescalate_non_escalated_record_is_idempotent_noop(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "reviewing",
            "review_dispatch_attempt_count": 1,
        }
        state["issues"]["123"] = {"number": 123, "status": "reviewing"}
        save_state(app.paths.state_file, state)
    before = load_state(app.paths.state_file)

    result = app.unescalate(pr_number=456)

    assert result.ok is True
    assert result.data["changed"] is False
    assert "nothing to unescalate" in result.message
    after = load_state(app.paths.state_file)
    assert after["prs"] == before["prs"]
    assert after["issues"] == before["issues"]
    assert after["events"] == before["events"]
    assert app.gh.labels_added == []
    assert app.gh.labels_removed == []


def test_unescalate_dry_run_reports_transitions_without_mutating_anything(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "escalated",
            "review_dispatch_attempt_count": 3,
        }
        state["issues"]["123"] = {"number": 123, "status": "escalated"}
        save_state(app.paths.state_file, state)
    before = load_state(app.paths.state_file)

    result = app.unescalate(pr_number=456, dry_run=True)

    assert result.ok is True
    assert result.data["changed"] is False
    assert result.data["transitions"]["pr.status"] == ["escalated", PASSIVE_OPEN_STATUS]
    assert result.data["transitions"]["issue.status"] == ["escalated", PASSIVE_OPEN_STATUS]
    assert result.data["label_edge"] == "unescalated_pr_open"

    after = load_state(app.paths.state_file)
    assert after["prs"] == before["prs"]
    assert after["issues"] == before["issues"]
    assert after["events"] == before["events"]
    assert app.gh.labels_added == []
    assert app.gh.labels_removed == []


def test_unescalate_dry_run_on_blocked_reports_would_void_verdict_without_mutating(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path)
    live_head = "sha-abc123"
    _write_review_packet(
        tmp_path,
        456,
        live_head,
        decision={
            "pr_number": 456,
            "issue_number": 123,
            "decision": "blocked",
            "summary": "security concern",
            "reviewed_head_sha": live_head,
            "reviewed_at": "2026-09-01T00:00:00Z",
            "verdict_provenance": "fresh_llm_review",
        },
    )
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "blocked",
            "escalation_reason": "review_blocked",
        }
        state["issues"]["123"] = {
            "number": 123,
            "status": "blocked",
            "escalation_reason": "review_blocked",
            "reason_class": "judgment",
        }
        save_state(app.paths.state_file, state)
    before = load_state(app.paths.state_file)
    decision_before = app._review_decision(456)

    result = app.unescalate(pr_number=456, dry_run=True)

    assert result.ok is True
    assert result.data["changed"] is False
    assert result.data["verdict_would_be_voided"] is True
    assert result.data["transitions"]["pr.status"] == ["blocked", PASSIVE_OPEN_STATUS]
    assert result.data["transitions"]["pr.review_decision"] == ["blocked", "pending"]

    after = load_state(app.paths.state_file)
    assert after["prs"] == before["prs"]
    assert after["issues"] == before["issues"]
    assert after["events"] == before["events"]
    assert app._review_decision(456) == decision_before
    assert app.gh.labels_added == []
    assert app.gh.labels_removed == []


def test_cli_unescalate_dry_run_parses_and_dispatches(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli, "GitHub", _FakeGitHub)
    repo = _make_repo(tmp_path)
    state_path = repo / ".var" / "charlie-work" / "state.json"
    state_path.write_text(
        json.dumps(
            {
                "version": 1,
                "issues": {"1": {"number": 1, "status": "escalated"}},
                "prs": {"1": {"number": 1, "issue_number": 1, "status": "escalated"}},
                "events": [],
            }
        ),
        encoding="utf-8",
    )

    rc = cli.main(["--repo", str(repo), "unescalate", "--pr", "1", "--dry-run"])

    assert rc == 0
    captured = capsys.readouterr()
    assert "dry-run" in captured.out
    on_disk = json.loads(state_path.read_text(encoding="utf-8"))
    assert on_disk["prs"]["1"]["status"] == "escalated"


def test_unescalate_refuses_entirely_when_worker_session_alive(tmp_path: Path) -> None:
    import os
    from datetime import UTC, datetime

    app = _app(tmp_path)
    fresh_dispatched_at = datetime.now(UTC).isoformat()
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "janitor_blocked",
            "janitor_ok": False,
            "janitor_failures": ["merge conflict"],
            "conflict_rework_attempts": 1,
            "conflict_rework_attempts_last_head": "sha-mid-cycle",
        }
        state["issues"]["123"] = {
            "number": 123,
            "status": "dispatched",
            "worker_pid": os.getpid(),
            "dispatched_at": fresh_dispatched_at,
        }
        save_state(app.paths.state_file, state)

    result = app.unescalate(456, None, dry_run=False)

    assert result.ok is True
    assert result.data["issue_worker_alive"] is True
    assert result.data["changed"] is False
    assert result.data["issue_worker_source"] == "state"
    assert result.data["issue_worker_pid"] == os.getpid()
    assert result.data["issue_worker_session_started_at"] is not None
    assert "inconclusive" in result.message
    assert app.gh.labels_added == []
    assert app.gh.labels_removed == []

    state = load_state(app.paths.state_file)
    issue = state["issues"]["123"]
    assert issue["status"] == "dispatched"
    assert issue["worker_pid"] == os.getpid()
    assert issue["dispatched_at"] == fresh_dispatched_at
    pr = state["prs"]["456"]
    assert pr["status"] == "janitor_blocked"
    assert pr["conflict_rework_attempts"] == 1
    assert pr["conflict_rework_attempts_last_head"] == "sha-mid-cycle"
    assert pr["janitor_failures"] == ["merge conflict"]


def test_unescalate_proceeds_when_worker_alive_but_wedged(tmp_path: Path) -> None:
    import os

    app = _app(tmp_path)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "janitor_blocked",
            "janitor_ok": False,
            "janitor_failures": ["merge conflict"],
            "conflict_rework_attempts": 1,
            "conflict_rework_attempts_last_head": "sha-mid-cycle",
        }
        state["issues"]["123"] = {
            "number": 123,
            "status": "dispatched",
            "worker_pid": os.getpid(),
            "dispatched_at": "2026-07-23T19:44:05+00:00",
        }
        save_state(app.paths.state_file, state)

    result = app.unescalate(456, None, dry_run=False)

    assert result.ok is True
    assert result.data["changed"] is True
    assert result.data.get("issue_worker_alive") is not True
    state = load_state(app.paths.state_file)
    pr = state["prs"]["456"]
    assert pr["status"] == PASSIVE_OPEN_STATUS
    issue = state["issues"]["123"]
    assert issue["status"] == PASSIVE_OPEN_STATUS
    assert "worker_pid" not in issue
    assert "dispatched_at" not in issue


def test_unescalate_concurrent_writer_fields_survive_the_write(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "escalated",
        }
        state["issues"]["123"] = {"number": 123, "status": "escalated"}
        save_state(app.paths.state_file, state)

    original_pr_view = app.gh.pr_view

    def _pr_view_with_concurrent_write(number: int):
        with state_lock(app.paths.state_file):
            state = load_state(app.paths.state_file)
            state["prs"]["456"] = {
                **state["prs"]["456"],
                "concurrent_field": "must-survive",
            }
            state["issues"]["123"] = {
                **state["issues"]["123"],
                "concurrent_issue_field": "must-survive",
            }
            save_state(app.paths.state_file, state)
        return original_pr_view(number)

    app.gh.pr_view = _pr_view_with_concurrent_write  # type: ignore[method-assign]

    result = app.unescalate(456, None, dry_run=False)

    assert result.ok is True
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["concurrent_field"] == "must-survive"
    assert state["issues"]["123"]["concurrent_issue_field"] == "must-survive"
    assert state["prs"]["456"]["status"] == PASSIVE_OPEN_STATUS


def test_unescalate_refuses_worktree_unsafe_when_worktree_still_dirty(
    tmp_path: Path,
) -> None:
    import subprocess

    from charlie_work.worktree import worktree_path_for_branch

    branch = "agent/issue-849-unescalate-refuse"
    subprocess.run(["git", "init", "-b", "main", str(tmp_path)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "config", "user.email", "test@example.test"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(tmp_path), "config", "user.name", "Test User"],
        check=True,
        capture_output=True,
    )
    (tmp_path / "README.md").write_text("initial\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(tmp_path), "add", "README.md"], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "-C", str(tmp_path), "commit", "-m", "initial"], check=True, capture_output=True
    )

    app = _app(tmp_path)
    wt_path = worktree_path_for_branch(app.repo_root, branch, app._layout.worktrees)
    if len(str(wt_path / ".git")) > 240:
        pytest.skip(f"worktree target path too deep for git's internal buffers: {wt_path}")
    wt_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "worktree", "add", str(wt_path), "-b", branch],
        check=True,
        capture_output=True,
    )
    (wt_path / "worker_wip.txt").write_text("uncommitted work\n", encoding="utf-8")

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "status": "escalated",
            "escalation_reason": "worktree_unsafe_shim_dirt",
            "reason_class": "mechanical",
            "branch_name": branch,
        }
        save_state(app.paths.state_file, state)

    result = app.unescalate(None, 123, dry_run=False)

    assert result.ok is True
    assert result.data["changed"] is False
    assert result.data["worktree_still_unsafe"] is True

    state = load_state(app.paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert state["issues"]["123"]["escalation_reason"] == "worktree_unsafe_shim_dirt"
    assert (wt_path / "worker_wip.txt").read_text(encoding="utf-8") == "uncommitted work\n"


def test_unescalate_closed_pr_drops_escalated_issue_in_same_call(tmp_path: Path) -> None:
    app = _app(tmp_path)
    app.gh.prs[0]["state"] = "CLOSED"
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "escalated",
        }
        state["issues"]["123"] = {"number": 123, "status": "escalated"}
        save_state(app.paths.state_file, state)

    result = app.unescalate(issue_number=123)

    assert result.ok is True
    assert result.data["changed"] is True
    assert result.data["label_edge"] == "unescalated_requeued"
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["status"] == "closed"
    assert "status" not in state["issues"]["123"]
    removed = {label for (num, label) in app.gh.labels_removed if num == 123}
    assert removed == app.config.labels.workflow_labels


def test_unescalate_merged_pr_drops_escalated_issue_in_same_call(tmp_path: Path) -> None:
    app = _app(tmp_path)
    app.gh.prs[0]["state"] = "MERGED"
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "escalated",
        }
        state["issues"]["123"] = {"number": 123, "status": "escalated"}
        save_state(app.paths.state_file, state)

    result = app.unescalate(issue_number=123)

    assert result.ok is True
    assert result.data["changed"] is True
    assert result.data["label_edge"] == "unescalated_requeued"
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["status"] == "merged"
    assert "status" not in state["issues"]["123"]


def test_unescalate_closed_pr_leaves_issue_when_other_open_pr_exists(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path)
    app.gh.prs[0]["state"] = "CLOSED"
    app.gh.prs.append(
        {
            "number": 789,
            "title": "Fix #123: alt",
            "url": "https://example.test/pull/789",
            "headRefName": "agent/issue-123-alt",
            "baseRefName": "main",
            "headRefOid": "sha-def456",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #123",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        }
    )
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "escalated",
        }
        state["prs"]["789"] = {
            "number": 789,
            "issue_number": 123,
            "status": "reviewing",
        }
        state["issues"]["123"] = {"number": 123, "status": "escalated"}
        save_state(app.paths.state_file, state)

    result = app.unescalate(issue_number=123)

    assert result.ok is True
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["status"] == "closed"
    assert state["issues"]["123"]["status"] == "escalated"
    assert result.data["label_edge"] is None


def test_unescalate_closed_pr_leaves_non_escalated_issue(tmp_path: Path) -> None:
    app = _app(tmp_path)
    app.gh.prs[0]["state"] = "CLOSED"
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "escalated",
        }
        state["issues"]["123"] = {"number": 123, "status": "reviewing"}
        save_state(app.paths.state_file, state)

    result = app.unescalate(pr_number=456)

    assert result.ok is True
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["status"] == "closed"
    assert state["issues"]["123"]["status"] == "reviewing"
    assert result.data["label_edge"] is None


def test_unescalate_rearms_mention_flagged_issue(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "merged_pr_mention_flagged_at": "2026-09-04T12:00:00Z",
            "reason_class": "judgment",
        }
        save_state(app.paths.state_file, state)

    result = app.unescalate(issue_number=123)

    assert result.ok is True
    assert result.data["changed"] is True
    assert result.data["mention_rearmed"] is True
    assert result.data["label_edge"] == "unescalated_requeued"

    state = load_state(app.paths.state_file)
    entry = state["issues"]["123"]
    assert entry.get("merged_pr_mention_flagged_at") is not None
    assert entry.get("mention_rearmed_at") is not None

    rearmed_events = _events(state, "dispatch_merged_pr_mention_rearmed")
    assert len(rearmed_events) == 1
    assert rearmed_events[0]["payload"]["issue_numbers"] == [123]

    assert (123, app.config.labels.human_needed) in app.gh.labels_removed

    result2 = app.unescalate(issue_number=123)
    assert result2.ok is True
    assert result2.data["changed"] is False
    assert "nothing to unescalate" in result2.message
    state = load_state(app.paths.state_file)
    assert len(_events(state, "dispatch_merged_pr_mention_rearmed")) == 1


def test_unescalate_clears_dead_worker_failure_kind(tmp_path: Path) -> None:
    from charlie_work.unescalate_reset_fields import UNESCALATE_ISSUE_RESET_FIELDS

    assert "dead_worker_failure_kind" in UNESCALATE_ISSUE_RESET_FIELDS

    app = _app(tmp_path)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "escalated",
        }
        state["issues"]["123"] = {
            "number": 123,
            "status": "escalated",
            "escalation_reason": "dead_dispatched_worker_reap",
            "dead_worker_failure_kind": "rate_limited",
        }
        save_state(app.paths.state_file, state)

    result = app.unescalate(pr_number=456)

    assert result.ok is True
    assert result.data["changed"] is True
    issue_entry = load_state(app.paths.state_file)["issues"]["123"]
    assert "dead_worker_failure_kind" not in issue_entry

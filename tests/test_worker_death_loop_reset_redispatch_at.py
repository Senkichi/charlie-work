"""Regression tests for the worker-death-loop auto-clear budget reset (issue #3587)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from _fakes_github import FakeGitHub
from _unescalate_fixtures import _app
from charlie_work.config import OrchestratorConfig, PostMortemConfig, WorkerRoleConfig
from charlie_work.paths import runtime_paths
from charlie_work.state import PASSIVE_OPEN_STATUS, load_state, save_state, state_lock
from charlie_work.unescalate_reset_fields import ISSUE_BUDGET_RESET_BY_ESCALATION_REASON
from charlie_work.workflow import OrchestratorApp

ISSUE = 123
PR = 456
HEAD = "sha-abc123"


def _recent_stamps(count: int) -> list[str]:
    now = datetime.now(UTC)
    return [(now - timedelta(minutes=index + 1)).isoformat() for index in range(count)]


def _seed_worker_death_loop_escalation(state_file: Path, *, stamp_count: int) -> None:
    now = datetime.now(UTC)
    stamps = _recent_stamps(stamp_count)
    with state_lock(state_file):
        state = load_state(state_file)
        state["prs"][str(PR)] = {
            "number": PR,
            "issue_number": ISSUE,
            "status": "escalated",
            "escalation_reason": "worker_death_loop",
        }
        state["issues"][str(ISSUE)] = {
            "number": ISSUE,
            "status": "escalated",
            "escalation_reason": "worker_death_loop",
            "reason_class": "mechanical",
            "terminal_since": now.isoformat(),
            "worker_death_at": list(stamps),
            "redispatch_at": list(stamps),
        }
        save_state(state_file, state)


def test_worker_death_loop_reset_names_both_windows() -> None:
    assert ISSUE_BUDGET_RESET_BY_ESCALATION_REASON["worker_death_loop"] == (
        "worker_death_at",
        "redispatch_at",
    )


def test_worker_death_loop_auto_clear_drops_redispatch_at(tmp_path: Path) -> None:
    app = _app(tmp_path)
    _seed_worker_death_loop_escalation(app.paths.state_file, stamp_count=3)

    app._maybe_deescalate_mechanical()

    issue = load_state(app.paths.state_file)["issues"][str(ISSUE)]
    assert issue["status"] == PASSIVE_OPEN_STATUS
    assert "worker_death_at" not in issue
    assert "redispatch_at" not in issue


def test_next_rework_pass_after_a_worker_death_loop_clear_does_not_escalate_no_op(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(
        worker=WorkerRoleConfig(harness="command"),
        post_mortem=PostMortemConfig(db_path=str(tmp_path / "missing-sessions.db")),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeGitHub()
    live_app = OrchestratorApp(tmp_path, paths, config, gh)
    _seed_worker_death_loop_escalation(
        paths.state_file,
        stamp_count=config.watchdog.max_auto_redispatch,
    )

    live_app._maybe_deescalate_mechanical()

    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        assert state["issues"][str(ISSUE)]["status"] == PASSIVE_OPEN_STATUS
        state["issues"][str(ISSUE)]["status"] = "rework_requested"
        state["prs"][str(PR)] = {
            "number": PR,
            "issue_number": ISSUE,
            "decision": "request_changes",
            "reviewed_head_sha": HEAD,
        }
        save_state(paths.state_file, state)

    dry_run_app = OrchestratorApp(tmp_path, paths, config, gh, dry_run=True)
    result = dry_run_app.dispatch_rework()

    assert ISSUE not in result.data["no_op_rework_escalated"]

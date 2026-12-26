"""The dead-session Rework restore must compare its caps against the windowed
``worker_death_at`` tally while persisting the raw history, and a
provider-throttle death (which credits nothing) must leave the stored
``worker_death_at`` untouched. Only read-time accessors window the history
(issue 1784 finding 4)."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401
from _fakes_github import FakeGitHub
from _rework_dispatch_fixtures import _wg
from charlie_work.config import DevinConfig, OrchestratorConfig, WorkerRoleConfig
from charlie_work.devin_shell import SessionRecord
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state, state_lock
from charlie_work.workflow import _classify_dead_sessions_and_update_throttle_state

ORDINARY_LOG = "Error: worker exited before its first turn.\n"
RATE_LIMIT_LOG = (
    "applying rework\n"
    "Error: Agent error: Reached free model rate limit. Upgrade to Max for higher "
    "limits, or switch to a different model. Your limit will reset in 45 minutes.\n"
)


def _run_restore(
    tmp_path: Path,
    *,
    redispatch_minutes_ago: tuple[int, ...],
    old_deaths: list[str],
    log_text: str,
) -> dict:
    """Seed a dispatched Rework issue with in-window redispatches and the
    given death history, reap its dead Worker, and return the State cache."""
    config = OrchestratorConfig(
        devin=DevinConfig(
            dispatch_command=(
                sys.executable,
                "-c",
                "import sys; print(sys.argv[1])",
                "{issue_number}",
            )
        ),
        worker=WorkerRoleConfig(harness="command"),
    )
    assert config.watchdog.max_auto_redispatch == 3
    assert config.watchdog.redispatch_window_minutes == 240
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.state_file.parent.mkdir(parents=True, exist_ok=True)
    fake_gh = FakeGitHub()
    fake_gh.issues[0]["labels"] = [{"name": config.labels.in_progress}]
    now = datetime.now(UTC)

    def _iso(minutes_ago: int) -> str:
        return (now - timedelta(minutes=minutes_ago)).isoformat().replace("+00:00", "Z")

    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "status": "dispatched",
            "worker_pid": 99999,
            "worker_process_start_time": 1234567890.0,
            "branch_name": "agent/issue-123-fix-search",
            "redispatch_at": [_iso(m) for m in redispatch_minutes_ago],
            "worker_death_at": list(old_deaths),
        }
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "decision": "request_changes",
            "reviewed_head_sha": "sha-abc123",
        }
        save_state(paths.state_file, state)
    pr_decision_dir = paths.prs / "pr-456"
    pr_decision_dir.mkdir(parents=True, exist_ok=True)
    (pr_decision_dir / "review-decision.json").write_text(
        json.dumps({"decision": "request_changes", "reviewed_head_sha": "sha-abc123"}),
        encoding="utf-8",
    )
    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    log_path = sessions_dir / "issue-123.log"
    log_path.write_text(log_text, encoding="utf-8")
    record = SessionRecord(
        issue_number=123,
        branch="agent/issue-123-fix-search",
        worktree_path=str(tmp_path / "worktrees" / "agent-123"),
        prompt_path=str(paths.prs / "pr-456" / "rework-prompt.md"),
        command=("devin", "--prompt-file", "rework-prompt.md"),
        pid=None,
        started_at=now.isoformat().replace("+00:00", "Z"),
        log_path=str(log_path),
        error="devin launch failed: worker exited",
    )
    (sessions_dir / "issue-123.json").write_text(json.dumps(record.to_dict()), encoding="utf-8")
    _classify_dead_sessions_and_update_throttle_state(
        sessions_dir, paths.state_file, fake_gh, config, write_gate=_wg(paths.state_file)
    )
    return load_state(paths.state_file)


def _old_deaths() -> list[str]:
    now = datetime.now(UTC)
    return [
        (now - timedelta(minutes=m)).isoformat().replace("+00:00", "Z")
        for m in (1500, 1490, 1480, 1470)
    ]


@pytest.mark.parametrize("old", [True, False], ids=["old_deaths", "control"])
def test_old_deaths_do_not_hide_no_op_stagnation(tmp_path: Path, old: bool) -> None:
    """Five in-window Rework launches and one in-window death are four no-ops,
    over the cap of 3. Deaths from a day earlier must not be subtracted from
    that no-op count or be paired into a death loop."""
    old_deaths = _old_deaths() if old else []
    state = _run_restore(
        tmp_path,
        redispatch_minutes_ago=(50, 40, 30, 20, 10),
        old_deaths=old_deaths,
        log_text=ORDINARY_LOG,
    )
    entry = state["issues"]["123"]
    assert (entry["status"], entry.get("escalation_reason")) == (
        "escalated",
        "redispatch_cap_exceeded",
    )
    # The credited death is persisted on top of the raw history.
    assert entry["worker_death_at"][: len(old_deaths)] == old_deaths, entry["worker_death_at"]
    assert len(entry["worker_death_at"]) == len(old_deaths) + 1


def test_throttle_restore_keeps_raw_worker_death_history(tmp_path: Path) -> None:
    old_deaths = _old_deaths()
    state = _run_restore(
        tmp_path,
        redispatch_minutes_ago=(30, 20, 10),
        old_deaths=old_deaths,
        log_text=RATE_LIMIT_LOG,
    )
    entry = state["issues"]["123"]
    # Precondition: the restore took the throttle arm (not escalated).
    assert entry["status"] == "rework_requested", entry.get("escalation_reason")
    assert state["prs"]["456"]["last_rework_failure_kind"] in (
        "rate_limited",
        "quota_exhausted",
    ), state["prs"]["456"]
    # A throttle death credits nothing, so the stored history is unchanged.
    assert entry.get("worker_death_at") == old_deaths, entry.get("worker_death_at")

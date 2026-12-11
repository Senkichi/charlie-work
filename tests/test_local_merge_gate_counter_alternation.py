"""The merge gate's orphan and resync relaunch counters must survive each other.

``LOCAL_SUITE_GATE_MAX_ORPHANS`` and ``LOCAL_SUITE_GATE_MAX_RESYNCS`` bound a
gate episode, which only a terminal resolution (merge, Rework, Escalation)
ends. An orphan relaunch must carry the resync count, a resync relaunch must
carry the orphan count, and a reused passing result must settle against the
launch's counters, or an alternating episode relaunches the suite without
bound and never reaches the Operator queue.

``launch_suite_gate`` is replaced by a fake that scrubs the result, pid file
and runner stderr log exactly as the real launch does and returns a pid no operating system
can allocate, so no real suite ever runs and every next pass reads the runner
as dead.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

import pytest

from charlie_work import local_suite_runner
from charlie_work.local_lane import branch_head_sha
from charlie_work.orchestration.local_merge_gate import (
    LOCAL_SUITE_GATE_MAX_ORPHANS,
    LOCAL_SUITE_GATE_MAX_RESYNCS,
)
from charlie_work.state import load_state_locked
from charlie_work.unescalate_reset_fields import (
    REWORK_BUDGET_RESET_BY_ESCALATION_REASON,
    UNESCALATE_PR_RESET_FIELDS,
)
from charlie_work.workflow import OrchestratorApp

from _local_gate_async_fixtures import (  # noqa: E402
    UNALLOCATABLE_PID,
    _adopt_and_approve,
    _commit_file,
    _events_of_kind,
    _gate_paths,
    _init_repo,
    _lane_app,
    _make_branch,
    _no_windows_child_enumeration,  # noqa: F401 -- registers the kill-stub autouse fixture
    _seed_dead_claim,
)


@pytest.fixture
def lane_repo() -> Path:
    """Real git repo under the system temp dir (``$GIT_DIR`` path headroom,
    see ``test_local_issues_merge_gate.lane_repo``)."""
    return Path(tempfile.mkdtemp(prefix="cw-gate-alt-"))


def _fake_launch_suite_gate(
    worktree_path: Path,
    suite_argv: Any,
    *,
    paths: local_suite_runner.SuiteGatePaths,
    head_sha: str,
    base_sha: str | None,
    env: Any = None,
) -> local_suite_runner.SuiteGateLaunch:
    """Same scrub as ``local_suite_runner.launch_suite_gate``, then no spawn."""
    paths.gate_dir.mkdir(parents=True, exist_ok=True)
    for stale in (paths.result, paths.pid_file, paths.runner_stderr):
        stale.unlink(missing_ok=True)
    return local_suite_runner.SuiteGateLaunch(
        pid=UNALLOCATABLE_PID, process_start_time=None, paths=paths
    )


@pytest.fixture
def gate(lane_repo: Path, monkeypatch: pytest.MonkeyPatch) -> OrchestratorApp:
    monkeypatch.setattr(local_suite_runner, "launch_suite_gate", _fake_launch_suite_gate)
    _init_repo(lane_repo)
    issues_dir = lane_repo / "docs" / "issues"
    head = _make_branch(lane_repo, "agent/issue-7-x", "a.py", "a = 1\n")
    app = _lane_app(lane_repo, issues_dir)
    _adopt_and_approve(app, issues_dir, 7, "agent/issue-7-x", head)
    return app


def _record(app: OrchestratorApp) -> dict[str, Any]:
    return load_state_locked(app.paths.state_file)["prs"]["7"]


def _counts(app: OrchestratorApp) -> tuple[int, int]:
    record = _record(app)
    return (
        int(record.get("local_suite_orphan_count") or 0),
        int(record.get("local_suite_resync_count") or 0),
    )


def _orphan_pass(app: OrchestratorApp) -> dict[str, Any]:
    """The claimed runner is dead and wrote no result: an orphan."""
    return app._local_merge_approved()[0]


def _resync_pass(app: OrchestratorApp, repo: Path, n: int) -> dict[str, Any]:
    """A passing result for the claimed pairing lands, then the base moves."""
    record = _record(app)
    _gate_paths(app, 7).result.write_text(
        json.dumps(
            {
                "ok": True,
                "returncode": 0,
                "head_sha": record["local_suite_head"],
                "base_sha": record["local_suite_base_sha"],
                "ended_at": "2026-12-11T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    _commit_file(repo, f"move{n}.py", f"m = {n}\n", f"base move {n}")
    return app._local_merge_approved()[0]


def test_each_relaunch_carries_the_other_kinds_counter(
    gate: OrchestratorApp, lane_repo: Path
) -> None:
    assert gate._local_merge_approved()[0]["outcome"] == "suite_launched"

    assert _orphan_pass(gate)["reason"] == "orphaned_gate"
    assert _counts(gate) == (1, 0)

    assert _resync_pass(gate, lane_repo, 1)["reason"] == "resync"
    assert _counts(gate) == (1, 1), "the resync relaunch reset the orphan counter"

    assert _orphan_pass(gate)["reason"] == "orphaned_gate"
    assert _counts(gate) == (2, 1), "the orphan relaunch reset the resync counter"


def test_alternating_episode_escalates_at_the_orphan_cap(
    gate: OrchestratorApp, lane_repo: Path
) -> None:
    """Orphan, resync, orphan, ... : the fourth orphan passes the cap of 3."""
    assert LOCAL_SUITE_GATE_MAX_ORPHANS == 3
    assert LOCAL_SUITE_GATE_MAX_RESYNCS == 3
    assert gate._local_merge_approved()[0]["outcome"] == "suite_launched"

    for n in range(1, LOCAL_SUITE_GATE_MAX_ORPHANS + 1):
        assert _orphan_pass(gate)["outcome"] == "suite_launched", f"orphan {n}"
        assert _resync_pass(gate, lane_repo, n)["outcome"] == "suite_launched", f"resync {n}"
        assert _counts(gate) == (n, n)

    entry = _orphan_pass(gate)

    record = _record(gate)
    launches = len(_events_of_kind(gate, "local_suite_launched"))
    assert record["status"] == "escalated", (
        f"alternating episode still relaunching after {launches} launches, "
        f"orphan and resync counts {_counts(gate)}"
    )
    assert entry["outcome"] == "error"
    assert record["escalation_reason"] == "local_merge_error"
    assert "died without writing a result 3 times" in entry["detail"]
    # One first launch plus 3 orphan and 3 resync relaunches, then no more.
    assert launches == 7
    assert len(_events_of_kind(gate, "local_merge_failed")) == 1


def test_reused_result_settles_against_the_launch_counters(
    gate: OrchestratorApp, lane_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An orphan relaunch whose launch reuses a passing result, with the base
    moving before the settle, relaunches as a resync. That resync must carry
    the orphan count the orphan relaunch had just bumped."""
    _seed_dead_claim(gate, lane_repo, 7, branch_head_sha(lane_repo, "agent/issue-7-x"))
    hits: list[str] = []

    def _reuse_once(paths: Any, *, head_sha: Any, base_sha: Any, suite_argv: Any) -> Any:
        if hits:
            return None
        hits.append(str(head_sha))
        _commit_file(lane_repo, "move_during_reuse.py", "m = 1\n", "base move during reuse")
        return {
            "ok": True,
            "returncode": 0,
            "head_sha": head_sha,
            "base_sha": base_sha,
            "suite_argv": list(suite_argv),
            "ended_at": "2026-12-11T00:00:00Z",
        }

    monkeypatch.setattr(local_suite_runner, "reusable_gate_result", _reuse_once)

    entry = gate._local_merge_approved()[0]

    assert hits, "the orphan relaunch never consulted the reuse check"
    assert entry["reused_result"] is True
    assert entry["reason"] == "resync"
    assert _counts(gate) == (1, 1), "the reuse settle dropped the orphan relaunch's bump"


def test_unescalate_resets_every_gate_episode_counter() -> None:
    for field in (
        "local_suite_resync_count",
        "local_suite_orphan_count",
        "local_suite_infra_relaunch_count",
    ):
        assert field in UNESCALATE_PR_RESET_FIELDS, field
    # local_merge_error also covers a missing test command and spawn failures:
    # the automatic de-escalation sweep must not get a reset entry for it.
    assert "local_merge_error" not in REWORK_BUDGET_RESET_BY_ESCALATION_REASON

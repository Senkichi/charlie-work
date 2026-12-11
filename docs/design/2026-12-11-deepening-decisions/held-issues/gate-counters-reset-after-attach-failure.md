<!-- Held issue draft. Waits on: LMG-D1. Not filed. File with labels bug and automated-ready once decided, then delete this file. -->

# A gate relaunch that fails to attach a worktree drops the episode's relaunch counters, and the next pass restarts them at 0

## Decision needed

When a merge-gate relaunch on the Local path cannot attach a worktree, should the gate (a) escalate with `local_merge_error`, ending the gate episode the way every other launch failure does, or (b) keep the attach failure as a silent per-pass retry and instead make a `reason="new"` launch carry the record's relaunch counters, resetting them only at terminal resolutions (merge, Rework routing, Escalation) and `charlie unescalate`?

Recommendation: (a), restricted to relaunches (any `reason` other than `"new"`). It is a few lines, ends the episode terminally so the bounds cannot be evaded through this route, and makes the failure visible as an Escalation with an Event. Restricting it to relaunches keeps a single transient `git worktree` failure on a first launch as a retry, so approved records are not escalated by one hiccup. Option (b) also closes two related reset routes (a stale green pairing dropped before a `reason="new"` launch, and a crash between the claim clear and the relaunch's claim write), but it moves the reset into every terminal resolution site and into `charlie unescalate`; a missed site would carry stale counters into a new episode and escalate early. The Change section below is written for the recommendation.

Today, when the orphan arm (or a resync or infra relaunch) clears the claim and its relaunch fails to attach a worktree, `_local_gate_launch` returns with no Escalation, no Event and no counter write. The bumped count is lost. On the next Repo pass the record is approved and unclaimed, so the walk launches with `reason="new"`, which writes all three relaunch counters as 0. Each attach failure silently restarts the orphan, resync and infra bounds, so an intermittent attach failure combined with recurring orphans or resyncs can relaunch the full suite without bound.

## Evidence

- `src/charlie_work/orchestration/local_merge_gate.py`, comment above `LOCAL_SUITE_GATE_MAX_ORPHANS`: the relaunch counters are per gate episode and "only a terminal resolution (merge / rework / escalation) ends the episode".
- `_local_gate_poll`, orphan arm: calls `_local_gate_clear_claim(pr_key)` before `_local_gate_launch(reason="orphaned_gate", orphan_count=orphans, ...)`. `_local_gate_resolve_result` (drift branch) and `local_gate_infra_relaunch.py` `_local_gate_infra_relaunch` likewise clear the claim before relaunching.
- `_local_gate_launch`: when `ensure_branch_worktree(self.repo_root, branch, self._layout.worktrees)` returns `None` it sets `entry["outcome"] = "error"`, `entry["detail"] = f"could not attach a worktree for {branch!r}"` and returns `False`. Every other failure in the same function (no resolvable test command, base sync merge failure, suite runner spawn failure) calls `self._local_merge_error_escalate(...)`.
- The approved-record walk in `_local_merge_approved`: with no claim and no adoptable runner it calls `_local_gate_launch(..., reason="new")` without counters, and the claim write in `_local_gate_launch` writes `local_suite_resync_count`, `local_suite_orphan_count` and `local_suite_infra_relaunch_count` from parameters that default to 0.
- `src/charlie_work/local_lane.py`, `ensure_branch_worktree` returns `None` when `git worktree add` fails. It can also fail when `git worktree list` fails, because `list_worktrees` in `worktree.py` returns `[]` on a git failure and the add is then attempted for a branch that is already checked out.
- The attach failure surfaces only as an `error` entry in the Repo pass result's `merges` list (`local_lanes.py`), not in `events.db` and not as an Escalation.
- Reproduced through `app._local_merge_approved()` with a fake `launch_suite_gate`: one orphan relaunch (`local_suite_orphan_count == 1`), then an orphan pass with `ensure_branch_worktree` patched to return `None`, then a normal pass. The record ends `approved` with `local_suite_orphan_count == 0`.

## Cause

The relaunch paths clear the claim before attempting the launch, and the worktree attach failure is the one launch failure that neither escalates nor persists the bumped counter. The next pass sees an unclaimed approved record and starts a fresh episode with counters at 0, although no terminal resolution happened.

## Change

- In `_local_gate_launch` in `src/charlie_work/orchestration/local_merge_gate.py`, in the `worktree_path is None` branch: keep setting `entry["outcome"] = "error"` and `entry["detail"]` as today. Then, when `reason != "new"`, call `self._local_merge_error_escalate(pr_number, issue_number, branch, detail)` with `detail = f"could not attach a worktree for {branch!r} on a {reason} relaunch of the merge gate for pr-{pr_number}"`, using the default escalation reason `local_merge_error`. Return `False` in both cases.
- When `reason == "new"`, behaviour is unchanged: no Escalation, return `False`, retry on the next pass.
- Do not change: `_local_gate_launch`'s signature, the `reason` strings (`"new"`, `"orphaned_gate"`, `"resync"`, `"infra_relaunch"`, and the adopt path's), the escalation reason `local_merge_error`, the `local_merge_failed` event kind, the counter field names, or `ensure_branch_worktree`. Labels come from `self.config.labels` inside `_local_merge_error_escalate` as today; do not hard-code label strings. State writes stay atomic and the Event goes through `_record_event` inside the existing helper.

## Tests

Add `tests/test_local_merge_gate_attach_failure.py`. The first test fails today (record ends `approved` with orphan count 0) and must pass after the fix. The second test passes today and must keep passing: it pins that a first-launch attach failure stays a retry.

```python
"""A merge-gate relaunch whose worktree attach fails must end the gate
episode terminally, not silently restart its relaunch counters.

A first launch (reason "new") whose attach fails stays a per-pass retry.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from charlie_work.local_suite_runner import SuiteGateLaunch
from charlie_work.state import load_state_locked

from _local_gate_async_fixtures import (  # noqa: E402
    UNALLOCATABLE_PID,
    _adopt_and_approve,
    _event_kinds,
    _init_repo,
    _lane_app,
    _make_branch,
    _no_windows_child_enumeration,  # noqa: F401 -- registers the kill-stub autouse fixture
)


@pytest.fixture
def lane_repo() -> Path:
    return Path(tempfile.mkdtemp(prefix="cw-gate-attach-"))


def _fake_launch(worktree_path, suite_argv, *, paths, head_sha, base_sha, env=None):
    paths.gate_dir.mkdir(parents=True, exist_ok=True)
    for stale in (paths.result, paths.pid_file, paths.runner_stderr):
        stale.unlink(missing_ok=True)
    return SuiteGateLaunch(pid=UNALLOCATABLE_PID, process_start_time=None, paths=paths)


def test_attach_failure_on_relaunch_escalates(
    lane_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work.orchestration import local_merge_gate

    monkeypatch.setattr("charlie_work.local_suite_runner.launch_suite_gate", _fake_launch)
    _init_repo(lane_repo)
    issues_dir = lane_repo / "docs" / "issues"
    head = _make_branch(lane_repo, "agent/issue-7-x", "a.py", "a = 1\n")
    app = _lane_app(lane_repo, issues_dir)
    _adopt_and_approve(app, issues_dir, 7, "agent/issue-7-x", head)

    assert app._local_merge_approved()[0]["outcome"] == "suite_launched"
    assert app._local_merge_approved()[0]["reason"] == "orphaned_gate"
    assert load_state_locked(app.paths.state_file)["prs"]["7"]["local_suite_orphan_count"] == 1

    # Second orphan; its relaunch cannot attach a worktree this pass.
    real_attach = local_merge_gate.ensure_branch_worktree
    monkeypatch.setattr(local_merge_gate, "ensure_branch_worktree", lambda *a, **k: None)
    app._local_merge_approved()
    monkeypatch.setattr(local_merge_gate, "ensure_branch_worktree", real_attach)

    app._local_merge_approved()

    record = load_state_locked(app.paths.state_file)["prs"]["7"]
    assert record["status"] == "escalated", (
        "the gate episode's orphan counter went back to "
        f"{record.get('local_suite_orphan_count')} with no terminal resolution"
    )
    assert record.get("escalation_reason") == "local_merge_error"
    assert "local_merge_failed" in _event_kinds(app)


def test_attach_failure_on_first_launch_retries(
    lane_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work.orchestration import local_merge_gate

    monkeypatch.setattr("charlie_work.local_suite_runner.launch_suite_gate", _fake_launch)
    _init_repo(lane_repo)
    issues_dir = lane_repo / "docs" / "issues"
    head = _make_branch(lane_repo, "agent/issue-7-x", "a.py", "a = 1\n")
    app = _lane_app(lane_repo, issues_dir)
    _adopt_and_approve(app, issues_dir, 7, "agent/issue-7-x", head)

    real_attach = local_merge_gate.ensure_branch_worktree
    monkeypatch.setattr(local_merge_gate, "ensure_branch_worktree", lambda *a, **k: None)
    assert app._local_merge_approved()[0]["outcome"] == "error"
    record = load_state_locked(app.paths.state_file)["prs"]["7"]
    assert record["status"] == "approved"
    monkeypatch.setattr(local_merge_gate, "ensure_branch_worktree", real_attach)

    assert app._local_merge_approved()[0]["outcome"] == "suite_launched"
```

Existing tests: no test exercises `ensure_branch_worktree` returning `None` inside the gate (`tests/test_local_issues_merge_gate.py` mentions it only in a docstring; `tests/test_local_lane.py` and `tests/test_local_lane_worktree.py` test the helper itself). The orphan and resync bound tests in `tests/test_local_merge_gate_async.py` must pass unchanged. Never delete or skip a test.

Run `uv run --extra dev pytest -q --tb=short tests/test_local_merge_gate_attach_failure.py tests/test_local_merge_gate_async.py` and `uv run ruff check .`.

## Out of scope

- Option (b): moving the counter reset to terminal resolutions and `charlie unescalate`, and carrying counters into `reason="new"` launches.
- The other two reset routes (stale green pairing dropped before a `reason="new"` launch; a crash between the claim clear and the relaunch's claim write).
- Making `ensure_branch_worktree` or `list_worktrees` more robust to git failures.
- Counter carry-over between orphan and resync relaunches, and the result-read versus liveness-probe race in `_local_gate_poll`. Those are tracked separately.

Background: docs/design/2026-12-11-deepening-local-merge-gate.md (proposed design, not yet merged).

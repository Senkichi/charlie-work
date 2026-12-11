<!-- Held issue draft. Waits on: LMG-Q1, LMG-Q3. Not filed. File with labels bug and automated-ready once decided, then delete this file. -->

# Orphan and resync relaunches reset each other's counter, so an alternating gate episode relaunches without bound

On the Local path, the merge gate bounds its two self-healing relaunches: at most 3 orphan relaunches (runner died without a result) and 3 resync relaunches (base or head moved under a finished suite) per gate episode, after which it escalates with `local_merge_error`. Today each of those relaunches writes the other kind's counter back to 0. A gate episode that alternates orphan, resync, orphan, resync never passes either bound, so the full suite reruns forever and the record never reaches the Operator queue.

This burns suite-hours on exactly the repo the bounds exist to protect (a busy Local path repo with flaky host conditions) and leaves the PR record stuck in `approved` with no Escalation.

## Evidence

- `src/charlie_work/orchestration/local_merge_gate.py`, comment above `LOCAL_SUITE_GATE_MAX_RESYNCS` / `LOCAL_SUITE_GATE_MAX_ORPHANS`: both are per gate episode counters, "the launch write sets them explicitly, and only a terminal resolution (merge / rework / escalation) ends the episode".
- `_local_gate_launch` takes `resync_count`, `orphan_count` and `infra_relaunch_count`, each defaulting to `0`, and its claim write (`_local_gate_update` with the `local_suite_launched` event) always writes all three as `local_suite_resync_count`, `local_suite_orphan_count`, `local_suite_infra_relaunch_count`.
- The orphan arm at the end of `_local_gate_poll` computes `orphans` from `record["local_suite_orphan_count"]` and calls `_local_gate_launch(reason="orphaned_gate", orphan_count=orphans, infra_relaunch_count=...)` with no `resync_count`, so the resync counter is written as 0.
- The drift branch of `_local_gate_resolve_result` computes `resyncs` from `record["local_suite_resync_count"]` and calls `_local_gate_launch(reason="resync", resync_count=resyncs, infra_relaunch_count=...)` with no `orphan_count`, so the orphan counter is written as 0.
- `_local_gate_clear_claim` (docstring: "counters survive for the bound checks") does not touch the counters, so the omitted keyword in the launch call is the only thing that zeroes them.
- `src/charlie_work/orchestration/local_gate_infra_relaunch.py`, `_local_gate_infra_relaunch` already carries all three, with the comment "Carry the sibling bounds: resetting them here would let an infra/orphan/resync alternation evade every one of the three."
- Reproduced through `app._local_merge_approved()` with a fake `launch_suite_gate` returning an unallocatable pid: after one orphan relaunch then one resync relaunch the record shows `local_suite_orphan_count == 0`; 9 alternating cycles (18 relaunches) left the record `approved`, never `escalated`.

## Cause

The two relaunch call sites pass only the counter they bump (plus the infra counter). Because `_local_gate_launch` defaults the other counter to 0 and writes every counter on each launch, each relaunch erases the other kind's progress toward its bound.

## Change

- In `_local_gate_poll` (orphan arm, `reason="orphaned_gate"`), add `resync_count=int(record.get("local_suite_resync_count") or 0)` to the `_local_gate_launch` call.
- In `_local_gate_resolve_result` (drift branch, `reason="resync"`), add `orphan_count=int(record.get("local_suite_orphan_count") or 0)` to the `_local_gate_launch` call.
- Remove the `= 0` defaults from `_local_gate_launch`'s `resync_count`, `orphan_count` and `infra_relaunch_count` keyword-only parameters, so a future call site cannot silently drop one. Update every caller to pass all three explicitly: the `reason="new"` launch in the approved-record walk passes `0` for all three (a new episode still starts at zero; do not change that), the adopt path and `_local_gate_infra_relaunch` already pass values. Grep `src/` and `tests/` for `_local_gate_launch(` and fix every call.
- Do not change: the bound values (3 and 3), the on-disk field names `local_suite_resync_count` / `local_suite_orphan_count` / `local_suite_infra_relaunch_count`, the `local_suite_launched` and `local_merge_failed` event kinds, the escalation reason `local_merge_error`, or the `reason` strings passed to `_local_gate_launch`.
- State writes keep going through `_local_gate_update` (atomic JSON write, events through `_record_event`). Do not add a new write path.

## Tests

Add `tests/test_local_merge_gate_counter_alternation.py`. It fails today on the `local_suite_orphan_count == 1` assertion and must pass after the fix.

```python
"""The orphan and resync relaunches must carry each other's counter.

``LOCAL_SUITE_GATE_MAX_ORPHANS`` / ``LOCAL_SUITE_GATE_MAX_RESYNCS`` are
per gate episode counters that only a terminal resolution ends. An orphan
relaunch then a resync relaunch, alternating, must escalate once either
bound is passed.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

import pytest

from charlie_work.local_suite_runner import SuiteGateLaunch
from charlie_work.state import load_state_locked

from _local_gate_async_fixtures import (  # noqa: E402
    UNALLOCATABLE_PID,
    _adopt_and_approve,
    _commit_file,
    _gate_paths,
    _init_repo,
    _lane_app,
    _make_branch,
    _no_windows_child_enumeration,  # noqa: F401 -- registers the kill-stub autouse fixture
)


@pytest.fixture
def lane_repo() -> Path:
    return Path(tempfile.mkdtemp(prefix="cw-gate-alt-"))


def _fake_launch(
    worktree_path: Path,
    suite_argv: list[str],
    *,
    paths: Any,
    head_sha: str,
    base_sha: str | None,
    env: dict[str, str] | None = None,
) -> SuiteGateLaunch:
    # Same scrub as the real launch; the pid is unallocatable, so the next
    # pass reads the runner as dead (an orphan).
    paths.gate_dir.mkdir(parents=True, exist_ok=True)
    for stale in (paths.result, paths.pid_file, paths.runner_stderr):
        stale.unlink(missing_ok=True)
    return SuiteGateLaunch(pid=UNALLOCATABLE_PID, process_start_time=None, paths=paths)


def _write_drifting_result(app: Any, repo: Path, n: int) -> None:
    """A head-matched result lands, then the base moves under it: a resync."""
    record = load_state_locked(app.paths.state_file)["prs"]["7"]
    paths = _gate_paths(app, 7)
    paths.result.write_text(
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


def test_orphan_resync_alternation_escalates_within_the_bounds(
    lane_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("charlie_work.local_suite_runner.launch_suite_gate", _fake_launch)
    _init_repo(lane_repo)
    issues_dir = lane_repo / "docs" / "issues"
    head = _make_branch(lane_repo, "agent/issue-7-x", "a.py", "a = 1\n")
    app = _lane_app(lane_repo, issues_dir)
    _adopt_and_approve(app, issues_dir, 7, "agent/issue-7-x", head)

    assert app._local_merge_approved()[0]["outcome"] == "suite_launched"

    # First orphan, then a resync: the resync relaunch must keep the orphan count.
    assert app._local_merge_approved()[0]["reason"] == "orphaned_gate"
    _write_drifting_result(app, lane_repo, 0)
    assert app._local_merge_approved()[0]["reason"] == "resync"
    record = load_state_locked(app.paths.state_file)["prs"]["7"]
    assert record["local_suite_resync_count"] == 1
    assert record["local_suite_orphan_count"] == 1, (
        "resync relaunch reset the orphan counter"
    )

    # Keep alternating: 4 orphans (bound 3) must escalate well inside 10 cycles.
    status = record["status"]
    for cycle in range(1, 10):
        app._local_merge_approved()  # orphan
        status = load_state_locked(app.paths.state_file)["prs"]["7"]["status"]
        if status == "escalated":
            break
        _write_drifting_result(app, lane_repo, cycle)
        app._local_merge_approved()  # resync
        status = load_state_locked(app.paths.state_file)["prs"]["7"]["status"]
        if status == "escalated":
            break
    assert status == "escalated", "orphan/resync alternation relaunched without bound"
```

Existing tests: `tests/test_local_merge_gate_async.py` checks each bound on its own (the orphan loop asserting `local_suite_orphan_count == orphan` and the resync loop asserting `local_suite_resync_count == resync`). They do not pin the reset and must keep passing unchanged. If removing the parameter defaults breaks a test that calls `_local_gate_launch` directly, pass the missing counters explicitly in that test; never delete or skip a test.

Run `uv run --extra dev pytest -q --tb=short tests/test_local_merge_gate_counter_alternation.py tests/test_local_merge_gate_async.py` and `uv run ruff check .`.

## Out of scope

- Changing the bound values, or replacing the 3 + 3 + 2 bounds with one combined episode bound.
- Counter resets on other routes (a worktree attach failure during a relaunch, a stale green pairing dropped before a `reason="new"` launch, a crash between the claim clear and the relaunch's claim write). Those are tracked separately.
- The race where a result lands between the result read and the liveness probe in `_local_gate_poll`. Tracked separately.
- Any restructuring of `local_merge_gate.py`.

Background: docs/design/2026-12-11-deepening-local-merge-gate.md (proposed design, not yet merged).

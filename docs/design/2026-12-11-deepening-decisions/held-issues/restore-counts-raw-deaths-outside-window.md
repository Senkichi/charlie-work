<!-- Held issue draft. Waits on: RLD-Q4. Not filed. File with labels bug and automated-ready once decided, then delete this file. -->

# The dead-session Rework restore compares its caps against the raw worker_death_at history, ignoring the window

When the dead-session lane restores a Rework Worker that died for an ordinary (non-throttle, non-deterministic) reason, it compares the death-loop and no-op caps against the full, unwindowed `worker_death_at` history. Deaths older than `watchdog.redispatch_window_minutes`, or older than a no-op checkpoint, still count. `redispatch_at` in the same comparison is windowed, so the two sides of the comparison cover different time ranges.

Operationally, an issue with crash history from earlier days is escalated as `worker_death_loop` after a single in-window death, and old deaths are subtracted from the no-op count, which can hide genuine no-op stagnation. `worker_death_at` is never pruned on write (only an unescalate clears it), so long-lived PRs reach this path.

## Evidence

- `src/charlie_work/dead_worker_sweep/effects_rework.py`, `_reap_restore_rework_requested`: on the non-throttle, non-immediate arm, `worker_death_at = _credit_worker_death(entry, kind=failure_kind)`.
- `src/charlie_work/dispatch_selection.py`, `_credit_worker_death`: returns `_normalized_timestamps(entry.get("worker_death_at")) + [timestamp]`, the raw history plus this death. Its docstring (issue 1784 finding 4) says the raw list is what gets persisted and "Only the read-time windowed accessors bound what a cap check considers 'recent'".
- Back in `_reap_restore_rework_requested`, that raw list feeds `no_op_count = max(0, len(redispatch_at) - len(worker_death_at))`, `death_count = len(worker_death_at)`, and `_paired_death_count(redispatch_at=redispatch_at, worker_death_at=worker_death_at)`, which returns the smaller of the two lengths. `redispatch_at` is `_windowed_redispatch_at(...)`.
- The dispatch-side pre-check in `src/charlie_work/orchestration/state_dispatch_rework.py`, `_dispatch_rework_impl`, windows both lists (`_wf._windowed_redispatch_at` and `_wf._windowed_worker_death_at`) for the same comparison.
- Reproduced with the test below at the default cap of 3: 3 in-window redispatches and 4 deaths from about 24 hours earlier. In the window that is at most 4 redispatches and 1 death, so neither cap should trip, yet the issue ends `escalated` with `worker_death_loop`. The control with no old deaths restores to `rework_requested`.

## Cause

The non-throttle arm uses the single value returned by `_credit_worker_death` for two jobs: the list to persist (which must be raw) and the tally to compare (which must be windowed). The other arm already uses `_windowed_worker_death_at`, so only the crediting arm compares raw history.

## Change

- In `src/charlie_work/dead_worker_sweep/effects_rework.py`, `_reap_restore_rework_requested`, split the two jobs:
  - On the crediting arm (`not immediate_escalation and not provider_throttled`): `worker_death_at_raw = _credit_worker_death(entry, kind=failure_kind)` and `death_tally = _windowed_worker_death_at({**entry, "worker_death_at": worker_death_at_raw}, window_minutes=config.watchdog.redispatch_window_minutes)`. Call `_credit_worker_death` exactly once (it records the failure kind on `entry["worker_death_failure_kinds"]`).
  - On the other arm: `death_tally = _windowed_worker_death_at(entry, window_minutes=config.watchdog.redispatch_window_minutes)` as today.
  - Use `death_tally` for `no_op_count`, `death_count` (and so the `worker_death_count` event payload value), and `_paired_death_count`.
  - On the crediting arm, persist `worker_death_at_raw` wherever the function writes `worker_death_at` today: `issue_extra["worker_death_at"]` on the escalation branch and `entry["worker_death_at"]` on the restore branch.
- `_windowed_worker_death_at` also floors at the no-op checkpoint (`_no_op_window_start`); that is intended and matches the dispatch-side pre-check.
- Do not change `_credit_worker_death`, `_windowed_worker_death_at`, `_paired_death_count`, the cap comparisons (`>`), on-disk field names, event kinds, or escalation reason strings. State writes stay on `write_gate.save_state`, events on `write_gate.append_event`.

## Tests

Add `tests/test_rework_restore_windowed_death_tally.py` with the test below. The `old_deaths` case fails today (`('escalated', 'worker_death_loop')`) and must pass after the fix. The `control` case passes today and must keep passing. The last assertion pins that the raw history is still persisted.

```python
"""The dead-session Rework restore must compare its caps against windowed
``worker_death_at`` while still persisting the raw history. The control has
no old deaths."""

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


@pytest.mark.parametrize("old", [True, False], ids=["old_deaths", "control"])
def test_restore_death_loop_ignores_deaths_outside_the_window(tmp_path: Path, old: bool) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(
            dispatch_command=(sys.executable, "-c", "import sys; print(sys.argv[1])", "{issue_number}")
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

    recent_redispatches = [_iso(m) for m in (30, 20, 10)]
    old_deaths = [_iso(m) for m in (1500, 1490, 1480, 1470)] if old else []
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "status": "dispatched",
            "worker_pid": 99999,
            "worker_process_start_time": 1234567890.0,
            "branch_name": "agent/issue-123-fix-search",
            "redispatch_at": recent_redispatches,
            "worker_death_at": old_deaths,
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
    log_path.write_text("Error: worker exited before its first turn.\n", encoding="utf-8")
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
    entry = load_state(paths.state_file)["issues"]["123"]
    assert entry["status"] == "rework_requested", (entry.get("status"), entry.get("escalation_reason"))
    if old:
        # The raw history must still be persisted.
        assert set(old_deaths) <= set(entry["worker_death_at"])
```

No existing test pins the raw tally. All of `tests/test_charlie_work_classify_dead_rework.py`, `tests/test_issue_1684_quota_classifier.py`, and `tests/test_rework_throttle_exemption*.py` must keep passing; their seeds are all in-window, so the windowed tally equals the raw one there.

## Out of scope

- Whether the restore should append its own `redispatch_at` stamp; that has its own issue.
- The throttle arm writing a windowed `worker_death_at` back to the State cache; that has its own issue.
- `_dispatch_rework_impl` in `state_dispatch_rework.py` persisting a windowed `prior_deaths` on its death-loop escalation (the same write-time truncation pattern on the dispatch side).

Background: docs/design/2026-12-11-deepening-rework-launch-decision.md (proposed design, not yet merged).

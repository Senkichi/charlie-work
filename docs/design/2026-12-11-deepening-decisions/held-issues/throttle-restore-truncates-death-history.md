<!-- Held issue draft. Waits on: RLD-Q4. Not filed. File with labels bug and automated-ready once decided, then delete this file. -->

# A provider-throttle death in the dead-session Rework restore deletes recorded deaths from worker_death_at

When the dead-session lane restores a Rework Worker that died on a provider throttle (`rate_limited`, `quota_exhausted`, `provider_auth`), it writes the windowed view of `worker_death_at` back to the State cache. Every recorded death older than `watchdog.redispatch_window_minutes`, or older than a no-op checkpoint, is deleted.

A throttle death credits nothing, so it should leave `worker_death_at` untouched. The loss is silent and shows up later: a wider window under-counts deaths, and the `worker_death_failure_kinds` map (issue 2002) has keys that no longer appear in `worker_death_at`. Throttle waves are common, so many issues are affected at once.

## Evidence

- `src/charlie_work/dead_worker_sweep/effects_rework.py`, `_reap_restore_rework_requested`: when the arm is the throttle arm or the immediate-escalation arm, `worker_death_at = _windowed_worker_death_at(entry, window_minutes=config.watchdog.redispatch_window_minutes)`.
- The restore branch (`else:` after `if should_escalate:`) then does `if not immediate_escalation: entry["worker_death_at"] = worker_death_at`. A throttle death is not an immediate escalation, so it reaches this write with the windowed list.
- The escalation branch writes `issue_extra["worker_death_at"]` only when `not immediate_escalation`, and a throttle death never escalates here, so that branch is not affected.
- `src/charlie_work/dispatch_selection.py`, `_credit_worker_death` docstring (issue 1784 finding 4): "pre-truncating by the current redispatch_window_minutes at write time silently discards timestamps a later, wider window would want to see."
- Reproduced with the test below: 4 deaths from about 24 hours earlier, then a restore on a free-model rate-limit death. Preconditions hold (`status` is `rework_requested`, `last_rework_failure_kind` is `rate_limited`), and afterwards `worker_death_at` is `[]`.

## Cause

One local variable holds both the comparison tally and the value to persist. On the throttle arm that variable is the windowed tally, and the restore branch persists it whenever the arm is not an immediate escalation.

## Change

- In `src/charlie_work/dead_worker_sweep/effects_rework.py`, `_reap_restore_rework_requested`:
  - Keep the windowed list only as the cap comparison tally on the throttle and immediate-escalation arms.
  - On the restore branch, write `entry["worker_death_at"]` only when this call credited a death (the arm where `not immediate_escalation and not provider_throttled`), and write the raw list returned by `_credit_worker_death` there. On the throttle arm, leave `entry["worker_death_at"]` exactly as loaded from the State cache.
  - Name the condition once, for example `death_credited = not immediate_escalation and not provider_throttled`, and use it both to choose the arm and to guard the write.
- Do not change the immediate-escalation arm's behaviour (it does not persist `worker_death_at`), the throttle refund in `exempt_provider_throttle_rework_death`, the `redispatch_at` write, on-disk field names, event kinds, or escalation reasons. State writes stay on `write_gate.save_state`.

## Tests

Add `tests/test_throttle_restore_keeps_death_history.py` with the test below. It fails today (`worker_death_at` is `[]`) and must pass after the fix.

```python
"""On a provider-throttle death the dead-session Rework restore must not
overwrite ``worker_death_at`` with its windowed view. The raw history is
persisted; only read-time accessors window it (issue 1784 finding 4)."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401
from _fakes_github import FakeGitHub
from _rework_dispatch_fixtures import _wg
from charlie_work.config import DevinConfig, OrchestratorConfig, WorkerRoleConfig
from charlie_work.devin_shell import SessionRecord
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state, state_lock
from charlie_work.workflow import _classify_dead_sessions_and_update_throttle_state

RATE_LIMIT_LINE = (
    "Error: Agent error: Reached free model rate limit. Upgrade to Max for higher "
    "limits, or switch to a different model. Your limit will reset in 45 minutes."
)


def test_throttle_restore_keeps_raw_worker_death_history(tmp_path: Path) -> None:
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
    old_deaths = [_iso(m) for m in (1500, 1490, 1480, 1470)]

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
    log_path.write_text("applying rework\n" + RATE_LIMIT_LINE + "\n", encoding="utf-8")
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

    state_after = load_state(paths.state_file)
    entry = state_after["issues"]["123"]
    # Precondition: the restore took the throttle arm (not escalated).
    assert entry["status"] == "rework_requested", entry.get("escalation_reason")
    assert state_after["prs"]["456"]["last_rework_failure_kind"] in (
        "rate_limited",
        "quota_exhausted",
    ), state_after["prs"]["456"]
    # The recorded deaths outside the window must survive the write.
    assert set(old_deaths) <= set(entry.get("worker_death_at") or []), entry.get(
        "worker_death_at"
    )
```

No existing test pins the truncation. The throttle tests in `tests/test_rework_throttle_exemption*.py` and `tests/test_issue_1684_quota_classifier.py` assert `not entry.get("worker_death_at")` on empty seeds; they keep passing when the field is left untouched and must not be changed.

## Out of scope

- How the crediting arm computes its cap tally (raw versus windowed); that has its own issue.
- Whether the restore appends its own `redispatch_at` stamp; that has its own issue.
- The windowed `redispatch_at` write, which every lane does and is not part of this defect.
- `_dispatch_rework_impl` persisting a windowed `prior_deaths` on its death-loop escalation.

Background: docs/design/2026-12-11-deepening-rework-launch-decision.md (proposed design, not yet merged).

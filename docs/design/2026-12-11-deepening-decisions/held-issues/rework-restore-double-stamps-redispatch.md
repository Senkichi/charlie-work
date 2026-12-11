<!-- Held issue draft. Waits on: RLD-Q2. Not filed. File with labels bug and automated-ready once decided, then delete this file. -->

# A Rework launch and the dead-session restore of the same Worker both stamp redispatch_at, so a death counts as a no-op

## Decision needed

The extra stamp in the restore lane was added on purpose (the code comment cites issue 315 finding 2), and one existing test asserts it. Later contracts treat the launch stamp written by `_dispatch_rework_impl` as the one record of an attempt: issue 1134 separated deaths from no-ops as `no_op_count = len(redispatch_at) - len(worker_death_at)`, and the issue 2282 throttle refund removes "the session's own redispatch_at stamp". The operator must confirm that this later contract supersedes the issue 315 rationale. Recommendation: confirm, and apply the Change below. Issue 315's goal (the cap must be able to trip) is already met by the launch stamp that issue 165 added to every successful Rework launch.

When a Rework Worker dies and the dead-session lane restores the issue to `rework_requested`, the restore appends a second `redispatch_at` stamp for the same attempt and credits one death. One launch-and-death cycle therefore leaves two `redispatch_at` stamps and one `worker_death_at` stamp, which reads as one no-op.

Operationally, a Rework Worker that keeps crashing escalates as `redispatch_cap_exceeded` (triage: "worker is spinning") instead of `worker_death_loop` (triage: "check the worktree for stranded work"), and a cycle earlier than the cap intends. The operator is sent to the wrong triage and loses the stranded-commit payload that the `worker_death_loop` arm attaches.

## Evidence

- `src/charlie_work/orchestration/state_dispatch_rework.py`, `_dispatch_rework_impl`, launch-success block (`if ok:`, around line 1420, commented issue 165): appends one stamp, `_wf._windowed_redispatch_at(entry, ...) + [now]`, and persists it.
- `src/charlie_work/dead_worker_sweep/effects_rework.py`, `_reap_restore_rework_requested` (around line 258): `redispatch_at = _windowed_redispatch_at(...)`, then `if not provider_throttled: redispatch_at = redispatch_at + [now]`. The value is persisted on the restore branch (`entry["redispatch_at"] = redispatch_at`) and on the escalation branch (`issue_extra["redispatch_at"]`).
- The same function credits the death with `_credit_worker_death(entry, kind=failure_kind)` and computes `no_op_count = max(0, len(redispatch_at) - len(worker_death_at))`.
- `src/charlie_work/rework_attempt_exemption.py` module docstring: every Rework dispatch stamps `redispatch_at` in `_dispatch_rework_impl`, and a dispatch stamp with no matching death "is exactly what a no-op looks like".
- The orphan sweep credit seam in `src/charlie_work/dead_worker_classification.py` credits a death without adding a `redispatch_at` stamp, so the two lanes disagree on the same kind of death.
- Reproduced with the test below: after a real `dispatch_rework` launch and one `_reap_restore_rework_requested` with `failure_kind=None`, `redispatch_at` holds two timestamps.
- Hand trace from the code, not run, with the default cap of 3 on a pure death loop: today L1 gives r=1; D1 gives r=2, d=1; L2 gives r=3; D2 gives r=4, d=2; at L3 the launch-success cap sees 5 > 3 and escalates `redispatch_cap_exceeded`. After the fix: L1..D3 gives r=3, d=3; the dispatch-side pre-check in `_dispatch_rework_impl` sees `_paired_death_count >= 3` and escalates `worker_death_loop` before L4.

## Cause

The restore lane stamps `redispatch_at` because, when it was written, Rework launches did not stamp reliably. The launch-success block now stamps every successful Rework launch, so the restore stamp double counts the attempt, and the no-op subtraction reads every pure death as a no-op.

## Change

- In `src/charlie_work/dead_worker_sweep/effects_rework.py`, `_reap_restore_rework_requested`: remove the `if not provider_throttled: redispatch_at = redispatch_at + [...]` append. `redispatch_at` is the windowed list as loaded (`_windowed_redispatch_at(entry, window_minutes=config.watchdog.redispatch_window_minutes)`); it already holds this attempt's launch stamp. Use it unchanged for `no_op_count`, `_paired_death_count`, the persisted `entry["redispatch_at"]`, `issue_extra["redispatch_at"]`, and the `redispatch_count` event payload value.
- Rewrite the issue 315 finding 2 comment above that code to say the launch stamp written by `_dispatch_rework_impl` is the attempt record and this lane only reads it.
- Keep the strict `>` comparisons for `death_loop` and `no_op_loop` unchanged.
- Do not change the death credit (`_credit_worker_death`), the throttle arm, `exempt_provider_throttle_rework_death`, the launch-success block in `state_dispatch_rework.py`, any on-disk field name (`redispatch_at`, `worker_death_at`), any event kind (`session_failed_escalated`, `rework_requeued`) or escalation reason string.
- State writes keep going through `write_gate.save_state` and events through `write_gate.append_event`, as today.

## Tests

Add `tests/test_rework_restore_single_stamp.py` with the test below. It fails today (`redispatch_at` has 2 entries) and must pass after the fix.

```python
"""A Rework launch stamps ``redispatch_at`` once; the dead-session restore of
that same Worker must not stamp it again, so one launch-and-death cycle is not
a no-op."""

from __future__ import annotations

import dataclasses
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

from _dead_session_fixtures import _write_flat_review_decision
from _fakes_github import FakeGitHub
from _rework_dispatch_fixtures import _wg
from charlie_work.config import (
    DevinConfig,
    OrchestratorConfig,
    WatchdogConfig,
    WorkerRoleConfig,
)
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state, state_lock
from charlie_work.workflow import OrchestratorApp

ISSUE, PR, HEAD = 123, 456, "sha-abc123"


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _dispatch(app: OrchestratorApp) -> Any:
    import charlie_work.host as host_pkg
    from charlie_work.adapters import SessionDispatchResult
    from charlie_work.host.fakes import FakeWorkerLauncher

    def fake_dispatch_sessions(_repo_root, _manifest, _results, _settings, requests):
        return [
            SessionDispatchResult(
                issue_number=r.issue_number,
                issue_title=r.issue_title,
                prompt_path=str(r.prompt_path),
                branch_name=r.branch_name,
                adapter="command",
                ok=True,
                pid=99999,
                process_start_time=datetime.now(UTC).isoformat(),
            )
            for r in requests
        ]

    ports = dataclasses.replace(
        host_pkg.current(), worker_launch=FakeWorkerLauncher([fake_dispatch_sessions])
    )
    with (
        patch.object(host_pkg, "_ACTIVE", ports),
        patch("charlie_work.process_utils._enumerate_child_pids", lambda _pid: []),
    ):
        return app.dispatch_rework()


def test_one_launch_and_one_death_is_not_a_no_op(tmp_path: Path) -> None:
    from charlie_work.dead_worker_sweep.effects_rework import _reap_restore_rework_requested
    from charlie_work.worker import WorkerView

    config = OrchestratorConfig(
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "print('ok')")),
        worker=WorkerRoleConfig(harness="command"),
        watchdog=WatchdogConfig(max_auto_redispatch=3, redispatch_window_minutes=240),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeGitHub(repo_root=tmp_path)
    gh.issues[0]["labels"] = [{"name": config.labels.needs_rework}]
    paths.root.mkdir(parents=True, exist_ok=True)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"][str(ISSUE)] = {
            "number": ISSUE,
            "title": "Fix search",
            "url": "https://example.test/issues/123",
            "status": "rework_requested",
            "branch_name": "agent/issue-123-fix-search",
        }
        state["prs"][str(PR)] = {
            "number": PR,
            "issue_number": ISSUE,
            "decision": "request_changes",
            "reviewed_head_sha": HEAD,
        }
        save_state(paths.state_file, state)
    _write_flat_review_decision(paths, PR, "request_changes", HEAD)
    (paths.prs / f"pr-{PR}" / "rework-prompt.md").write_text("Fix the issues", encoding="utf-8")
    app = OrchestratorApp(tmp_path, paths, config, gh)

    # Launch: the real Rework dispatch stamps redispatch_at once.
    _dispatch(app)
    entry = load_state(paths.state_file)["issues"][str(ISSUE)]
    assert entry["status"] == "dispatched"
    assert len(entry["redispatch_at"]) == 1

    # Death: the dead-session restore of that Worker, an ordinary crash.
    worker = WorkerView(
        adapter_kind="devin",
        issue_number=ISSUE,
        repo_key="",
        pid=None,
        started_at=_now(),
        process_start_time=None,
        log_path=str(tmp_path / "issue-123.log"),
        worktree_path=str(tmp_path / "wt" / "issue-123"),
        error=None,
        failure_kind=None,
        reclaimed=None,
        branch="agent/issue-123-fix-search",
    )
    _reap_restore_rework_requested(
        paths.state_file,
        gh,
        config,
        {ISSUE: list(gh.prs)},
        worker,
        failure_kind=None,
        repo_root=None,
        write_gate=_wg(paths.state_file),
    )

    entry = load_state(paths.state_file)["issues"][str(ISSUE)]
    assert entry["status"] == "rework_requested"
    assert len(entry["worker_death_at"]) == 1
    # One attempt, one death: no no-op may be recorded.
    assert len(entry["redispatch_at"]) == 1, entry["redispatch_at"]
```

Existing tests that pin the old behaviour. Update each as described; do not delete or skip any of them.

- `tests/test_charlie_work_classify_dead_rework.py::test_classify_dead_rework_session_returns_to_rework_requested`: it seeds `redispatch_at: ["2020-01-01T00:00:00Z"]` and asserts the restore appended a fresh stamp. Re-seed `redispatch_at` with the 2020 stamp plus one in-window stamp for the current launch (for example now minus 1 minute), and assert the persisted list equals exactly that one in-window stamp (the 2020 stamp is still windowed out, and nothing is appended). Rewrite the docstring paragraph about finding 2 to say the launch stamp is the attempt record and the restore only windows it.
- `tests/test_charlie_work_classify_dead_rework.py::test_classify_dead_rework_session_escalates_at_death_cap`: it seeds 3 `redispatch_at` and 3 `worker_death_at` stamps without the current launch's stamp. Add the current launch's stamp to `redispatch_at` only (4 redispatches at, for example, 8, 6, 4, 2 minutes ago; deaths stay at 6, 4, 2). The existing assertions (`escalated`, `worker_death_loop`, `len(redispatch_at) == 4`, `len(worker_death_at) == 4`) then hold unchanged. Update the docstring to say the seed includes the dying Worker's launch stamp.
- `tests/test_charlie_work_classify_dead_rework.py::test_classify_dead_rework_session_no_op_cap_with_prior_no_ops`: it seeds 4 no-op stamps. Add a fifth in-window stamp for the current launch, keep the assertions (`redispatch_cap_exceeded`, `len(redispatch_at) == 5`, `len(worker_death_at) == 1`), and replace "the reap adds 1 redispatch + 1 death" in the docstring with "the seed includes this launch's stamp and the reap adds 1 death".
- `tests/test_issue_1684_quota_classifier.py::test_rework_restore_stalled_death_counts_caps`: `_seed_dispatched_rework` seeds no `redispatch_at`. After seeding, write one in-window `redispatch_at` stamp onto the issue entry (as the neighbouring test does with `state["issues"][str(issue_number)].update(...)`), keep the assertions, and change the docstring to "an ordinary death credits worker_death_at and keeps the launch's redispatch_at stamp".
- The throttle exemption suites (`tests/test_rework_throttle_exemption*.py`) must keep passing unchanged; the throttle arm never appended a stamp.

## Out of scope

- The raw versus windowed `worker_death_at` handling in the same function (cap tally and the throttle-arm write); that has its own issue.
- Any change to the launch-success cap in `_dispatch_rework_impl` or the dispatch-side pre-checks.
- Any change to the orphan sweep credit seam.

Background: docs/design/2026-12-11-deepening-rework-launch-decision.md (proposed design, not yet merged).

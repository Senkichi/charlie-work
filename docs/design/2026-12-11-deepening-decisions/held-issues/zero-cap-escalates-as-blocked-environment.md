<!-- Held issue draft. Waits on: RLD-Q8. Not filed. File with labels bug and automated-ready once decided, then delete this file. -->

# With watchdog.max_auto_redispatch set to 0, every Rework candidate is escalated as dispatch_blocked_environment

## Decision needed

What should `watchdog.max_auto_redispatch: 0` mean for Rework dispatch? The comment on `max_foreign_writer_reaps` in `src/charlie_work/config.py` says 0 means "never redispatch", and `WatchdogConfig.max_auto_redispatch` has no lower bound.

- (a) Never redispatch: escalate every Rework candidate before launch under a cap reason that fits, such as `redispatch_cap_exceeded`.
- (b) Fall through to the existing caps: do not let the blocked-environment check trip without a recorded block, and let the other checks decide. In the code today that means a candidate whose head has not moved since `request_changes` is escalated before launch by the no-op pre-check (`no_op_count >= cap`, so 0 >= 0, as `redispatch_cap_exceeded`), and any other candidate launches once and is escalated by the launch-success cap (`len(redispatch_at) > cap`, 1 > 0) while its Worker is live.
- (c) Reject 0 when the config is parsed. This also changes the documented meaning of `max_foreign_writer_reaps = 0`, which the config comment justifies by analogy, and existing tests that use cap 0 as a fixture.

Recommendation: (b). It is the smallest change, every resulting Escalation carries a reason that describes what happened, and it reuses escalation paths that already exist and are tested. The Change below implements (b). If the operator picks (a), add a pre-launch cap-0 escalation in both the live and dry-run fork as well; if (c), replace the Change with config validation.

Today, with `watchdog.max_auto_redispatch: 0`, the blocked-environment pre-check in `dispatch_rework` trips on an empty `blocked_environment_at` list (0 >= 0). Every Rework candidate is escalated with `escalation_reason` `dispatch_blocked_environment`, although no blocked environment was ever recorded, and the check first tries a foreign-writer reap when a worktree marker exists.

The reason sends the operator to look for a foreign worktree writer that does not exist. The setting is non-default, but when it is set the effect covers every Rework candidate on every pass.

## Evidence

- `src/charlie_work/orchestration/state_dispatch_rework.py`, `_dispatch_rework_impl`, live pre-check (around line 489): `prior_blocked = _wf._windowed_blocked_environment_at(...)`, then `if len(prior_blocked) >= self.config.watchdog.max_auto_redispatch:` attempts `_reap_idle_foreign_writer` and otherwise appends to `blocked_environment_escalated`.
- Same file, dry-run fork (around line 277, commented issue 1393): `if len(dry_prior_blocked) >= self.config.watchdog.max_auto_redispatch:` appends to `dry_blocked_environment_escalated`.
- `src/charlie_work/config.py`, `WatchdogConfig.max_auto_redispatch`: no lower bound. The `max_foreign_writer_reaps` comment documents 0 for `max_auto_redispatch` as "never redispatch".
- `dispatch_blocked_environment` is defined in `src/charlie_work/dispatch_selection.py` as escalation after the same `max_auto_redispatch` budget of pre-launch environment blocks. The launch recorder in `src/charlie_work/worker_launch_outcome.py` stamps a block first and then checks `count > cap`, so it needs at least one block before it escalates.
- Reproduced with the test below: an issue in `rework_requested` with no `blocked_environment_at` and no `redispatch_at` lands in `blocked_environment_escalated`.

## Cause

The pre-check uses `>=` against the cap so that it trips once the recorded blocks reach the budget. At cap 0 an empty list already satisfies `>=`, so the check fires with no recorded block at all.

## Change

- In `src/charlie_work/orchestration/state_dispatch_rework.py`, `_dispatch_rework_impl`:
  - Live pre-check: change the condition to `if prior_blocked and len(prior_blocked) >= self.config.watchdog.max_auto_redispatch:`.
  - Dry-run pre-check: change the condition to `if dry_prior_blocked and len(dry_prior_blocked) >= self.config.watchdog.max_auto_redispatch:`.
  - Change both sites together so the dry-run keeps matching the live pass.
- Do not change the cap value semantics anywhere else, `WatchdogConfig`, the launch recorder in `worker_launch_outcome.py`, the fresh-dispatch lane, the reap logic inside the branch, escalation reason strings, event kinds, or label strings from `LabelConfig`.

## Tests

Add `tests/test_rework_zero_cap_blocked_environment.py` with the test below. It fails today (`[123]` is in `blocked_environment_escalated`) and must pass after the fix.

```python
"""With ``watchdog.max_auto_redispatch = 0`` the Rework blocked-environment
pre-check must not trip on an empty ``blocked_environment_at`` and escalate a
candidate with ``dispatch_blocked_environment`` when no block was recorded."""

from __future__ import annotations

import sys
from pathlib import Path

from _fakes_github import FakeGitHub
from charlie_work.config import (
    DevinConfig,
    OrchestratorConfig,
    WatchdogConfig,
    WorkerRoleConfig,
)
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state, state_lock
from charlie_work.workflow import OrchestratorApp


def test_zero_cap_does_not_escalate_as_blocked_environment_without_any_block(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "print('ok')")),
        worker=WorkerRoleConfig(harness="command"),
        watchdog=WatchdogConfig(max_auto_redispatch=0, redispatch_window_minutes=240),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class ReworkGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues[0]["labels"] = [{"name": config.labels.needs_rework}]

    fake_gh = ReworkGitHub()
    paths.root.mkdir(parents=True, exist_ok=True)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "title": "Fix search",
            "url": "https://example.test/issues/123",
            "status": "rework_requested",
            # No blocked_environment_at, no redispatch_at: never blocked.
        }
        save_state(paths.state_file, state)

    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    result = app.dispatch_rework()

    assert 123 not in result.data.get("blocked_environment_escalated", []), result.data
    state = load_state(paths.state_file)
    assert state["issues"]["123"].get("escalation_reason") != "dispatch_blocked_environment"
```

Existing test that relies on the old behaviour; update it, do not delete or skip it:

- `tests/test_worker_launch_failures.py::test_blocked_environment_at_cap_reaps_instead_of_escalating[rework]`: its fixture `_blocked_at_cap_app` uses `max_auto_redispatch=0` with an empty `blocked_environment_at`, and relies on the pre-check reaping once before launch. With the guard, the pre-check no longer fires and `len(entry["foreign_writer_reaps"])` comes out 1 instead of 2. In `_blocked_at_cap_app`, when `lane == REWORK`, seed the entry with one in-window block: `entry=_seed(lane, blocked_environment_at=[_stamps_ago(0.1)[0]])` (keep `_seed(lane)` for the fresh lane). The pre-check then reaps once and resets the counter, as the test expects, and the existing assertions hold. Update the docstring to say the rework lane seeds one recorded block so the pre-claim safety net has something to act on.

## Out of scope

- Options (a) and (c) above unless the operator picks one.
- Changing the meaning or documentation of `max_foreign_writer_reaps`.
- Any change to the fresh-dispatch blocked-environment handling or to `worker_launch_outcome.py`.

Background: docs/design/2026-12-11-deepening-rework-launch-decision.md (proposed design, not yet merged).

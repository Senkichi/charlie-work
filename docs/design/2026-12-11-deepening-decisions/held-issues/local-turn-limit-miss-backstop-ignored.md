<!-- Held issue draft. Waits on: RC-Q4 (step 14). Not filed. File with labels bug and automated-ready once decided, then delete this file. -->

# The Local path re-dispatches a Reviewer for a PR already at the max_consecutive_turn_limit_misses backstop

On the Local path, `_local_dispatch_reviewers` never checks `review_turn_limit_miss_streak` against `review_dispatch.max_consecutive_turn_limit_misses`. A record whose Reviewers have run out of turns that many times in a row is claimed again and launched with the already maxed turn cap. With `max_review_dispatch_attempts = 5` and `max_consecutive_turn_limit_misses = 2`, a record at streak 2 and attempt 2 gets a new Reviewer instead of an Escalation.

Operationally this wastes Reviewer budget on sessions that cannot converge, and when the record finally escalates it does so under the generic reason `max_review_dispatch_attempts_exceeded`. That reason matters beyond the diagnosis: `unescalate_reset_fields` resets fields by reason, and the generic reason clears only `review_dispatch_attempt_count`, leaving `review_turn_limit_miss_streak` at the cap. So after un-escalation the next Local Reviewer still launches with the maxed turn cap (inference from reading the reset table, not run). On defaults (3 and 3) the Local path still escalates in the same repo pass, but always with the generic reason.

## Evidence

- `src/charlie_work/orchestration/local_lanes.py`, `_local_dispatch_reviewers`: the scan over `local_pr_records(state)` blocks a record only on `review_dispatch_attempt_count >= cfg.max_review_dispatch_attempts` and appends it to `escalated`. It never compares `review_turn_limit_miss_streak` with the backstop.
- Same function: the only read of `review_turn_limit_miss_streak` is the turn cap resolution (`_wf.resolve_review_turn_cap(...)`), which raises the cap to its maximum.
- Same function, the `for pr_number in escalated:` block hard-codes `"max_review_dispatch_attempts_exceeded"` three times: the PR record's `escalation_reason`, the `_wf._escalate_issue(..., reason=...)` call, and the `review_dispatch_escalated` Event payload `reason`.
- `src/charlie_work/orchestration/misc_review_verdicts.py`: the shared verdict reaper increments `review_turn_limit_miss_streak` on turn-limit deaths, including on Local records, and the Local packet builder in `local_lanes.py` keeps the streak across rounds on the same head. So the counter grows but nothing on this path acts on it.
- `src/charlie_work/dispatch_selection.py`, `_is_review_dispatchable`: the PR path blocks when `max_consecutive_turn_limit_misses > 0` and the streak is at or above it.
- `src/charlie_work/workflow.py`, `dispatch_reviews` escalation block (around line 4732): streak at the backstop wins and escalates with `max_consecutive_turn_limit_misses_exceeded`; otherwise the attempt cap escalates with `max_review_dispatch_attempts_exceeded`.
- `src/charlie_work/config.py`, `max_consecutive_turn_limit_misses`: "After this many CONSECUTIVE turn-limit misses on one PR, escalate to a human instead of redispatching ... 0 disables the backstop." It names no path.
- `src/charlie_work/unescalate_reset_fields.py`: `max_consecutive_turn_limit_misses_exceeded` resets both `review_turn_limit_miss_streak` and `review_dispatch_attempt_count`; `max_review_dispatch_attempts_exceeded` resets only the attempt count.
- Reproduced: the acceptance test below fails today with `assert 7 not in {7, 8}`.

## Cause

The Local scan copied the attempt cap from `dispatch_reviews` but not the turn-limit miss backstop, and its Escalation block carries a single literal reason instead of a reason per record.

## Change

- In `src/charlie_work/orchestration/local_lanes.py`, `_local_dispatch_reviewers`, change `escalated` from `list[int]` to `list[tuple[int, str]]` (PR number, escalation reason).
- In the scan, replace the attempt check with this, in this order (streak first, matching `dispatch_reviews`), in the same position after the status, claim, failed cooldown, Verdict and prompt checks:
  ```python
  attempt_count = int(record.get("review_dispatch_attempt_count", 0))
  miss_streak = int(record.get("review_turn_limit_miss_streak", 0))
  if (
      cfg.max_consecutive_turn_limit_misses > 0
      and miss_streak >= cfg.max_consecutive_turn_limit_misses
  ):
      escalated.append((int(pr_key), "max_consecutive_turn_limit_misses_exceeded"))
      continue
  if attempt_count >= cfg.max_review_dispatch_attempts:
      escalated.append((int(pr_key), "max_review_dispatch_attempts_exceeded"))
      continue
  ```
- Change the loop to `for pr_number, escalation_reason in escalated:` and use `escalation_reason` in place of all three `"max_review_dispatch_attempts_exceeded"` literals in that block (record `escalation_reason`, `_wf._escalate_issue` `reason`, Event payload `reason`).
- Keep everything else in that block unchanged: `status = "escalated"`, `reason_class="mechanical"`, the Event kind `review_dispatch_escalated` and its payload keys (`pr_number`, `issue_number`, `reason`, `local`), the label transition via `_wf._escalation_edge("escalated", "mechanical")`, saving through `self.write_gate.save_state`, and `result["escalated"]` staying a list of PR numbers.
- Record Events only through `self._record_event` as today. Do not hard-code label strings; the edge already comes from `LabelConfig` through `_escalation_edge`.
- Do not change the reason strings, `unescalate_reset_fields.py`, `dispatch_selection.py`, or `workflow.py`.

## Tests

Add `tests/test_local_review_turn_limit_backstop.py`. `test_local_path_escalates_at_turn_limit_miss_backstop` and `test_local_path_streak_reason_wins_over_attempt_cap` fail today and must pass after the fix. `test_local_path_backstop_zero_disables` is a control that passes before and after.

```python
"""The Local path honours the max_consecutive_turn_limit_misses backstop."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from _local_lane_fixtures import (
    _git,
    _init_repo,
    _local_config,
    _make_branch,
    _parked_issue,
)
from _review_fixtures import _fake_claude_worker_record
from charlie_work.local_issues import LocalFileGitHub
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state, state_lock
from charlie_work.workflow import OrchestratorApp


@pytest.fixture
def launches(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    launched: list[int] = []

    def fake_launch(*args: Any, **kwargs: Any) -> Any:
        number = kwargs.get("issue_number") or args[0]
        launched.append(number)
        return _fake_claude_worker_record(number, kwargs.get("branch") or args[1])

    monkeypatch.setattr("charlie_work.workflow.launch_claude_worker", fake_launch)
    return launched


def _local_review_app(tmp_path: Path, **review_dispatch: Any) -> OrchestratorApp:
    repo = tmp_path / "localrepo"
    repo.mkdir()
    _init_repo(repo)
    issues_dir = repo / "docs" / "issues"
    config = _local_config(repo, issues_dir, review_dispatch=review_dispatch)
    gh = LocalFileGitHub(repo_root=repo, issues_dir=issues_dir)
    paths = runtime_paths(repo, config.runtime.state_dir)
    app = OrchestratorApp(repo, paths, config, gh, fleet_dir_override=str(tmp_path / "fleet"))
    for number in (7, 8):
        _make_branch(repo, f"agent/issue-{number}-x", f"f{number}.py", f"x = {number}\n")
        _git(repo, "checkout", "main")
        _parked_issue(app, issues_dir, number, f"agent/issue-{number}-x")
    app._local_review_packets()
    return app


def _set_counters(app: OrchestratorApp, pr: int, *, streak: int, attempts: int) -> None:
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"][str(pr)] = {
            **state["prs"][str(pr)],
            "review_turn_limit_miss_streak": streak,
            "review_dispatch_attempt_count": attempts,
        }
        save_state(app.paths.state_file, state)


def _escalation_events(app: OrchestratorApp) -> list[dict[str, Any]]:
    events = load_state(app.paths.state_file)["events"]
    return [e["payload"] for e in events if e["kind"] == "review_dispatch_escalated"]


def test_local_path_escalates_at_turn_limit_miss_backstop(
    tmp_path: Path, launches: list[int]
) -> None:
    app = _local_review_app(
        tmp_path,
        max_review_dispatch_attempts=5,
        max_consecutive_turn_limit_misses=2,
        max_local_review_processes=0,
    )
    _set_counters(app, 7, streak=2, attempts=2)

    result = app._local_dispatch_reviewers()

    launched_prs = {x["pr"] for x in result["launched"]}
    assert 8 in launched_prs  # control: the healthy record is still dispatched
    assert 7 not in launched_prs
    assert 7 not in launches
    assert result["escalated"] == [7]
    record = load_state(app.paths.state_file)["prs"]["7"]
    assert record["status"] == "escalated"
    assert record["escalation_reason"] == "max_consecutive_turn_limit_misses_exceeded"
    payloads = _escalation_events(app)
    assert [p["pr_number"] for p in payloads] == [7]
    assert payloads[0]["reason"] == "max_consecutive_turn_limit_misses_exceeded"
    assert payloads[0]["local"] is True


def test_local_path_streak_reason_wins_over_attempt_cap(
    tmp_path: Path, launches: list[int]
) -> None:
    app = _local_review_app(
        tmp_path,
        max_review_dispatch_attempts=3,
        max_consecutive_turn_limit_misses=3,
        max_local_review_processes=0,
    )
    _set_counters(app, 7, streak=3, attempts=3)

    app._local_dispatch_reviewers()

    record = load_state(app.paths.state_file)["prs"]["7"]
    assert record["escalation_reason"] == "max_consecutive_turn_limit_misses_exceeded"


def test_local_path_backstop_zero_disables(tmp_path: Path, launches: list[int]) -> None:
    app = _local_review_app(
        tmp_path,
        max_review_dispatch_attempts=5,
        max_consecutive_turn_limit_misses=0,
        max_local_review_processes=0,
    )
    _set_counters(app, 7, streak=4, attempts=2)

    result = app._local_dispatch_reviewers()

    assert 7 in {x["pr"] for x in result["launched"]}
    assert result["escalated"] == []
```

No existing test pins the old behaviour. With the change above applied, the Local and review test files showed no new failures. `tests/test_unescalate_local_park.py` builds its own escalated records with a `reason` parameter (default `max_review_dispatch_attempts_exceeded`) and is not affected. If a test that counts Local Escalations by reason fails, update its expected reason to the one the record's counters now produce; never delete or skip a test.

## Out of scope

- Sharing one eligibility function between `dispatch_reviews` and the Local path.
- Any change to `review_dispatch.max_local_review_processes` handling or the Local `review_dispatch` Event payload, which have their own issues.
- Changing how the streak is incremented or reset, the turn cap resolution, or `unescalate_reset_fields.py`.

Background: docs/design/2026-12-11-deepening-reviewer-claim.md (proposed design, not yet merged).

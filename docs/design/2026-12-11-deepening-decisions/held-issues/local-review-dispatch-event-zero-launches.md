<!-- Held issue draft. Waits on: RC-Q4 (step 17), RC-D2. Not filed. File with labels bug and automated-ready once decided, then delete this file. -->

# A Local path review_dispatch Event is rolled up as a review_samples row reporting zero launches

## Decision needed

Where should the fix go?

- **(a) Writer (recommended):** add `launched`, `failed` and `quota_hit` to the Local path's `review_dispatch` Event payload, in the same shapes the PR path writes. Additive keys; the rollup then reports real counts for Local repos with no reader change. `failed` and `quota_hit` become real values too, which (b) cannot give.
- **(b) Reader:** make `rollup_derive._review_dispatch` fall back to `payload["pr_numbers"]` for `launched` when `payload.get("local")`. `failed` and `quota_hit` stay 0 or null for Local repos.
- **(c) Exclude:** derive no `review_samples` row from local Events. Local repos then vanish from `review_samples` and from the instrumented check for the reviewers gauges.

The Change section is written for (a). Making the Local path emit the Event on every repo pass with all PR path fields is a larger, separate choice that changes dashboard means; it is not part of this issue.

When the Local path launches at least one Reviewer, `_local_dispatch_reviewers` records a `review_dispatch` Event whose payload is only `{"pr_numbers": [...], "local": True}`. The dashboard rollup derives a `review_samples` row from every `review_dispatch` Event and reads `launched`, `failed` and `quota_hit` from keys this payload never has. So every Local launch Event becomes a row saying zero Reviewers launched.

Today no dashboard metric selects `review_samples.launched`, `failed` or `quota_hit` (the capacity metric reads only `live_reviews` and `review_limit`), so no chart is wrong yet. But the table holds a false fact for every Local repo, and any later metric or ad hoc query over those columns undercounts Reviewer launches on the Local path.

## Evidence

- `src/charlie_work/orchestration/local_lanes.py`, `_local_dispatch_reviewers`: in the final state lock, `if launched:` records `review_dispatch` with payload `{"pr_numbers": sorted(launched_prs), "local": True}`. The function already holds `launched`, `failed` and `quota_hit` locals at that point.
- `src/charlie_work/workflow.py`, `dispatch_reviews`: the PR path's `review_dispatch` payload carries `"launched": [x["pr"] for x in launched]`, `"failed": [x["pr"] for x in failed]`, `"quota_hit": quota_hit`.
- `src/charlie_work/dashboard/rollup_derive.py`, `_review_dispatch`: always returns one `("review_samples", row)` with `launched = len(p.get("launched") or [])`, `failed = len(p.get("failed") or [])`, `quota_hit = _flag(p.get("quota_hit"))`. For the Local payload that gives `launched = 0`, `failed = 0`, `quota_hit = None`.
- `src/charlie_work/dashboard/metrics_capacity.py` reads only `live_reviews` and `review_limit` from `review_samples`.
- `src/charlie_work/experiment_report_scan.py`, `_dispatch_prs`: for `review_dispatch` it reads PRs from `launched` and `failed`. `src/charlie_work/experiment_report.py` keeps only the earliest timestamp per PR across `review_dispatch` and `review_dispatch_claim` Events, so adding `launched` to the Local payload does not double count; it only adds a later timestamp for PRs the claim Event already named.
- Reproduced: the acceptance test below fails today with `KeyError: 'launched'`; a hand-built Local payload fed to `derive_event` yields a row with `launched` 0.

## Cause

The Local path writes a reduced `review_dispatch` payload under the same Event kind as the PR path, and the rollup derives the same table row from both without knowing the Local payload lacks the count keys.

## Change

- In `src/charlie_work/orchestration/local_lanes.py`, `_local_dispatch_reviewers`, extend the `review_dispatch` payload in the final state lock to:
  ```python
  {
      "pr_numbers": sorted(launched_prs),
      "local": True,
      "launched": [x["pr"] for x in launched],
      "failed": [x["pr"] for x in failed],
      "quota_hit": quota_hit,
  }
  ```
- Keep the `if launched:` emit condition unchanged (the Event is still written only on repo passes that launched a Reviewer). Keep `pr_numbers` and `local` with their current values. Keep the Event kind `review_dispatch` and record it through `self._record_event` as today.
- Do not change `rollup_derive.py`, `rollup_schema.py`, `experiment_report_scan.py` or the PR path payload.
- Do not add the PR path's fleet governor fields or round-kind fields to the Local payload.

## Tests

Add `tests/test_local_review_dispatch_event_counts.py`. It drives the real writer, then feeds the recorded payload through `derive_event`. It fails today (`KeyError: 'launched'`) and must pass after the fix.

```python
"""The Local path's review_dispatch Event reports its launches to the rollup."""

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
from charlie_work.dashboard.rollup_derive import derive_event
from charlie_work.local_issues import LocalFileGitHub
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state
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


def test_local_path_review_dispatch_event_carries_launch_counts(
    tmp_path: Path, launches: list[int]
) -> None:
    app = _local_review_app(tmp_path, max_local_review_processes=0)

    result = app._local_dispatch_reviewers()
    assert {x["pr"] for x in result["launched"]} == {7, 8}

    events = [
        e for e in load_state(app.paths.state_file)["events"] if e["kind"] == "review_dispatch"
    ]
    assert len(events) == 1
    payload = events[0]["payload"]
    # Existing keys stay as they are.
    assert payload["pr_numbers"] == [7, 8]
    assert payload["local"] is True
    # New keys, same shapes as the PR path's review_dispatch payload.
    assert payload["launched"] == [7, 8]
    assert payload["failed"] == []
    assert payload["quota_hit"] is False

    ev = {
        "id": 1,
        "ts": "2026-12-11T00:00:00Z",
        "kind": "review_dispatch",
        "issue_number": None,
        "pr_number": None,
        "payload": payload,
    }
    rows = [cols for table, cols in derive_event("localrepo", ev) if table == "review_samples"]
    assert len(rows) == 1
    assert rows[0]["launched"] == 2
    assert rows[0]["failed"] == 0
    assert rows[0]["quota_hit"] == 0
```

No existing test pins the old payload. `tests/test_fleet_review_cap.py` reads `review_dispatch` Events only for the PR path (`dispatch_reviews`). With the change above applied, the Local, dashboard and experiment report test files showed no new failures.

## Out of scope

- Emitting the Local `review_dispatch` Event on every repo pass, or adding the PR path's fleet governor and round-kind fields to it.
- Any change to `rollup_derive.py`, the `review_samples` schema, or dashboard metrics.
- Reviewer process caps and the turn-limit miss backstop on the Local path, which have their own issues.

Background: docs/design/2026-12-11-deepening-reviewer-claim.md (proposed design, not yet merged).

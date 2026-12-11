<!-- Held issue draft. Waits on: RC-Q4 (step 15), RC-D1. Not filed. File with labels bug and automated-ready once decided, then delete this file. -->

# The Local path launches more Reviewers than review_dispatch.max_local_review_processes allows

## Decision needed

Should `review_dispatch.max_local_review_processes` bind Reviewer dispatch on the Local path?

- **Option A (recommended): yes.** The config comment calls the knob a "Local-only process bound" whose default of 2 exists "so a host that enables review_dispatch without overriding this key does not run an unbounded number of local Claude Code reviewers", and `dispatch_selection._apply_local_review_cap` calls it "a per-host safety valve". The Local path launches the same Reviewers into the same review checkouts. Cost: on default config the Local path drops from 3 concurrent Reviewers (`max_concurrent_reviews`) to 2.
- **Option B: no.** Leave the code alone and document the knob as applying only to `dispatch_reviews`.

If A, a second choice: which count feeds the cap. Recommended: `_host.current().sessions.live_reviews(reviews_dir, state_file)`, the same live Reviewer count `dispatch_reviews` uses. The alternative is the Local path's own `in_flight` claim-field count. The Change section below is written for Option A with the live count.

On a repo on the Local path with `review_dispatch.enabled`, every repo pass reaches `_local_dispatch_reviewers`, which never reads `review_dispatch.max_local_review_processes`. With `max_local_review_processes = 1` and `max_concurrent_reviews = 3` it launches two Reviewers for two packetized records. With `max_concurrent_reviews = 0` and no Reviewer cap, the Local path has no bound on Reviewer processes at all.

This matters because the knob is the host's guard against too many concurrent Reviewer processes and review checkouts. On the Local path it is silently off, so a backlog of review packets runs more Reviewers than the operator configured.

## Evidence

- `src/charlie_work/orchestration/local_lanes.py`, `_local_dispatch_reviewers`: the scan over `local_pr_records(state)` builds `selected`, then clamps only by `cfg.max_concurrent_reviews - in_flight` (the block starting `if cfg.max_concurrent_reviews > 0:`), then by `read_fleet_review_cap(self)`, then claims and launches every survivor. No reference to `max_local_review_processes` anywhere in the function.
- `src/charlie_work/dispatch_selection.py`, `_select_review_dispatch_candidates` (around line 711) is the only reader of `review_dispatch_config.max_local_review_processes`. It applies it through `_apply_local_review_cap(requested_limit, max_local, live_count)` with `live_count = _host.current().sessions.live_reviews(reviews_dir, state_file)`. Only `dispatch_reviews` reaches this function.
- `src/charlie_work/config.py`, `ReviewDispatchConfig.max_local_review_processes` (default 2): comment says "Local-only process bound ... so a host that enables review_dispatch without overriding this key does not run an unbounded number of local Claude Code reviewers".
- `src/charlie_work/orchestration/local_lanes.py`, `_local_lane` calls `_local_dispatch_reviewers` whenever `review_dispatch.enabled` is true and the backend does not publish pull requests.
- Reproduced: the acceptance test below fails today with `assert [7, 8] == [7]`.

## Cause

The Local path's Reviewer dispatch was written as a smaller copy of `dispatch_reviews` and took over the `max_concurrent_reviews` clamp and the Reviewer cap, but not the `max_local_review_processes` clamp. The clamp lives only inside `_select_review_dispatch_candidates`, which the Local path does not call.

## Change

- In `src/charlie_work/orchestration/local_lanes.py`, `_local_dispatch_reviewers`, immediately after the existing `max_concurrent_reviews` clamp block and before the `for pr_number in escalated:` loop, add:
  ```python
  local_cap = _apply_local_review_cap(
      len(selected),
      cfg.max_local_review_processes,
      _host.current().sessions.live_reviews(reviews_dir, self.paths.state_file),
  )
  result.update(local_cap.report_fields())
  result["skipped"] = [*result["skipped"], *selected[local_cap.dispatch_limit :]]
  selected = selected[: local_cap.dispatch_limit]
  ```
- Add the imports at module top: `from charlie_work import host as _host` and `from charlie_work.dispatch_selection import _apply_local_review_cap`. Reuse `_apply_local_review_cap` as is; do not copy its logic.
- `0` keeps meaning unlimited (that is `_apply_local_review_cap`'s existing behaviour).
- Leave the existing `max_concurrent_reviews` clamp (which counts claim fields) and the Reviewer cap clamp (`read_fleet_review_cap`) unchanged and in their current order.
- Do not change the config default, the knob name, `LocalReviewCapResult`, `_apply_local_review_cap`'s signature, or `dispatch_reviews`.
- Update the `config.py` comment on `max_local_review_processes` only if it wording needs to say it covers both `dispatch_reviews` and the Local path; no behaviour change there.
- Do not add a new Event kind. The three `report_fields()` keys (`max_local_review_processes`, `live_review_count`, `available_review_slots`) go into the returned result dict only.

## Tests

Add `tests/test_local_review_process_cap.py`. `test_local_path_honours_max_local_review_processes` fails today (`assert [7, 8] == [7]`) and must pass after the fix. `test_local_path_max_local_review_processes_zero_is_unlimited` is a control that passes before and after.

```python
"""The Local path honours review_dispatch.max_local_review_processes."""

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


def test_local_path_honours_max_local_review_processes(
    tmp_path: Path, launches: list[int]
) -> None:
    app = _local_review_app(tmp_path, max_local_review_processes=1, max_concurrent_reviews=3)

    result = app._local_dispatch_reviewers()

    assert [x["pr"] for x in result["launched"]] == [7]
    assert launches == [7]
    assert result["claimed"] == [7]
    assert 8 in result["skipped"]
    assert result["max_local_review_processes"] == 1
    assert result["live_review_count"] == 0
    assert result["available_review_slots"] == 1


def test_local_path_max_local_review_processes_zero_is_unlimited(
    tmp_path: Path, launches: list[int]
) -> None:
    app = _local_review_app(tmp_path, max_local_review_processes=0, max_concurrent_reviews=3)

    result = app._local_dispatch_reviewers()

    assert sorted(x["pr"] for x in result["launched"]) == [7, 8]
```

No existing test pins the old behaviour. The Local tests that call `_local_dispatch_reviewers` (`tests/test_fleet_review_cap.py` `_local_review_app`, `tests/test_issue_2837_local_lane.py`, `tests/test_role_waterfall_local_reviewers.py`) already set `max_local_review_processes` to 0 and keep passing. With the change above applied, the Local and review test files showed no new failures. If any other test fails because it expected more than 2 simultaneous Local launches on default config, set `max_local_review_processes=0` in that test's config and say why in a comment; never delete or skip a test.

## Out of scope

- Sharing one selection function between `dispatch_reviews` and the Local path.
- Changing the Local `max_concurrent_reviews` clamp to count live Reviewers instead of claim fields.
- The turn-limit miss backstop on the Local path and the Local `review_dispatch` Event payload, which have their own issues.
- Any change to the config default of `max_local_review_processes`.

Background: docs/design/2026-12-11-deepening-reviewer-claim.md (proposed design, not yet merged).

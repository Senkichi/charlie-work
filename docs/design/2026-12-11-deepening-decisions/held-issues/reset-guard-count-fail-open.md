<!-- Held issue draft. Waits on: GIT-Q1. Not filed. File with labels bug and automated-ready once decided, then delete this file. -->

# Reset guard permits the reset when git rev-list --count fails for a branch that is not on origin

## Decision needed

A failed commit count must refuse the reset. Which kind of refusal is the open choice:

- **Option A (recommended):** raise `WorktreeProbeFailedError`. Adapters surface it as `failure_kind="worktree_probe_failed"`, which takes the normal redispatch-cap path. This matches every other probe failure in `_worktree_refuse_to_reset_reason` (local tip, `git status`, `git ls-remote`) and the `WorktreeProbeFailedError` class docstring.
- **Option B:** return the count-less local-commits refusal text the function already returns when `git merge-base` fails. That text is classed `worktree_unsafe_local_commits`, so `_raise_if_unsafe_to_reset` archives the tip on a repo with no origin, or attempts a rescue ref capture and raises `WorktreeUnsafeError` (a judgment Escalation on first occurrence) if capture fails. A transient lock could therefore escalate.

The Change section below is written for Option A. The acceptance test accepts either option.

When the orchestrator decides whether a branch can be reset, `_worktree_refuse_to_reset_reason` in `src/charlie_work/worktree.py` returns `None` ("nothing to lose, reset is safe") if `git rev-list --count <merge-base>..<local tip>` times out or errors for a branch whose local tip is ahead of base and that is not on origin (no origin remote, or the branch was never pushed). Callers then delete the branch or the worktree without archiving the tip and without a rescue ref capture.

This happens for a Worker that was killed before it pushed, or on a repo with no origin, whenever an index or ref lock, an antivirus-held handle, or a timeout on the operator's Windows host makes that one git call fail. The outcome is loss of the only copy of the Worker's commits from any branch; they survive only in an attempt snapshot when `issue_number` was passed, otherwise only in the reflog.

## Evidence

- `_worktree_refuse_to_reset_reason` (`src/charlie_work/worktree.py`): when `remote_sha is None`, a failed `git merge-base <base> <local_sha>` returns a refusal string. The following `git rev-list --count` refuses only when `rev_list_result.ok and stdout.isdigit() and int(stdout) > 0`. Every other result falls through to the final `return None` of that block.
- The same function raises `WorktreeProbeFailedError` when the local-tip `rev-parse --verify` or `git ls-remote` probe fails, and its docstring says a probe failure refuses. The `WorktreeProbeFailedError` class docstring says: "The reset is still refused (the caller cannot confirm safety)".
- Callers that act on `None`:
  - `create_worktree._raise_if_unsafe_to_reset` (`src/charlie_work/worktree.py`) returns early on a falsy reason, so neither `_archive_unreachable_tip_if_applicable` nor `_capture_or_raise` runs, and the recovery and fresh-dispatch paths go on to `git branch -D` or worktree removal.
  - `pr_lane_verdict` closed-unmerged lane (`src/charlie_work/worktree_pr_lanes.py`) returns `PrLaneVerdict(decline_reason=None, terminal=True)`, after which `clean_worktrees` removes the worktree and branch.
  - `_refuse_reason` inside the clear check in `src/charlie_work/orchestration/misc_worker_dispatch.py` returns `None`, which lets the blocker clear.
- Reproduced with a real repo whose branch has one commit beyond `main` and no origin: the unfaulted call returns the refusal text; with only `git rev-list --count` faulted to a timeout, it returns `None`.

## Cause

The count check is written as "refuse if the count is a positive integer" instead of "permit only if the count is a confirmed zero". A failed or unparseable count is therefore indistinguishable from zero and fails open, unlike every sibling probe in the same function.

## Change

- In `_worktree_refuse_to_reset_reason` (`src/charlie_work/worktree.py`), in the `remote_sha is None` block, after the `git rev-list --count` call:
  - If `rev_list_result.ok` is False, or `rev_list_result.stdout.strip()` is not a digit string, raise `WorktreeProbeFailedError(f"git rev-list --count {merge_base}..{local_sha} probe failed: {rev_list_result.error or rev_list_result.stderr or rev_list_result.stdout!r}")`. Use a timed-out wording (`"... timed out"`) when `rev_list_result.timed_out` is True, mirroring the existing `git ls-remote` handling in the same function.
  - If the count parses to an integer greater than 0, keep today's refusal text unchanged.
  - Only an `ok` result whose stdout parses to exactly 0 may reach `return None`.
- Update the function docstring's `Raises:` section to list `git rev-list --count` among the probes whose failure raises.
- Do not change: the refusal text strings (`_worktree_unsafe_kind_from_reason` classifies them by text), the function signature, the `merge-base` failure branch, or any caller. `pr_lane_verdict` already catches `WorktreeProbeFailedError` and returns a terminal decline; the clear check in `misc_worker_dispatch.py` already catches it and returns a fail-closed reason; both Adapters (`claude_code.py`, `devin_shell.py`) already map it to `failure_kind="worktree_probe_failed"`.
- Invariant: errors from external processes come back as values. `run_captured` already returns a `RunResult`; this change only reads it, it adds no new subprocess call.

## Tests

Add `tests/test_worktree_refuse_reset_count_probe.py`. It fails today (`assert None is not None`) and must pass after the fix.

```python
"""The reset guard must refuse, never permit, when git rev-list --count fails."""

from __future__ import annotations

from pathlib import Path

import pytest

import charlie_work.worktree as wt
from _worktree_fixtures import _init_repo, _seed_diverged_branch
from charlie_work.subprocess_runner import RunResult
from charlie_work.worktree import WorktreeProbeFailedError, _worktree_refuse_to_reset_reason

_TIMEOUT = RunResult(
    returncode=None, stdout="", stderr="", timed_out=True, error="command timed out after 60s"
)


def _fault(monkeypatch: pytest.MonkeyPatch, match) -> list[list[str]]:
    real = wt.run_captured
    hits: list[list[str]] = []

    def fake(cmd, *args, **kwargs):
        if isinstance(cmd, list) and match(cmd):
            hits.append(list(cmd))
            return _TIMEOUT
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(wt, "run_captured", fake)
    return hits


def test_reset_guard_refuses_when_count_probe_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    branch = "agent/issue-1-count-fail"
    _seed_diverged_branch(repo, branch)
    assert _worktree_refuse_to_reset_reason(repo, branch, "main") is not None  # control

    hits = _fault(monkeypatch, lambda c: c[:3] == ["git", "rev-list", "--count"])
    try:
        reason = _worktree_refuse_to_reset_reason(repo, branch, "main")
    except WorktreeProbeFailedError:
        reason = "refused: probe failed"
    assert hits, "rev-list --count was not reached"
    assert reason is not None, "a failed rev-list --count permitted the reset of an unpushed commit"


def test_reset_guard_raises_probe_failure_on_count_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    branch = "agent/issue-1-count-fail-kind"
    _seed_diverged_branch(repo, branch)

    _fault(monkeypatch, lambda c: c[:3] == ["git", "rev-list", "--count"])
    with pytest.raises(WorktreeProbeFailedError):
        _worktree_refuse_to_reset_reason(repo, branch, "main")
```

The second test encodes Option A; if the operator picks Option B, replace it with an assertion that the returned reason classifies as `WORKTREE_UNSAFE_KIND_LOCAL_COMMITS` via `_worktree_unsafe_kind_from_reason`.

No existing test pins the fail-open behaviour. Run `tests/test_worktree_recovery_probes_and_salvage.py`, `tests/test_worktree_clean_worktrees.py` and `tests/test_salvage_retry.py`; if any assertion there turns out to rely on `None` after a faulted count, update the assertion to expect the refusal. Never delete or skip a test.

## Out of scope

- The local-against-remote ancestry probe in the same function (the branch-exists-on-origin case) and the recovery commit count in `create_worktree`; each has its own issue.
- Any change to `_raise_if_unsafe_to_reset`, the archive path, rescue ref capture, or the redispatch cap.
- A general redesign of how git probes report results.

Background: docs/design/2026-12-11-deepening-git-probes.md (proposed design, not yet merged).

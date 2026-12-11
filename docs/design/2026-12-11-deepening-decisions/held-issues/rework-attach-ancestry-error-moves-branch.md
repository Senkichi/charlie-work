<!-- Held issue draft. Waits on: GIT-Q3. Not filed. File with labels bug and automated-ready once decided, then delete this file. -->

# Rework attach moves a local branch that is ahead of origin back to origin when the ancestry probe fails

## Decision needed

When the local branch is present and a `git merge-base --is-ancestor` probe in the rework attach fails (timeout, lock, exit code other than 0 or 1), choose between:

- **Option A (recommended):** refuse by raising `WorktreeProbeFailedError` before any snapshot or `git branch -f`. Both Adapters already map it to `failure_kind="worktree_probe_failed"`, which takes the redispatch-cap path. A probe failure is not evidence of divergence, and refusing is the only safe answer that does not need the probe's result.
- **Option B:** keep today's behaviour (move the branch to `origin/<branch>`), accepting that unpushed local commits leave the branch on a transient git failure.

Keeping the local tip without refusing is not an option, because the "local is behind origin" case also needs the probe. The Change section is written for Option A. The acceptance test accepts a refusal and fails only if the branch is moved.

A rework dispatch (PR review feedback, CI fix) for a branch whose managed worktree was removed calls `create_worktree(..., rework=True)`, which fetches `origin/<branch>` and asks whether `origin/<branch>` is an ancestor of the local branch. If that `git merge-base --is-ancestor` call times out or errors, the answer is read as "no". When the local branch is ahead of origin (unpushed commits), the code then treats it as diverged and runs `git branch -f <branch> origin/<branch>`, discarding the local commits from the branch.

The commits survive only in an attempt snapshot when `issue_number` is passed, otherwise only in the reflog, and the Worker continues from the origin tip without its own latest work.

## Evidence

- `create_worktree` in `src/charlie_work/worktree.py`, rework block, "No existing worktree" branch, when `_has_origin_remote(repo_root)` is True: after `git fetch origin <branch>`, `origin_is_ancestor = _is_ancestor(repo_root, f"origin/{branch}", branch)` and `branch_is_ancestor = _is_ancestor(repo_root, branch, f"origin/{branch}")`.
- `_is_ancestor` (`src/charlie_work/worktree.py`) returns `result.ok`, so a timeout or exit 128 reads exactly like "not an ancestor" (exit 1).
- With the local branch ahead, `branch_is_ancestor` is genuinely False, so a failed first probe sends the code into the "Diverged" path (`_snapshot_before_delete`, `_rework_reset_reason`) and then `if not origin_is_ancestor:` runs `git branch -f <branch> origin/<branch>`. No `_raise_if_unsafe_to_reset` call guards this block.
- The block's own comment says: "origin/branch is an ancestor of branch -> local is ahead/equal, so keep the local tip (it contains the origin work)." The `create_worktree` docstring resets the local ref only on non-fast-forward divergence.
- When `refs/heads/<branch>` is absent, both probes exit 128 legitimately and `git branch -f` is how the local branch is created from `origin/<branch>`. That path must keep working.
- Reproduced with a clone whose branch is pushed and a local branch one commit ahead of `origin/<branch>`, no worktree: unfaulted `create_worktree(rework=True)` keeps the local tip; with only `git merge-base --is-ancestor origin/<branch> <branch>` faulted to a timeout, `refs/heads/<branch>` ends at the origin tip.

## Cause

The block uses the two-valued `_is_ancestor` for a three-valued question (yes, no, probe failed), and it uses the same exit-128 signal to detect an absent local branch. A probe failure is therefore treated as divergence and drives a destructive `git branch -f`.

## Change

In `create_worktree` (`src/charlie_work/worktree.py`), in the rework block's "No existing worktree" branch with origin present, after the existing fetch, replace the two `_is_ancestor` calls and the logic that reads them with:

- Resolve the local branch first: `local_result = run_captured(["git", "rev-parse", "--verify", "-q", f"refs/heads/{branch}"], cwd=repo_root, timeout_seconds=_DEFAULT_TIMEOUT_SECONDS)`.
  - If `_is_confirmed_missing_ref(local_result)` (already imported from `worktree_archive`): the local branch is absent. Keep today's path exactly: run `git branch -f <branch> origin/<branch>` with today's error handling, with no snapshot and no `_rework_reset_reason` call (today those run only when both probes read False, so the absent case currently does call them; keep calling them in the absent case too if removing them changes any existing test, otherwise do not call them). Either way, do not touch `reclaimed` beyond what the existing tests expect.
  - Else if `local_result.ok` is False: raise `WorktreeProbeFailedError(f"git rev-parse --verify refs/heads/{branch} probe failed: {local_result.error or local_result.stderr}")`.
- Local branch present: run `git merge-base --is-ancestor origin/<branch> <branch>` via `run_captured` and read `returncode`:
  - `0`: local is ahead or equal. Keep the local tip; do not run the second probe, `_snapshot_before_delete`, or `git branch -f`.
  - `1`: run `git merge-base --is-ancestor <branch> origin/<branch>` and read it the same way: `0` means behind (run today's `git branch -f` fast-forward, no snapshot); `1` means diverged (today's path: `_snapshot_before_delete`, base-branch fetch, `reclaimed = _rework_reset_reason(...)`, then `git branch -f`); anything else raises.
  - Anything else (timeout, `returncode` None, 128, any other code): raise `WorktreeProbeFailedError(f"git merge-base --is-ancestor ... probe failed: {result.error or result.stderr}")`.
- Every raise happens before `_snapshot_before_delete` and before `git branch -f`.
- Leave the `_is_ancestor` helper itself unchanged (signature and behaviour); other code in the module still calls it.
- Do not change: the fetch and its `RuntimeError` on failure, the `git worktree add` step, the no-origin path, `reclaimed` strings, `create_worktree`'s signature, or Adapter handling. Both Adapters already map `WorktreeProbeFailedError` to `failure_kind="worktree_probe_failed"` (`claude_code.py`, `devin_shell.py`).
- Invariant: Adapters must not block on Worker completion; this change adds only short `run_captured` probes inside `create_worktree` and no wait on a Worker. Errors from external processes still come back as `RunResult` values and are converted to the existing exception type here.

## Tests

Add `tests/test_worktree_rework_attach_ancestry_probe.py`. `test_rework_attach_keeps_local_tip_on_ancestry_probe_failure` fails today (the branch ends at the origin tip) and must pass after the fix. `test_rework_attach_creates_branch_from_origin_when_local_absent` passes today and must keep passing: it guards the create-from-origin path.

```python
"""Rework attach must not move an ahead local branch when an ancestry probe fails."""

from __future__ import annotations

from pathlib import Path

import pytest

import charlie_work.worktree as wt
from _worktree_fixtures import _clone_with_pushed_branch, _git, _seed_diverged_branch
from charlie_work.subprocess_runner import RunResult
from charlie_work.worktree import WorktreeProbeFailedError, create_worktree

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


def test_rework_attach_keeps_local_tip_on_ancestry_probe_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    branch = "agent/issue-4-rework-ancestry"
    _remote, repo = _clone_with_pushed_branch(tmp_path, branch)
    # Local branch one commit ahead of origin/<branch>, no worktree: a fast-forward state.
    _git(repo, "branch", "-D", branch)
    local_tip = _seed_diverged_branch(repo, branch)
    origin_tip = _git(repo, "rev-parse", f"origin/{branch}").stdout.strip()
    _git(repo, "merge-base", "--is-ancestor", origin_tip, local_tip)  # control: local is ahead

    hits = _fault(
        monkeypatch,
        lambda c: c[:3] == ["git", "merge-base", "--is-ancestor"] and c[3] == f"origin/{branch}",
    )
    try:
        create_worktree(repo, branch, base_ref="HEAD", rework=True)
    except WorktreeProbeFailedError:
        pass
    assert hits, "rework ancestry probe was not reached"
    assert _git(repo, "rev-parse", f"refs/heads/{branch}").stdout.strip() == local_tip, (
        "a failed ancestry probe moved the local branch (one unpushed commit ahead) to origin"
    )


def test_rework_attach_creates_branch_from_origin_when_local_absent(tmp_path: Path) -> None:
    branch = "agent/issue-7-rework-absent"
    _remote, repo = _clone_with_pushed_branch(tmp_path, branch)
    origin_tip = _git(repo, "rev-parse", f"origin/{branch}").stdout.strip()
    _git(repo, "branch", "-D", branch)

    create_worktree(repo, branch, base_ref="HEAD", rework=True)
    assert _git(repo, "rev-parse", f"refs/heads/{branch}").stdout.strip() == origin_tip
```

No existing test pins the probe-failure behaviour. Existing rework tests (search `tests/` for `rework=True`) cover the behind and diverged cases with real git and must keep passing unchanged, including any assertion on `reclaimed`. Never delete or skip a test.

## Out of scope

- The `reclaimed` reason reported when the branch is created from origin (`_rework_reset_reason` output in the absent case); leave it as today.
- The recovery commit count, the reset guard, and salvage push ancestry handling; each has its own issue.
- Changing `_is_ancestor` or its other callers, or `supervise.py`'s separate `_is_ancestor`.
- A general redesign of how git probes report results.

Background: docs/design/2026-12-11-deepening-git-probes.md (proposed design, not yet merged).

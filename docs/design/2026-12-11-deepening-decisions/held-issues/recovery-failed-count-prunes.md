<!-- Held issue draft. Waits on: GIT-Q4. Not filed. File with labels bug and automated-ready once decided, then delete this file. -->

# Recovery reads a failed commit count as no commits and prunes a branch that holds a dead Worker's commits

When the orchestrator redispatches an issue whose Worker died (`create_worktree(..., recovery=...)`), it counts the leftover branch's commits beyond base to decide between continuing the partial work and starting fresh. If `git rev-list --count <merge-base>..<branch>` times out or errors, the count is read as zero: the branch is deleted with `git branch -D`, `reclaimed` is set to `"pruned"`, and the redispatched Worker starts from base instead of continuing.

This applies when the leftover branch exists locally and either the repo has no origin or the branch exists on origin, on any transient git failure (lock, antivirus-held handle, timeout). The Worker's commits then survive only on an archive ref or rescue ref (when the reset guard's own count succeeds) or in an attempt snapshot; the work done so far is not resumed. The `create_worktree` docstring promises the opposite: a branch that has commits is reused via the rework-style attach.

## Evidence

- `create_worktree` in `src/charlie_work/worktree.py`, recovery block, leftover-worktree case: after `git merge-base` succeeds, `has_commits = rev_list_result.ok and int(rev_list_result.stdout.strip()) > 0`. A failed result gives `has_commits = False`. The adjacent `else` branch, for a failed `merge-base`, sets `has_commits = True` with the comment "If merge-base fails, assume has commits to be safe".
- Same function, branch-without-worktree case: the identical expression `has_commits = (rev_list_result.ok and int(rev_list_result.stdout.strip()) > 0)`, with the same `has_commits = True` on a failed `merge-base`.
- With `has_commits` False (and the tree clean) both cases take the "Clean" path: `_raise_if_unsafe_to_reset`, `_snapshot_before_delete`, `git branch -D <branch>`, `reclaimed = "pruned"`, then the fresh-dispatch path.
- `int(...)` is unguarded in both places, so an `ok` result with non-integer stdout would raise `ValueError` out of `create_worktree` (read only; not reproducible with real git).
- Reproduced with a repo with no origin and a branch one commit ahead of `main`: unfaulted recovery keeps the tip and returns `reclaimed=None`; with only the recovery site's `rev-list --count <mb>..<branch>` faulted to a timeout, it returns `reclaimed='pruned'` and `refs/heads/<branch>` moves to `main`. The same happens in the leftover-worktree case.

## Cause

Both count sites test "count is positive" instead of "count is a confirmed zero", so an undetermined count reads as zero, while the merge-base failure four lines earlier already treats an undetermined answer as "has commits".

## Change

- In `src/charlie_work/worktree.py`, add a module-level helper next to `_is_ancestor`:
  ```python
  def _count_is_confirmed_zero(result: RunResult) -> bool:
      """True only when a ``git rev-list --count`` ran and printed exactly 0."""
      if not result.ok:
          return False
      text = result.stdout.strip()
      return text.isdigit() and int(text) == 0
  ```
  (`RunResult` is already importable from `charlie_work.subprocess_runner`; import it if `worktree.py` does not already.)
- In `create_worktree`, at both recovery count sites (leftover worktree, and branch without worktree), replace the `has_commits = rev_list_result.ok and int(...) > 0` expression with `has_commits = not _count_is_confirmed_zero(rev_list_result)`. A failed, timed-out or non-integer count then routes to `rework = True`, the rework-style attach that the `create_worktree` docstring prescribes for a branch with commits. This also removes the unguarded `int()`.
- Do not change: the merge-base failure branches, the "Clean" path itself, the `reclaimed` values (`"pruned"` and others are read elsewhere), `create_worktree`'s signature, or `_raise_if_unsafe_to_reset`.
- Invariant: errors from external processes come back as values; this only changes how an existing `RunResult` is read.

## Tests

Add `tests/test_worktree_recovery_count_probe.py`. Both tests fail today (`assert 'pruned' != 'pruned'`) and must pass after the fix.

```python
"""Recovery must treat an undetermined commit count as 'has commits', not 'none'."""

from __future__ import annotations

from pathlib import Path

import pytest

import charlie_work.worktree as wt
from _worktree_fixtures import _git, _init_repo, _seed_diverged_branch
from charlie_work.subprocess_runner import RunResult
from charlie_work.worktree import create_worktree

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


def _recovery_count(branch: str):
    # Fault only the recovery site's count (``<merge-base>..<branch>``), not the
    # reset guard's (which counts ``..<local sha>``).
    return lambda c: c[:3] == ["git", "rev-list", "--count"] and c[-1].endswith(f"..{branch}")


def test_recovery_failed_count_keeps_partial_work_branch_without_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)  # no origin
    branch = "agent/issue-2-recovery-count"
    tip = _seed_diverged_branch(repo, branch)

    hits = _fault(monkeypatch, _recovery_count(branch))
    info = create_worktree(
        repo,
        branch,
        base_ref="HEAD",
        recovery={"branch_name": branch, "status": "dispatched"},
    )
    assert hits, "recovery's rev-list --count was not reached"
    assert info.reclaimed != "pruned", "an undetermined commit count pruned a branch with commits"
    assert _git(repo, "rev-parse", f"refs/heads/{branch}").stdout.strip() == tip


def test_recovery_failed_count_keeps_partial_work_leftover_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)  # no origin
    branch = "agent/issue-6-recovery-count-wt"
    info = create_worktree(repo, branch, base_ref="HEAD")
    (info.path / "work.txt").write_text("partial\n", encoding="utf-8")
    _git(info.path, "add", "work.txt")
    _git(info.path, "commit", "-m", "partial work")
    tip = _git(repo, "rev-parse", f"refs/heads/{branch}").stdout.strip()

    hits = _fault(monkeypatch, _recovery_count(branch))
    again = create_worktree(
        repo,
        branch,
        base_ref="HEAD",
        recovery={"branch_name": branch, "status": "dispatched"},
    )
    assert hits, "recovery's rev-list --count was not reached"
    assert again.reclaimed != "pruned", "an undetermined commit count pruned a branch with commits"
    assert _git(repo, "rev-parse", f"refs/heads/{branch}").stdout.strip() == tip
```

No existing test pins the current behaviour. Run `tests/test_worktree_recovery_probes_and_salvage.py` and any other `tests/test_worktree_*recovery*` files; a recovery test that monkeypatches `run_captured` to return a failed count and expects `"pruned"` would be pinning the defect, and its assertion must be updated to expect the rework-style attach. Never delete or skip a test.

## Out of scope

- The reset guard `_worktree_refuse_to_reset_reason` and the rework attach ancestry probes in `create_worktree`; each has its own issue.
- Any change to the merge-base failure handling, the "Clean" path, or the redispatch cap.
- A general redesign of how git probes report results.

Background: docs/design/2026-12-11-deepening-git-probes.md (proposed design, not yet merged).

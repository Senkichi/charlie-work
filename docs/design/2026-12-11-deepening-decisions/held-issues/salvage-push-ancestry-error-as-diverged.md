<!-- Held issue draft. Waits on: GIT-Q5. Not filed. File with labels bug and automated-ready once decided, then delete this file. -->

# Salvage push reports a failed ancestry probe as diverged, so the salvage retry hands it to the guards instead of retrying

`salvage_push_stranded_commits` tries to publish a dead Worker's stranded commits by fast-forwarding `origin/<branch>`. Before pushing it asks whether the remote tip is an ancestor of the local tip. If that `git merge-base --is-ancestor` call times out or errors, the function returns `skip_reason="diverged"`, the same answer as a real divergence.

`salvage_retry` classes `diverged` as "someone else may be writing the branch" and falls through to the refuse-to-reset guards instead of deferring for another attempt. A stranded fast-forward that should simply be pushed is then handled as divergent local work (`worktree_unsafe_local_commits`, a judgment Escalation) on the first transient git failure, during the orphan sweep salvage and the bounded salvage retry at the start of `create_worktree`.

## Evidence

- `salvage_push_stranded_commits` in `src/charlie_work/worktree.py`: when the branch exists on origin and the remote tip passes `_object_exists`, `if not _is_ancestor(worktree_path, old_remote_sha, local_sha): return SalvagePushResult(pushed=False, skip_reason="diverged", old_remote_sha=old_remote_sha)`.
- `_is_ancestor` returns `result.ok`, so a timeout or exit 128 reads exactly like "not an ancestor" (exit 1). Both objects are already confirmed present at this point, so exit 1 is the only answer that means divergence.
- `src/charlie_work/salvage_retry.py`: `TRANSIENT_SKIPS = {"remote_probe_failed", "count_failed", "base_unresolvable"}` ("The probe itself failed ... Defer while attempts remain"); `"diverged"` is in `FALL_THROUGH_SKIPS` ("Someone else may be writing the branch ... leave the decision to the refuse-to-reset guards"). The sibling probe failures of the same function already use transient reasons.
- The `salvage_push_stranded_commits` docstring says ancestry is gated on object existence so that a decision is not attached to a false reason string, and that every failure comes back as a value.
- `tests/test_salvage_retry.py::test_every_skip_reason_has_exactly_one_cause_class` derives every `skip_reason` literal from the function's source and requires each to be in exactly one class set.
- Reproduced with a clone whose branch is pushed and one stranded commit in the worktree: unfaulted `salvage_push_stranded_commits(..., dry_run=True)` returns `pushed=True, commit_count=1`; with `git merge-base --is-ancestor` faulted to a timeout it returns `skip_reason='diverged'`.

## Cause

The ancestry check uses the two-valued `_is_ancestor`, so a failed probe and a confirmed "not an ancestor" produce the same `diverged` reason, which the retry classifier treats as a real finding.

## Change

- In `salvage_push_stranded_commits` (`src/charlie_work/worktree.py`), replace the `_is_ancestor(worktree_path, old_remote_sha, local_sha)` call with an inline `run_captured(["git", "merge-base", "--is-ancestor", old_remote_sha, local_sha], cwd=worktree_path, timeout_seconds=_DEFAULT_TIMEOUT_SECONDS)` and read `returncode`:
  - `0`: continue to the count and push exactly as today.
  - `1`: return `SalvagePushResult(pushed=False, skip_reason="diverged", old_remote_sha=old_remote_sha)` as today.
  - Anything else (timeout, `returncode` None, 128, any other code): return `SalvagePushResult(pushed=False, skip_reason="ancestry_probe_failed", old_remote_sha=old_remote_sha)`. Use the plain string literal so the source-derived test can read it.
- In `src/charlie_work/salvage_retry.py`, add `"ancestry_probe_failed"` to `TRANSIENT_SKIPS`.
- Do not change: the existing skip reason strings (they are recorded in events and read by `salvage_retry`), `SalvagePushResult` fields, the function signature, the `_object_exists` gate, or the `_is_ancestor` helper (other code still calls it). Keep `SalvagePushResult` a frozen dataclass if it is one.
- Invariant: errors from external processes come back as values. The function must still never raise on a git failure.

## Tests

Add `tests/test_worktree_salvage_ancestry_probe.py`. It fails today (`assert 'diverged' != 'diverged'`) and must pass after the fix.

```python
"""A failed ancestry probe during salvage push is transient, not 'diverged'."""

from __future__ import annotations

from pathlib import Path

import pytest

import charlie_work.worktree as wt
from _worktree_fixtures import _clone_with_pushed_branch, _git
from charlie_work.salvage_retry import TRANSIENT_SKIPS, skip_kind
from charlie_work.subprocess_runner import RunResult
from charlie_work.worktree import create_worktree, salvage_push_stranded_commits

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


def test_salvage_push_ancestry_error_is_transient_not_diverged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    branch = "agent/issue-3-salvage-ancestry"
    _remote, repo = _clone_with_pushed_branch(tmp_path, branch)
    info = create_worktree(repo, branch, base_ref="HEAD", rework=True)
    (info.path / "work.txt").write_text("work\n", encoding="utf-8")
    _git(info.path, "add", "work.txt")
    _git(info.path, "commit", "-m", "stranded")

    control = salvage_push_stranded_commits(repo, branch, info.path, dry_run=True)
    assert control.pushed and control.commit_count == 1

    hits = _fault(monkeypatch, lambda c: c[:3] == ["git", "merge-base", "--is-ancestor"])
    result = salvage_push_stranded_commits(repo, branch, info.path, dry_run=True)
    assert hits, "ancestry probe was not reached"
    assert result.skip_reason != "diverged", "a failed ancestry probe was reported as diverged"
    assert skip_kind(result.skip_reason) in TRANSIENT_SKIPS
```

Existing tests:
- `tests/test_salvage_retry.py::test_every_skip_reason_has_exactly_one_cause_class` will fail if the new literal is not in `TRANSIENT_SKIPS`; adding it there is part of the change. Do not edit the test.
- `tests/test_worktree_push.py` asserts `diverged` for a real divergence with real git; it must keep passing unchanged.

Never delete or skip a test.

## Out of scope

- The `_object_exists` gate just before the ancestry check, whose failed `git cat-file -e` would read as `remote_head_not_local`; that misread was found by reading only and is not part of this change.
- The reset guard and rework attach ancestry probes; each has its own issue.
- Changing `_is_ancestor`, `_object_exists`, or the salvage retry policy.

Background: docs/design/2026-12-11-deepening-git-probes.md (proposed design, not yet merged).

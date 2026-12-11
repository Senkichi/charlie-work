<!-- Held issue draft. Waits on: GIT-Q2. Not filed. File with labels bug and automated-ready once decided, then delete this file. -->

# Reset guard reports a failed ancestry probe as confirmed diverged local commits instead of a probe failure

When a branch exists on origin at a different tip than the local branch, `_worktree_refuse_to_reset_reason` asks `git merge-base --is-ancestor <local> <remote>` whether the local tip is behind origin. If that call times out or errors, it returns the "diverged from origin" refusal text, which is classed as confirmed local commits (`worktree_unsafe_local_commits`).

This fails closed, so nothing is lost, but a transient lock or timeout becomes an unnecessary rescue ref capture or a judgment Escalation (`WorktreeUnsafeError`) on its first occurrence, instead of a `worktree_probe_failed` redispatch under the cap. It affects redispatch over a leftover worktree, recovery, and closed-unmerged cleanup.

## Evidence

- `_worktree_refuse_to_reset_reason` in `src/charlie_work/worktree.py`, after `local_sha != remote_sha`: `ancestor_result = run_captured(["git", "merge-base", "--is-ancestor", local_sha, remote_sha], ...)`; `if ancestor_result.ok: return None`; every other result returns the "worktree has local commits not on remote branch (... diverged from origin/<branch> ...)" text.
- `_worktree_unsafe_kind_from_reason` (`src/charlie_work/worktree_unsafe_kinds.py`) classes that text as `WORKTREE_UNSAFE_KIND_LOCAL_COMMITS`. `create_worktree._raise_if_unsafe_to_reset` then archives (no origin only) or calls `_capture_or_raise`, which raises `WorktreeUnsafeError` if capture fails.
- `WorktreeProbeFailedError` class docstring: raised when the safety probe itself failed, "NOT when the probe ran and confirmed" local work; it must stay off `DETERMINISTIC_ESCALATION_FAILURE_KINDS`, and keeping the two apart avoids "silently reclassifying a probe failure as confirmed-dirty". The same function already raises it for the local-tip, `git status` and `git ls-remote` probes.
- `git merge-base --is-ancestor` also exits non-zero (128) when `remote_sha` is not in the local object store (someone else pushed and it was never fetched). In that case "diverged" is a real finding and must stay.
- Reproduced with a local branch pushed and origin then advanced one commit, both objects local: the unfaulted call returns `None` (local is behind); with only the local-against-remote `--is-ancestor` call faulted to a timeout, it returns the diverged text and does not raise `WorktreeProbeFailedError`.

## Cause

The check reads any non-`ok` result as "not an ancestor", so a probe failure and a confirmed divergence produce the same refusal text and the same Escalation kind.

## Change

In `_worktree_refuse_to_reset_reason` (`src/charlie_work/worktree.py`), replace the handling of `ancestor_result` with:

- `returncode == 0`: return `None` (as today).
- `returncode == 1`: return today's diverged refusal text, unchanged.
- Anything else (timeout, `returncode` None, 128, any other code): call `_object_exists(repo_root, remote_sha)`.
  - If it returns False, return today's diverged refusal text (the remote tip is not available locally, so the local branch cannot be confirmed behind it; same outcome as today).
  - If it returns True, raise `WorktreeProbeFailedError(f"git merge-base --is-ancestor {local_sha[:12]} {remote_sha[:12]} probe failed: {ancestor_result.error or ancestor_result.stderr}")`, with a timed-out wording when `ancestor_result.timed_out` is True, mirroring the existing `git ls-remote` handling in the same function.
- Update the function docstring's `Raises:` section to list this ancestry probe.
- Do not change: the refusal text strings (`_worktree_unsafe_kind_from_reason` classifies them by text), the function signature, the `remote_sha is None` block, or any caller. `pr_lane_verdict` (`src/charlie_work/worktree_pr_lanes.py`) already catches `WorktreeProbeFailedError` and returns a terminal decline; the clear check in `src/charlie_work/orchestration/misc_worker_dispatch.py` already catches it and returns a fail-closed reason; both Adapters map it to `failure_kind="worktree_probe_failed"`.
- Invariant: errors from external processes come back as values; this change only reads existing `RunResult`s and the existing `_object_exists` helper.

## Tests

Add `tests/test_worktree_refuse_reset_ancestry_probe.py`. `test_reset_guard_ancestry_error_with_both_tips_present_is_probe_failure` fails today (`DID NOT RAISE WorktreeProbeFailedError`) and must pass after the fix. `test_reset_guard_ancestry_error_with_remote_tip_missing_stays_diverged` passes today and must keep passing.

```python
"""A failed local-against-remote ancestry probe is a probe failure, not 'diverged'."""

from __future__ import annotations

from pathlib import Path

import pytest

import charlie_work.worktree as wt
from _worktree_fixtures import _clone_with_pushed_branch, _git, _seed_diverged_branch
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


def _local_behind_origin(tmp_path: Path, branch: str) -> tuple[Path, str]:
    _remote, repo = _clone_with_pushed_branch(tmp_path, branch)
    # Local branch one commit ahead of main and pushed; origin then one commit further.
    _git(repo, "branch", "-D", branch)
    local_tip = _seed_diverged_branch(repo, branch)
    _git(repo, "push", "-f", "origin", branch)
    tree = _git(repo, "rev-parse", f"{local_tip}^{{tree}}").stdout.strip()
    origin_tip = _git(
        repo, "commit-tree", tree, "-p", local_tip, "-m", "remote advance"
    ).stdout.strip()
    _git(repo, "push", "origin", f"{origin_tip}:refs/heads/{branch}")
    return repo, origin_tip


def test_reset_guard_ancestry_error_with_both_tips_present_is_probe_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    branch = "agent/issue-5-guard-ancestry"
    repo, origin_tip = _local_behind_origin(tmp_path, branch)
    # Control: local is behind origin, both objects local, so the guard permits the reset.
    assert _worktree_refuse_to_reset_reason(repo, branch, "main") is None

    hits = _fault(
        monkeypatch,
        lambda c: c[:3] == ["git", "merge-base", "--is-ancestor"] and c[-1] == origin_tip,
    )
    with pytest.raises(WorktreeProbeFailedError):
        _worktree_refuse_to_reset_reason(repo, branch, "main")
    assert hits, "local-against-remote ancestry probe was not reached"


def test_reset_guard_ancestry_error_with_remote_tip_missing_stays_diverged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    branch = "agent/issue-5-guard-ancestry-missing"
    repo, origin_tip = _local_behind_origin(tmp_path, branch)

    # Both the ancestry probe and the object-existence check fail: the remote tip
    # cannot be confirmed present, so the guard keeps today's diverged refusal.
    _fault(
        monkeypatch,
        lambda c: (c[:3] == ["git", "merge-base", "--is-ancestor"] and c[-1] == origin_tip)
        or (c[:3] == ["git", "cat-file", "-e"] and c[3].startswith(origin_tip)),
    )
    reason = _worktree_refuse_to_reset_reason(repo, branch, "main")
    assert reason is not None and "diverged from origin/" in reason
```

No existing test pins the probe-failure behaviour. Tests that assert the diverged text for a real divergence (exit 1) or for an unfetched remote tip must keep passing unchanged. Never delete or skip a test.

## Out of scope

- The `remote_sha is None` block of the same function (failed `git rev-list --count`), which has its own issue.
- Any change to `_raise_if_unsafe_to_reset`, rescue ref capture, archiving, or the Escalation kinds.
- Changing `_object_exists` or `_is_ancestor`.

Background: docs/design/2026-12-11-deepening-git-probes.md (proposed design, not yet merged).

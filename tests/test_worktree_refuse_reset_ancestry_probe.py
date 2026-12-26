"""A failed ancestry probe with both tips present is a probe failure, not "diverged".

When origin's tip is not in the local object store the guard keeps refusing as
local commits, with a reason that says what is actually known.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

import charlie_work.worktree as wt
from _worktree_fixtures import (
    _clone_with_pushed_branch,
    _git,
    _push_sibling_commit,
    _seed_diverged_branch,
)
from charlie_work.subprocess_runner import RunResult
from charlie_work.worktree import WorktreeProbeFailedError, _worktree_refuse_to_reset_reason
from charlie_work.worktree_unsafe_kinds import (
    WORKTREE_UNSAFE_KIND_LOCAL_COMMITS,
    _worktree_unsafe_kind_from_reason,
)

_TIMEOUT = RunResult(
    returncode=None, stdout="", stderr="", timed_out=True, error="command timed out after 60s"
)
_LOCKED = RunResult(
    returncode=128, stdout="", stderr="fatal: unable to read packed-refs: Permission denied"
)


def _fault_ancestry(
    monkeypatch: pytest.MonkeyPatch, remote_tip: str, result: RunResult
) -> list[list[str]]:
    real = wt.run_captured
    hits: list[list[str]] = []

    def fake(cmd, *args, **kwargs):
        if (
            isinstance(cmd, list)
            and cmd[:3] == ["git", "merge-base", "--is-ancestor"]
            and cmd[-1] == remote_tip
        ):
            hits.append(list(cmd))
            return result
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(wt, "run_captured", fake)
    return hits


def _pushed_branch_ahead_of_main(tmp_path: Path, branch: str) -> tuple[Path, Path, str]:
    """Clone whose ``branch`` is one commit ahead of main and pushed to origin."""
    remote, repo = _clone_with_pushed_branch(tmp_path, branch)
    _git(repo, "branch", "-D", branch)
    local_tip = _seed_diverged_branch(repo, branch)
    _git(repo, "push", "-f", "origin", branch)
    return remote, repo, local_tip


def _local_behind_origin(tmp_path: Path, branch: str) -> tuple[Path, str]:
    """Origin one commit beyond the local tip, with both commits in the local store."""
    _remote, repo, local_tip = _pushed_branch_ahead_of_main(tmp_path, branch)
    tree = _git(repo, "rev-parse", f"{local_tip}^{{tree}}").stdout.strip()
    origin_tip = _git(
        repo, "commit-tree", tree, "-p", local_tip, "-m", "remote advance"
    ).stdout.strip()
    _git(repo, "push", "origin", f"{origin_tip}:refs/heads/{branch}")
    return repo, origin_tip


@pytest.mark.parametrize("faulted", [_TIMEOUT, _LOCKED], ids=["timeout", "exit-128"])
def test_ancestry_error_with_both_tips_present_raises_probe_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, faulted: RunResult
) -> None:
    branch = "agent/issue-5-guard-ancestry"
    repo, origin_tip = _local_behind_origin(tmp_path, branch)
    # Control: local is behind origin and both objects are local, so the reset is safe.
    assert _worktree_refuse_to_reset_reason(repo, branch, "main") is None

    hits = _fault_ancestry(monkeypatch, origin_tip, faulted)
    with pytest.raises(WorktreeProbeFailedError, match="merge-base --is-ancestor"):
        reason = _worktree_refuse_to_reset_reason(repo, branch, "main")
        pytest.fail(f"a failed ancestry probe returned {reason!r} instead of raising")
    assert hits, "local-against-remote ancestry probe was not reached"


def test_remote_tip_missing_from_local_store_refuses_with_what_is_known(
    tmp_path: Path,
) -> None:
    branch = "agent/issue-6-guard-unfetched"
    remote, repo, local_tip = _pushed_branch_ahead_of_main(tmp_path, branch)
    # Someone else advances origin; this clone never fetches it.
    origin_tip = _push_sibling_commit(remote, tmp_path, branch, "sibling.txt")
    probe = subprocess.run(["git", "cat-file", "-e", origin_tip], cwd=repo, capture_output=True)
    assert probe.returncode != 0, "fixture error: origin tip is already in the local store"

    reason = _worktree_refuse_to_reset_reason(repo, branch, "main")

    assert reason is not None
    assert "diverged" not in reason, "an unconfirmed divergence is reported as fact"
    assert f"origin/{branch} at {origin_tip[:12]} is not in the local object store" in reason
    assert "cannot be confirmed that the local commits are on origin" in reason
    assert local_tip[:12] in reason
    assert _worktree_unsafe_kind_from_reason(reason) == WORKTREE_UNSAFE_KIND_LOCAL_COMMITS


def test_confirmed_divergence_keeps_the_diverged_refusal(tmp_path: Path) -> None:
    branch = "agent/issue-7-guard-diverged"
    _remote, repo, local_tip = _pushed_branch_ahead_of_main(tmp_path, branch)
    # Origin moves to a sibling of the local tip, fetched, so ancestry answers "no".
    tree = _git(repo, "rev-parse", f"{local_tip}^{{tree}}").stdout.strip()
    sibling = _git(repo, "commit-tree", tree, "-p", "main", "-m", "sibling").stdout.strip()
    _git(repo, "push", "-f", "origin", f"{sibling}:refs/heads/{branch}")

    reason = _worktree_refuse_to_reset_reason(repo, branch, "main")

    assert reason is not None
    assert f"diverged from origin/{branch} @ {sibling[:12]}" in reason
    assert _worktree_unsafe_kind_from_reason(reason) == WORKTREE_UNSAFE_KIND_LOCAL_COMMITS

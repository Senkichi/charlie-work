"""The reset guard must raise a probe failure, never permit, when the commit count fails."""

from __future__ import annotations

from pathlib import Path

import pytest

import charlie_work.worktree as wt
from _worktree_fixtures import _git, _init_repo, _seed_diverged_branch
from charlie_work.subprocess_runner import RunResult
from charlie_work.worktree import WorktreeProbeFailedError, _worktree_refuse_to_reset_reason

_TIMEOUT = RunResult(
    returncode=None, stdout="", stderr="", timed_out=True, error="command timed out after 60s"
)
_LOCKED = RunResult(
    returncode=128, stdout="", stderr="fatal: Unable to create '.git/index.lock': File exists."
)
_NOT_A_NUMBER = RunResult(returncode=0, stdout="warning: refname is ambiguous\n", stderr="")


def _fault_count(monkeypatch: pytest.MonkeyPatch, result: RunResult) -> list[list[str]]:
    real = wt.run_captured
    hits: list[list[str]] = []

    def fake(cmd, *args, **kwargs):
        if isinstance(cmd, list) and cmd[:3] == ["git", "rev-list", "--count"]:
            hits.append(list(cmd))
            return result
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(wt, "run_captured", fake)
    return hits


@pytest.mark.parametrize(
    "faulted",
    [_TIMEOUT, _LOCKED, _NOT_A_NUMBER],
    ids=["timeout", "nonzero-exit", "non-integer-output"],
)
def test_reset_guard_raises_probe_failure_when_count_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, faulted: RunResult
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    branch = "agent/issue-1-count-fail"
    _seed_diverged_branch(repo, branch)
    # Control: unfaulted, the unpushed commit is counted and the reset refused.
    control = _worktree_refuse_to_reset_reason(repo, branch, "main")
    assert control is not None and "1 local commit(s)" in control

    hits = _fault_count(monkeypatch, faulted)
    with pytest.raises(WorktreeProbeFailedError, match="rev-list --count"):
        reason = _worktree_refuse_to_reset_reason(repo, branch, "main")
        pytest.fail(f"a failed rev-list --count returned {reason!r} instead of raising")
    assert hits, "rev-list --count was not reached"


def test_dispatch_keeps_unpushed_branch_when_count_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    branch = "agent/issue-2-count-fail-dispatch"
    tip = _seed_diverged_branch(repo, branch)

    _fault_count(monkeypatch, _TIMEOUT)
    with pytest.raises(WorktreeProbeFailedError):
        wt.create_worktree(repo, branch, base_ref="main")
    monkeypatch.undo()
    assert _git(repo, "rev-parse", branch).stdout.strip() == tip, (
        "the only copy of the unpushed commit was dropped"
    )

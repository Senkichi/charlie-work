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

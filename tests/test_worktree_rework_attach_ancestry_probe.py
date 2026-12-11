"""Rework attach: a failed ancestry probe refuses; an absent local branch is reported truthfully."""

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


def test_rework_attach_refuses_and_keeps_local_tip_on_ancestry_probe_failure(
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
    with pytest.raises(WorktreeProbeFailedError):
        create_worktree(repo, branch, base_ref="HEAD", rework=True)
    assert hits, "rework ancestry probe was not reached"
    assert _git(repo, "rev-parse", f"refs/heads/{branch}").stdout.strip() == local_tip, (
        "a failed ancestry probe moved the local branch (one unpushed commit ahead) to origin"
    )


def test_rework_attach_creates_branch_from_origin_when_local_absent(tmp_path: Path) -> None:
    branch = "agent/issue-7-rework-absent"
    _remote, repo = _clone_with_pushed_branch(tmp_path, branch)
    origin_tip = _git(repo, "rev-parse", f"origin/{branch}").stdout.strip()
    _git(repo, "branch", "-D", branch)

    info = create_worktree(repo, branch, base_ref="HEAD", rework=True)
    assert _git(repo, "rev-parse", f"refs/heads/{branch}").stdout.strip() == origin_tip
    assert info.reclaimed == "fetch-origin:local-absent", (
        "an origin-only attach (no local branch) reported a reset-origin reason"
    )

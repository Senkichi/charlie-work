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
    assert result.skip_reason == "ancestry_failed", (
        f"a failed ancestry probe was reported as {result.skip_reason!r}"
    )
    assert skip_kind(result.skip_reason) in TRANSIENT_SKIPS

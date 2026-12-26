from __future__ import annotations

from pathlib import Path

import pytest

import charlie_work.worktree as wt
from _worktree_fixtures import (
    _clone_with_pushed_branch,
    _git,
    _init_bare_remote_and_clone,
    _setup_completed_worktree,
)
from _worktree_fixtures import _wt_scratch as _register_wt_scratch  # noqa: F401
from charlie_work.subprocess_runner import RunResult
from charlie_work.worktree import create_worktree, salvage_push_stranded_commits

_LS_REMOTE_HEAD = ["git", "ls-remote", "origin"]


def _record_run_captured(
    monkeypatch: pytest.MonkeyPatch, *, ls_remote_result: RunResult | None = None
) -> list[list[str]]:
    real = wt.run_captured
    calls: list[list[str]] = []

    def recorder(argv: list[str], *args: object, **kwargs: object) -> RunResult:
        recorded = list(argv)
        calls.append(recorded)
        if ls_remote_result is not None and recorded[:3] == _LS_REMOTE_HEAD:
            return ls_remote_result
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(wt, "run_captured", recorder)
    return calls


def _ls_remote_reads(calls: list[list[str]]) -> list[list[str]]:
    return [argv for argv in calls if argv[:3] == _LS_REMOTE_HEAD]


def test_salvage_push_reads_an_existing_remote_branch_once(
    wt_scratch: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    branch = "agent/issue-3542-existing-remote"
    _remote, repo = _clone_with_pushed_branch(wt_scratch, branch)
    info = create_worktree(repo, branch, base_ref="HEAD", rework=True)
    (info.path / "work.txt").write_text("work\n", encoding="utf-8")
    _git(info.path, "add", "work.txt")
    _git(info.path, "commit", "-m", "stranded")

    calls = _record_run_captured(monkeypatch)
    result = salvage_push_stranded_commits(repo, branch, info.path, dry_run=True)

    assert result.pushed
    assert result.commit_count == 1
    assert _ls_remote_reads(calls) == [["git", "ls-remote", "origin", f"refs/heads/{branch}"]]


def test_salvage_push_reads_an_absent_remote_branch_once(
    wt_scratch: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _remote, repo = _init_bare_remote_and_clone(wt_scratch)
    worktree_path, branch = _setup_completed_worktree(repo, 3542)

    calls = _record_run_captured(monkeypatch)
    result = salvage_push_stranded_commits(repo, branch, worktree_path, dry_run=True)

    assert result.pushed
    assert _ls_remote_reads(calls) == [["git", "ls-remote", "origin", f"refs/heads/{branch}"]]


def test_salvage_push_reports_a_failed_remote_read_as_remote_probe_failed(
    wt_scratch: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    branch = "agent/issue-3542-failed-remote-read"
    _remote, repo = _clone_with_pushed_branch(wt_scratch, branch)
    info = create_worktree(repo, branch, base_ref="HEAD", rework=True)
    (info.path / "work.txt").write_text("work\n", encoding="utf-8")
    _git(info.path, "add", "work.txt")
    _git(info.path, "commit", "-m", "stranded")
    failure = RunResult(
        returncode=128,
        stdout="",
        stderr="fatal: Authentication failed for 'https://example.invalid/x.git/'",
        error="command exited 128",
    )

    calls = _record_run_captured(monkeypatch, ls_remote_result=failure)
    result = salvage_push_stranded_commits(repo, branch, info.path, dry_run=True)

    assert result.skip_reason == "remote_probe_failed"
    assert not any(len(argv) > 1 and argv[1] in {"merge-base", "rev-list"} for argv in calls)

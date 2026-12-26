from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import charlie_work.git_retry as git_retry_module
import charlie_work.worktree as worktree_module
from _worktree_fixtures import _clone_with_pushed_branch, _git
from charlie_work.subprocess_runner import RunResult
from charlie_work.worktree import remote_branch_ahead_count

_TRANSIENT_STDERR = (
    "fatal: unable to access 'https://github.com/x/y.git/': Failed to connect to "
    "github.com port 443 after 2093 ms: Couldn't connect to server"
)
_FETCH_ARGV = ["git", "fetch", "origin", "main"]


@pytest.fixture(autouse=True)
def _no_retry_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(git_retry_module.time, "sleep", lambda _seconds: None)


def _clone_with_remote_branch_one_ahead(tmp_path: Path, branch: str) -> Path:
    _remote, repo = _clone_with_pushed_branch(tmp_path, branch)
    _git(repo, "checkout", branch)
    (repo / "ahead.txt").write_text("ahead\n", encoding="utf-8")
    _git(repo, "add", "ahead.txt")
    _git(repo, "commit", "-m", "advance branch")
    _git(repo, "push", "origin", branch)
    _git(repo, "update-ref", "-d", "refs/remotes/origin/main")
    return repo


def _install_fetch_recorder(
    monkeypatch: pytest.MonkeyPatch,
    answer: Callable[[], RunResult | None],
) -> list[tuple[list[str], int]]:
    real_run_captured = worktree_module.run_captured
    fetch_calls: list[tuple[list[str], int]] = []

    def recording(
        command: list[str],
        *,
        cwd: Path,
        timeout_seconds: int,
        **kwargs: Any,
    ) -> RunResult:
        if command == _FETCH_ARGV:
            fetch_calls.append((list(command), timeout_seconds))
            replacement = answer()
            if replacement is not None:
                return replacement
        return real_run_captured(command, cwd=cwd, timeout_seconds=timeout_seconds, **kwargs)

    monkeypatch.setattr(worktree_module, "run_captured", recording)
    return fetch_calls


def test_remote_ahead_fallback_fetch_retries_a_transient_network_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    branch = "agent/remote-ahead-retry"
    repo = _clone_with_remote_branch_one_ahead(tmp_path, branch)
    transient_failure = RunResult(
        returncode=128,
        stdout="",
        stderr=_TRANSIENT_STDERR,
        error="command exited 128",
    )
    answers = iter([transient_failure])
    fetch_calls = _install_fetch_recorder(monkeypatch, lambda: next(answers, None))

    result = remote_branch_ahead_count(repo, branch, "main")

    assert result == (1, None)
    assert fetch_calls == [(_FETCH_ARGV, 20), (_FETCH_ARGV, 20)]


def test_remote_ahead_failed_fetch_reports_the_fetch_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    branch = "agent/remote-ahead-fetch-error"
    repo = _clone_with_remote_branch_one_ahead(tmp_path, branch)
    timeout_failure = RunResult(
        returncode=None,
        stdout="",
        stderr="",
        timed_out=True,
        error="command timed out after 20s",
    )
    _install_fetch_recorder(monkeypatch, lambda: timeout_failure)

    count, error = remote_branch_ahead_count(repo, branch, "main")

    assert count is None
    assert error is not None
    assert "git fetch origin main failed: command timed out after 20s" in error

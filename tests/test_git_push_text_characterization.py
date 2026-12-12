"""Characterize today's ``push_branch`` result text for push and read-back failures."""

from __future__ import annotations

from pathlib import Path

import pytest

import charlie_work.worktree as worktree
from _git_probe_faults import TIMEOUT, fault_operation, matches
from _worktree_fixtures import _clone_repo, _init_repo, _reject_pushes, _seed_diverged_branch
from charlie_work.subprocess_runner import RunResult


@pytest.fixture(autouse=True)
def _no_git_retry_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("charlie_work.git_retry.time.sleep", lambda _seconds: None)


def _clone_with_branch(root: Path) -> tuple[Path, Path]:
    remote = root / "remote.git"
    _init_repo(remote, bare=True)
    repo = root / "repo"
    _clone_repo(remote, repo)
    _seed_diverged_branch(repo, "agent/p")
    return remote, repo


@pytest.mark.parametrize(
    "arrangement",
    [
        "unfaulted",
        "rejected_by_remote_hook",
        "push_timeout",
        "readback_timeout",
        "readback_exit_128",
        "readback_other_sha",
        "readback_empty",
    ],
    ids=[
        "unfaulted",
        "rejected_by_remote_hook",
        "push_timeout",
        "readback_timeout",
        "readback_exit_128",
        "readback_other_sha",
        "readback_empty",
    ],
)
def test_push_branch_text(
    arrangement: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote, repo = _clone_with_branch(tmp_path)
    seen: list[list[str]] = []
    if arrangement == "rejected_by_remote_hook":
        _reject_pushes(remote)
    elif arrangement == "push_timeout":
        seen = fault_operation(monkeypatch, worktree, "push_origin", TIMEOUT)
    elif arrangement == "readback_timeout":
        seen = fault_operation(
            monkeypatch,
            worktree,
            "ls_remote_origin",
            RunResult(
                returncode=None,
                stdout="",
                stderr="",
                timed_out=True,
                error="command timed out after 20s",
            ),
        )
    elif arrangement == "readback_exit_128":
        seen = fault_operation(
            monkeypatch,
            worktree,
            "ls_remote_origin",
            RunResult(
                returncode=128,
                stdout="",
                stderr="fatal: Authentication failed for 'origin'",
                error="command exited 128",
            ),
        )
    elif arrangement == "readback_other_sha":
        seen = fault_operation(
            monkeypatch,
            worktree,
            "ls_remote_origin",
            RunResult(
                returncode=0,
                stdout="f" * 40 + "\trefs/heads/agent/p\n",
                stderr="",
            ),
        )
    elif arrangement == "readback_empty":
        seen = fault_operation(
            monkeypatch,
            worktree,
            "ls_remote_origin",
            RunResult(returncode=0, stdout="", stderr=""),
        )

    ok, error = worktree.push_branch(repo, "agent/p")

    if arrangement == "unfaulted":
        assert (ok, error) == (True, None)
    elif arrangement == "rejected_by_remote_hook":
        assert (ok, error) == (False, "command exited 1")
    elif arrangement == "push_timeout":
        assert (ok, error) == (False, "command timed out after 60s")
    elif arrangement == "readback_timeout":
        assert (ok, error) == (False, "command timed out after 20s")
        readbacks = [argv for argv in seen if matches("ls_remote_origin", argv)]
        assert len(readbacks) == 2
    elif arrangement == "readback_exit_128":
        assert (ok, error) == (False, "command exited 128")
    elif arrangement == "readback_other_sha":
        assert (ok, error) == (
            False,
            "remote branch agent/p does not match local tip after push",
        )
    else:
        assert (ok, error) == (False, "remote branch agent/p not found after push")

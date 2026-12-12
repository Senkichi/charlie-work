"""Tests for the worktree-specific ``_run_remote_captured`` binding.

The retried remote-read implementation lives in
``git_retry.run_remote_read`` and is covered in ``tests/test_git_retry.py``.
What remains here is the worktree seam: the binding must keep looking up
``worktree.run_captured`` on every call so monkeypatching that module global
intercepts remote reads, and must pass ``_REMOTE_TIMEOUT_SECONDS`` on every
attempt.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import charlie_work.git_retry as git_retry_module
import charlie_work.worktree as worktree_module
from charlie_work.subprocess_runner import RunResult

# A real curl/schannel shape this host's own `git fetch`/`git ls-remote`
# produces against an unroutable remote (see transient_errors.py's module
# docstring).
_TRANSIENT_STDERR = (
    "fatal: unable to access 'https://github.com/x/y.git/': Failed to connect to "
    "github.com port 443 after 2093 ms: Couldn't connect to server"
)


def test_binding_intercepts_patched_worktree_run_captured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A patched ``worktree.run_captured`` receives every remote-read attempt
    with the worktree binding's short remote timeout."""
    remote_command = ["git", "ls-remote", "origin", "refs/heads/agent/x"]
    results = [
        RunResult(
            returncode=128,
            stdout="",
            stderr=_TRANSIENT_STDERR,
            error="command exited 128",
        ),
        RunResult(returncode=0, stdout="", stderr=""),
    ]
    calls: list[list[str]] = []

    def stub(command: list[str], *, cwd: Path, timeout_seconds: int) -> RunResult:
        assert timeout_seconds == worktree_module._REMOTE_TIMEOUT_SECONDS
        calls.append(command)
        return results.pop(0)

    monkeypatch.setattr(worktree_module, "run_captured", stub)
    monkeypatch.setattr(git_retry_module.time, "sleep", lambda _seconds: None)

    result = worktree_module._run_remote_captured(remote_command, cwd=tmp_path)

    assert result.ok is True
    assert calls == [remote_command, remote_command]

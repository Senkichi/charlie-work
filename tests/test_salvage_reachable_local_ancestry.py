from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import charlie_work.git_retry as git_retry
import charlie_work.worktree as worktree
from _worktree_fixtures import _init_bare_remote_and_clone, _setup_completed_worktree
from charlie_work.subprocess_runner import RunResult

_ANCESTRY_PREFIX = ["git", "merge-base", "--is-ancestor"]
_NETWORK_LOOKING_STDERR = (
    "fatal: unable to access 'https://github.com/x/y.git/': Failed to connect to "
    "github.com port 443 after 2093 ms: Couldn't connect to server"
)


class RunCapturedRecorder:
    def __init__(self, delegate: Callable[..., RunResult]) -> None:
        self._delegate = delegate
        self.calls: list[tuple[list[str], int | None]] = []
        self.ancestry_result: RunResult | None = None

    def __call__(self, argv: list[str], *args: Any, **kwargs: Any) -> RunResult:
        self.calls.append((list(argv), kwargs.get("timeout_seconds")))
        if self.ancestry_result is not None and argv[:3] == _ANCESTRY_PREFIX:
            return self.ancestry_result
        return self._delegate(argv, *args, **kwargs)


@pytest.fixture
def salvage_reachability_harness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, str, RunCapturedRecorder]:
    _remote, repo_root = _init_bare_remote_and_clone(tmp_path)
    _worktree_path, branch = _setup_completed_worktree(repo_root, 3545)
    monkeypatch.setattr(git_retry.time, "sleep", lambda _seconds: None)
    recorder = RunCapturedRecorder(worktree.run_captured)
    monkeypatch.setattr(worktree, "run_captured", recorder)
    return repo_root, branch, recorder


def _ancestry_calls(recorder: RunCapturedRecorder) -> list[tuple[list[str], int | None]]:
    return [(argv, timeout) for argv, timeout in recorder.calls if argv[:3] == _ANCESTRY_PREFIX]


def test_reachability_ancestry_runs_once_at_the_local_timeout(
    salvage_reachability_harness: tuple[Path, str, RunCapturedRecorder],
) -> None:
    repo_root, branch, recorder = salvage_reachability_harness

    assert worktree.salvage_branch_reachable_from_main(repo_root, branch, "main") is False

    assert _ancestry_calls(recorder) == [
        (
            ["git", "merge-base", "--is-ancestor", branch, "origin/main"],
            worktree._DEFAULT_TIMEOUT_SECONDS,
        )
    ]


def test_reachability_ancestry_is_not_retried_on_network_looking_stderr(
    salvage_reachability_harness: tuple[Path, str, RunCapturedRecorder],
) -> None:
    repo_root, branch, recorder = salvage_reachability_harness
    recorder.ancestry_result = RunResult(
        returncode=128,
        stdout="",
        stderr=_NETWORK_LOOKING_STDERR,
        error="command exited 128",
    )

    assert worktree.salvage_branch_reachable_from_main(repo_root, branch, "main") is False

    assert len(_ancestry_calls(recorder)) == 1


def test_reachability_fails_open_on_an_ancestry_timeout(
    salvage_reachability_harness: tuple[Path, str, RunCapturedRecorder],
) -> None:
    repo_root, branch, recorder = salvage_reachability_harness
    recorder.ancestry_result = RunResult(
        returncode=None,
        stdout="",
        stderr="",
        timed_out=True,
        error="command timed out after 60s",
    )

    assert worktree.salvage_branch_reachable_from_main(repo_root, branch, "main") is False

    assert len(_ancestry_calls(recorder)) == 1

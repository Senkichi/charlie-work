"""The local_lane and main_sync_git clients bind git probes with their own timeouts."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import charlie_work.local_lane as local_lane
import charlie_work.main_sync_git as main_sync_git
from _git_probe_faults import EXIT_128, TIMEOUT, matches
from _worktree_fixtures import _git, _init_repo, _seed_diverged_branch
from charlie_work.subprocess_runner import RunResult

NON_INTEGER_OUTPUT = RunResult(returncode=0, stdout="warning\n", stderr="")


def _repo_with_diverged_branch(root: Path) -> tuple[Path, str, str]:
    repo = root / "repo"
    _init_repo(repo)
    main_sha = _git(repo, "rev-parse", "main").stdout.strip()
    branch_tip = _seed_diverged_branch(repo, "agent/probe-client")
    return repo, main_sha, branch_tip


def _record_run_captured(
    module: Any, monkeypatch: pytest.MonkeyPatch
) -> list[tuple[tuple[Any, ...], dict[str, Any]]]:
    real_runner = module.run_captured
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def recording(*args: Any, **kwargs: Any) -> RunResult:
        calls.append((args, dict(kwargs)))
        return real_runner(*args, **kwargs)

    monkeypatch.setattr(module, "run_captured", recording)
    return calls


def test_local_lane_binding_carries_its_timeout_and_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert local_lane._GIT.local_seconds == local_lane.GIT_OP_TIMEOUT_SECONDS == 120
    repo, main_sha, branch_tip = _repo_with_diverged_branch(tmp_path)
    calls = _record_run_captured(local_lane, monkeypatch)

    assert local_lane.branch_head_sha(repo, "main") == main_sha

    assert calls == [
        (
            (["git", "rev-parse", "--verify", "-q", "refs/heads/main"],),
            {"cwd": repo, "timeout_seconds": 120},
        )
    ]

    calls.clear()
    assert local_lane.is_ancestor(repo, main_sha, branch_tip) is True

    assert calls == [
        (
            (["git", "merge-base", "--is-ancestor", main_sha, branch_tip],),
            {"cwd": repo, "timeout_seconds": 120},
        )
    ]


def test_main_sync_git_binding_carries_its_timeout_and_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert main_sync_git._GIT.local_seconds == main_sync_git.GIT_TIMEOUT_SECONDS == 30
    repo, main_sha, branch_tip = _repo_with_diverged_branch(tmp_path)
    calls = _record_run_captured(main_sync_git, monkeypatch)

    assert main_sync_git.is_ancestor(repo, main_sha, branch_tip) is True

    assert calls == [
        (
            (["git", "merge-base", "--is-ancestor", main_sha, branch_tip],),
            {"cwd": repo, "timeout_seconds": 30},
        )
    ]

    calls.clear()
    assert main_sync_git.count_commits(repo, main_sha, branch_tip) == 1

    assert calls == [
        (
            (["git", "rev-list", "--count", f"{main_sha}..{branch_tip}"],),
            {"cwd": repo, "timeout_seconds": 30},
        )
    ]


@pytest.mark.parametrize("fault", [TIMEOUT, EXIT_128], ids=["timeout", "exit-128"])
def test_local_lane_readings_when_git_cannot_answer(
    fault: RunResult, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, main_sha, branch_tip = _repo_with_diverged_branch(tmp_path)
    monkeypatch.setattr(local_lane, "run_captured", lambda *args, **kwargs: fault)

    assert local_lane.branch_head_sha(repo, "main") is None
    assert local_lane.is_ancestor(repo, main_sha, branch_tip) is False


@pytest.mark.parametrize(
    "fault",
    [TIMEOUT, EXIT_128, NON_INTEGER_OUTPUT],
    ids=["timeout", "exit-128", "non-integer-output"],
)
def test_main_sync_git_readings_when_git_cannot_answer(
    fault: RunResult, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, main_sha, branch_tip = _repo_with_diverged_branch(tmp_path)

    def runner(command: list[str], **kwargs: Any) -> RunResult:
        if fault is NON_INTEGER_OUTPUT:
            # rc 0 answers yes to merge-base, so this row faults only rev-list.
            if matches("rev_list_count", command):
                return fault
            return EXIT_128
        return fault

    monkeypatch.setattr(main_sync_git, "run_captured", runner)

    assert main_sync_git.is_ancestor(repo, main_sha, branch_tip) is False
    assert main_sync_git.count_commits(repo, main_sha, branch_tip) == 0


def test_branch_head_sha_absent_branch_is_none(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)

    assert local_lane.branch_head_sha(repo, "missing-branch") is None

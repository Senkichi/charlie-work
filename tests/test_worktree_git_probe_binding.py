"""Regression tests for ``worktree.py``'s ``git_probes`` binding."""

from __future__ import annotations

from pathlib import Path

import pytest

import charlie_work.worktree as worktree
from _worktree_fixtures import _git, _init_repo, _seed_diverged_branch
from charlie_work.subprocess_runner import RunResult
from charlie_work.worktree import WorktreeProbeFailedError


def _repo_with_diverged_branch(tmp_path: Path, branch: str) -> tuple[Path, str, str]:
    repo = tmp_path / "repo"
    _init_repo(repo)
    main_sha = _git(repo, "rev-parse", "main").stdout.strip()
    branch_tip = _seed_diverged_branch(repo, branch)
    return repo, main_sha, branch_tip


def _record_run_captured(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[list[str], dict[str, object]]]:
    real = worktree.run_captured
    calls: list[tuple[list[str], dict[str, object]]] = []

    def recorder(argv: list[str], *args: object, **kwargs: object) -> RunResult:
        calls.append((list(argv), dict(kwargs)))
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(worktree, "run_captured", recorder)
    return calls


def test_worktree_binding_reads_run_captured_at_call_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert worktree._GIT.local_seconds == worktree._DEFAULT_TIMEOUT_SECONDS
    assert worktree._GIT.remote_read_seconds == worktree._REMOTE_TIMEOUT_SECONDS

    repo, main_sha, branch_tip = _repo_with_diverged_branch(tmp_path, "agent/probe-binding")
    calls = _record_run_captured(monkeypatch)

    assert worktree._is_ancestor(repo, main_sha, branch_tip) is True

    probe_calls = [
        (argv, kwargs)
        for argv, kwargs in calls
        if argv[:3] == ["git", "merge-base", "--is-ancestor"]
    ]
    assert probe_calls == [
        (
            ["git", "merge-base", "--is-ancestor", main_sha, branch_tip],
            {"cwd": repo, "timeout_seconds": 60},
        )
    ]


def test_object_exists_asks_a_peeled_rev_parse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    head_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    tree_sha = _git(repo, "rev-parse", "HEAD^{tree}").stdout.strip()
    absent_sha = "0" * 40
    calls = _record_run_captured(monkeypatch)

    assert worktree._object_exists(repo, head_sha) is True
    assert worktree._commit_exists_locally(repo, head_sha) is True

    expected_argv = ["git", "rev-parse", "--verify", "-q", f"{head_sha}^{{commit}}"]
    present_calls = [argv for argv, _kwargs in calls]
    assert present_calls == [expected_argv, expected_argv]

    calls.clear()
    for sha in (tree_sha, absent_sha):
        assert worktree._object_exists(repo, sha) is False
        assert worktree._commit_exists_locally(repo, sha) is False


def test_reset_guard_local_tip_exit_zero_without_output_is_a_probe_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _main_sha, _branch_tip = _repo_with_diverged_branch(
        tmp_path, "agent/probe-empty-local-tip"
    )
    branch = "agent/probe-empty-local-tip"
    real = worktree.run_captured

    def empty_local_tip(argv: list[str], *args: object, **kwargs: object) -> RunResult:
        if argv == ["git", "rev-parse", "--verify", "-q", branch]:
            return RunResult(returncode=0, stdout="", stderr="")
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(worktree, "run_captured", empty_local_tip)

    with pytest.raises(WorktreeProbeFailedError, match="not a confirmed-missing ref"):
        worktree._worktree_refuse_to_reset_reason(repo, branch, "main")


@pytest.mark.parametrize("arrangement", ["ancestor", "not-ancestor", "exit-128"])
def test_ancestry_or_raise_reads_each_exit(
    arrangement: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, main_sha, branch_tip = _repo_with_diverged_branch(tmp_path, "agent/probe-ancestry")

    if arrangement == "ancestor":
        assert worktree._ancestry_or_raise(repo, main_sha, branch_tip) is True
        return
    if arrangement == "not-ancestor":
        assert worktree._ancestry_or_raise(repo, branch_tip, main_sha) is False
        return

    real = worktree.run_captured

    def exit_128(argv: list[str], *args: object, **kwargs: object) -> RunResult:
        if argv[:3] == ["git", "merge-base", "--is-ancestor"]:
            return RunResult(
                returncode=128,
                stdout="",
                stderr="fatal: simulated probe failure",
                error="command exited 128",
            )
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(worktree, "run_captured", exit_128)
    with pytest.raises(WorktreeProbeFailedError, match="merge-base --is-ancestor"):
        worktree._ancestry_or_raise(repo, main_sha, branch_tip)

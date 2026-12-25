"""Remote git probe readings against real repositories and runner faults."""

from __future__ import annotations

from pathlib import Path

import pytest

import charlie_work.git_retry as git_retry_module
from _git_probe_faults import matches
from _worktree_fixtures import (
    _git,
    _init_bare_remote_and_clone,
    _init_repo,
    _seed_diverged_branch,
)
from charlie_work import git_probes
from charlie_work.subprocess_runner import RunResult, run_captured

_TRANSIENT_STDERR = "fatal: unable to access 'origin': Connection reset by peer"


def _no_retry_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(git_retry_module.time, "sleep", lambda _seconds: None)


def _transient_failure() -> RunResult:
    return RunResult(
        returncode=128,
        stdout="",
        stderr=_TRANSIENT_STDERR,
        error="command exited 128",
    )


def _tip_output(branch: str, sha: str) -> RunResult:
    return RunResult(returncode=0, stdout=f"{sha}\trefs/heads/{branch}\n", stderr="")


def test_remote_branch_tip_present(tmp_path: Path) -> None:
    _remote, repo = _init_bare_remote_and_clone(tmp_path)
    branch = "agent/probe-present"
    pushed_sha = _seed_diverged_branch(repo, branch)
    _git(repo, "push", "origin", branch)

    tip = git_probes.remote_branch_tip(repo, branch)

    assert tip.present is True
    assert tip.sha == pushed_sha


def test_remote_branch_tip_absent(tmp_path: Path) -> None:
    _remote, repo = _init_bare_remote_and_clone(tmp_path)
    branch = "agent/probe-absent"
    _seed_diverged_branch(repo, branch)

    tip = git_probes.remote_branch_tip(repo, branch)

    assert tip.absent is True
    assert tip.sha is None


def test_remote_branch_tip_inconclusive_without_origin(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)

    tip = git_probes.remote_branch_tip(repo, "main")

    assert tip.inconclusive is True
    assert tip.failure is not None
    assert tip.failure.stage == "ls_remote"
    assert tip.failure.timed_out is False


def test_remote_branch_tip_retries_a_transient_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_retry_sleep(monkeypatch)
    branch = "agent/probe-transient"
    sha = "a" * 40
    results = [_transient_failure(), _tip_output(branch, sha)]
    calls: list[list[str]] = []

    def fake(command: list[str], *, cwd: Path, timeout_seconds: int) -> RunResult:
        calls.append(list(command))
        return results.pop(0)

    tip = git_probes.remote_branch_tip(
        tmp_path,
        branch,
        via=git_probes.GitExec(run=fake),
    )

    assert tip.present is True
    assert tip.sha == sha
    assert calls == [
        ["git", "ls-remote", "origin", f"refs/heads/{branch}"],
        ["git", "ls-remote", "origin", f"refs/heads/{branch}"],
    ]


def test_remote_branch_tip_gets_one_more_attempt_after_a_bare_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_retry_sleep(monkeypatch)
    branch = "agent/probe-timeout"
    sha = "b" * 40
    timed_out = RunResult(
        returncode=None,
        stdout="",
        stderr="",
        timed_out=True,
        error="command timed out after 20s",
    )
    results = [timed_out, _tip_output(branch, sha)]
    calls: list[list[str]] = []

    def fake(command: list[str], *, cwd: Path, timeout_seconds: int) -> RunResult:
        calls.append(list(command))
        return results.pop(0)

    tip = git_probes.remote_branch_tip(
        tmp_path,
        branch,
        via=git_probes.GitExec(run=fake),
    )

    assert tip.present is True
    assert tip.sha == sha
    assert len(calls) == 2


def test_remote_reads_use_remote_read_seconds(tmp_path: Path) -> None:
    calls: list[tuple[list[str], Path, int]] = []

    def fake(command: list[str], *, cwd: Path, timeout_seconds: int) -> RunResult:
        calls.append((list(command), cwd, timeout_seconds))
        return RunResult(returncode=0, stdout="", stderr="")

    via = git_probes.GitExec(run=fake, remote_read_seconds=7)
    git_probes.remote_branch_tip(tmp_path, "main", via=via)
    git_probes.fetch_origin(tmp_path, "main", via=via)

    assert len(calls) == 2
    assert all(cwd == tmp_path for _command, cwd, _timeout in calls)
    assert all(timeout_seconds == 7 for _command, _cwd, timeout_seconds in calls)


def test_remote_branch_tip_rejects_an_invalid_branch_without_running_git(tmp_path: Path) -> None:
    def never_called(command: list[str], *, cwd: Path, timeout_seconds: int) -> RunResult:
        raise AssertionError(f"runner must not be called: {command}")

    tip = git_probes.remote_branch_tip(
        tmp_path,
        "bad..branch",
        via=git_probes.GitExec(run=never_called),
    )

    assert tip.inconclusive is True
    assert tip.failure is not None
    assert tip.failure.stage == "validation"
    assert tip.failure.timed_out is False


def test_fetch_origin_forwards_extra_env_only_when_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_retry_sleep(monkeypatch)
    absent = object()
    extra_env = {"GIT_TERMINAL_PROMPT": "0"}
    success_without = RunResult(returncode=0, stdout="", stderr="")
    success_with = RunResult(returncode=0, stdout="", stderr="")
    results = [_transient_failure(), success_without, _transient_failure(), success_with]
    seen_envs: list[object] = []
    seen_argv: list[list[str]] = []

    def fake(
        command: list[str],
        *,
        cwd: Path,
        timeout_seconds: int,
        extra_env: dict[str, str] | object = absent,
    ) -> RunResult:
        seen_envs.append(extra_env)
        seen_argv.append(list(command))
        return results.pop(0)

    via = git_probes.GitExec(run=fake)
    result_without = git_probes.fetch_origin(tmp_path, "main", via=via)
    result_with = git_probes.fetch_origin(tmp_path, "main", extra_env=extra_env, via=via)

    expected_argv = ["git", "fetch", "origin", "main"]
    assert result_without is success_without
    assert result_with is success_with
    assert seen_envs == [absent, absent, extra_env, extra_env]
    assert seen_argv == [expected_argv] * 4


def test_remote_branch_tip_result_refuses_bool(tmp_path: Path) -> None:
    _remote, repo = _init_bare_remote_and_clone(tmp_path)

    tip = git_probes.remote_branch_tip(repo, "main")

    with pytest.raises(TypeError):
        bool(tip)


def test_remote_probe_argv_matches_fault_table(tmp_path: Path) -> None:
    _remote, repo = _init_bare_remote_and_clone(tmp_path)
    calls: list[list[str]] = []

    def recording(command: list[str], *, cwd: Path, timeout_seconds: int) -> RunResult:
        calls.append(list(command))
        return run_captured(command, cwd=cwd, timeout_seconds=timeout_seconds)

    via = git_probes.GitExec(run=recording)
    assert git_probes.remote_branch_tip(repo, "main", via=via).present is True
    assert git_probes.fetch_origin(repo, "main", via=via).ok is True

    assert len(calls) == 2
    assert matches("ls_remote_origin", calls[0])
    assert matches("fetch_origin", calls[1])

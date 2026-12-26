"""Remote git probe readings against real repositories and runner faults."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

import charlie_work.git_retry as git_retry_module
from _git_probe_faults import matches
from _worktree_fixtures import (
    REJECTED_PUSH_MESSAGE,
    _git,
    _init_bare_remote_and_clone,
    _init_repo,
    _reject_pushes,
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


def _recording_runner(
    calls: list[tuple[list[str], Path, int]],
    override: Callable[[list[str]], RunResult | None] | None = None,
) -> Callable[..., RunResult]:
    def recording(command: list[str], *, cwd: Path, timeout_seconds: int) -> RunResult:
        calls.append((list(command), cwd, timeout_seconds))
        if override is not None:
            replaced = override(list(command))
            if replaced is not None:
                return replaced
        return run_captured(command, cwd=cwd, timeout_seconds=timeout_seconds)

    return recording


def test_push_to_origin_advertised(tmp_path: Path) -> None:
    _remote, repo = _init_bare_remote_and_clone(tmp_path)
    branch = "agent/push-advertised"
    pushed_sha = _seed_diverged_branch(repo, branch)
    calls: list[tuple[list[str], Path, int]] = []
    via = git_probes.GitExec(run=_recording_runner(calls))

    outcome = git_probes.push_to_origin(repo, branch, f"refs/heads/{branch}", via=via)

    assert outcome.status is git_probes.PushStatus.ADVERTISED
    assert outcome.remote_sha == pushed_sha
    assert outcome.failure is None
    assert outcome.landed(pushed_sha) is True
    assert outcome.landed("0" * 40) is False


def test_push_to_origin_rejected(tmp_path: Path) -> None:
    remote, repo = _init_bare_remote_and_clone(tmp_path)
    branch = "agent/push-rejected"
    pushed_sha = _seed_diverged_branch(repo, branch)
    _reject_pushes(remote)
    calls: list[tuple[list[str], Path, int]] = []
    via = git_probes.GitExec(run=_recording_runner(calls))

    outcome = git_probes.push_to_origin(repo, branch, f"refs/heads/{branch}", via=via)

    assert outcome.status is git_probes.PushStatus.REJECTED
    assert outcome.remote_sha is None
    assert outcome.failure is not None
    assert outcome.failure.stage == "push"
    assert outcome.failure.timed_out is False
    assert REJECTED_PUSH_MESSAGE in outcome.failure.message
    assert outcome.landed(pushed_sha) is False


def test_push_to_origin_push_timed_out(tmp_path: Path) -> None:
    _remote, repo = _init_bare_remote_and_clone(tmp_path)
    branch = "agent/push-timeout"
    pushed_sha = _seed_diverged_branch(repo, branch)
    timed_out = RunResult(
        returncode=None,
        stdout="",
        stderr="",
        timed_out=True,
        error="command timed out after 60s",
    )
    calls: list[tuple[list[str], Path, int]] = []

    def fake(command: list[str], *, cwd: Path, timeout_seconds: int) -> RunResult:
        calls.append((list(command), cwd, timeout_seconds))
        return timed_out

    outcome = git_probes.push_to_origin(
        repo,
        branch,
        f"refs/heads/{branch}",
        via=git_probes.GitExec(run=fake),
    )

    assert outcome.status is git_probes.PushStatus.PUSH_TIMED_OUT
    assert outcome.remote_sha is None
    assert outcome.failure is not None
    assert outcome.failure.stage == "push"
    assert outcome.failure.timed_out is True
    assert outcome.landed(pushed_sha) is False
    assert len(calls) == 1


def test_push_to_origin_readback_failed(tmp_path: Path) -> None:
    _remote, repo = _init_bare_remote_and_clone(tmp_path)
    branch = "agent/push-readback-failed"
    pushed_sha = _seed_diverged_branch(repo, branch)
    readback_failure = RunResult(
        returncode=128,
        stdout="",
        stderr="fatal: Authentication failed for 'origin'",
        error="command exited 128",
    )

    def override(command: list[str]) -> RunResult | None:
        if command[:3] == ["git", "ls-remote", "origin"]:
            return readback_failure
        return None

    calls: list[tuple[list[str], Path, int]] = []
    via = git_probes.GitExec(run=_recording_runner(calls, override))

    outcome = git_probes.push_to_origin(repo, branch, f"refs/heads/{branch}", via=via)

    assert outcome.status is git_probes.PushStatus.READBACK_FAILED
    assert outcome.remote_sha is None
    assert outcome.failure is not None
    assert outcome.failure.stage == "ls_remote"
    assert outcome.failure.timed_out is False
    assert outcome.landed(pushed_sha) is False


def test_push_to_origin_not_advertised(tmp_path: Path) -> None:
    _remote, repo = _init_bare_remote_and_clone(tmp_path)
    branch = "agent/push-not-advertised"
    pushed_sha = _seed_diverged_branch(repo, branch)

    def override(command: list[str]) -> RunResult | None:
        if command[:3] == ["git", "ls-remote", "origin"]:
            return RunResult(returncode=0, stdout="", stderr="")
        return None

    calls: list[tuple[list[str], Path, int]] = []
    via = git_probes.GitExec(run=_recording_runner(calls, override))

    outcome = git_probes.push_to_origin(repo, branch, f"refs/heads/{branch}", via=via)

    assert outcome.status is git_probes.PushStatus.NOT_ADVERTISED
    assert outcome.remote_sha is None
    assert outcome.failure is None
    assert outcome.landed(pushed_sha) is False


def test_push_to_origin_runs_one_push_even_when_stderr_looks_transient(tmp_path: Path) -> None:
    _remote, repo = _init_bare_remote_and_clone(tmp_path)
    branch = "agent/push-transient-looking"
    _seed_diverged_branch(repo, branch)
    calls: list[list[str]] = []

    def fake(command: list[str], *, cwd: Path, timeout_seconds: int) -> RunResult:
        calls.append(list(command))
        return _transient_failure()

    outcome = git_probes.push_to_origin(
        repo,
        branch,
        f"refs/heads/{branch}",
        via=git_probes.GitExec(run=fake),
    )

    assert outcome.status is git_probes.PushStatus.REJECTED
    assert calls == [["git", "push", "origin", branch]]


def test_push_to_origin_refuses_a_force_refspec(tmp_path: Path) -> None:
    _remote, repo = _init_bare_remote_and_clone(tmp_path)

    def never_called(command: list[str], *, cwd: Path, timeout_seconds: int) -> RunResult:
        raise AssertionError(f"runner must not be called: {command}")

    outcome = git_probes.push_to_origin(
        repo,
        "+main",
        "refs/heads/main",
        via=git_probes.GitExec(run=never_called),
    )

    assert outcome.status is git_probes.PushStatus.REJECTED
    assert outcome.remote_sha is None
    assert outcome.failure is not None
    assert outcome.failure.stage == "validation"
    assert outcome.failure.timed_out is False
    assert outcome.landed("0" * 40) is False


def test_push_to_origin_runner_sees_only_cwd_and_timeout(tmp_path: Path) -> None:
    _remote, repo = _init_bare_remote_and_clone(tmp_path)
    branch = "agent/push-runner-contract"
    _seed_diverged_branch(repo, branch)
    calls: list[tuple[list[str], Path, int]] = []

    def strict(command: list[str], *, cwd: Path, timeout_seconds: int) -> RunResult:
        calls.append((list(command), cwd, timeout_seconds))
        return run_captured(command, cwd=cwd, timeout_seconds=timeout_seconds)

    outcome = git_probes.push_to_origin(
        repo,
        branch,
        f"refs/heads/{branch}",
        via=git_probes.GitExec(run=strict, remote_read_seconds=7, push_seconds=63),
    )

    assert outcome.status is git_probes.PushStatus.ADVERTISED
    assert calls == [
        (["git", "push", "origin", branch], repo, 63),
        (["git", "ls-remote", "origin", f"refs/heads/{branch}"], repo, 7),
    ]


def _probe_failure() -> git_probes.ProbeFailure:
    return git_probes.ProbeFailure(
        stage="push",
        timed_out=False,
        error_text="command exited 1",
        message="git push origin main: command exited 1",
    )


@pytest.mark.parametrize(
    ("status", "remote_sha", "with_failure"),
    [
        (git_probes.PushStatus.ADVERTISED, None, False),
        (git_probes.PushStatus.ADVERTISED, "a" * 40, True),
        (git_probes.PushStatus.REJECTED, None, False),
        (git_probes.PushStatus.REJECTED, "a" * 40, True),
        (git_probes.PushStatus.PUSH_TIMED_OUT, None, False),
        (git_probes.PushStatus.READBACK_FAILED, None, False),
        (git_probes.PushStatus.NOT_ADVERTISED, "a" * 40, False),
        (git_probes.PushStatus.NOT_ADVERTISED, None, True),
    ],
)
def test_push_outcome_rejects_inconsistent_states(
    status: git_probes.PushStatus, remote_sha: str | None, with_failure: bool
) -> None:
    failure = _probe_failure() if with_failure else None

    with pytest.raises(ValueError):
        git_probes.PushOutcome(status, remote_sha=remote_sha, failure=failure)


def test_push_outcome_refuses_bool() -> None:
    outcome = git_probes.PushOutcome(git_probes.PushStatus.ADVERTISED, remote_sha="a" * 40)

    with pytest.raises(TypeError):
        bool(outcome)


def test_push_to_origin_argv_matches_fault_table(tmp_path: Path) -> None:
    _remote, repo = _init_bare_remote_and_clone(tmp_path)
    branch = "agent/push-argv"
    _seed_diverged_branch(repo, branch)
    calls: list[list[str]] = []

    def recording(command: list[str], *, cwd: Path, timeout_seconds: int) -> RunResult:
        calls.append(list(command))
        return run_captured(command, cwd=cwd, timeout_seconds=timeout_seconds)

    outcome = git_probes.push_to_origin(
        repo,
        branch,
        f"refs/heads/{branch}",
        via=git_probes.GitExec(run=recording),
    )

    assert outcome.status is git_probes.PushStatus.ADVERTISED
    assert len(calls) == 2
    assert matches("push_origin", calls[0])
    assert matches("ls_remote_origin", calls[1])

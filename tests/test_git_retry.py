from __future__ import annotations

from pathlib import Path

import pytest

import charlie_work.subprocess_runner as subprocess_runner_module
from charlie_work.git_retry import (
    DEFAULT_MAX_RETRIES,
    RetryOutcome,
    run_git_with_retry,
    run_remote_read,
)
from charlie_work.subprocess_runner import RunResult

_TRANSIENT_STDERR = (
    "fatal: unable to access 'https://github.com/x/y.git/': Failed to connect to "
    "github.com port 443 after 2093 ms: Couldn't connect to server"
)
_TERMINAL_STDERR = "fatal: Not possible to fast-forward, aborting."


def _ok_result() -> RunResult:
    return RunResult(returncode=0, stdout="", stderr="")


def _transient_result() -> RunResult:
    return RunResult(returncode=128, stdout="", stderr=_TRANSIENT_STDERR)


def _terminal_result() -> RunResult:
    return RunResult(returncode=1, stdout="", stderr=_TERMINAL_STDERR)


class _QueueRunner:
    def __init__(self, results: list[RunResult]) -> None:
        self._results = list(results)
        self.calls: list[list[str]] = []

    def __call__(self, command: list[str], *, cwd: Path | str, timeout_seconds: int) -> RunResult:
        self.calls.append(command)
        return self._results.pop(0)


def _no_sleep(_seconds: float) -> None:
    return None


def _no_jitter(low: float, high: float) -> float:
    return 0.0


def test_transient_then_success_retries_and_returns_ok(tmp_path: Path) -> None:
    runner = _QueueRunner([_transient_result(), _ok_result()])
    on_retry_calls: list[RetryOutcome] = []

    result = run_git_with_retry(
        ["git", "fetch", "origin", "main"],
        cwd=tmp_path,
        timeout_seconds=30,
        run_command=runner,
        sleep=_no_sleep,
        random_uniform=_no_jitter,
        on_retry=on_retry_calls.append,
    )

    assert result.ok is True
    assert len(runner.calls) == 2
    assert on_retry_calls == [RetryOutcome(attempts=2, ok=True, error=None)]


def test_transient_exhausted_returns_error_value_never_raises(tmp_path: Path) -> None:
    results = [_transient_result() for _ in range(DEFAULT_MAX_RETRIES + 1)]
    runner = _QueueRunner(results)
    on_retry_calls: list[RetryOutcome] = []

    result = run_git_with_retry(
        ["git", "fetch", "origin", "main"],
        cwd=tmp_path,
        timeout_seconds=30,
        run_command=runner,
        sleep=_no_sleep,
        random_uniform=_no_jitter,
        on_retry=on_retry_calls.append,
    )

    assert result.ok is False
    assert result is results[-1]
    assert len(runner.calls) == DEFAULT_MAX_RETRIES + 1
    assert on_retry_calls == [
        RetryOutcome(attempts=DEFAULT_MAX_RETRIES + 1, ok=False, error=result.error)
    ]


def test_non_transient_error_is_not_retried(tmp_path: Path) -> None:
    runner = _QueueRunner([_terminal_result()])
    on_retry_calls: list[RetryOutcome] = []

    result = run_git_with_retry(
        ["git", "pull", "--ff-only", "origin", "main"],
        cwd=tmp_path,
        timeout_seconds=30,
        run_command=runner,
        sleep=_no_sleep,
        random_uniform=_no_jitter,
        on_retry=on_retry_calls.append,
    )

    assert result.ok is False
    assert len(runner.calls) == 1
    assert on_retry_calls == []


def test_on_retry_not_called_when_first_attempt_succeeds(tmp_path: Path) -> None:
    runner = _QueueRunner([_ok_result()])
    on_retry_calls: list[RetryOutcome] = []

    result = run_git_with_retry(
        ["git", "fetch", "origin", "main"],
        cwd=tmp_path,
        timeout_seconds=30,
        run_command=runner,
        sleep=_no_sleep,
        random_uniform=_no_jitter,
        on_retry=on_retry_calls.append,
    )

    assert result.ok is True
    assert len(runner.calls) == 1
    assert on_retry_calls == []


def test_stderr_is_classified_over_generic_error_field(tmp_path: Path) -> None:
    shadowed = RunResult(
        returncode=128,
        stdout="",
        stderr=_TRANSIENT_STDERR,
        error="command exited 128",
    )
    runner = _QueueRunner([shadowed, _ok_result()])

    result = run_git_with_retry(
        ["git", "fetch", "origin", "main"],
        cwd=tmp_path,
        timeout_seconds=30,
        run_command=runner,
        sleep=_no_sleep,
        random_uniform=_no_jitter,
    )

    assert result.ok is True
    assert len(runner.calls) == 2


def test_max_elapsed_seconds_budget_stops_retrying(monkeypatch, tmp_path: Path) -> None:
    results = [_transient_result(), _transient_result(), _ok_result()]
    runner = _QueueRunner(results)

    clock = iter([0.0, 100.0, 100.0, 100.0, 100.0])

    import charlie_work.git_retry as git_retry_module

    def fake_monotonic() -> float:
        try:
            return next(clock)
        except StopIteration:
            return 100.0

    monkeypatch.setattr(git_retry_module.time, "monotonic", fake_monotonic)

    result = run_git_with_retry(
        ["git", "fetch", "origin", "main"],
        cwd=tmp_path,
        timeout_seconds=30,
        run_command=runner,
        sleep=_no_sleep,
        random_uniform=_no_jitter,
        max_elapsed_seconds=20.0,
    )

    assert result.ok is False
    assert len(runner.calls) == 1


def test_backoff_delay_and_jitter_bounds_passed_to_injected_callables(tmp_path: Path) -> None:
    results = [_transient_result(), _transient_result(), _ok_result()]
    runner = _QueueRunner(results)
    delays_seen: list[tuple[float, float]] = []

    def recording_uniform(low: float, high: float) -> float:
        delays_seen.append((low, high))
        return 0.0

    run_git_with_retry(
        ["git", "fetch", "origin", "main"],
        cwd=tmp_path,
        timeout_seconds=30,
        run_command=runner,
        sleep=_no_sleep,
        random_uniform=recording_uniform,
        base_delay_seconds=1.0,
    )

    assert delays_seen == [(-0.25, 0.25), (-0.5, 0.5)]


def test_max_elapsed_seconds_accounts_for_the_imminent_sleep(tmp_path: Path) -> None:
    runner = _QueueRunner([_transient_result(), _ok_result()])

    result = run_git_with_retry(
        ["git", "fetch", "origin", "main"],
        cwd=tmp_path,
        timeout_seconds=30,
        run_command=runner,
        sleep=_no_sleep,
        random_uniform=_no_jitter,
        base_delay_seconds=1.0,
        max_elapsed_seconds=0.5,
    )

    assert result.ok is False
    assert len(runner.calls) == 1


def test_run_command_none_resolves_subprocess_runner_module_attribute_dynamically(
    monkeypatch, tmp_path: Path
) -> None:
    calls: list[list[str]] = []

    def fake_run_captured(command: list[str], *, cwd: Path, timeout_seconds: int) -> RunResult:
        calls.append(command)
        return _ok_result()

    monkeypatch.setattr(subprocess_runner_module, "run_captured", fake_run_captured)

    result = run_git_with_retry(
        ["git", "fetch", "origin", "main"],
        cwd=tmp_path,
        timeout_seconds=30,
    )

    assert result.ok is True
    assert calls == [["git", "fetch", "origin", "main"]]


def test_sleep_none_resolves_time_module_attribute_dynamically(
    monkeypatch, tmp_path: Path
) -> None:
    import charlie_work.git_retry as git_retry_module

    sleep_calls: list[float] = []
    monkeypatch.setattr(git_retry_module.time, "sleep", sleep_calls.append)

    runner = _QueueRunner([_transient_result(), _ok_result()])
    result = run_git_with_retry(
        ["git", "fetch", "origin", "main"],
        cwd=tmp_path,
        timeout_seconds=30,
        run_command=runner,
        random_uniform=_no_jitter,
    )

    assert result.ok is True
    assert sleep_calls == [1.0]


_REMOTE_AUTH_TERMINAL_STDERR = "fatal: Authentication failed for 'https://github.com/x/y.git/'"


class _RemoteReadQueueRunner:
    def __init__(self, results: list[RunResult], *, expected_timeout_seconds: int) -> None:
        self._results = list(results)
        self._expected_timeout_seconds = expected_timeout_seconds
        self.calls: list[list[str]] = []

    def __call__(self, command: list[str], *, cwd: Path | str, timeout_seconds: int) -> RunResult:
        assert timeout_seconds == self._expected_timeout_seconds
        self.calls.append(command)
        return self._results.pop(0)


@pytest.fixture
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    import charlie_work.git_retry as git_retry_module

    sleeps: list[float] = []
    monkeypatch.setattr(git_retry_module.time, "sleep", sleeps.append)
    return sleeps


def test_transient_then_success_retries(tmp_path: Path, no_sleep: list[float]) -> None:
    runner = _RemoteReadQueueRunner(
        [
            RunResult(
                returncode=128,
                stdout="",
                stderr=_TRANSIENT_STDERR,
                error="command exited 128",
            ),
            _ok_result(),
        ],
        expected_timeout_seconds=20,
    )

    result = run_remote_read(
        ["git", "ls-remote", "origin", "refs/heads/agent/x"],
        cwd=tmp_path,
        timeout_seconds=20,
        run_command=runner,
    )

    assert result.ok is True
    assert len(runner.calls) == 2
    assert len(no_sleep) == 1


def test_terminal_error_is_not_retried(tmp_path: Path, no_sleep: list[float]) -> None:
    runner = _RemoteReadQueueRunner(
        [
            RunResult(
                returncode=128,
                stdout="",
                stderr=_REMOTE_AUTH_TERMINAL_STDERR,
                error="command exited 128",
            )
        ],
        expected_timeout_seconds=20,
    )

    result = run_remote_read(
        ["git", "ls-remote", "origin", "refs/heads/agent/x"],
        cwd=tmp_path,
        timeout_seconds=20,
        run_command=runner,
    )

    assert result.ok is False
    assert len(runner.calls) == 1
    assert no_sleep == []


def test_timeout_still_retried_once(tmp_path: Path, no_sleep: list[float]) -> None:
    timed_out = RunResult(
        returncode=None,
        stdout="",
        stderr="",
        timed_out=True,
        error="command timed out after 20s",
    )
    runner = _RemoteReadQueueRunner([timed_out, _ok_result()], expected_timeout_seconds=20)

    result = run_remote_read(
        ["git", "fetch", "origin", "main"],
        cwd=tmp_path,
        timeout_seconds=20,
        run_command=runner,
    )

    assert result.ok is True
    assert len(runner.calls) == 2
    assert no_sleep == []


def test_extra_env_forwarded_on_every_attempt(tmp_path: Path, no_sleep: list[float]) -> None:
    seen_envs: list[dict[str, str] | None] = []
    results = [
        RunResult(returncode=128, stdout="", stderr=_TRANSIENT_STDERR),
        _ok_result(),
    ]

    def stub(
        command: list[str],
        *,
        cwd: Path,
        timeout_seconds: int,
        extra_env: dict[str, str] | None = None,
    ) -> RunResult:
        assert timeout_seconds == 20
        seen_envs.append(extra_env)
        return results.pop(0)

    result = run_remote_read(
        ["git", "fetch", "origin", "main"],
        cwd=tmp_path,
        timeout_seconds=20,
        run_command=stub,
        extra_env={"GIT_TERMINAL_PROMPT": "0"},
    )

    assert result.ok is True
    assert seen_envs == [{"GIT_TERMINAL_PROMPT": "0"}, {"GIT_TERMINAL_PROMPT": "0"}]


def test_run_remote_read_run_command_none_resolves_subprocess_runner_dynamically(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[tuple[list[str], int]] = []

    def fake_run_captured(command: list[str], *, cwd: Path, timeout_seconds: int) -> RunResult:
        calls.append((command, timeout_seconds))
        return _ok_result()

    monkeypatch.setattr(subprocess_runner_module, "run_captured", fake_run_captured)

    result = run_remote_read(
        ["git", "ls-remote", "origin", "refs/heads/agent/x"],
        cwd=tmp_path,
        timeout_seconds=20,
    )

    assert result.ok is True
    assert calls == [(["git", "ls-remote", "origin", "refs/heads/agent/x"], 20)]

from __future__ import annotations

import logging
import random
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import subprocess_runner
from .subprocess_runner import RunResult
from .transient_errors import is_transient_network_error

logger = logging.getLogger(__name__)

_JITTER_FRACTION = 0.25

DEFAULT_MAX_RETRIES = 3
DEFAULT_BASE_DELAY_SECONDS = 1.0
DEFAULT_MAX_ELAPSED_SECONDS = 20.0


@dataclass(frozen=True)
class RetryOutcome:
    attempts: int
    ok: bool
    error: str | None


def run_git_with_retry(
    command: list[str],
    *,
    cwd: Path | str,
    timeout_seconds: int,
    run_command: Callable[..., RunResult] | None = None,
    max_retries: int = DEFAULT_MAX_RETRIES,
    base_delay_seconds: float = DEFAULT_BASE_DELAY_SECONDS,
    max_elapsed_seconds: float = DEFAULT_MAX_ELAPSED_SECONDS,
    is_retryable: Callable[[str], bool] = is_transient_network_error,
    sleep: Callable[[float], None] | None = None,
    random_uniform: Callable[[float, float], float] | None = None,
    on_retry: Callable[[RetryOutcome], None] | None = None,
) -> RunResult:
    if run_command is None:
        run_command = subprocess_runner.run_captured
    if sleep is None:
        sleep = time.sleep
    if random_uniform is None:
        random_uniform = random.uniform

    start = time.monotonic()
    result = run_command(command, cwd=cwd, timeout_seconds=timeout_seconds)
    attempts = 1

    while (
        not result.ok
        and attempts <= max_retries
        and is_retryable((result.stderr or result.error or "").strip())
    ):
        delay = base_delay_seconds * (2 ** (attempts - 1))
        jitter = random_uniform(-_JITTER_FRACTION * delay, _JITTER_FRACTION * delay)
        sleep_seconds = max(0.0, delay + jitter)
        if (time.monotonic() - start) + sleep_seconds >= max_elapsed_seconds:
            break
        logger.warning(
            "Transient git error (attempt %d/%d): %s; retrying in %.2fs",
            attempts,
            max_retries + 1,
            result.stderr or result.error,
            sleep_seconds,
        )
        sleep(sleep_seconds)
        result = run_command(command, cwd=cwd, timeout_seconds=timeout_seconds)
        attempts += 1

    if attempts > 1 and on_retry is not None:
        on_retry(RetryOutcome(attempts=attempts, ok=result.ok, error=result.error))

    return result


def run_remote_read(
    command: list[str],
    *,
    cwd: Path | str,
    timeout_seconds: int,
    run_command: Callable[..., RunResult] | None = None,
    extra_env: dict[str, str] | None = None,
) -> RunResult:
    if run_command is None:
        run_command = subprocess_runner.run_captured
    kwargs: dict[str, Any] = {"extra_env": extra_env} if extra_env else {}

    def _invoke(cmd: list[str], *, cwd: Path | str, timeout_seconds: int) -> RunResult:
        return run_command(cmd, cwd=cwd, timeout_seconds=timeout_seconds, **kwargs)

    result = run_git_with_retry(
        command,
        cwd=cwd,
        timeout_seconds=timeout_seconds,
        run_command=_invoke,
    )
    if result.timed_out:
        result = _invoke(command, cwd=cwd, timeout_seconds=timeout_seconds)
    return result

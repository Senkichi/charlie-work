from __future__ import annotations

import json
import re
from typing import Any

from ci_fleet.github import GitHubError

from ..github_transport.outcome import Outcome, Response, TransportFailure, render_legacy_error
from ._base import GitHubRunResult

TIMEOUT_RETURNCODE = 124
CIRCUIT_OPEN_RETURNCODE = 125


class GitHubNotFoundError(GitHubError): ...


def is_not_found_gh_error(error: str) -> bool:
    text = error.lower()
    if "could not resolve to a" in text or "not_found" in text:
        return True
    return bool(re.search(r"\bhttp 404\b", text))


def failure_text(outcome: Outcome) -> str:
    if isinstance(outcome, Response) and outcome.status == 0:
        return outcome.body.strip() or str(outcome.returncode)
    return render_legacy_error(outcome)


def is_success(outcome: Outcome) -> bool:
    return isinstance(outcome, Response) and outcome.ok


def number_from_response(outcome: Response) -> int | None:
    try:
        payload = outcome.json()
    except ValueError:
        return None
    number = payload.get("number") if isinstance(payload, dict) else None
    return number if isinstance(number, int) and not isinstance(number, bool) else None


def raise_for_failure(outcome: Outcome) -> None:
    if is_success(outcome):
        return
    text = failure_text(outcome)
    if is_not_found_gh_error(text):
        raise GitHubNotFoundError(text)
    raise GitHubError(text)


def _failure_returncode(outcome: Outcome) -> int:
    if isinstance(outcome, TransportFailure):
        kind = outcome.kind.value
        if kind == "timeout":
            return TIMEOUT_RETURNCODE
        if kind == "circuit_open":
            return CIRCUIT_OPEN_RETURNCODE
        if kind == "cli_missing":
            return 0
        return 1
    return outcome.returncode if outcome.returncode is not None else 1


def to_run_result(outcome: Outcome, *, json_output: bool, command: str) -> GitHubRunResult:
    if isinstance(outcome, Response) and outcome.ok:
        output = outcome.body.strip()
        value: Any | None = None
        if not json_output:
            value = output
        elif output:
            try:
                value = json.loads(output)
            except json.JSONDecodeError:
                return GitHubRunResult(
                    ok=False,
                    returncode=_ok_returncode(outcome),
                    stdout=outcome.body,
                    stderr="",
                    value=None,
                    error=f"Expected JSON from gh command: {command}",
                )
        return GitHubRunResult(
            ok=True,
            returncode=_ok_returncode(outcome),
            stdout=outcome.body,
            stderr="",
            value=value,
            error=None,
        )
    error = failure_text(outcome)
    stdout = outcome.body if isinstance(outcome, Response) else ""
    if isinstance(outcome, Response) and outcome.status != 0 and not outcome.graphql_errors:
        stdout = ""
    stderr = error
    if isinstance(outcome, TransportFailure) and outcome.kind.value == "cli_missing":
        stderr = ""
    value = None
    output = stdout.strip()
    if json_output and output:
        try:
            value = json.loads(output)
        except json.JSONDecodeError:
            error = f"Expected JSON from gh command: {command}"
    return GitHubRunResult(
        ok=False,
        returncode=_failure_returncode(outcome),
        stdout=stdout,
        stderr=stderr,
        value=value,
        error=error,
    )


def _ok_returncode(response: Response) -> int:
    return response.returncode if response.returncode is not None else 0


def expect_ok(outcome: Outcome, *, command: str) -> str:
    del command
    raise_for_failure(outcome)
    assert isinstance(outcome, Response)
    return outcome.body.strip()


def expect_json(outcome: Outcome, *, command: str) -> Any:
    output = expect_ok(outcome, command=command)
    if not output:
        raise GitHubError(
            f"gh exited 0 with empty stdout for command: {command}; "
            "cannot distinguish an empty result from an unreadable one"
        )
    try:
        return json.loads(output)
    except json.JSONDecodeError as exc:
        raise GitHubError(f"Expected JSON from gh command: {command}") from exc


__all__ = [
    "CIRCUIT_OPEN_RETURNCODE",
    "GitHubNotFoundError",
    "TIMEOUT_RETURNCODE",
    "expect_json",
    "expect_ok",
    "failure_text",
    "is_not_found_gh_error",
    "number_from_response",
    "raise_for_failure",
    "to_run_result",
]

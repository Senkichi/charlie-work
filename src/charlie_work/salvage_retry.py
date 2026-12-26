from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import state as _state
from .git_probes import PushStatus

logger = logging.getLogger(__name__)

SALVAGE_PUSH_FAILED = "salvage_push_failed"
SALVAGE_PUSHED = "salvage_pushed_stranded_commits"
PUSH_FAILED_PREFIX = "push_failed:"
RETRY_COUNT_FIELD = "salvage_push_retries"
PUSH_TRANSIENT_FIELD = "push_transient"
_TIMEOUT_MARKER = "timed out after"

TRANSIENT_SKIPS = frozenset(
    {"remote_probe_failed", "count_failed", "base_unresolvable", "ancestry_failed"}
)
ON_ORIGIN_SKIPS = frozenset({"up_to_date", "no_stranded_commits"})
FALL_THROUGH_SKIPS = frozenset(
    {
        "diverged",
        "remote_head_not_local",
        "live_writer_marker",
        "operator_claimed",
        "branch_ref_missing",
        "no_worktree",
        "invalid_branch",
        "no_commits_beyond_base",
    }
)


def skip_kind(skip_reason: str | None) -> str:
    return (skip_reason or "").partition(":")[0]


def is_transient_push_status(status: PushStatus) -> bool:
    return status is not PushStatus.REJECTED


def is_transient_push_failure(error: str | None) -> bool:
    text = error or ""
    return text.startswith(PUSH_FAILED_PREFIX) and _TIMEOUT_MARKER in text


def landed_on_origin(result: Any) -> bool:
    return bool(result.pushed) or skip_kind(result.skip_reason) in ON_ORIGIN_SKIPS


@dataclass(frozen=True)
class SalvageRetryOutcome:
    attempted: bool = False
    pushed: bool = False
    attempt: int = 0
    limit: int = 0
    error: str | None = None
    skip_reason: str | None = None
    push_transient: bool | None = None

    @property
    def on_origin(self) -> bool:
        return self.attempted and (self.pushed or skip_kind(self.skip_reason) in ON_ORIGIN_SKIPS)

    @property
    def defer(self) -> bool:
        if not self.attempted or self.on_origin or self.attempt >= self.limit:
            return False
        push_transient = self.push_transient
        if push_transient is None:
            push_transient = is_transient_push_failure(self.error)
        return push_transient or skip_kind(self.skip_reason) in TRANSIENT_SKIPS

    @property
    def reason(self) -> str | None:
        return self.error or self.skip_reason


def _event_matches(event: Any, issue_number: int, branch: str) -> Mapping[str, Any] | None:
    if not isinstance(event, dict):
        return None
    payload = event.get("payload")
    if (
        not isinstance(payload, dict)
        or payload.get("issue_number") != issue_number
        or payload.get("branch") != branch
    ):
        return None
    return payload


def latest_retryable_failure(
    state: Mapping[str, Any], issue_number: int, branch: str
) -> Mapping[str, Any] | None:
    for event in reversed(state.get("events") or []):
        payload = _event_matches(event, issue_number, branch)
        if payload is None:
            continue
        kind = event.get("kind")
        if kind == SALVAGE_PUSHED:
            return None
        if kind == SALVAGE_PUSH_FAILED:
            error = payload.get("error")
            if not isinstance(error, str) or not error.startswith(PUSH_FAILED_PREFIX):
                return None
            transient = payload.get(PUSH_TRANSIENT_FIELD)
            if isinstance(transient, bool):
                return payload if transient else None
            return payload if is_transient_push_failure(error) else None
    return None


def _attempts_used(state: Mapping[str, Any], issue_number: int) -> int:
    entry = (state.get("issues") or {}).get(str(issue_number))
    used = entry.get(RETRY_COUNT_FIELD) if isinstance(entry, dict) else 0
    return used if isinstance(used, int) and not isinstance(used, bool) and used > 0 else 0


def _with_issue_fields(state: dict[str, Any], issue_number: int, **fields: Any) -> dict[str, Any]:
    issues = dict(state.get("issues") or {})
    entry = dict(issues.get(str(issue_number)) or {})
    for name, value in fields.items():
        if value is None:
            entry.pop(name, None)
        else:
            entry[name] = value
    issues[str(issue_number)] = entry
    return {**state, "issues": issues}


def _claim_attempt(state_file: Path, issue_number: int, branch: str, limit: int) -> int | None:
    with _state.state_lock(state_file):
        state = _state.load_state(state_file)
        if latest_retryable_failure(state, issue_number, branch) is None:
            return None
        attempt = _attempts_used(state, issue_number) + 1
        if attempt > limit:
            return None
        # write-gate-exempt(issue=2847): no write_gate receiver in create_worktree (config + state_file only); the preflight runs only on a real launch, which also creates the worktree
        _state.save_state(
            state_file, _with_issue_fields(state, issue_number, **{RETRY_COUNT_FIELD: attempt})
        )
        return attempt


def _record_outcome(
    state_file: Path,
    issue_number: int,
    branch: str,
    attempt: int,
    result: Any,
) -> None:
    payload: dict[str, Any] = {
        "issue_number": issue_number,
        "pr_number": None,
        "branch": branch,
        "old_remote_sha": result.old_remote_sha,
        "commit_count": result.commit_count,
        "retry_attempt": attempt,
    }
    if landed_on_origin(result):
        kind = SALVAGE_PUSHED
        if result.pushed:
            payload["new_remote_sha"] = result.new_remote_sha
        else:
            payload["new_remote_sha"] = result.old_remote_sha
            payload["already_on_origin"] = True
    elif result.error:
        kind = SALVAGE_PUSH_FAILED
        payload["error"] = result.error
        if result.push_transient is not None:
            payload[PUSH_TRANSIENT_FIELD] = result.push_transient
    else:
        return
    with _state.state_lock(state_file):
        state = _state.load_state(state_file)
        if kind == SALVAGE_PUSHED:
            state = _with_issue_fields(state, issue_number, **{RETRY_COUNT_FIELD: None})
        # write-gate-exempt(issue=2847): no write_gate receiver in create_worktree (config + state_file only); the preflight runs only on a real launch, which also creates the worktree
        state = _state.append_event(state, kind, payload, state_path=state_file)
        # write-gate-exempt(issue=2847): same preflight bookkeeping as the append_event above
        _state.save_state(state_file, state)


def retry_failed_salvage_push(
    state_file: Path,
    issue_number: int,
    branch: str,
    *,
    limit: int,
    push: Callable[[], Any],
) -> SalvageRetryOutcome:
    if limit <= 0:
        return SalvageRetryOutcome()
    try:
        attempt = _claim_attempt(state_file, issue_number, branch, limit)
    except Exception:  # noqa: BLE001 -- bookkeeping must never block a launch
        logger.warning(
            "salvage retry bookkeeping failed for issue #%s; not retrying",
            issue_number,
            exc_info=True,
        )
        return SalvageRetryOutcome()
    if attempt is None:
        return SalvageRetryOutcome()

    result = push()
    try:
        _record_outcome(state_file, issue_number, branch, attempt, result)
    except Exception:  # noqa: BLE001 -- the push already happened; do not lose it
        logger.warning(
            "could not record salvage retry %d/%d for issue #%s",
            attempt,
            limit,
            issue_number,
            exc_info=True,
        )
    return SalvageRetryOutcome(
        attempted=True,
        pushed=bool(result.pushed),
        attempt=attempt,
        limit=limit,
        error=result.error,
        skip_reason=result.skip_reason,
        push_transient=result.push_transient,
    )

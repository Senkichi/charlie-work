from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ..restart_intensity import Moment, RestartCaps, escalation_class, judge_redispatch
from ..throttle_signatures import is_provider_throttle_failure
from ..worktree import WORKTREE_UNSAFE_KINDS

REDISPATCH_CAP_REASON = "redispatch_cap_exceeded"


def stamp(now: datetime) -> str:
    return now.isoformat().replace("+00:00", "Z")


def launch_failure_escalates(failure_kind: str | None, *, has_open_pr: bool) -> bool:
    return escalation_class(failure_kind).immediate and not has_open_pr


def launch_failure_redispatch_at(windowed: Sequence[str], now: datetime) -> tuple[str, ...]:
    return (*windowed, stamp(now))


BACKGROUND_EXIT_MAX_SECONDS: float = 600.0
BACKGROUND_EXIT_FAILURE_KIND = "worker_exited_with_background_work"


def exited_with_background_work(
    terminal: Mapping[str, Any] | None,
    *,
    adapter_kind: str,
    dirty: bool,
    ahead_count: int,
    pid: int | None,
) -> bool:
    if adapter_kind != "claude-code" or terminal is None or pid is None:
        return False
    try:
        same_process = int(terminal.get("pid")) == int(pid)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    if not same_process:
        return False
    duration = terminal.get("duration_seconds")
    return bool(
        terminal.get("exit_code") == 0
        and isinstance(duration, int | float)
        and duration < BACKGROUND_EXIT_MAX_SECONDS
        and dirty
        and ahead_count == 0
    )


def dead_fallback_kind(
    *, is_completed: bool, worktree_unknown: bool, background_exit: bool = False
) -> str | None:
    if is_completed:
        return "unpublished_work"
    if background_exit and not worktree_unknown:
        return BACKGROUND_EXIT_FAILURE_KIND
    return None if worktree_unknown else "stalled"


def wants_unsafe_salvage(
    failure_kind: str | None,
    *,
    has_repo_root: bool,
    branch: str,
    active_labels: Collection[str],
) -> bool:
    return bool(
        failure_kind in WORKTREE_UNSAFE_KINDS and has_repo_root and branch and active_labels
    )


@dataclass(frozen=True)
class RedispatchVerdict:
    redispatch_at: tuple[str, ...]
    escalate: bool
    reason: str | None
    reason_class: str


def redispatch_verdict(
    windowed: Sequence[str],
    failure_kind: str | None,
    *,
    now: datetime,
    max_auto_redispatch: int,
) -> RedispatchVerdict:
    redispatch_at = tuple(windowed)
    if not is_provider_throttle_failure(failure_kind):
        redispatch_at = (*redispatch_at, stamp(now))
    cls = escalation_class(failure_kind)
    escalate = (
        judge_redispatch(
            len(redispatch_at),
            RestartCaps(
                max_auto_redispatch=max_auto_redispatch,
                max_foreign_writer_reaps=0,
                window_minutes=0,
            ),
            moment=Moment.AFTER_THIS_ATTEMPT,
            failure_kind=failure_kind,
            throttle_exempt=is_provider_throttle_failure(failure_kind),
        )
        is not None
    )
    reason = None
    if escalate:
        reason = (
            failure_kind if cls.immediate and failure_kind is not None else REDISPATCH_CAP_REASON
        )
    return RedispatchVerdict(
        redispatch_at=redispatch_at,
        escalate=escalate,
        reason=reason,
        reason_class=cls.reason_class,
    )

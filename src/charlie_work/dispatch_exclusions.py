from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class StateCacheExclusions:
    live_dispatched: frozenset[int]
    dispatch_blocked: frozenset[int]


def scan_state_cache_exclusions(
    issues: Mapping[str, Any],
    *,
    open_pr_issues: Collection[int],
    live_worker_issues: Collection[int],
    worker_alive: Callable[[Mapping[str, Any]], bool],
    claim_stale: Callable[[Any], bool],
    recent_failed_attempts: Callable[[Mapping[str, Any]], Sequence[str]],
    max_auto_redispatch: int,
) -> StateCacheExclusions:
    live_dispatched: set[int] = set()
    dispatch_blocked: set[int] = set()
    for number, entry in issues.items():
        if not isinstance(entry, dict):
            continue
        status = entry.get("status")
        if status == "dispatch_pending" and not claim_stale(entry.get("dispatch_pending_at")):
            live_dispatched.add(int(number))
        elif status == "dispatched":
            issue_number = int(number)
            alive = worker_alive(entry)
            if issue_number in live_worker_issues or alive or issue_number in open_pr_issues:
                live_dispatched.add(issue_number)
        elif status in ("dispatch_failed", "escalated"):
            issue_number = int(number)
            if status == "escalated":
                dispatch_blocked.add(issue_number)
            else:
                recent = recent_failed_attempts(entry)
                if len(recent) > max_auto_redispatch:
                    dispatch_blocked.add(issue_number)
    return StateCacheExclusions(
        live_dispatched=frozenset(live_dispatched),
        dispatch_blocked=frozenset(dispatch_blocked),
    )

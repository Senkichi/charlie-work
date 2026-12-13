"""State-cache exclusions shared by the fresh-dispatch dry-run and live passes."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class StateCacheExclusions:
    # Unstale claim, or dispatched with a live Worker or an open PR.
    live_dispatched: frozenset[int]
    # Escalated in the State cache, or dispatch_failed past the cap.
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
    """Derive fresh-dispatch exclusions from one State-cache issue mapping.

    The scan is pure: its callers supply wall-clock-derived retry counts,
    worker liveness probes, open-PR membership, and claim staleness as values
    or callables so the dry-run and live dispatch passes cannot drift apart.
    """
    live_dispatched: set[int] = set()
    dispatch_blocked: set[int] = set()
    for number, entry in issues.items():
        if not isinstance(entry, dict):
            continue
        status = entry.get("status")
        if status == "dispatch_pending" and not claim_stale(entry.get("dispatch_pending_at")):
            live_dispatched.add(int(number))
        elif status == "dispatched":
            # Issue #5: only exclude if the worker is alive OR there's an open PR.
            # A dead worker with no open PR is recoverable (crashed before PR opened).
            # A dead worker with an open PR is mid-review and must not be re-dispatched.
            # Issue #207: also check state.json worker_pid for liveness when session files are orphaned
            issue_number = int(number)
            alive = worker_alive(entry)
            if issue_number in live_worker_issues or alive or issue_number in open_pr_issues:
                live_dispatched.add(issue_number)
        elif status in ("dispatch_failed", "escalated"):
            # Issue #461: bound dispatch_failed retries using the same
            # redispatch-window cap that rework uses. A status already
            # marked ``escalated`` should also drop out of dispatch.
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

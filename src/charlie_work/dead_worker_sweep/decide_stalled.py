from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from ..worker import WorkerHealth
from .decide_common import Flow, run_flow
from .stalled_model import (
    STALLED_COMMIT_TYPES,
    FailureStamp,
    KillOrphans,
    KillTree,
    MarkBudgetExceeded,
    ProbeCompletedHandoff,
    ProbeHealth,
    ProbeRateLimitDefer,
    ReadAdapterProfile,
    ReadLogTail,
    RecordFailure,
    RecordPostMortem,
    RecordRoleQuota,
    ReleaseBlockedTool,
    StalledFacts,
    StalledPlan,
    StampSidecar,
    StateTxn,
    ThrottleArm,
)

REAP_SOURCE = "stalled_sessions_reap"
DEFER_SOURCE = "stalled_sessions_rate_limit_defer"

RELEASE_RESUME_GRACE = timedelta(minutes=10)


def _parse_defer_until(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed
    except (ValueError, TypeError):
        return None


def _is_deferred(facts: StalledFacts) -> bool:
    defer_until = _parse_defer_until(facts.worker.rate_limit_defer_until)
    if defer_until is None:
        return False
    return facts.now < defer_until


def _pairs(**fields: Any) -> tuple[tuple[str, Any], ...]:
    return tuple(fields.items())


def _kill(facts: StalledFacts) -> Flow:
    issue = facts.worker.issue_number
    tree = yield KillTree(issue)
    orphans = yield KillOrphans(issue)
    return [*tree, *orphans], list(orphans)


def _budget_flow(facts: StalledFacts) -> Flow:
    w = facts.worker
    killed, orphans = yield from _kill(facts)
    if not facts.dry_run:
        yield MarkBudgetExceeded(w.issue_number)
    yield StateTxn(
        event_kind="session_budget_exceeded",
        event_payload=_pairs(
            issue_number=w.issue_number,
            pid=w.pid,
            process_start_time=w.process_start_time,
            killed_pids=killed,
            orphan_pids=orphans if orphans else None,
            provider=w.provider,
        ),
    )


def _release_flow(facts: StalledFacts) -> Flow:
    w = facts.worker
    issue = w.issue_number
    released_at = _parse_defer_until(w.tool_released_at)
    if released_at is not None:
        return facts.now < released_at + RELEASE_RESUME_GRACE
    if facts.dry_run:
        return False
    released = yield ReleaseBlockedTool(issue)
    if not released:
        return False
    yield StampSidecar(issue, _pairs(tool_released_at=facts.now.isoformat()))
    tail = yield ReadLogTail(issue)
    yield StateTxn(
        event_kind="session_tool_released",
        event_payload=_pairs(
            issue_number=issue,
            pid=w.pid,
            process_start_time=w.process_start_time,
            released_pids=list(released),
            log_mtime=tail.mtime,
            last_log_line=tail.last_line,
        ),
    )
    return True


def _reap_flow(
    facts: StalledFacts, health: WorkerHealth, probe: Any, adapter: Any, fallback_kind: str
) -> Flow:
    w = facts.worker
    issue = w.issue_number
    killed, orphans = yield from _kill(facts)
    if not facts.dry_run:
        yield RecordPostMortem(issue)
    failure_kind: str | None = None
    throttled_until: str | None = None
    handed_off = health is WorkerHealth.DEAD and (yield ProbeCompletedHandoff(issue))
    if not handed_off and not facts.dry_run and adapter.can_record_failure:
        failure_kind, throttled_until = yield RecordFailure(issue, fallback_kind)
    if failure_kind and throttled_until:
        yield StateTxn(
            throttle=ThrottleArm(throttled_until, REAP_SOURCE, failure_kind, w.adapter_kind)
        )
    tail = yield ReadLogTail(issue)
    probe_payload = (
        probe.to_payload()
        if probe is not None
        else {"sources": [], "latest_timestamp": None, "latest_source": "probe unavailable"}
    )
    event_kind = "session_exited" if health is WorkerHealth.DEAD else "session_stalled"
    yield StateTxn(
        stamp=(
            FailureStamp(issue, failure_kind, w.adapter_kind) if failure_kind is not None else None
        ),
        event_kind=event_kind,
        event_payload=_pairs(
            issue_number=issue,
            pid=w.pid,
            process_start_time=w.process_start_time,
            worker_health=health.name,
            log_mtime=tail.mtime,
            last_log_line=tail.last_line,
            killed_pids=killed,
            orphan_pids=orphans if orphans else None,
            failure_kind=failure_kind,
            activity_sources=probe_payload.get("sources", []),
            latest_real_activity_at=probe_payload.get("latest_timestamp"),
            latest_real_activity_source=probe_payload.get("latest_source"),
        ),
    )


def stalled_flow(facts: StalledFacts) -> Flow:
    w = facts.worker
    if w.pid is None or w.error is not None:
        return None
    issue = w.issue_number
    entry = {"issue": issue, "pid": w.pid}

    adapter = yield ReadAdapterProfile(issue)
    if not facts.dry_run:
        yield StampSidecar(issue)
    observed_health = yield ProbeHealth(issue)
    health = observed_health.health
    if not facts.dry_run:
        yield StampSidecar(
            issue,
            _pairs(inconclusive_probe_deferred_count=observed_health.next_inconclusive_count),
        )

    if adapter.over_budget:
        yield from _budget_flow(facts)
        return entry

    launch_row = observed_health.launch_stalled and health not in (
        WorkerHealth.STALLED,
        WorkerHealth.DEAD,
    )

    if (health == WorkerHealth.STALLED or launch_row) and _is_deferred(facts):
        return None

    if health not in (WorkerHealth.STALLED, WorkerHealth.DEAD) and not launch_row:
        return None

    if (
        health == WorkerHealth.STALLED
        and facts.config.watchdog.rate_limit_defer_enabled
        and not _is_deferred(facts)
        and w.rate_limit_defer_until is None
    ):
        defer_until = yield ProbeRateLimitDefer(issue)
        if defer_until is not None:
            if not facts.dry_run:
                yield StampSidecar(issue, _pairs(rate_limit_defer_until=defer_until))
                yield RecordRoleQuota(issue, defer_until, "rate_limited", DEFER_SOURCE)
            yield StateTxn(
                throttle=ThrottleArm(defer_until, DEFER_SOURCE, "rate_limited", w.adapter_kind),
                event_kind="session_rate_limit_deferred",
                event_payload=_pairs(issue_number=issue, pid=w.pid, defer_until=defer_until),
            )
            return None

    if (
        health == WorkerHealth.STALLED
        and adapter.can_release_blocked_tool
        and facts.config.opencode.release_blocked_tool
        and (yield from _release_flow(facts))
    ):
        return None

    yield from _reap_flow(
        facts,
        health,
        observed_health.probe,
        adapter,
        "launch_stalled" if launch_row else "stalled",
    )
    return entry


def decide_stalled(facts: StalledFacts, observed: dict[Any, Any]) -> StalledPlan:
    value, commits, pending = run_flow(
        stalled_flow(facts), observed, commit_types=STALLED_COMMIT_TYPES
    )
    return StalledPlan(
        requests=() if pending is None else (pending,),
        commits=commits,
        done=pending is None,
        entry=value,
    )

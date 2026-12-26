from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, NamedTuple

from .config import OrchestratorConfig
from .review_claim import ClaimPolicy, DeathCause, ReviewerDied, step
from .state import reviewer_quota_last_probe_cleared_at
from .verdict_parsing import _extract_terminating_cause
from .worker import WorkerView
from .write_gate import WriteGate

ArmBackoff = Callable[[dict[str, Any]], tuple[dict[str, Any], dict[str, Any]]]


class ProviderApiErrorOutcome(NamedTuple):
    state: dict[str, Any]
    event_payload: dict[str, Any]
    backoff_armed: bool


PROVIDER_API_ERROR_STATUSES: frozenset[int] = frozenset({429, 500, 502, 503, 529})


def provider_api_error_status(cause: dict[str, Any]) -> int | None:
    if cause.get("terminal_reason") != "api_error":
        return None
    status = cause.get("api_error_status")
    if isinstance(status, bool) or not isinstance(status, int):
        return None
    return status if status in PROVIDER_API_ERROR_STATUSES else None


def session_api_error_status(log_path: Path) -> int | None:
    return provider_api_error_status(_extract_terminating_cause(log_path, log_path))


def _probe_cleared_since_death(state: dict[str, Any], log_mtime_dt: datetime | None) -> bool:
    cleared = reviewer_quota_last_probe_cleared_at(state)
    if not cleared or log_mtime_dt is None:
        return False
    try:
        cleared_dt = datetime.fromisoformat(cleared.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return False
    if cleared_dt.tzinfo is None:
        cleared_dt = cleared_dt.replace(tzinfo=UTC)
    return cleared_dt > log_mtime_dt


def apply_provider_api_error(
    state: dict[str, Any],
    pr_key: str,
    *,
    worker: WorkerView,
    config: OrchestratorConfig,
    write_gate: WriteGate,
    api_error_status: int,
    log_mtime_dt: datetime | None,
    arm_backoff: ArmBackoff,
    backoff_armed: bool,
) -> ProviderApiErrorOutcome:
    pr_state = state["prs"].get(pr_key, {})
    change = step(
        pr_state,
        ReviewerDied(DeathCause.PROVIDER_API_ERROR, failed_at=worker.started_at),
        ClaimPolicy.from_config(config.review_dispatch),
    )
    counted = change.counted
    streak = change.streak
    if not counted and not backoff_armed and not _probe_cleared_since_death(state, log_mtime_dt):
        state, quota_record = arm_backoff(state)
        backoff_armed = True
        state = write_gate.append_event(
            state,
            "review_provider_outage",
            {
                "api_error_status": api_error_status,
                "pr_number": worker.issue_number,
                "throttled_until": quota_record.get("throttled_until"),
                "probe_after": quota_record.get("probe_after"),
                "consecutive_probe_failures": quota_record.get("consecutive_probe_failures"),
                "source": "stalled_review_sweep",
            },
            level="warning",
        )
    new_pr = change.over(pr_state)
    if counted:
        new_pr["number"] = worker.issue_number
    state["prs"][pr_key] = new_pr
    event_payload = {
        "pr_number": worker.issue_number,
        "pid": worker.pid,
        "started_at": worker.started_at,
        "reason": change.reason,
        "api_error_status": api_error_status,
        "streak": streak,
    }
    return ProviderApiErrorOutcome(state, event_payload, backoff_armed)

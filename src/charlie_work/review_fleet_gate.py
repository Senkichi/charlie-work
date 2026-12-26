from __future__ import annotations

import functools
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from charlie_work.dispatch_deferral import deferral_reason, record_lane_result
from charlie_work.fleet_lock_holder import fleet_lock_held_extra
from charlie_work.fleet_registry import try_acquire_fleet_lock
from charlie_work.worker_launch_gate import (
    REASON_FLEET_LOCK_HELD,
    FleetLaunchLock,
    FleetLockAcquirer,
    acquire_fleet_launch_lock,
)

if TYPE_CHECKING:
    from charlie_work.workflow import OrchestratorApp

logger = logging.getLogger(__name__)

REVIEW_DISPATCH_LANE = "dispatch_reviews"

CLAMPED_BY_FLEET_MAX = "fleet_max"


@dataclass(frozen=True)
class FleetReviewCap:
    fleet_max: int
    fleet_live_count: int

    @property
    def available(self) -> int:
        return max(0, self.fleet_max - self.fleet_live_count)

    def report_fields(self, *, clamped: bool = False) -> dict[str, Any]:
        fields: dict[str, Any] = {
            "fleet_review_concurrency_limit": self.fleet_max,
            "fleet_live_review_count": self.fleet_live_count,
            "fleet_available_review_slots": self.available,
        }
        if clamped:
            fields["clamped_by"] = CLAMPED_BY_FLEET_MAX
        return fields


def acquire_fleet_review_launch_lock(
    app: OrchestratorApp, *, acquire: FleetLockAcquirer | None = None
) -> FleetLaunchLock:
    return acquire_fleet_launch_lock(
        app,
        acquire=acquire if acquire is not None else try_acquire_fleet_lock,
        cap=app.config.fleet.global_max_concurrent_reviews,
    )


def fleet_review_lock_deferral(
    app: OrchestratorApp, launch_lock: FleetLaunchLock | None
) -> dict[str, Any] | None:
    wait_seconds = app.config.fleet.launch_lock_wait_seconds
    if launch_lock is None or launch_lock.ensure_acquired(wait_seconds) is not None:
        return None
    return {
        "deferred_reason": REASON_FLEET_LOCK_HELD,
        **fleet_lock_held_extra(app, wait_seconds),
    }


def fleet_lock_held_result_data(lock_deferral: dict[str, Any], **carried: Any) -> dict[str, Any]:
    return {
        "selected_count": 0,
        "attempted_count": 0,
        "failed_count": 0,
        "launched_count": 0,
        **carried,
        **lock_deferral,
    }


def read_fleet_review_cap(app: OrchestratorApp) -> FleetReviewCap | None:
    fleet_max = app.config.fleet.global_max_concurrent_reviews
    if fleet_max <= 0:
        return None
    live_count, _skipped_repos = app.host.sessions.fleet_live_reviews(app.fleet_dir_override)
    return FleetReviewCap(fleet_max=fleet_max, fleet_live_count=live_count)


def record_review_lane_result(app: OrchestratorApp, result: Any) -> None:
    reason = deferral_reason(result)
    if reason is None:
        if app.config.fleet.global_max_concurrent_reviews > 0:
            record_lane_result(app, REVIEW_DISPATCH_LANE, result)
    elif reason == REASON_FLEET_LOCK_HELD:
        record_lane_result(app, REVIEW_DISPATCH_LANE, result)


def fleet_review_lock(
    to_result: Callable[[Any], Any] | None = None,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(fn)
        def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
            with acquire_fleet_review_launch_lock(self) as launch_lock:
                result = fn(self, *args, launch_lock=launch_lock, **kwargs)
            record_review_lane_result(self, to_result(result) if to_result else result)
            return result

        return wrapper

    return decorate

from __future__ import annotations

import threading
from typing import Any, Callable

from charlie_work.github_transport.governor import (
    RESOURCE,
    BudgetDecision,
    BudgetGovernor,
    BudgetReserves,
)
from charlie_work.github_transport.guarded import GuardedTransport
from charlie_work.local_work_park import publishes_pull_requests

_EVENT_KIND = "graphql_rate_limit_deferred"
_EMITTED: set[tuple[str, str, int | None]] = set()
_EMITTED_LOCK = threading.Lock()


def governor_for(app: Any) -> BudgetGovernor | None:
    if not publishes_pull_requests(app.gh):
        return None
    transport = getattr(app.gh, "_transport_v2", None)
    if not isinstance(transport, GuardedTransport):
        return None
    return BudgetGovernor(
        lambda: transport.rate_window(RESOURCE),
        BudgetReserves.from_runtime(app.config.runtime),
        enabled=transport.governor_enabled(),
    )


def budget_deferral(app: Any, lane: str) -> BudgetDecision | None:
    governor = governor_for(app)
    if governor is None:
        return None
    decision = governor.check(lane)
    if not decision.defer:
        return None
    key = (str(app.paths.state_file), lane, decision.reset)
    with _EMITTED_LOCK:
        first = key not in _EMITTED
        _EMITTED.add(key)
    if first:
        app.write_gate.log_event(
            kind=_EVENT_KIND,
            payload={
                "remaining": decision.remaining,
                "reset": decision.reset,
                "threshold": decision.threshold,
                "phase": lane,
                "tier": decision.tier.name.lower(),
            },
        )
    return decision


def budget_gate_for(app: Any) -> Callable[[str], bool]:
    return lambda lane: budget_deferral(app, lane) is not None

from __future__ import annotations

import datetime
from typing import Any

from .config import OrchestratorConfig
from .fleet_paths import fleet_dir
from .supervisor_lifecycle import read_supervisor_heartbeat
from ci_fleet.charlie_work_adapter import (
    ALLOCATION_STATE_FILENAME,
    CLI_ALLOCATION_SOURCE,
    UNATTENDED_ALLOCATION_SOURCE,
    load_allocation_stamp,
)


def _allocation_writer_label(source: str | None) -> str:
    if source is None:
        return "writer unrecorded — file predates provenance tracking"
    if source == UNATTENDED_ALLOCATION_SOURCE:
        return "unattended fleet pass"
    if source == CLI_ALLOCATION_SOURCE:
        return "a manual `charlie runners allocate`"
    return f"an unrecognised writer {source!r}"


def _positive_seconds(value: Any) -> int | None:
    try:
        parsed = int(value) if value is not None else None
    except (TypeError, ValueError):
        return None
    return parsed if parsed is not None and parsed > 0 else None


def _allocation_pass_runtime_cap(
    config: OrchestratorConfig, heartbeat: dict[str, Any] | None
) -> tuple[int, str]:
    cap = _positive_seconds((heartbeat or {}).get("max_pass_runtime_seconds"))
    if cap is not None:
        return cap, "supervisor-heartbeat.json"
    cap = _positive_seconds(
        getattr(getattr(config, "fleet_supervisor", None), "max_pass_runtime_seconds", None)
    )
    if cap is not None:
        return cap, "config fleet_supervisor.max_pass_runtime_seconds"
    return 0, "none"


def _check_runner_allocation(
    add: Any,
    config: OrchestratorConfig,
    fleet_dir_override: str | None = None,
    *,
    now: datetime.datetime | None = None,
) -> None:
    allocation = getattr(config, "runner_allocation", None)
    if allocation is None or not allocation.enabled:
        return

    state_dir = fleet_dir(override=fleet_dir_override)
    budget = allocation.max_running_runners

    stamp = load_allocation_stamp(state_dir)
    recorded_interval = stamp.full_pass_interval_seconds if stamp is not None else None
    interval = max(recorded_interval or config.supervisor.full_pass_interval_seconds, 1)

    if stamp is None:
        add(
            "runner allocation",
            False,
            f"enabled (budget {budget}) but has never run: "
            f"{state_dir / ALLOCATION_STATE_FILENAME} absent, "
            f"expected a pass every {interval}s",
            severity="warning",
        )
        return

    if stamp.updated_at is None:
        add(
            "runner allocation",
            False,
            f"enabled but {ALLOCATION_STATE_FILENAME} has no readable updated_at stamp",
            severity="warning",
        )
        return

    resolved_now = now if now is not None else datetime.datetime.now(datetime.timezone.utc)
    age = max(0, int((resolved_now - stamp.updated_at).total_seconds()))
    writer = _allocation_writer_label(stamp.source)

    cap_seconds, cap_source = _allocation_pass_runtime_cap(
        config, read_supervisor_heartbeat(fleet_dir_override)
    )
    stale_after = cap_seconds + interval * 3
    if cap_seconds:
        bound_detail = (
            f"{stale_after}s staleness bound "
            f"({cap_seconds}s pass-runtime cap from {cap_source} + 3 × {interval}s interval)"
        )
    else:
        bound_detail = (
            f"{stale_after}s staleness bound "
            f"(3 × {interval}s interval, no pass-runtime cap recorded)"
        )

    if stamp.skip_reason is not None:
        detail = (
            f"enabled (budget {budget}) but the last pass ({writer}) {age}s ago "
            f"declined to act: {stamp.skip_reason}"
        )
        clauses: list[str] = []
        if stamp.source != UNATTENDED_ALLOCATION_SOURCE:
            clauses.append(
                "this overwrites the same file the unattended pass uses, "
                "so it cannot confirm the daemon is rebalancing"
            )
        if age > stale_after:
            clauses.append(f"over the {bound_detail}, allocation is not running unattended")
        if clauses:
            detail += " — " + "; ".join(clauses) + " (issue #590)"
        add("runner allocation", False, detail, severity="warning")
        return

    if age > stale_after:
        add(
            "runner allocation",
            False,
            f"enabled (budget {budget}) but the last pass ({writer}) was {age}s ago, "
            f"over the {bound_detail} — allocation is configured but "
            f"is not running unattended (issue #590)",
            severity="warning",
        )
        return

    if stamp.source != UNATTENDED_ALLOCATION_SOURCE:
        add(
            "runner allocation",
            False,
            f"enabled (budget {budget}) but the most recent pass {age}s ago was "
            f"{writer}, which overwrites the same file the unattended pass uses — "
            f"this cannot confirm the daemon is rebalancing (issue #590)",
            severity="warning",
        )
        return

    add(
        "runner allocation",
        True,
        f"last unattended pass {age}s ago, budget {budget}",
    )

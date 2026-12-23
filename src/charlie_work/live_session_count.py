from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import host as _host
from . import state as _state
from .harnesses import remote_adapter_kinds
from .state import load_state_locked

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LiveSessionKind:
    state_map: str
    status_field: str
    status_value: str
    pid_field: str
    start_time_field: str
    subject_label: str
    sidecar_label: str
    cap_label: str


WORKER_LANE = LiveSessionKind(
    state_map="issues",
    status_field="status",
    status_value="dispatched",
    pid_field="worker_pid",
    start_time_field="worker_process_start_time",
    subject_label="issue",
    sidecar_label="session",
    cap_label="the concurrency governor",
)

REVIEW_LANE = LiveSessionKind(
    state_map="prs",
    status_field="review_dispatch_status",
    status_value="review_dispatch_dispatched",
    pid_field="reviewer_pid",
    start_time_field="reviewer_process_start_time",
    subject_label="PR",
    sidecar_label="review",
    cap_label="the local review cap",
)


def read_fleet_census_state(state_file: Path, name_with_owner: str) -> dict[str, Any] | None:
    snapshot = _state.read_state_snapshot(state_file)
    if snapshot is None:
        logger.warning(
            "Skipping ghost corroboration for %s in the fleet live-count: "
            "state file %s is unreadable -- counting live sidecars only",
            name_with_owner,
            state_file,
        )
        try:
            from .instrumentation import log_event

            # write-gate-exempt(issue=3141): no write_gate param; sibling raw calls remain
            log_event(
                state_file,
                "fleet_census_state_unreadable",
                {"repo": name_with_owner, "state_file": str(state_file)},
                repo=name_with_owner,
                level="warning",
            )
        except Exception:  # noqa: BLE001 — instrumentation never breaks the census
            logger.debug("Failed to record fleet_census_state_unreadable for %s", name_with_owner)
    return snapshot


def _ghost_pid_alive(entry: dict[str, Any], kind: LiveSessionKind) -> bool:
    pid = entry.get(kind.pid_field)
    if pid is None:
        return False
    return _host.current().probe.is_alive(pid, entry.get(kind.start_time_field))


def count_live_sessions_with_adapter_kinds(
    directory: Path,
    state_file: Path | None,
    kind: LiveSessionKind,
    *,
    state_snapshot: dict[str, Any] | None = None,
) -> tuple[int, dict[str, int]]:
    from .worker import iter_workers

    live_numbers: set[int] = set()
    live_count = 0
    counts: dict[str, int] = {}
    for w in iter_workers(directory):
        if w.is_alive():
            live_count += 1
            live_numbers.add(w.issue_number)
            counts[w.adapter_kind] = counts.get(w.adapter_kind, 0) + 1

    state: dict[str, Any] | None = state_snapshot
    if state is None and state_file is not None:
        state = load_state_locked(state_file)
    if state is not None:
        for number_str, entry in state.get(kind.state_map, {}).items():
            if not isinstance(entry, dict):
                continue
            if entry.get(kind.status_field) != kind.status_value:
                continue
            try:
                number = int(number_str)
            except (TypeError, ValueError):
                continue
            if number in live_numbers:
                continue
            if _ghost_pid_alive(entry, kind):
                live_count += 1
                print(
                    f"[reconcile] {kind.subject_label} {number}: {kind.pid_field} "
                    f"{entry.get(kind.pid_field)} is alive with no live "
                    f"{kind.sidecar_label} sidecar (ghost) -- counting it against "
                    f"{kind.cap_label} instead of treating the slot as free",
                    flush=True,
                )

    return live_count, counts


def count_live_sessions(
    directory: Path,
    state_file: Path | None,
    kind: LiveSessionKind,
    *,
    state_snapshot: dict[str, Any] | None = None,
) -> int:
    return count_live_sessions_with_adapter_kinds(
        directory, state_file, kind, state_snapshot=state_snapshot
    )[0]


def host_live_count(total: int, counts_by_kind: Mapping[str, int]) -> int:
    remote = remote_adapter_kinds()
    return max(0, total - sum(n for kind, n in counts_by_kind.items() if kind in remote))

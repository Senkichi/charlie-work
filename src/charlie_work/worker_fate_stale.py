from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .state import load_state, load_state_locked, state_lock
from .write_gate import WriteGate, require_write_gate

if TYPE_CHECKING:
    from .worker_fate import StaleEvidence, WorkerFate


def stale_evidence_key(stale: StaleEvidence) -> str:
    written = stale.written_at.isoformat() if stale.written_at is not None else "unknown"
    return f"{stale.source}:{written}"


def stale_evidence_events(
    entry: Mapping[str, Any], fate: WorkerFate
) -> list[tuple[str, dict[str, Any]]]:
    basis = fate.basis
    already_reported = set(entry.get("stale_evidence_reported") or ())
    dispatched_at = entry.get("dispatched_at")
    if dispatched_at is None and basis.dispatched_at is not None:
        dispatched_at = basis.dispatched_at.isoformat()
    adapter = entry.get("adapter")
    events: list[tuple[str, dict[str, Any]]] = []
    for stale in basis.stale:
        key = stale_evidence_key(stale)
        if key in already_reported:
            continue
        already_reported.add(key)
        events.append(
            (
                "worker_evidence_stale",
                {
                    "issue_number": basis.issue_number,
                    "source": str(stale.source),
                    "reason": str(stale.reason),
                    "written_at": stale.written_at.isoformat() if stale.written_at else None,
                    "dispatched_at": dispatched_at,
                    "evidence_head": stale.evidence_head,
                    "live_head": stale.live_head,
                    "adapter": adapter,
                },
            )
        )
    return events


def stale_terminal_fate(
    issue_number: int, ended_at: datetime | None, dispatched_at: datetime | None
) -> WorkerFate:
    from .worker_fate import (
        Crashed,
        EvidenceSource,
        FateBasis,
        StaleEvidence,
        StaleReason,
    )

    stale = StaleEvidence(
        source=EvidenceSource.TERMINAL,
        reason=StaleReason.OLDER_THAN_DISPATCH,
        written_at=ended_at,
        evidence_head=None,
        live_head=None,
    )
    basis = FateBasis(
        issue_number=issue_number,
        pid_alive=False,
        outcome=None,
        exit_code=None,
        stale=(stale,),
        rule="R1-stale-terminal",
        dispatched_at=dispatched_at,
    )
    return Crashed(basis=basis, failure=None)


def collect_fate(into: dict[int, list[WorkerFate]], fate: WorkerFate) -> None:
    into.setdefault(fate.basis.issue_number, []).append(fate)


def report_stale_evidence(
    state_file: Path,
    fates: Mapping[int, Sequence[WorkerFate]],
    *,
    write_gate: WriteGate,
) -> None:
    write_gate = require_write_gate(write_gate)
    if write_gate.dry_run or not fates:
        return
    snapshot = load_state_locked(state_file)
    pending: dict[int, list[tuple[str, dict[str, Any]]]] = {}
    for issue_number, issue_fates in fates.items():
        entry = snapshot.get("issues", {}).get(str(issue_number))
        entry_map: dict[str, Any] = dict(entry) if isinstance(entry, dict) else {}
        reported = set(entry_map.get("stale_evidence_reported") or ())
        events: list[tuple[str, dict[str, Any]]] = []
        for fate in issue_fates:
            entry_map["stale_evidence_reported"] = sorted(reported)
            events.extend(stale_evidence_events(entry_map, fate))
            reported.update(stale_evidence_key(s) for s in fate.basis.stale)
        if events:
            pending[issue_number] = events
    if not pending:
        return
    for events in pending.values():
        for kind, payload in events:
            write_gate.log_event(
                kind,  # event-consumer: audit-only -- always ``worker_evidence_stale`` (the one kind ``stale_evidence_events`` builds); an operator-visibility warning that rule 1 ignored a leftover outcome, with no state mutation keyed off it
                payload,
                level="warning",
            )
    with state_lock(state_file):
        locked_state = load_state(state_file)
        for issue_number in pending:
            locked_entry = locked_state.get("issues", {}).get(str(issue_number))
            if not isinstance(locked_entry, dict):
                continue
            already = set(locked_entry.get("stale_evidence_reported") or ())
            for fate in fates[issue_number]:
                already.update(stale_evidence_key(s) for s in fate.basis.stale)
            locked_entry["stale_evidence_reported"] = sorted(already)
        write_gate.save_state(locked_state)

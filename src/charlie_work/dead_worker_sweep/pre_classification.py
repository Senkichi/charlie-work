from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .. import dead_worker_classification, worker_fate
from .apply_context import SweepContext


@dataclass(frozen=True)
class PreClassifiedDeath:
    worker_pid: Any
    adapter_kind: str
    failure: worker_fate.FailureEvidence


def classify_before_fate(ctx: SweepContext, number: int, entry: dict[str, Any]) -> dict[str, Any]:
    if ctx.write_gate.dry_run or worker_fate.persisted_failure(entry).kind is not None:
        return entry
    classified = dead_worker_classification.classify_dead_worker_log(
        entry, ctx.sessions_dir, number, ctx.config, now=ctx.now
    )
    if classified is None:
        return entry
    adapter_kind, failure = classified
    ctx.pre_classified[number] = PreClassifiedDeath(
        worker_pid=entry.get("worker_pid"), adapter_kind=adapter_kind, failure=failure
    )
    stamped_state = worker_fate.persist_failure(
        {"issues": {str(number): entry}},
        number,
        worker_fate.FailureEvidence(kind=failure.kind, throttled_until=None, fresh=True),
        adapter_kind=adapter_kind,
        now=ctx.now,
        source="dead_worker_classification",
    )
    stamped = stamped_state["issues"][str(number)]
    issues = ctx.state.get("issues")
    if isinstance(issues, dict) and str(number) in issues:
        issues[str(number)] = stamped
    return stamped


def persist_pre_classified(ctx: SweepContext) -> None:
    for number, death in ctx.pre_classified.items():
        entry = ctx.issue_entry(number)
        if not entry or entry.get("worker_pid") != death.worker_pid:
            continue
        if worker_fate.persisted_failure(entry).kind is not None:
            continue
        ctx.state = worker_fate.persist_failure(
            ctx.state,
            number,
            death.failure,
            adapter_kind=death.adapter_kind,
            now=ctx.now,
            source="dead_worker_classification",
            write_gate=ctx.write_gate,
        )

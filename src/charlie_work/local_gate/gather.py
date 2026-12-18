"""Gather step for a claimed Local merge-gate record.

Reads only what the decision guards ask for, in the poll's exact read order.
Nothing here writes or blocks on the suite process.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import charlie_work.local_gate_infra as local_gate_infra
import charlie_work.local_lane as local_lane
from charlie_work import local_suite_runner
from charlie_work.host.clock import Clock
from charlie_work.host.liveness import ProcessProbe
from charlie_work.local_gate.decide import (
    NOT_GATHERED,
    ClaimedFacts,
    NotGathered,
    RunnerFileFact,
    SuiteResultFact,
    needs_base_sha,
    needs_liveness,
    needs_log_tail,
    needs_reread,
    needs_runner_file,
    reused_result_facts,
)
from charlie_work.local_gate.model import GateClaim, GateCounters


def _result_fact(payload: Mapping[str, Any] | None) -> SuiteResultFact | None:
    return SuiteResultFact(payload=payload) if payload is not None else None


def _runner_file_fact(
    meta: Mapping[str, Any] | None,
    *,
    claim: GateClaim,
    probe: ProcessProbe,
) -> RunnerFileFact | None:
    if meta is None:
        return None
    meta_pid = meta.get("pid")
    pid = meta_pid if isinstance(meta_pid, int) and meta_pid > 0 else None
    alive: bool | NotGathered = NOT_GATHERED
    if pid is not None and meta.get("head_sha") == claim.head:
        alive = probe.is_alive(pid, meta.get("process_start_time"))
    return RunnerFileFact(
        pid=pid,
        head_sha=meta.get("head_sha"),
        process_start_time=meta.get("process_start_time"),
        started_at=meta.get("started_at"),
        alive=alive,
    )


def gather_claimed(
    *,
    pr_number: int,
    claim: GateClaim,
    counters: GateCounters,
    live_head: str,
    paths: local_suite_runner.SuiteGatePaths,
    read_result: Callable[[], Mapping[str, Any] | None],
    dispatches_dir: Path,
    state_file: Path,
    repo_root: Path,
    base_ref: str,
    probe: ProcessProbe,
    clock: Clock,
) -> ClaimedFacts:
    """Read the facts of one claimed gate in the poll's exact order."""
    facts = ClaimedFacts(
        pr_number=pr_number,
        claim=claim,
        counters=counters,
        live_head=live_head,
        result=_result_fact(read_result()),
        alive=NOT_GATHERED,
        age_seconds=NOT_GATHERED,
        timeout_seconds=NOT_GATHERED,
        runner_file=NOT_GATHERED,
        result_reread=NOT_GATHERED,
        base_sha_now=NOT_GATHERED,
        log_tail=NOT_GATHERED,
    )

    if needs_liveness(facts):
        alive = probe.is_alive(claim.pid, claim.process_start_time)
        facts = replace(facts, alive=alive)
        if alive:
            started = local_lane._iso_dt(claim.started_at)
            age = (clock.now() - started).total_seconds() if started else 0
            timeout = local_gate_infra.effective_suite_timeout(dispatches_dir, state_file)
            facts = replace(facts, age_seconds=age, timeout_seconds=timeout)

    if needs_runner_file(facts):
        # A dead recorded pid can still mean a live runner under a corrected
        # identity: the wrapper's pid file is the one place that identity can
        # be recovered from before the orphan verdict.
        meta = local_suite_runner.read_gate_pid(paths)
        facts = replace(
            facts,
            runner_file=_runner_file_fact(meta, claim=claim, probe=probe),
        )
        if needs_reread(facts):
            # The wrapper writes its result and then exits, so a result can
            # land between the first read and the liveness probes (issue #3337).
            facts = replace(facts, result_reread=_result_fact(read_result()))

    return _gather_result_facts(facts, paths=paths, repo_root=repo_root, base_ref=base_ref)


def _gather_result_facts(
    facts: ClaimedFacts,
    *,
    paths: local_suite_runner.SuiteGatePaths,
    repo_root: Path,
    base_ref: str,
) -> ClaimedFacts:
    if needs_base_sha(facts):
        facts = replace(facts, base_sha_now=local_lane.resolve_ref_sha(repo_root, base_ref))
        if needs_log_tail(facts):
            facts = replace(facts, log_tail=local_suite_runner.read_log_tail(paths.log))
    return facts


def gather_reused(
    *,
    pr_number: int,
    claim: GateClaim,
    counters: GateCounters,
    result: Mapping[str, Any],
    paths: local_suite_runner.SuiteGatePaths,
    repo_root: Path,
    base_ref: str,
) -> ClaimedFacts:
    """Read the live-base facts a reused passing suite result is checked against."""
    facts = reused_result_facts(
        pr_number=pr_number,
        claim=claim,
        counters=counters,
        result=result,
        base_sha_now=NOT_GATHERED,
        log_tail=NOT_GATHERED,
    )
    return _gather_result_facts(facts, paths=paths, repo_root=repo_root, base_ref=base_ref)

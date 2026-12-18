"""Apply shell for the no-result half of a claimed Local merge-gate poll.

Every state write, process kill, event and relaunch goes through the
``OrchestratorApp`` member that owns it; this module only sequences the
step ``decide_claim`` returned.
"""

from __future__ import annotations

from typing import Any

from charlie_work import local_suite_runner
from charlie_work.local_gate.decide import ClaimEnd, ClaimedFacts, GateStep, StepKind
from charlie_work.local_gate.model import RelaunchReason
from charlie_work.local_gate.outcome import SuiteOutcome


def apply_claim_step(
    app: Any,
    *,
    pr_key: str,
    record: dict[str, Any],
    entry: dict[str, Any],
    branch: str,
    base_ref: str,
    decision: dict[str, Any],
    facts: ClaimedFacts,
    step: GateStep,
    paths: local_suite_runner.SuiteGatePaths,
) -> bool:
    """Perform one decided no-result gate step through the app's existing members."""
    pr_number = int(pr_key)
    issue_number = int(record.get("issue_number") or pr_number)

    if step.kind is StepKind.WAIT:
        entry["outcome"] = "suite_running"
        entry["pid"] = step.pid
        return True

    if step.kind is StepKind.HEAL:
        app._local_gate_update(pr_key, dict(step.heal or {}))
        entry["outcome"] = "suite_running"
        entry["pid"] = step.pid
        return True

    if step.end is ClaimEnd.TIMED_OUT:
        killed = app.write_gate.kill_process_tree(step.pid, facts.claim.process_start_time)
        app._local_gate_clear_claim(pr_key)
        app._local_gate_event(
            "local_suite_result",
            {
                "pr_number": pr_number,
                "issue_number": issue_number,
                "ok": False,
                "timed_out": True,
                "timeout_seconds": facts.timeout_seconds,
                "pid": step.pid,
                "killed_pids": killed,
                "argv": record.get("local_suite_argv") or [],
                "head_sha": record.get("local_suite_head"),
                "tail": local_suite_runner.read_log_tail(paths.log),
            },
        )
        entry["timed_out"] = True
        return app._local_gate_infra_relaunch(
            pr_key=pr_key,
            record=record,
            entry=entry,
            branch=branch,
            base_ref=base_ref,
            decision=decision,
            outcome=SuiteOutcome.SUITE_TIMED_OUT,
            duration_seconds=round(facts.age_seconds, 3),
        )

    if step.end is ClaimEnd.ORPHANED:
        app._local_gate_clear_claim(pr_key)
        if step.escalate:
            entry["outcome"] = "error"
            entry["detail"] = step.detail
            app._local_merge_error_escalate(pr_number, issue_number, branch, step.detail)
            return False
        return app._local_gate_launch(
            pr_key=pr_key,
            record=record,
            entry=entry,
            branch=branch,
            base_ref=base_ref,
            decision=decision,
            reason=RelaunchReason.ORPHAN,
            counters=step.counters,
        )

    raise ValueError(f"cannot apply gate step kind {step.kind!r} end {step.end!r}")

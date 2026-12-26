"""Apply shell for a claimed Local merge-gate poll.

Every state write, process kill, event and relaunch goes through the
``OrchestratorApp`` member that owns it; this module only sequences the
step ``decide_claim`` returned.
"""

from __future__ import annotations

from typing import Any

from charlie_work import local_suite_runner
from charlie_work.local_gate.decide import (
    ClaimEnd,
    ClaimedFacts,
    GateStep,
    ResultFollow,
    StepKind,
)
from charlie_work.local_gate.model import CLEARED_CLAIM, RelaunchReason


def _apply_infra_tail(
    app: Any,
    *,
    pr_key: str,
    record: dict[str, Any],
    entry: dict[str, Any],
    branch: str,
    base_ref: str,
    decision: dict[str, Any],
    step: GateStep,
    returncode: Any,
    duration_seconds: Any,
) -> bool:
    pr_number = int(pr_key)
    issue_number = int(record.get("issue_number") or pr_number)
    if step.escalate:
        entry["outcome"] = "error"
        entry["detail"] = step.detail
        app._local_merge_error_escalate(
            pr_number,
            issue_number,
            branch,
            step.detail,
            reason="local_merge_gate_infra_exhausted",
        )
        return False
    app._local_gate_event(
        "local_suite_infra_relaunched",
        {
            "pr_number": pr_number,
            "issue_number": issue_number,
            "outcome": step.outcome.value,
            "returncode": returncode,
            "relaunch_count": step.counters.infra,
            "duration_seconds": duration_seconds,
        },
        level="warning",
    )
    return app._local_gate_launch(
        pr_key=pr_key,
        record=record,
        entry=entry,
        branch=branch,
        base_ref=base_ref,
        decision=decision,
        reason=RelaunchReason.INFRA,
        counters=step.counters,
    )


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
    """Perform one decided gate step through the app's existing members."""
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
        return _apply_infra_tail(
            app,
            pr_key=pr_key,
            record=record,
            entry=entry,
            branch=branch,
            base_ref=base_ref,
            decision=decision,
            step=step,
            returncode=None,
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

    if step.end is ClaimEnd.DRIFTED:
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
            reason=RelaunchReason.RESYNC,
            counters=step.counters,
        )

    if step.end is ClaimEnd.RESULT_RECORDED:
        import charlie_work.workflow as _wf

        result = step.result.payload
        ok = step.result.ok
        argv = list(step.argv)
        gate_head = facts.claim.head
        gate_base = facts.claim.base_sha
        tail = facts.log_tail or ""
        app._local_gate_update(
            pr_key,
            {
                **CLEARED_CLAIM,
                "local_suite_passed_head": gate_head if ok else None,
                "local_suite_passed_base": gate_base if ok else None,
            },
            event=(
                "local_suite_result",
                {
                    "pr_number": pr_number,
                    "issue_number": issue_number,
                    "ok": ok,
                    "argv": argv,
                    "returncode": result.get("returncode"),
                    "head_sha": gate_head,
                    "tail": _wf._truncate_for_event(tail),
                    "duration_seconds": result.get("duration_seconds"),
                },
            ),
        )
        if step.follow is ResultFollow.FINALIZE:
            app._local_gate_event(
                "local_suite_ok",
                {
                    "pr_number": pr_number,
                    "issue_number": issue_number,
                    "argv": argv,
                    "returncode": result.get("returncode"),
                    "head_sha": gate_head,
                    "duration_seconds": result.get("duration_seconds"),
                },
            )
            return app._local_gate_finalize_merge(
                pr_key=pr_key,
                record=record,
                entry=entry,
                branch=branch,
                base_ref=base_ref,
                live_head=facts.live_head,
                decision=decision,
            )

        entry["returncode"] = result.get("returncode")
        if step.follow is ResultFollow.INFRA_RELAUNCH:
            return _apply_infra_tail(
                app,
                pr_key=pr_key,
                record=record,
                entry=entry,
                branch=branch,
                base_ref=base_ref,
                decision=decision,
                step=step,
                returncode=result.get("returncode"),
                duration_seconds=result.get("duration_seconds"),
            )
        if step.follow is ResultFollow.ROUTE_REWORK:
            entry["outcome"] = "suite_failed"
            entry["routed_to"] = app._local_route_merge_rework(
                pr_number,
                issue_number,
                record,
                decision,
                reason="suite_failed",
                note=step.detail,
            )
            return False

    raise ValueError(f"cannot apply gate step kind {step.kind!r} end {step.end!r}")

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from charlie_work import worker_fate
from charlie_work.attention_digest import (
    _emit_attention_digest,
    _emit_stalled_session_digest,
)
from charlie_work.ci_findings import check_dispatch_staleness
from charlie_work.command_result import CommandResult
import charlie_work.fleet_provider_throttle as fleet_provider_throttle
from charlie_work.state import (
    arm_dispatch_stale_alert,
    backfill_dispatch_baseline,
    clear_dispatch_stale_alert,
    load_state,
    operator_claimed_issues,
    record_non_empty_dispatch,
    state_lock,
)
from charlie_work.worker_launch_gate import FleetLaunchLock
from charlie_work.worker_launch_gates import (
    REASON_PROVIDER_THROTTLED,
    WorkerLaunchDeferral,
    lock_free_launch_gates,
)

if TYPE_CHECKING:
    from charlie_work.workflow import OrchestratorApp, _MergedPRListOutcome


def _workflow() -> Any:
    import charlie_work.workflow as wf

    return wf


def _dispatch_staleness_bookkeeping(
    app: OrchestratorApp,
    state: dict[str, Any],
    *,
    successful_issue_numbers: set[int],
    backlog_reachability: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    dispatch_cadence_now = app.host.clock.now()
    dispatch_cadence_now_iso = (
        dispatch_cadence_now.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    )
    if successful_issue_numbers:
        state = record_non_empty_dispatch(
            state, dispatch_cadence_now_iso, sorted(successful_issue_numbers)
        )
    state = backfill_dispatch_baseline(state, app.paths.state_file)
    dispatch_staleness = check_dispatch_staleness(
        state,
        app.config.dispatch,
        backlog_reachability,
        recent_issue_numbers=sorted(successful_issue_numbers),
        now=dispatch_cadence_now,
    )
    dispatch_staleness_for_event = {
        key: value for key, value in dispatch_staleness.items() if key != "should_emit"
    }
    if dispatch_staleness["stale"]:
        if dispatch_staleness["should_emit"]:
            state = arm_dispatch_stale_alert(state, dispatch_cadence_now_iso)
            state = app._record_event(state, "dispatch_stale", dispatch_staleness_for_event)
    else:
        state = clear_dispatch_stale_alert(state, reason=dispatch_staleness["reason"])
    return state, dispatch_staleness_for_event


def _dispatch_deferral_result(
    deferral: WorkerLaunchDeferral,
    *,
    merged_prs_for_tripwire: list[dict[str, Any]] | None,
    launch_lock: FleetLaunchLock,
) -> CommandResult:
    data = {
        "selected_count": 0,
        "attempted_count": 0,
        "failed_count": 0,
        "skipped_issue_numbers": [],
        "label_errors": [],
        "sessions": [],
        "dispatch_results": [],
        "merged_prs": merged_prs_for_tripwire,
        "deferred_reason": deferral.reason,
        **deferral.report_fields(),
        **launch_lock.event_fields(),
    }
    if deferral.reason == REASON_PROVIDER_THROTTLED:
        message = f"dispatch deferred: provider throttled until {deferral.throttled_until}"
    else:
        message = f"dispatch deferred: {deferral.reason}"
    return CommandResult(deferral.ok, message, data)


def _rework_deferral_result(
    app: OrchestratorApp,
    deferral: WorkerLaunchDeferral,
    *,
    operator_claimed_skipped: list[int],
    launch_lock: FleetLaunchLock,
) -> CommandResult:
    data = {
        "adapter": app.config.worker.harness,
        "selected_count": 0,
        "deferred_reason": deferral.reason,
        "operator_claimed_skipped": sorted(operator_claimed_skipped),
        "worker_death_escalated": [],
        **deferral.report_fields(),
        **launch_lock.event_fields(),
    }
    if deferral.reason == REASON_PROVIDER_THROTTLED:
        message = f"rework dispatch deferred: provider throttled until {deferral.throttled_until}"
    else:
        message = f"rework dispatch deferred: {deferral.reason}"
    return CommandResult(deferral.ok, message, data)


def nothing_to_dispatch(
    app: OrchestratorApp,
    *,
    issues: list[dict[str, Any]],
    dispatch_limit: int,
    merged_prs: _MergedPRListOutcome | None,
    resolved_merged_prs: list[dict[str, Any]],
    backlog_reachability: dict[str, Any],
    stalled_entries: list[dict[str, int]] | None,
    launch_lock: FleetLaunchLock,
) -> CommandResult:
    _wf = _workflow()
    merged_prs_for_tripwire: list[dict[str, Any]] | None = (
        merged_prs.items
        if merged_prs is not None and merged_prs.called and merged_prs.error is None
        else None
    )
    selection, preflight = lock_free_launch_gates(app)
    if preflight is not None:
        return _dispatch_deferral_result(
            preflight,
            merged_prs_for_tripwire=merged_prs_for_tripwire,
            launch_lock=launch_lock,
        )
    resume = fleet_provider_throttle.decide_for_app(app, selection=selection)
    if resume.deferred:
        return resume.deferred_result(
            "dispatch",
            {
                "selected_count": 0,
                "attempted_count": 0,
                "failed_count": 0,
                "skipped_issue_numbers": [],
                "label_errors": [],
                "sessions": [],
                "dispatch_results": [],
                "merged_prs": merged_prs_for_tripwire,
            },
        )
    manifest_path = app._layout.session_manifest
    results_path = app._layout.session_results
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        operator_claimed_ready = sorted(
            operator_claimed_issues(state) & {int(issue["number"]) for issue in issues}
        )
        if operator_claimed_ready:
            state = app.write_gate.append_event(
                state,
                # event-consumer: audit-only -- records a skip that the
                "dispatch_skip_operator_claimed",
                {"issue_numbers": operator_claimed_ready},
            )
        dispatch_failure_map = _wf._build_failure_map(
            [], set(), [], dispatch_limit, extra_failures={}
        )
        state, dispatch_staleness_for_event = _dispatch_staleness_bookkeeping(
            app,
            state,
            successful_issue_numbers=set(),
            backlog_reachability=backlog_reachability,
        )
        state = app.write_gate.append_event(
            state,
            "dispatch",
            {
                "issue_numbers": [],
                "live_worker_issue_numbers": [],
                "phantom_live_worker_issue_numbers": [],
                "failed_issue_numbers": [],
                "foreign_writer_issue_numbers": [],
                "cross_repo_escalated_issue_numbers": [],
                "cross_repo_override_issue_numbers": [],
                "label_errors": [],
                "skipped_issue_numbers": [],
                "deferred_by_concurrency": [],
                "deferred_by_concurrency_count": 0,
                "merged_pr_referenced_issue_numbers": [],
                "merged_pr_closed_issue_numbers": [],
                "merged_pr_flagged_issue_numbers": [],
                "merged_pr_mention_rearmed_issue_numbers": [],
                "failures": dispatch_failure_map,
                **launch_lock.event_fields(),
                "backlog_reachability": backlog_reachability,
                "dispatch_staleness": dispatch_staleness_for_event,
                "concurrency_governor": {
                    "clamped": False,
                    "dispatch_limit": dispatch_limit,
                },
            },
        )
        app.write_gate.save_state(state)
    worker_fate.report_stale_evidence(app.paths.state_file, {}, write_gate=app.write_gate)

    _emit_stalled_session_digest(app, stalled_entries)

    _emit_attention_digest(app, {}, state_field="dispatch_alert")

    data = {
        "selected_count": 0,
        "attempted_count": 0,
        "failed_count": 0,
        "failures": dispatch_failure_map,
        "live_worker_count": 0,
        "phantom_live_worker_count": 0,
        "phantom_live_worker_issue_numbers": [],
        "foreign_writer_count": 0,
        "cross_repo_escalated_issue_numbers": [],
        "cross_repo_override_issue_numbers": [],
        "skipped_issue_numbers": [],
        "deferred_by_concurrency": [],
        "deferred_by_concurrency_count": 0,
        "merged_prs": resolved_merged_prs,
        "merged_pr_referenced_issue_numbers": [],
        "merged_pr_closed_issue_numbers": [],
        "merged_pr_flagged_issue_numbers": [],
        "merged_pr_mention_rearmed_issue_numbers": [],
        "merged_pr_mention_details": {},
        "label_errors": [],
        "session_manifest": str(manifest_path),
        "session_results": str(results_path),
        "sessions": [],
        "dispatch_results": [],
        "live_worker_redispatch_averted": [],
        "stalled": stalled_entries,
        "blocked": [],
        "operator_claimed_ready": operator_claimed_ready,
        "backlog_reachability": backlog_reachability,
    }
    return CommandResult(True, "dispatch complete", data)


def nothing_to_dispatch_rework(
    app: OrchestratorApp,
    *,
    rework_limit: int,
    operator_claimed_skipped: list[int],
    launch_lock: FleetLaunchLock,
) -> CommandResult:
    _wf = _workflow()
    selection, preflight = lock_free_launch_gates(app)
    if preflight is not None:
        return _rework_deferral_result(
            app,
            preflight,
            operator_claimed_skipped=operator_claimed_skipped,
            launch_lock=launch_lock,
        )
    resume = fleet_provider_throttle.decide_for_app(app, selection=selection)
    if resume.deferred:
        data = {"adapter": app.config.worker.harness, "selected_count": 0}
        data["operator_claimed_skipped"] = sorted(operator_claimed_skipped)
        data["worker_death_escalated"] = []
        return resume.deferred_result("rework dispatch", data)
    data = {
        "adapter": app.config.worker.harness,
        "selected_count": 0,
        "failures": _wf._build_failure_map([], set(), [], rework_limit),
        "deferred_by_concurrency": [],
        "deferred_by_concurrency_count": 0,
        "routed_to_review": [],
        "skipped_head_indeterminate": [],
        "review_blocked_retry": [],
        "operator_claimed_skipped": sorted(operator_claimed_skipped),
        "no_op_rework_escalated": [],
        "worker_death_escalated": [],
        "salvaged_to_review": [],
        "blocked_environment_escalated": [],
        "escalation_deferred_live_worker": [],
    }
    return CommandResult(True, "no rework candidates found", data)

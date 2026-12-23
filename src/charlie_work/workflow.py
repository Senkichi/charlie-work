from __future__ import annotations

import functools
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from . import role_selection
from .adapters import (
    SessionDispatchResult,
    cleanup_stale_session_tmp_files,  # noqa: F401  (deliberate re-export; used by orchestration delegates via _wf.)
    write_session_manifest,  # noqa: F401  (deliberate re-export; patched on the workflow module in tests)
)
from .claude_code import (
    launch_claude_worker,  # noqa: F401  (deliberate re-export; patched on the workflow module, reached via review_launch._wf())
    run_quota_probe,  # noqa: F401  (deliberate re-export; used by moved L01 b3 delegates via _wf.)
)
from .api_worker import launch_api_worker  # noqa: F401  (deliberate re-export; see review_launch)
from .devin_shell import launch_devin_session  # noqa: F401  (deliberate re-export; see review_launch)
from .opencode_worker import launch_opencode_worker  # noqa: F401  (deliberate re-export; see review_launch)
from .checks import (
    summarize_checks,
)
from .collect_gate_exemption_rerun import prepare_collect_gate_exemption_rerun
from .config import (
    OrchestratorConfig,
)
from .host import HostPorts, current as _host_current
from .worker_launch_gate import FleetLaunchLock
from .review_fleet_gate import (
    fleet_lock_held_result_data,
    fleet_review_lock,
    fleet_review_lock_deferral,
    read_fleet_review_cap,
)
from .fleet_registry import managed_repo_names  # noqa: F401  (deliberate re-export; used by review_fleet_gate via _wf.)
from . import layout, status_snapshot  # noqa: F401  (deliberate re-export; layout reached via _wf.layout by orchestration/misc_reconcile.py)
from .main_ci_reclaim import reclaim_superseded_main_ci_runs  # noqa: F401  (deliberate re-export; used by moved L01 b3 delegates via _wf.)
from .notify import (  # noqa: F401  (AttentionDigest/AttentionEntry are deliberate re-exports; reached via _wf. by orchestration/state_maintenance.py)
    AttentionDigest,
    AttentionEntry,
    emit_digest,
    reviewer_quota_alert_digest,
)
from .rescue_review import (
    LEGACY_VACUOUS_SUMMARY,
    run_cross_family_review,  # noqa: F401  (deliberate re-export; patched on the workflow module in tests)
)
from .github import (
    GitHub,
    GitHubError,
    GitHubLike,
    GitHubRunResult,
    detect_prose_only_dependencies,  # noqa: F401  (deliberate re-export; used by moved delegates via _wf.)
    issue_numbers_mentioned_by_pr,  # noqa: F401  (deliberate re-export; used by moved L01 b3 delegates via _wf.)
    label_names,
    parse_blockers,  # noqa: F401  (deliberate re-export; used by moved delegates via _wf.)
)
from .host_routing import local_prs as host_local_prs  # noqa: F401  (reap_loop seam)
from .fleet_ownership import pr_fleet_owned
from .issue_linking import linked_issue_number
from .pr_body_closing_autofix_flow import autofix_body_closing_kw
from .pr_unlinked_visibility import summarize_unlinked_prs

# LOAD-BEARING RE-EXPORT -- NOT AN UNUSED IMPORT. Do not delete; the `noqa`
from .attachment_budget_prompt import (  # noqa: F401  (deliberate re-export)
    ATTACHMENT_BUDGET_CLAUSE as _ATTACHMENT_BUDGET_CLAUSE,
    render_attachment_budget_section,
    OverCapFileFinding,
    _diff_file_summary,
    _over_cap_file_findings,
    render_over_cap_section,
)
from .cross_pr_revert import (  # noqa: F401  (deliberate re-export)
    CrossPrRevertResult,
    CrossPrRevertStatus,
    detect_cross_pr_revert,
)
from .janitor import (
    _calculate_patch_id,  # noqa: F401  (deliberate re-export; patched on the workflow module in tests)
    _diff_content_signature,  # noqa: F401  (deliberate re-export; reached via _wf. by orchestration/state_record_review.py)
    check_operator_containment,
    check_test_adequacy,
    is_stale_ci_verdict,
    no_op_escape_needs_pr_commits,
    run_janitor,
    DiffContentSignature,  # noqa: F401  (deliberate re-export; reached via _wf. by orchestration/local_lanes.py)
    TestAdequacyFacts,
    TestAdequacyVerdict,
)
from .diff_coverage_probe import StaticProbeVerdict, run_static_probe
from .labels import TransitionOutcome, transition
from .paths import RuntimePaths, prompt_override_dirs, resolved_layout
from .prompt_sections import section_variant_names
from .prompts import (
    PromptOverrideDriftError,  # noqa: F401  (deliberate re-export)
    PromptTemplateError,
    render_prompt,  # noqa: F401  (deliberate re-export; patched on the workflow module in tests, reached via _wf.render_prompt by orchestration/prompt_ops.py -- Tier D, #1627)
    resolve_template,
    unsupplied_placeholders,
)
from .review_decision import (
    classify_verdict_void,
    force_voided_event_payload,
    record_decision,
    review_decision,
)
from .review_claim import (
    CapExhausted,
    ClaimPolicy,
    PacketBuilt,
    cap_reached,
    step,
)
from .review_claim.apply import (
    DispatchDifferences,
    DispatchEventShape,
    QuotaConsequence,
    ReviewSubject,
    run_reviewer_dispatch,
)
from .review_interdiff import packet_round_facts
from .review_series_context import (
    build_series_context,
    issue_may_be_series,
    render_production_caller_rule,
    render_series_units_section,
)
from .worktree import (
    _reap_idle_foreign_writer,
    remote_branch_ahead_count,  # noqa: F401  (deliberate re-export; dead_worker_sweep.ports resolves it here at call time)
    remote_branch_head_sha,  # noqa: F401  (deliberate re-export; dead_worker_sweep.ports resolves it here at call time)
    salvage_push_stranded_commits,  # noqa: F401  (deliberate re-export; dead_worker_sweep.ports resolves it here at call time)
    worktree_head_sha,  # noqa: F401  (deliberate re-export; dead_worker_sweep.ports resolves it here at call time)
    worktree_path_for_branch,  # noqa: F401  (deliberate re-export; reached via _wf. by orchestration/state_*.py)
    clean_worktrees,  # noqa: F401  (deliberate re-export; used by moved L01 b3 delegates via _wf.)
    merge_clean_results,  # noqa: F401  (deliberate re-export; used by moved L01 b3 delegates via _wf.)
    read_worktree_marker,
    remove_review_checkout,  # noqa: F401  (deliberate re-export; patched on the workflow module and reached via _wf. by orchestration/misc_review_verdicts.py)
    remove_worktree_marker,  # noqa: F401  (deliberate re-export; used by moved L01 b4 delegates via _wf.)
    write_worktree_marker,  # noqa: F401  (deliberate re-export; used by moved L01 b4 delegates via _wf.)
)
from . import state as _state
from .command_result import CommandResult as _CommandResult
from .unescalate_reset_fields import (
    ISSUE_BUDGET_RESET_BY_ESCALATION_REASON,
    REWORK_BUDGET_RESET_BY_ESCALATION_REASON,
    UNESCALATE_ISSUE_RESET_FIELDS,
    UNESCALATE_PR_RESET_FIELDS,
)
from .merge_finalize import _merged_issue_fields  # noqa: F401  (deliberate re-export; used by moved merge-finalization delegates via _wf.)
from .state import (
    SINK_STATUSES,
    StateLockBusy,
    age_days_since,  # noqa: F401  (deliberate re-export; used by moved orchestration delegates via _wf.)
    append_event,
    arm_operator_queue_review,  # noqa: F401  (deliberate re-export; used by moved L01 b3 delegates via _wf.)
    arm_quota_probe,  # noqa: F401  (deliberate re-export; used by moved L01 b3 delegates via _wf.)
    arm_reconcile_pass,  # noqa: F401  (deliberate re-export; used by moved L01 b3 delegates via _wf.)
    clear_operator_queue_impact_baseline,  # noqa: F401  (deliberate re-export; issue #1768, used by moved L01 b3 delegates via _wf.)
    clear_quota_throttles,  # noqa: F401  (deliberate re-export; used by moved L01 b3 delegates via _wf.)
    clear_reviewer_quota,
    defer_reviewer_probe_after,  # noqa: F401  (deliberate re-export; used by moved L01 b3 delegates via _wf.)
    clear_dead_worker_failure_kind,  # noqa: F401  (deliberate re-export; used by moved orchestration delegates via _wf.)
    clear_escalation,  # noqa: F401  (deliberate re-export; used by moved orchestration delegates via _wf.)
    clear_escalation_on_issue_prs,  # noqa: F401  (deliberate re-export; used by moved orchestration delegates via _wf.)
    disarm_quota_probe,  # noqa: F401  (deliberate re-export; used by moved L01 b3 delegates via _wf.)
    is_claim_stale,  # noqa: F401  (deliberate re-export; used by moved L08 delegate via _wf.)
    is_operator_queue_review_due,  # noqa: F401  (deliberate re-export; used by moved L01 b3 delegates via _wf.)
    is_quota_probe_actionable,  # noqa: F401  (deliberate re-export; used by moved L01 b3 delegates via _wf.)
    is_quota_probe_armed,  # noqa: F401  (deliberate re-export; used by moved L01 b3 delegates via _wf.)
    is_quota_probe_due,  # noqa: F401  (deliberate re-export; used by moved L01 b3 delegates via _wf.)
    is_reconcile_due,  # noqa: F401  (deliberate re-export; used by moved L01 b3 delegates via _wf.)
    is_reviewer_probe_ready,
    is_reviewer_quota_exhausted,
    is_throttled,  # noqa: F401  (deliberate re-export; used by orchestration delegates via _wf.)
    is_worktree_reclamation_due,  # noqa: F401  (deliberate re-export; used by moved L01 b3 delegates via _wf.)
    load_state,
    load_state_locked,
    mark_reviewer_quota_alerted,
    operator_claimed_issues,
    operator_queue_impact_baseline,  # noqa: F401  (deliberate re-export; issue #1768, used by moved L01 b3 delegates via _wf.)
    read_state_snapshot,  # noqa: F401  (deliberate re-export; the sanctioned lock-free reader, issue #3141)
    record_operator_queue_impact_signature,  # noqa: F401  (deliberate re-export; issue #1768, used by moved L01 b3 delegates via _wf.)
    release_operator_claimed,  # noqa: F401  (deliberate re-export; used by moved L01 b4 delegates via _wf.)
    save_state,
    schedule_worktree_reclamation,  # noqa: F401  (deliberate re-export; used by moved L01 b3 delegates via _wf.)
    set_operator_claimed,  # noqa: F401  (deliberate re-export; used by moved L01 b4 delegates via _wf.)
    stale_operator_claims,
    state_lock,
    utc_now,
    without_review_dispatch_claim,
)
from .instrumentation import (
    current_correlation_id,
    log_event,
    query_events,  # noqa: F401  (deliberate re-export; used by moved L02 state_stale_checks delegate via _wf.)
)
from .preflight import (
    run_preflight,  # noqa: F401  (deliberate re-export; Tier D patch target + used by moved L05 _loop_impl delegate via _wf.)
)
from . import infra_rerun_refusal as _refusal
from . import markdown_guard
from .write_gate import WriteGate

# LOAD-BEARING RE-EXPORT — NOT AN UNUSED IMPORT. Do not delete; the `noqa`
from .dispatch_selection import (  # noqa: F401  (deliberate re-export)
    LocalReviewCapResult,
    ReviewDispatchSelection,
    parse_issue_numbers,
    _MAX_RECOVERY_RETRY_PER_PASS,
    _MAX_DEFERRED_CONCURRENCY_EXAMPLES,
    _is_recovery_candidate,
    _select_dispatch_candidates,
    _select_rework_candidates,
    _reviewer_pid_alive,
    _apply_local_review_cap,
    _windowed_redispatch_at,
    _windowed_worker_death_at,
    _credit_worker_death,
    _windowed_orphan_redispatch_at,
    _windowed_blocked_environment_at,
    _windowed_foreign_writer_reaps,
    _is_review_dispatchable,
    _select_review_dispatch_candidates,
)
from .no_op_checkpoint import _paired_death_count  # noqa: F401  (deliberate re-export)

# LOAD-BEARING RE-EXPORT — NOT AN UNUSED IMPORT. Do not delete; the `noqa`
from .review_empty_diff_route import (  # noqa: F401  (deliberate re-export)
    EMPTY_DIFF_ESCALATION_REASON,
    EMPTY_DIFF_ROUTED_HEAD_FIELD,
    EmptyDiffSkip,
    route_empty_diff_prs,
)
from .no_op_rework_body import _body_content_sha256  # noqa: F401  (deliberate re-export; reached via _wf. by orchestration/state_record_review.py)
from .operator_gated_route import park_operator_gated_review

# LOAD-BEARING RE-EXPORT — NOT AN UNUSED IMPORT. Do not delete; the `noqa`
from .attention_digest import (  # noqa: F401  (deliberate re-export)
    _build_attention_digest,
    _detect_stalled_sessions_for_notify,
    _emit_attention_digest,
    _emit_stalled_session_digest,
)
from .orchestration.helpers_merge_gate import (  # noqa: F401  (deliberate re-export; reached via _wf. by orchestration/)
    _BASE_CURRENT_UNSET,
    _BaseCurrentUnset,
)
from .concurrency_governor_result import ConcurrencyGovernorResult  # noqa: F401  (deliberate re-export)
from . import orchestration as _orchestration
from .workflow_delegation import _install_delegates, discover_delegate_modules

# LOAD-BEARING RE-EXPORT — NOT AN UNUSED IMPORT. Do not delete; the `noqa`
from .escalation import (  # noqa: F401  (deliberate re-export)
    _escalation_flags,
    _stale_template_warning_suppressed,
    _deescalation_skip,
    _record_issue_label_error,
    _escalate_issue,
    _strip_active_and_flag_human_needed,
    _escalated_label_needs_repair,
    _collect_escalated_label_subjects,
    _escalation_edge,
    _escalation_label,
    _repair_reason_class,
    _worker_launched_before_cap_escalation,
    _cap_escalation_pr_extra,
    _reset_linked_pr_status_to_passive_open,
    _MECHANICAL_ESCALATION_EDGES,
)

# LOAD-BEARING RE-EXPORT — NOT AN UNUSED IMPORT. Do not delete; the `noqa`
from .live_worker_deferral import (  # noqa: F401  (deliberate re-export)
    _live_worker_cap_escalation_deferrals,
    _filter_cap_escalation_lanes_for_live_workers,
    _defer_cap_escalation_for_live_worker,
    _record_cap_escalation_deferrals,
    _defer_janitor_cap_escalation_for_live_worker,
)

# LOAD-BEARING RE-EXPORT — NOT AN UNUSED IMPORT. Do not delete; the `noqa`
from .verdict_parsing import (  # noqa: F401  (deliberate re-export)
    ReviewSessionOutcome,
    REVIEW_MISS_TURN_LIMIT,
    REVIEW_MISS_LAUNCH_FAILED,
    REVIEW_MISS_DIED_MID_SESSION,
    CAUSE_UNKNOWN,
    CAUSE_REVIEWER_EXEC_REJECTED,
    EXEC_REJECTED_LOG_SIGNATURE,
    _log_reports_exec_rejection,
    _VERDICT_FENCE_RE,
    _REVIEW_MD_PATH_RE,
    _REVIEW_FALLBACK_FILE_MAX_BYTES,
    _REVIEW_FALLBACK_MTIME_SLACK_S,
    _REVIEW_FALLBACK_MAX_CANDIDATES,
    _DEFAULT_REVIEW_SESSION_LIMIT_MARKERS,
    _EXTRACTED_VERDICT_SOURCES,
    _RESULT_EVENT_CAUSE_FIELDS,
    _validate_review_verdict,
    _extract_verdict_from_text,
    _extract_verdict_from_stream_json,
    _parse_review_verdict_from_log,
    _parse_review_verdict_from_events,
    _parse_review_verdict_from_files,
    _session_mtime_cutoff,
    _reviewer_session_metrics,
    _extract_terminating_cause,
    _extract_review_session_summary,
    REVIEW_SESSION_FAILED_HEADING,
    REVIEW_SESSION_SUMMARY_HEADING,
    body_has_crash_signature,
    is_extracted_verdict_source,
    provenance_caveat_for,
)

from .verdict_log_extraction import (  # noqa: F401  (deliberate re-export)
    _REVIEW_THROTTLE_TAIL_CHARS,
    _log_died_on_provider_error,
    _log_tail_throttled,
)

# LOAD-BEARING RE-EXPORT — NOT AN UNUSED IMPORT. Do not delete; the `noqa`
from .rework_prompts import (  # noqa: F401  (deliberate re-export)
    _EXTERNAL_FINDINGS_POINTER,
    _EXTERNAL_FINDINGS_SECTION_INTRO,
    _REQUIRED_CHANGES_TIER1_INTRO,
    _ROUND_COMPARE_KEYS,
    _existing_round_numbers,
    _finish_required_changes_section,
    _is_verdict_newer_than_brief,
    _next_round_number,
    _provenance_caveat_from_decision,
    _read_review_decision,
    _render_external_findings_section,
    _render_required_changes_section,
    _render_round_findings,
    _render_rework_prompt,
    _round_history_entries,
    _rework_prompt_search_dirs,
    _write_rework_prompt,
    _write_text_atomic,
)

# LOAD-BEARING RE-EXPORT — NOT AN UNUSED IMPORT. Do not delete; the `noqa`
from .ci_findings import (  # noqa: F401  (deliberate re-export)
    _ci_status_section,
    _collect_gate_exemption_section,
    _non_required_check_findings,
    _backlog_is_non_empty,
    _latest_non_empty_dispatch,
    _parse_iso_ts,
    check_dispatch_staleness,
    _annotation_to_required_change,
    _required_changes_from_checks,
)

# LOAD-BEARING RE-EXPORT — NOT AN UNUSED IMPORT. Do not delete; the `noqa`
from .backlog_reachability import (  # noqa: F401  (deliberate re-export)
    _MergedPRListOutcome,
    _get_open_blockers_for_issue,
    classify_backlog_reachability,
    compute_mention_coverage_map,
    fetch_merged_prs_fail_open,
    mention_scan_repo_context,
    resolve_dispatch_mention_coverage,
    scan_merged_pr_references,
)
from .blocker_cycles import (  # noqa: F401  (deliberate re-export; used by moved delegates via _wf.)
    detect_open_blocker_cycles,
)

from .operator_queue_impact import (  # noqa: F401  (deliberate re-export)
    LOW_RATE_REMINDER_HOURS,
    OperatorQueueImpact,
    age_bucket_label,
    compute_operator_queue_impact,
    operator_queue_impact_signature,
    should_fire_operator_queue_impact,
)

# LOAD-BEARING RE-EXPORT — NOT AN UNUSED IMPORT. Do not delete; the `noqa`
from .stalled_review_reap import (  # noqa: F401  (deliberate re-export)
    _remove_review_checkout_with_warning,
    _set_reviewer_quota_exhausted_with_backoff,
    _merge_on_write_save,
    _ThrottleClassification,
    _detect_and_handle_stalled_reviews,
    _reap_review_sidecar,
    _reap_completed_review_checkouts,
    _reap_orphaned_review_checkouts,
    _classify_review_dispatch_stalled_level,
    _append_sweep_events,
)
from .queue_sync_coverage import (  # noqa: F401  (deliberate re-export)
    _QUEUE_SYNC_RETRY_ATTEMPTS,
    _QUEUE_SYNC_RETRY_BACKOFF_SECONDS,
    _QUEUE_SYNC_RETRY_SLEEP,
    _QueueSyncCoverageResult,
    _fetch_commit_retrying,
    _fetch_compare_retrying,
    _queue_sync_merge_covered,
)


from .dead_worker_sweep.effects_sessions import (  # noqa: F401  (deliberate re-export)
    STARTUP_DEATH_THRESHOLD_SECONDS,
    _is_startup_death,
    _worker_death_bounded_runtime_seconds,
    _session_failed_relabeled_payload,
    _emit_session_failed_relabeled,
    _detect_stalled_sessions,
    _orphan_head_fingerprint,
    _ZERO_ARTIFACT_ESCALATION_THRESHOLD,
    _is_zero_artifact_dispatch_loop,
    _sweep_orphan_processes_for_dead_sessions,
    _log_worker_census,
    _issues_with_live_workers,
)
from .dead_worker_sweep.effects_rework import (  # noqa: F401  (deliberate re-export)
    _rework_pr_for_worker,
    _reap_restore_rework_requested,
    _is_pr_updated_at_older_than,
    _is_pre_review_rework_candidate,
    _route_dead_worker_to_pre_review_rework,
)
from .merge_path.rules import (  # noqa: F401  (deliberate re-export; used by moved rework routing via _wf.)
    REWORK_ALREADY_ROUTED_STATUSES as _REWORK_ALREADY_ROUTED_STATUSES,
)
from .merge_path.apply import run_merge_ready
from .merge_path.rules import (  # noqa: F401  (deliberate re-export)
    is_readiness_no_ci_stall as _is_readiness_no_ci_stall,
)
from .dead_worker_sweep.effects_pr import (  # noqa: F401  (deliberate re-export)
    _safe_repo_slug,
    _dispatching_repo_name,
    _open_salvage_pr,
    _salvage_already_landed,
    _attempt_salvage,
    _open_pr_for_orphaned_branch,
)
from .dead_worker_sweep import (  # noqa: F401  (deliberate re-export)
    classify_dead_sessions as _classify_dead_sessions_and_update_throttle_state,
    run_orphan_sweep as _detect_and_handle_orphaned_workers,
    run_stalled_sweep as _detect_and_handle_stalled_sessions,
)
from .iso_timestamp import parse_iso_timestamp as _parse_iso_timestamp
from .review_turn_cap import (  # noqa: F401  (deliberate re-export; reached via _wf. by orchestration/local_lanes.py and imported by tests)
    _max_touched_file_line_count,
    resolve_review_turn_cap,
    structure_turn_cap_multiplier,
)


def _diff_size_section(diff: str, threshold: int, diff_path: Path) -> str:
    if threshold <= 0:
        return ""
    total, files = _diff_file_summary(diff)
    if total <= threshold:
        return ""
    lines = [
        "",
        "## Large diff guidance",
        "",
        f"This diff has {total} changed lines across {len(files)} file(s). "
        f"Do **not** read the entire diff in one pass — it will waste your "
        f"token budget. Instead, read `$diff_path` file-by-file, starting "
        f"with the files that have the most changes.",
        "",
        "| File | + | - |",
        "|------|---|---|",
    ]
    for name, add, dele in sorted(files, key=lambda x: x[1] + x[2], reverse=True):
        lines.append(f"| `{name}` | +{add} | -{dele} |")
    lines.append("")
    return "\n".join(lines)


_PR_SLIM_FIELDS: frozenset[str] = frozenset(
    {
        "number",
        "title",
        "url",
        "body",
        "headRefOid",
        "baseRefName",
        "headRefName",
        "isDraft",
        "state",
        "labels",
        "author",
        "additions",
        "deletions",
        "mergeable",
        "mergeStateStatus",
        "isCrossRepository",
        "reviewDecision",
    }
)


def _slim_pr_json(pr: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in pr.items() if k in _PR_SLIM_FIELDS}


def _state_lock_busy_result(message: str, **extra: Any) -> _CommandResult:
    data: dict[str, Any] = {
        "pass_skipped": True,
        "reason": "state_lock_busy",
        "state_lock_busy": True,
    }
    data.update(extra)
    return _CommandResult(True, message, data)


def _truncate_reason(reason: str, max_len: int = 200) -> str:
    if len(reason) <= max_len:
        return reason
    return reason[: max_len - 3] + "..."


def _dispatch_failure_reason(result: SessionDispatchResult) -> str:
    if result.error:
        return result.error
    if result.failure_kind:
        return f"dispatch failed: {result.failure_kind}"
    return "dispatch failed"


def _recent_dispatch_failed_attempts(
    entry: dict[str, Any], now: datetime, window_minutes: int
) -> list[str]:
    attempts = entry.get("dispatch_failed_at") or []
    if not isinstance(attempts, (list, tuple)):
        return []
    window_start = now - timedelta(minutes=window_minutes)
    recent: list[str] = []
    for value in attempts:
        ts = _parse_iso_timestamp(value)
        if ts is not None and ts >= window_start:
            recent.append(value)
    return recent


DEFERRED_BY_CONCURRENCY_REASON_PREFIX = "deferred by concurrency cap"


def _build_failure_map(
    dispatch_results: Sequence[SessionDispatchResult],
    failed_issue_numbers: Iterable[int],
    deferred_by_concurrency: Iterable[int],
    limit: int,
    extra_failures: Mapping[int, str] | None = None,
) -> dict[int, str]:
    failures: dict[int, str] = {}
    for issue_number in deferred_by_concurrency:
        failures[issue_number] = _truncate_reason(
            f"{DEFERRED_BY_CONCURRENCY_REASON_PREFIX} (limit: {limit})"
        )
    for result in dispatch_results:
        if result.issue_number in failed_issue_numbers:
            failures[result.issue_number] = _truncate_reason(_dispatch_failure_reason(result))
    for issue_number, reason in (extra_failures or {}).items():
        failures[issue_number] = _truncate_reason(reason)
    return failures


def _guard_state_lock(func: Any) -> Any:
    @functools.wraps(func)
    def wrapper(self: Any, *args: Any, **kwargs: Any) -> _CommandResult:
        try:
            return func(self, *args, **kwargs)
        except StateLockBusy:
            return _state_lock_busy_result("state lock held, skipped")

    return wrapper


def _summary_is_vacuous(summary: str) -> bool:
    stripped = summary.strip()
    return not stripped or stripped == LEGACY_VACUOUS_SUMMARY


def _janitor_section(warnings: tuple[str, ...]) -> str:
    if not warnings:
        return ""
    lines = "\n".join(f"- {warning}" for warning in warnings)
    return (
        "\n## Janitor warnings (non-blocking)\n\n"
        f"{lines}\n\n"
        "These deterministic pre-checks passed the gate but deserve reviewer attention.\n"
    )


def render_test_adequacy_section(
    facts: TestAdequacyFacts | None, warnings: tuple[str, ...]
) -> str:
    if facts is None:
        return ""
    lines = [
        "## Test-adequacy facts (Tier 1, deterministic)",
        "",
        f"- Added product LOC: {facts.added_product_loc}",
        f"- Added test LOC: {facts.added_test_loc}",
        f"- Assertion-bearing added test lines: {facts.assertion_count}",
        f"- Test files changed: {facts.test_files_changed}",
    ]
    if facts.untested_product_files:
        lines.append("- Untested product files: " + ", ".join(facts.untested_product_files))
    if facts.exempt:
        lines.append(f'- Test-exempt claim: "{facts.exempt_reason}" (verify against the diff)')
    if warnings:
        lines.append("")
        lines.extend(f"- {warning}" for warning in warnings)
    lines.append("")
    return "\n".join(lines)


def render_test_adequacy_summary(verdict: TestAdequacyVerdict, exempt_marker: str) -> str:
    facts = verdict.facts
    untested_files = facts.untested_product_files
    added_loc = facts.added_product_loc

    file_list = "\n".join(f"  - {file}" for file in untested_files)

    return (
        f"Test adequacy check failed: {added_loc} lines of product code added "
        f"but no test files changed.\n\n"
        f"Untested product files:\n{file_list}\n\n"
        f"To exempt this PR from the test-adequacy gate, add a "
        f"'{exempt_marker} <reason>' trailer to a commit (an empty commit is fine: "
        f"`git commit --allow-empty` with the trailer as the last paragraph), "
        f"or add the line to the PR body, with a clear justification."
    )


def render_static_probe_section(verdict: StaticProbeVerdict | None) -> str:
    if verdict is None:
        return ""

    lines: list[str] = []
    if verdict.warnings:
        lines.extend(f"- {warning}" for warning in verdict.warnings)

    if verdict.branch_findings:
        if lines:
            lines.append("")
        lines.append("**Branch-coverage heuristic (W3):**")
        for finding in verdict.branch_findings:
            reason = (
                "no added test/assertion lines in this diff"
                if finding.reason == "no_test_adds"
                else f"branch:test-add ratio high ({finding.branch_adds}:{finding.test_adds})"
            )
            lines.append(f"- `{finding.filename}`: {finding.branch_adds} branch-adds, {reason}")

    if verdict.unwired_findings:
        if lines:
            lines.append("")
        lines.append("**Unwired-symbol probe (W20):**")
        for finding in verdict.unwired_findings:
            lines.append(
                f"- `{finding.symbol}` ({finding.kind}) in `{finding.filename}`: referenced "
                "only from tests/, no src/ caller found"
            )

    if not lines:
        return "Static probe: no findings.\n"

    return "\n".join(lines) + "\n"


def slugify(value: str, *, max_length: int = 48) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    slug = re.sub(r"-+", "-", slug)
    return slug[:max_length].rstrip("-") or "work"


_MAX_SKIPPED_WORKTREE_EXAMPLES = 20

_MAX_PREFETCH_WORKERS = 8


UNAUTHORIZED_MERGE_BASELINE_KEY = "unauthorized_merge_baseline"

UNAUTHORIZED_MERGE_ACK_KEY = "unauthorized_merge_acknowledged"

UNAUTHORIZED_MERGE_DETECTED_KEY = "unauthorized_merge_detected"


def _authorized_override_matches(decision: dict[str, Any], live_head_sha: str | None) -> bool:
    override = decision.get("authorized_override")
    if not isinstance(override, dict):
        return False
    authorized_sha = override.get("authorized_sha")
    reason = override.get("reason")
    return (
        isinstance(authorized_sha, str)
        and bool(authorized_sha)
        and authorized_sha == live_head_sha
        and isinstance(reason, str)
        and bool(reason.strip())
    )


_LOOP_ERROR_MAX_PRS = 20
_LOOP_ERROR_MAX_DETAILS = 5
_LOOP_ERROR_DETAIL_CHARS = 300

_REWORK_ISSUE_FETCH_SKIPPED_MAX_ISSUES = 20
_REWORK_ISSUE_FETCH_SKIPPED_REASON_CHARS = 300
_REWORK_ISSUE_FETCH_SKIPPED_MAX_REASONS = 5


def _build_rework_issue_fetch_skip_payload(
    failures: list[tuple[int, Exception]],
    *,
    max_issue_numbers: int = _REWORK_ISSUE_FETCH_SKIPPED_MAX_ISSUES,
    reason_chars: int = _REWORK_ISSUE_FETCH_SKIPPED_REASON_CHARS,
    max_reasons: int = _REWORK_ISSUE_FETCH_SKIPPED_MAX_REASONS,
) -> dict[str, Any]:
    if not failures:
        return {
            "issue_numbers": [],
            "issue_numbers_truncated": 0,
            "reason": "",
            "error_type": "",
            "reasons": [],
            "reasons_truncated": 0,
        }

    issue_numbers = sorted({issue for issue, _ in failures})
    representative = failures[0][1]
    reason = str(representative) or representative.__class__.__name__
    if len(reason) > reason_chars:
        reason = reason[: reason_chars - 3] + "..."

    seen: set[tuple[str, str]] = set()
    distinct: list[dict[str, Any]] = []
    for _, exc in failures:
        text = str(exc) or exc.__class__.__name__
        if len(text) > reason_chars:
            text = text[: reason_chars - 3] + "..."
        cls = exc.__class__.__name__
        key = (text, cls)
        if key in seen:
            continue
        seen.add(key)
        distinct.append({"reason": text, "error_type": cls})

    return {
        "issue_numbers": issue_numbers[:max_issue_numbers],
        "issue_numbers_truncated": max(0, len(issue_numbers) - max_issue_numbers),
        "reason": reason,
        "error_type": representative.__class__.__name__,
        "reasons": distinct[:max_reasons],
        "reasons_truncated": max(0, len(distinct) - max_reasons),
    }


def summarize_loop_errors(
    errors: list[dict[str, Any]],
    *,
    max_prs: int = _LOOP_ERROR_MAX_PRS,
    max_details: int = _LOOP_ERROR_MAX_DETAILS,
    detail_chars: int = _LOOP_ERROR_DETAIL_CHARS,
) -> dict[str, Any]:
    pr_numbers: list[int] = []
    for entry in errors:
        raw = entry.get("pr")
        if isinstance(raw, bool) or not isinstance(raw, int):
            continue
        if raw not in pr_numbers:
            pr_numbers.append(raw)

    details: list[str] = []
    for entry in errors[:max_details]:
        text = str(entry.get("error") or "")
        if len(text) > detail_chars:
            text = text[: detail_chars - 3] + "..."
        details.append(text)

    return {
        "error_prs": pr_numbers[:max_prs],
        "error_prs_truncated": max(0, len(pr_numbers) - max_prs),
        "error_details": details,
        "error_details_truncated": max(0, len(errors) - max_details),
    }


def _should_reprobe_foreign_marker(
    marker: dict[str, Any], now: datetime, reprobe_hours: int
) -> bool:
    if reprobe_hours <= 0:
        return False
    threshold = timedelta(hours=reprobe_hours)
    anchor = _parse_iso_timestamp(marker.get("last_reprobe_at"))
    if anchor is None:
        anchor = _parse_iso_timestamp(marker.get("detected_at"))
    if anchor is None:
        return True
    return (now - anchor) >= threshold


def _clear_foreign_issue_ref_marker(state_file: Path, pr_number: int) -> bool:
    with state_lock(state_file):
        state = load_state(state_file)
        pr_state = state["prs"].get(str(pr_number), {})
        if "foreign_issue_ref" not in pr_state:
            return False
        del pr_state["foreign_issue_ref"]
        state["prs"][str(pr_number)] = pr_state
        save_state(state_file, state)
    return True


def _touch_foreign_issue_ref_marker(state_file: Path, pr_number: int, issue_number: int) -> None:
    with state_lock(state_file):
        state = load_state(state_file)
        pr_state = state["prs"].get(str(pr_number), {})
        marker = pr_state.get("foreign_issue_ref") or {}
        if marker.get("issue") != issue_number:
            return
        ts = utc_now()
        pr_state["foreign_issue_ref"] = {
            **marker,
            "last_reprobe_at": ts,
        }
        state["prs"][str(pr_number)] = pr_state
        save_state(state_file, state)


_SINK_STATUSES: frozenset[str] = SINK_STATUSES

_infra_blocked_window: dict[str, dict[str, Any]] = {}


def sink_census(state: dict[str, Any]) -> set[int]:
    issues = state.get("issues", {})
    if not isinstance(issues, dict):
        return set()
    parked: set[int] = set()
    for num, entry in issues.items():
        if not isinstance(entry, dict):
            continue
        if entry.get("status") in _SINK_STATUSES and str(num).isdigit():
            parked.add(int(num))
    return parked


def is_operator_queue_issue(entry: dict[str, Any]) -> bool:
    return entry.get("status") == "escalated" and entry.get("reason_class") == "mechanical"


def operator_queue_depth(state: dict[str, Any]) -> set[int]:
    issues = state.get("issues", {})
    if not isinstance(issues, dict):
        return set()
    queued: set[int] = set()
    for num, entry in issues.items():
        if not isinstance(entry, dict):
            continue
        if is_operator_queue_issue(entry) and str(num).isdigit():
            queued.add(int(num))
    return queued


WORKER_PROMPT_KEYS: frozenset[str] = frozenset(
    {
        "issue_number",
        "issue_title",
        "issue_url",
        "issue_body",
        "issue_body_block",
        "issue_comments",
        "branch_name",
        "module_map",
        "attachment_budget",
        "targeted_test_command",
        "full_suite_command",
        "test_step_instruction",
        "test_execution_contract",
    }
)
REWORK_PROMPT_KEYS: frozenset[str] = frozenset(
    {
        "pr_number",
        "pr_title",
        "pr_url",
        "issue_number",
        "dispatch_note",
        "dispatch_note_block",
        "required_changes_section",
        "branch_name",
        "targeted_test_command",
        "full_suite_command",
        "test_step_instruction",
        "test_execution_contract",
    }
)

VERDICT_PROVENANCE_VALUES: frozenset[str] = frozenset(
    {
        "ci_gate_auto_reject",
        "test_adequacy_auto_reject",
        "fresh_llm_review",
        "stranded_reconciliation",
        "rescue_review",
        "operator_manual",
        "carried_forward",
    }
)

NO_OP_RESET_PROVENANCES: frozenset[str] = frozenset({"fresh_llm_review", "operator_manual"})


def check_prompt_template_drift(
    config: OrchestratorConfig, *, search_dirs: Sequence[Path] = ()
) -> list[PromptTemplateError]:
    pairs: list[tuple[str, frozenset[str]]] = [
        (config.dispatch.worker_template, WORKER_PROMPT_KEYS),
        (config.dispatch.rework_template, REWORK_PROMPT_KEYS),
        (config.api_worker.worker_template, WORKER_PROMPT_KEYS),
        (config.api_worker.rework_template, REWORK_PROMPT_KEYS),
    ]
    errors: list[PromptTemplateError] = []
    seen: set[str] = set()
    for template_name, keys in pairs:
        if template_name in seen:
            continue
        seen.add(template_name)
        resolved = resolve_template(template_name, search_dirs)
        if not resolved.is_file():
            continue
        missing: set[str] = set()
        for variants in ((), *((name,) for name in section_variant_names(search_dirs))):
            missing |= unsupplied_placeholders(
                template_name, keys, search_dirs=search_dirs, variants=variants
            )
        if missing:
            errors.append(PromptTemplateError(resolved, missing))
    return errors


ORCHESTRATOR_COMMENT_MARKER = "<!-- charlie-work:orchestrator-generated -->"
"""Provenance marker stamped into every PR comment the orchestrator writes.

Issue #950's external-findings ingestion cannot use author identity to tell its
own output apart from a human's: the orchestrator authenticates with a *user*
token, so ``gh api user`` reports ``type=User`` and its comments are
indistinguishable from genuine review comments by the same person. Filtering on
the login would suppress exactly the human findings the feature exists to
capture.

So provenance travels in the body instead. ``_comment_pr`` stamps this marker;
``_is_orchestrator_comment`` skips anything carrying it. An HTML comment is
invisible in rendered markdown, so the posted comment is unchanged for readers.

Note this covers only comments written by *this* process. A worker's own rework
reply is machine-generated too and is not stamped here -- it is excluded from
ingestion by a *temporal* cutoff instead (issue #998): ``_collect_external_findings``
drops any comment posted after the reviewed head commit's committer date, and a
worker's reply is by construction posted after the rework commit it describes.
"""


def _is_orchestrator_comment(item: dict[str, Any]) -> bool:
    body = item.get("body")
    return isinstance(body, str) and body.lstrip().startswith(ORCHESTRATOR_COMMENT_MARKER)


def _is_bot_comment(item: dict[str, Any]) -> bool:
    user = item.get("user")
    if isinstance(user, dict) and user.get("type") == "Bot":
        return True
    author = item.get("author")
    if isinstance(author, dict):
        if author.get("type") == "Bot" or author.get("is_bot") is True:
            return True
    return False


def _gh_api_list(gh: GitHubLike, path: str) -> list[dict[str, Any]]:
    result = gh.run(
        ["api", "--paginate", path],
        json_output=True,
        allow_failure=True,
    )
    if isinstance(result, GitHubRunResult):
        if not result.ok or not isinstance(result.value, list):
            return []
        return result.value
    if isinstance(result, list):
        return [item for item in result if isinstance(item, dict)]
    return []


def _actions_job_log_text(gh: GitHubLike, job_id: int) -> str | None:
    return gh.actions_job_log(job_id)


def _commit_timestamp(gh: GitHubLike, sha: str | None) -> str | None:
    if not sha:
        return None
    result = gh.commit(sha)
    value = result.value if isinstance(result, GitHubRunResult) and result.ok else None
    if not isinstance(value, dict):
        return None
    commit = value.get("commit")
    if not isinstance(commit, dict):
        return None
    committer = commit.get("committer")
    if isinstance(committer, dict):
        date = committer.get("date")
        if isinstance(date, str) and date:
            return date
    author = commit.get("author")
    if isinstance(author, dict):
        date = author.get("date")
        if isinstance(date, str) and date:
            return date
    return None


def _collect_external_findings(
    gh: GitHubLike,
    pr_number: int,
    *,
    since: str | None = None,
    before: str | None = None,
) -> list[str]:
    bodies: list[str] = []
    owner_repo = "{owner}/{repo}"

    surfaces = (
        f"repos/{owner_repo}/issues/{pr_number}/comments",
        f"repos/{owner_repo}/pulls/{pr_number}/reviews",
        f"repos/{owner_repo}/pulls/{pr_number}/comments",
    )

    since_dt = _parse_iso_timestamp(since) if since else None
    before_dt = _parse_iso_timestamp(before) if before else None

    for path in surfaces:
        for item in _gh_api_list(gh, path):
            if _is_bot_comment(item) or _is_orchestrator_comment(item):
                continue
            item_dt = _parse_iso_timestamp(item.get("created_at") or item.get("submitted_at"))
            if item_dt is not None:
                if since_dt is not None and item_dt <= since_dt:
                    continue
                if before_dt is not None and item_dt > before_dt:
                    continue
            body_value = item.get("body")
            if not isinstance(body_value, str):
                continue
            body = body_value.strip()
            if body and not body_has_crash_signature(body):
                bodies.append(body)

    return list(dict.fromkeys(bodies))


_EVENT_TEXT_MAX_BYTES = 16 * 1024
_EVENT_TRUNCATE_MARKER = "...truncated"


def _truncate_for_event(text: str, max_bytes: int = _EVENT_TEXT_MAX_BYTES) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    marker_bytes = _EVENT_TRUNCATE_MARKER.encode("utf-8")
    keep = max(0, max_bytes - len(marker_bytes))
    return encoded[:keep].decode("utf-8", errors="ignore") + _EVENT_TRUNCATE_MARKER


def _format_stale_base_alarm_message(pr_number: int, attempts: int, reason: str) -> str:
    pass_str = "pass" if attempts == 1 else "passes"
    if reason == "base_stale":
        detail = "base is stale"
    elif reason == "compare_unavailable":
        detail = "base freshness comparison unavailable"
    else:
        detail = f"base is not current (reason: {reason})"
    return f"PR #{pr_number} approved but {detail} for {attempts} consecutive {pass_str}"


def _is_rerun_already_running_error(error: str) -> bool:
    return _refusal.is_rerun_already_running(error)


def _try_reap_blocked_foreign_writer(
    failed_result: Any,
    config: OrchestratorConfig,
    state_file: Path,
    issue_number: int,
    sessions_dir: Path,
) -> bool:
    if failed_result is None:
        return False
    failure_kind = getattr(failed_result, "failure_kind", None)
    if failure_kind != "worktree_foreign_writer":
        return False
    worktree_path_str = getattr(failed_result, "worktree_path", None)
    if not worktree_path_str:
        return False
    worktree_path = Path(worktree_path_str)
    marker = read_worktree_marker(worktree_path)
    if marker is None:
        return False
    return _reap_idle_foreign_writer(
        worktree_path,
        marker,
        config,
        sessions_dir,
        state_file=state_file,
        issue_number=issue_number,
    )


def _has_other_open_pr(
    state: dict[str, Any], issue_number: int | None, exclude_pr_number: int | None
) -> bool:
    if issue_number is None:
        return False
    for k, v in state.get("prs", {}).items():
        if not isinstance(v, dict) or not k.isdigit():
            continue
        if v.get("issue_number") != issue_number:
            continue
        if exclude_pr_number is not None and int(k) == exclude_pr_number:
            continue
        if v.get("status") not in ("merged", "closed"):
            return True
    return False


class OrchestratorApp:
    def __init__(
        self,
        repo_root: Path,
        paths: RuntimePaths,
        config: OrchestratorConfig,
        gh: GitHubLike,
        *,
        dry_run: bool = False,
        fleet_dir_override: str | None = None,
        host: HostPorts | None = None,
        ignore_pause: bool = False,
    ):
        self._host = host
        self.ignore_pause = ignore_pause
        self.repo_root = repo_root
        self.paths = paths
        self.config = config
        self._layout = resolved_layout(config, repo_root)
        self.gh = gh
        self.dry_run = dry_run
        self.write_gate = WriteGate(
            dry_run=self.dry_run, state_path=self.paths.state_file, repo=self.repo_root.name
        )
        self.fleet_dir_override = fleet_dir_override
        markdown_guard.bind_state_path(self.paths.state_file, self.repo_root.name)
        self._preflight_config_mtimes: dict[str, float] = {}
        _state.EVENT_RING_SIZE = config.runtime.event_ring_size
        self.prompt_dirs: tuple[Path, ...] = prompt_override_dirs(config, repo_root)
        self.paths.ensure()

        drift_errors = check_prompt_template_drift(self.config, search_dirs=self.prompt_dirs)
        if drift_errors:
            raise PromptOverrideDriftError(drift_errors)

        if isinstance(self.gh, GitHub):
            self.gh.validate_field_lists()

    @property
    def host(self) -> HostPorts:
        return self._host if self._host is not None else _host_current()

    @_guard_state_lock
    def status(self, *, use_cache: bool = True) -> _CommandResult:
        if use_cache and (cached := status_snapshot.read_status_snapshot(self)) is not None:
            return cached
        issues = self.gh.issue_list(self.config.labels.ready)
        foreman_prefix = self.config.labels.foreman_prefix
        foreman_owned: list[dict[str, Any]] = []
        if foreman_prefix:
            ready_numbers = {issue.get("number") for issue in issues}
            foreman_owned = [
                issue
                for issue in self.gh.issue_list()
                if issue.get("number") not in ready_numbers
                and any(name.startswith(foreman_prefix) for name in label_names(issue))
            ]
        prs = self.gh.pr_list()
        state = load_state_locked(self.paths.state_file)
        operator_claimed = operator_claimed_issues(state)
        stale_claims = stale_operator_claims(state)
        active_issues = [
            issue for issue in issues if label_names(issue) & self.config.labels.active
        ]
        available_issues = [
            issue for issue in issues if self._is_dispatchable(issue, operator_claimed)
        ]

        self._prefetch_blocker_data(issues + foreman_owned)

        truly_available, blocked_issues, _open_blockers_by_issue = self._filter_blocked_issues(
            available_issues
        )

        sessions_dir = self._layout.sessions_dir
        stalled_entries = _detect_stalled_sessions(sessions_dir, self.config)

        from .worker import classify_worker_health, iter_workers, real_activity_probe_for

        worker_views = list(iter_workers(sessions_dir))
        now = self.host.clock.now()
        workers = []
        for view in worker_views:
            if not view.is_alive():
                continue
            probe = real_activity_probe_for(view, self.config, now)
            workers.append(
                self._summarize_worker(
                    view,
                    classify_worker_health(view, self.config, now, probe),
                    probe=probe,
                )
            )

        runners_data = None
        if self.config.runner_scaling.enabled:
            from ci_fleet.charlie_work_adapter import format_runner_pool_state, observe_runner_pool

            try:
                pool_state = observe_runner_pool(
                    self.gh.ci_fleet_client(), self.config.runner_scaling, dry_run=self.gh.dry_run
                )
                runners_data = format_runner_pool_state(pool_state)
            except Exception:
                runners_data = None

        branch_validator = self._make_branch_issue_validator()
        linked_prs = [
            self._summarize_pr(pr)
            for pr in prs
            if linked_issue_number(
                pr,
                is_cross_repository=pr.get("isCrossRepository"),
                branch_prefix=self.config.dispatch.branch_prefix,
                branch_issue_validator=branch_validator,
            )
            is not None
        ]
        unlinked_prs = summarize_unlinked_prs(
            prs,
            state.get("prs", {}),
            branch_prefix=self.config.dispatch.branch_prefix,
            now=now,
            branch_issue_validator=branch_validator,
        )
        data = {
            "ready_issue_count": len(issues),
            "available_issue_count": len(truly_available),
            "active_issue_count": len(active_issues),
            "open_linked_pr_count": len(linked_prs),
            "state_file": str(self.paths.state_file),
            "auto_merge_enabled": self.config.auto_merge.enabled,
            "issues": [self._summarize_issue(issue) for issue in issues + foreman_owned],
            "prs": linked_prs,
            "unlinked_prs": unlinked_prs,
            "unlinked_pr_count": len(unlinked_prs),
            "last_generated_at": state.get("generated_at"),
            "blocked": [
                {"issue": issue_number, "blockers": blockers}
                for issue_number, blockers in sorted(blocked_issues.items())
            ],
            "stalled": stalled_entries,
            "workers": workers,
            "operator_claimed": sorted(operator_claimed),
            "stale_claims": sorted(stale_claims),
            "backlog_reachability": classify_backlog_reachability(
                self.gh,
                self.config,
                operator_claimed,
                ready_open_count=len(issues),
                mention_covered=compute_mention_coverage_map(
                    issues,
                    fetch_merged_prs_fail_open(self.gh),
                    self,
                ),
            ),
            "snapshot_written_at": None,
            "cache_age_seconds": None,
        }

        if runners_data is not None:
            data["runners"] = runners_data

        return _CommandResult(True, "status complete", data)

    @_guard_state_lock
    def review(
        self,
        pr_number: int,
        *,
        force: bool = False,
    ) -> _CommandResult:
        pr = self.gh.pr_view(pr_number)
        if not pr:
            return _CommandResult(False, f"PR #{pr_number} was not found", {})
        issue_number = linked_issue_number(
            pr,
            is_cross_repository=pr.get("isCrossRepository"),
            branch_prefix=self.config.dispatch.branch_prefix,
            branch_issue_validator=self._make_branch_issue_validator(),
        )

        if issue_number is not None and not pr_fleet_owned(
            self.gh,
            self.config,
            pr,
            issue_number,
            load_state_locked(self.paths.state_file),
        ):
            if not self.dry_run:
                log_event(
                    self.paths.state_file,
                    # event-consumer: audit-only -- operator-visible refusal; the
                    "review_refused_not_fleet_owned",
                    {"pr_number": pr_number, "issue_number": issue_number},
                    repo=self.repo_root.name,
                )
            return _CommandResult(
                False,
                f"PR #{pr_number} is not fleet-owned (issue #{issue_number} was never "
                "dispatched, is not automated-ready, and the PR is off the dispatch "
                "branch namespace); review refused",
                {"pr": pr_number, "issue": issue_number, "not_fleet_owned": True},
            )

        if self.dry_run:
            return _CommandResult(
                True,
                f"dry-run: would generate review packet for PR #{pr_number}",
                {
                    "pr": pr_number,
                    "issue": issue_number,
                    "dry_run": True,
                    "checks_unavailable": False,
                },
            )

        state = load_state_locked(self.paths.state_file)
        pr_state = state.get("prs", {}).get(str(pr_number), {})
        issue_state = (
            state.get("issues", {}).get(str(issue_number), {})
            if issue_number is not None
            else None
        )
        pr_escalated, issue_escalated = _escalation_flags(pr_state, issue_state)
        if pr_escalated or issue_escalated:
            reason = (
                f"issue #{issue_number} is escalated; review skipped"
                if issue_number is not None and issue_escalated
                else f"PR #{pr_number} is escalated; review skipped"
            )
            escalated_checks = self.gh.pr_checks(pr_number)
            escalated_diff = self.gh.pr_diff(pr_number)
            escalated_verdict = None
            known_ci_run_never_created_head = None
            escalated_decision = self._review_decision(pr_number)
            escalated_pr_commits = (
                self.gh.pr_commits(pr_number)
                if no_op_escape_needs_pr_commits(
                    self.config.test_adequacy, escalated_decision, pr.get("headRefOid")
                )
                else None
            )
            with state_lock(self.paths.state_file):
                fresh_state = load_state(self.paths.state_file)
                existing_pr_state = fresh_state["prs"].get(str(pr_number))
                if existing_pr_state is not None:
                    known_ci_run_never_created_head = existing_pr_state.get(
                        "ci_run_never_created_head"
                    )
                    escalated_verdict = run_janitor(
                        pr,
                        escalated_checks,
                        self.config,
                        pr_state=existing_pr_state,
                        repo_root=self.repo_root,
                        pr_diff=escalated_diff,
                        review_decision=escalated_decision,
                        pr_commits=escalated_pr_commits,
                    )
                    failures_changed = existing_pr_state.get("janitor_failures") != list(
                        escalated_verdict.failures
                    )
                    fresh_state["prs"][str(pr_number)] = {
                        **existing_pr_state,
                        "janitor_ok": escalated_verdict.ok,
                        "janitor_failures": list(escalated_verdict.failures),
                        "is_missing_checks_only_block": escalated_verdict.is_missing_checks_only_block,
                    }
                    if failures_changed:
                        fresh_state = self._record_event(
                            fresh_state,
                            "janitor_gate",
                            {
                                "pr_number": pr_number,
                                "failures": list(escalated_verdict.failures),
                                "escalated": True,
                            },
                        )
                    save_state(self.paths.state_file, fresh_state)

            ci_run_never_created_head_sha = None
            if escalated_verdict is not None:
                ci_run_never_created_head_sha = self._detect_ci_run_never_created(
                    pr,
                    escalated_verdict,
                    known_head=known_ci_run_never_created_head,
                )
            if ci_run_never_created_head_sha is not None and escalated_verdict is not None:
                with state_lock(self.paths.state_file):
                    fresh_state = load_state(self.paths.state_file)
                    existing_pr_state = fresh_state["prs"].get(str(pr_number))
                    if existing_pr_state is not None and (
                        existing_pr_state.get("ci_run_never_created_head")
                        != ci_run_never_created_head_sha
                    ):
                        fresh_state["prs"][str(pr_number)] = {
                            **existing_pr_state,
                            "ci_run_never_created_head": ci_run_never_created_head_sha,
                        }
                        fresh_state = self._record_event(
                            fresh_state,
                            "ci_run_never_created",
                            {
                                "pr_number": pr_number,
                                "issue_number": issue_number,
                                "head_sha": ci_run_never_created_head_sha,
                                "branch": pr.get("headRefName"),
                                "missing_checks": list(escalated_verdict.missing_required_checks),
                                "escalated": True,
                            },
                        )
                        save_state(self.paths.state_file, fresh_state)

            if issue_number is not None and escalated_verdict is not None:
                is_merge_conflict_block = str(
                    pr.get("mergeable") or ""
                ).upper() == "CONFLICTING" or (
                    str(pr.get("mergeStateStatus") or "").upper() == "DIRTY"
                )
                escalated_stale_ci = False
                if (
                    escalated_verdict.is_no_op_rework
                    and not escalated_verdict.failed_required_checks
                ):
                    required = self.config.auto_merge.required_checks
                    escalated_stale_ci = (
                        bool(required)
                        and escalated_checks is not None
                        and is_stale_ci_verdict(
                            self._review_decision(pr_number),
                            summarize_checks(escalated_checks, required),
                        )
                    )
                is_no_op_rework_block = (
                    escalated_verdict.is_no_op_rework
                    and not escalated_verdict.failed_required_checks
                    and not escalated_stale_ci
                )
                if is_merge_conflict_block or is_no_op_rework_block:
                    if is_merge_conflict_block:
                        routed = self._route_janitor_gate_failure_to_rework(
                            pr,
                            issue_number,
                            attempts_key="conflict_rework_attempts",
                            max_attempts=self.config.review.max_conflict_rework_attempts,
                            reason="merge_conflict",
                            router=self._request_merge_conflict_rework,
                        )
                    else:
                        routed = self._route_janitor_gate_failure_to_rework(
                            pr,
                            issue_number,
                            attempts_key="no_op_rework_attempts",
                            max_attempts=self.config.review.max_no_op_rework_attempts,
                            reason="no_op_rework",
                            router=self._request_no_op_rework_repair,
                        )
                    if routed is not None:
                        return routed

            return _CommandResult(
                True,
                reason,
                {
                    "pr": pr_number,
                    "issue": issue_number,
                    "pass_skipped": True,
                    "checks_unavailable": escalated_checks is None,
                },
            )

        issue = self.gh.issue_view(issue_number) if issue_number is not None else {}
        checks = self.gh.pr_checks(pr_number)
        checks_unavailable = checks is None
        if not checks_unavailable:
            checks = self._enrich_checks_infra_blocked(
                checks, self.config.auto_merge.required_checks
            )
            checks = self._enrich_checks_run_ids(checks, self.config.auto_merge.required_checks)

        pr_state = None
        if str(pr_number) in state.get("prs", {}):
            with state_lock(self.paths.state_file):
                state = load_state(self.paths.state_file)
                pr_state = state["prs"].get(str(pr_number), {})

        collect_gate_exemption = prepare_collect_gate_exemption_rerun(
            config=self.config,
            state_file=self.paths.state_file,
            write_gate=self.write_gate,
            gh=self.gh,
            pr=pr,
            pr_number=pr_number,
            issue_number=issue_number,
            checks=checks,
            pr_state=pr_state,
            now=self.host.clock.now(),
        )
        janitor_config = self.config
        if collect_gate_exemption.checks is not None:
            checks = collect_gate_exemption.checks
        if collect_gate_exemption.janitor_config is not None:
            janitor_config = collect_gate_exemption.janitor_config

        diff = self.gh.pr_diff(pr_number)

        _hm_issue_labels: set[str] | None = None
        if self.config.dispatch.human_merge_labels:
            _hm_issue_num = linked_issue_number(
                pr,
                is_cross_repository=pr.get("isCrossRepository"),
                branch_prefix=self.config.dispatch.branch_prefix,
            )
            if _hm_issue_num is not None:
                try:
                    _hm_issue_labels = label_names(self.gh.issue_view(_hm_issue_num))
                except (GitHubError, ValueError):
                    _hm_issue_labels = None
        gate_decision = self._review_decision(pr_number)
        pr_commits = (
            self.gh.pr_commits(pr_number)
            if no_op_escape_needs_pr_commits(
                self.config.test_adequacy, gate_decision, pr.get("headRefOid")
            )
            else None
        )
        verdict = run_janitor(
            pr,
            checks,
            janitor_config,
            pr_state=pr_state,
            repo_root=self.repo_root,
            pr_diff=diff,
            review_decision=gate_decision,
            issue_labels=_hm_issue_labels,
            pr_commits=pr_commits,
        )

        if collect_gate_exemption.suppress_check and verdict.ok:
            data = {
                "pr": pr_number,
                "issue": issue_number,
                "run_id": collect_gate_exemption.run_id,
                "checks_unavailable": checks is None,
            }
            if collect_gate_exemption.triggered:
                data["collect_gate_exemption_rerun"] = True
                message = (
                    f"Collect-only gate failure on PR #{pr_number} is stale under the "
                    f"exemption label; re-run requested for run "
                    f"{collect_gate_exemption.run_id} (deferring to next pass)"
                )
            else:
                data["collect_gate_exemption_rerun_in_progress"] = True
                message = (
                    f"Collect-only gate exemption re-run for PR #{pr_number} is still in progress"
                )
            return _CommandResult(False, message, data)

        if verdict.ok and verdict.no_op_check_skipped_stale_ci and not self.dry_run:
            gate_pass_head = str(pr.get("headRefOid") or "") or None
            with state_lock(self.paths.state_file):
                state = load_state(self.paths.state_file)
                existing_pr_state = state["prs"].get(str(pr_number), {})
                if existing_pr_state.get("stale_ci_gate_pass_head") != gate_pass_head:
                    state["prs"][str(pr_number)] = {
                        **existing_pr_state,
                        "stale_ci_gate_pass_head": gate_pass_head,
                    }
                    state = self._record_event(
                        state,
                        "stale_ci_verdict_gate_pass",
                        {"pr_number": pr_number, "head_sha": gate_pass_head},
                    )
                    save_state(self.paths.state_file, state)

        merge_hold = self.config.labels.merge_hold in label_names(pr)
        merge_hold_check_unavailable = False
        if not merge_hold and issue_number is not None:
            if not isinstance(issue, dict) or "labels" not in issue:
                merge_hold_check_unavailable = True
            else:
                merge_hold = self.config.labels.merge_hold in label_names(issue)
        draft_hold_reason = (
            ("operator_merge_hold" if merge_hold else "merge_hold_check_unavailable")
            if verdict.is_draft_only_block and (merge_hold or merge_hold_check_unavailable)
            else None
        )
        with state_lock(self.paths.state_file):
            state = load_state(self.paths.state_file)
            existing_pr_state = state["prs"].get(str(pr_number), {})
            draft_hold_reason_changed = (
                existing_pr_state.get("draft_ready_held_reason") != draft_hold_reason
            )
            if draft_hold_reason_changed:
                state["prs"][str(pr_number)] = {
                    **existing_pr_state,
                    "draft_ready_held_reason": draft_hold_reason,
                }
                save_state(self.paths.state_file, state)

        if not verdict.ok:
            if str(pr.get("state") or "").upper() == "CLOSED":
                with state_lock(self.paths.state_file):
                    state = load_state(self.paths.state_file)
                    existing_pr_state = state["prs"].get(str(pr_number), {})
                    if existing_pr_state.get("status") != "closed":
                        state["prs"][str(pr_number)] = {
                            **without_review_dispatch_claim(existing_pr_state),
                            "number": pr_number,
                            "issue_number": issue_number,
                            "status": "closed",
                        }
                        state = self._record_event(
                            state,
                            "closed_unmerged_pr_state_converged",
                            {"pr_number": pr_number, "issue_number": issue_number},
                        )
                        save_state(self.paths.state_file, state)
                return _CommandResult(
                    True,
                    f"PR #{pr_number} is CLOSED (unmerged) on GitHub; "
                    f"converged state status to 'closed'",
                    {
                        "pr": pr_number,
                        "issue": issue_number,
                        "closed_unmerged_converged": True,
                    },
                )

            if verdict.is_draft_only_block:
                if draft_hold_reason is not None:
                    with state_lock(self.paths.state_file):
                        state = load_state(self.paths.state_file)
                        existing_pr_state = state["prs"].get(str(pr_number), {})
                        state["prs"][str(pr_number)] = {
                            **existing_pr_state,
                            "number": pr_number,
                            "issue_number": issue_number,
                            "status": "janitor_blocked",
                            "janitor_ok": False,
                            "janitor_failures": list(verdict.failures),
                            "is_missing_checks_only_block": verdict.is_missing_checks_only_block,
                        }
                        if draft_hold_reason_changed:
                            state = self._record_event(
                                state,
                                "draft_pr_ready_held",
                                {
                                    "pr_number": pr_number,
                                    "issue_number": issue_number,
                                    "reason": draft_hold_reason,
                                },
                            )
                        save_state(self.paths.state_file, state)
                    return _CommandResult(
                        False,
                        f"PR #{pr_number} is a draft; auto-ready held ({draft_hold_reason})",
                        {
                            "pr": pr_number,
                            "issue": issue_number,
                            "draft_ready_held": True,
                            "draft_ready_held_reason": draft_hold_reason,
                            "checks_unavailable": checks is None,
                        },
                    )

                ready_result = self.gh.pr_ready(pr_number)
                if ready_result.ok:
                    log_event(
                        self.paths.state_file,
                        "draft_pr_ready_triggered",
                        {
                            "pr_number": pr_number,
                            "issue_number": issue_number,
                            "head_sha": pr.get("headRefOid"),
                        },
                        repo=self.repo_root.name,
                    )
                    return _CommandResult(
                        False,
                        f"PR #{pr_number} was a draft; marked ready for review "
                        "(deferring to next pass)",
                        {
                            "pr": pr_number,
                            "issue": issue_number,
                            "draft_readied": True,
                            "checks_unavailable": checks is None,
                        },
                    )
                draft_ready_error = (
                    ready_result.error or f"gh pr ready exited {ready_result.returncode}"
                )
                with state_lock(self.paths.state_file):
                    state = load_state(self.paths.state_file)
                    existing_pr_state = state["prs"].get(str(pr_number), {})
                    error_changed = existing_pr_state.get("draft_ready_error") != draft_ready_error
                    state["prs"][str(pr_number)] = {
                        **existing_pr_state,
                        "number": pr_number,
                        "issue_number": issue_number,
                        "status": "janitor_blocked",
                        "janitor_ok": False,
                        "janitor_failures": list(verdict.failures),
                        "draft_ready_error": draft_ready_error,
                        "is_missing_checks_only_block": verdict.is_missing_checks_only_block,
                    }
                    if error_changed:
                        state = append_event(
                            state,
                            "draft_pr_ready_failed",
                            {
                                "pr_number": pr_number,
                                "issue_number": issue_number,
                                "error": draft_ready_error,
                            },
                            state_path=self.paths.state_file,
                        )
                    save_state(self.paths.state_file, state)
                return _CommandResult(
                    False,
                    f"PR #{pr_number} is a draft and `gh pr ready` failed: {draft_ready_error}",
                    {
                        "pr": pr_number,
                        "issue": issue_number,
                        "draft_ready_failed": True,
                        "checks_unavailable": checks is None,
                    },
                )

            autofixed = autofix_body_closing_kw(self, pr, issue_number, verdict, checks)
            if autofixed is not None:
                return autofixed
            parked = park_operator_gated_review(
                config=self.config,
                state_file=self.paths.state_file,
                write_gate=self.write_gate,
                gh=self.gh,
                pr=pr,
                pr_number=pr_number,
                issue=issue,
                issue_number=issue_number,
                verdict=verdict,
            )
            if parked is not None:
                return _CommandResult(False, parked.message, parked.data)
            if verdict.rerun_run_ids:
                rerun_errors: list[str] = []
                triggered_run_ids: list[int] = []
                for run_id in verdict.rerun_run_ids:
                    result = self.gh.workflow_run_command(run_id, "rerun_failed")
                    if result.ok:
                        triggered_run_ids.append(run_id)
                    else:
                        rerun_errors.append(
                            result.error or f"gh run rerun {run_id} exited {result.returncode}"
                        )

                if triggered_run_ids and not rerun_errors:
                    with state_lock(self.paths.state_file):
                        state = load_state(self.paths.state_file)
                        state["prs"][str(pr_number)] = {
                            **state["prs"].get(str(pr_number), {}),
                            "number": pr_number,
                            "issue_number": issue_number,
                            "check_rerun_attempts": verdict.check_rerun_attempts,
                        }
                        state = append_event(
                            state,
                            # event-consumer: audit-only -- records a successfully-triggered
                            "flake_rerun_triggered",
                            {
                                "pr_number": pr_number,
                                "run_ids": triggered_run_ids,
                                "head_sha": pr.get("headRefOid"),
                            },
                            state_path=self.paths.state_file,
                        )
                        save_state(self.paths.state_file, state)
                    return _CommandResult(
                        False,
                        f"flake rerun triggered for PR #{pr_number}: run(s) "
                        + ", ".join(str(rid) for rid in triggered_run_ids),
                        {
                            "pr": pr_number,
                            "issue": issue_number,
                            "rerun_run_ids": triggered_run_ids,
                            "checks_unavailable": checks is None,
                        },
                    )

                with state_lock(self.paths.state_file):
                    state = load_state(self.paths.state_file)
                    state = append_event(
                        state,
                        "flake_rerun_failed",
                        {
                            "pr_number": pr_number,
                            "run_ids": list(verdict.rerun_run_ids),
                            "errors": rerun_errors,
                        },
                        state_path=self.paths.state_file,
                    )
                    save_state(self.paths.state_file, state)

                if (
                    not triggered_run_ids
                    and rerun_errors
                    and all(_is_rerun_already_running_error(e) for e in rerun_errors)
                ):
                    return _CommandResult(
                        False,
                        f"flake rerun for PR #{pr_number} refused: "
                        + "workflow run(s) still in progress",
                        {
                            "pr": pr_number,
                            "issue": issue_number,
                            "rerun_run_ids": list(verdict.rerun_run_ids),
                            "rerun_errors": rerun_errors,
                            "already_running": True,
                            "checks_unavailable": checks is None,
                        },
                    )

            infra_remediation = self._drive_infra_rerun_or_escalate(
                pr_number,
                issue_number,
                head_sha=pr.get("headRefOid"),
                rerun_run_ids=verdict.infra_rerun_run_ids,
                infra_rerun_attempts=verdict.infra_rerun_attempts,
                definitive_failed=verdict.infra_definitive_failed,
                escalate_exhausted=verdict.is_infra_failure_block,
                ok=False,
                extra_data={"checks_unavailable": checks is None},
            )
            if infra_remediation is not None:
                return infra_remediation

            if verdict.is_infra_blocked_block:
                log_event(
                    self.paths.state_file,
                    "check_infra_blocked",
                    {
                        "pr_number": pr_number,
                        "issue_number": issue_number,
                        "checks": list(verdict.infra_blocked_checks),
                    },
                    repo=self.repo_root.name,
                    level="warning",
                )
                cfg = self.config.auto_merge.infra_blocked
                repo_key = str(self.repo_root)
                window = _infra_blocked_window.setdefault(
                    repo_key,
                    {
                        "consecutive_passes": 0,
                        "last_escalation": None,
                        "last_pass_cid": None,
                    },
                )
                cid = current_correlation_id()
                if cid is None or window.get("last_pass_cid") != cid:
                    window["consecutive_passes"] = window.get("consecutive_passes", 0) + 1
                    window["last_pass_cid"] = cid
                last_esc = window.get("last_escalation")
                now_dt = self.host.clock.now()
                should_escalate = window["consecutive_passes"] >= cfg.persistence_passes
                if should_escalate and (
                    last_esc is None
                    or (now_dt - last_esc).total_seconds() >= cfg.escalation_window_minutes * 60
                ):
                    log_event(
                        self.paths.state_file,
                        "infra_blocked_escalated",
                        {
                            "consecutive_passes": window["consecutive_passes"],
                            "persistence_passes": cfg.persistence_passes,
                            "window_minutes": cfg.escalation_window_minutes,
                        },
                        repo=self.repo_root.name,
                        level="error",
                    )
                    window["last_escalation"] = now_dt
                return _CommandResult(
                    False,
                    f"PR #{pr_number} infra-blocked (billing/runner outage): "
                    + ", ".join(verdict.infra_blocked_checks),
                    {
                        "infra_blocked": True,
                        "checks": list(verdict.infra_blocked_checks),
                        "checks_unavailable": False,
                    },
                )

            if issue_number is not None and verdict.is_check_failure_block:
                transition(
                    self.gh,
                    self.config.labels,
                    issue_number,
                    "review_started",
                    state_path=self.paths.state_file,
                    repo=self.repo_root.name,
                    pr_number=pr_number,
                )
                summary = f"CI failed on {', '.join(verdict.failed_required_checks)}; push a fix"
                required_changes = _required_changes_from_checks(
                    checks, verdict.failed_required_checks, self.gh.check_run_annotations
                )
                log_event(
                    self.paths.state_file,
                    "review_dispatch_skipped_ci_red",
                    {
                        "pr_number": pr_number,
                        "issue_number": issue_number,
                        "failed_required_checks": list(verdict.failed_required_checks),
                        "co_occurring_failures": [],
                        "co_occurring": False,
                    },
                    repo=self.repo_root.name,
                )
                return self.record_review(
                    pr_number,
                    "request_changes",
                    summary=summary,
                    reviewed_head=pr.get("headRefOid"),
                    required_changes=required_changes,
                    verdict_provenance="ci_gate_auto_reject",
                )

            is_merge_conflict_block = str(pr.get("mergeable") or "").upper() == "CONFLICTING" or (
                str(pr.get("mergeStateStatus") or "").upper() == "DIRTY"
            )
            stale_ci_verdict = False
            if verdict.is_no_op_rework and not verdict.failed_required_checks:
                required = self.config.auto_merge.required_checks
                stale_ci_verdict = (
                    bool(required)
                    and checks is not None
                    and is_stale_ci_verdict(
                        self._review_decision(pr_number),
                        summarize_checks(checks, required),
                    )
                )
            is_no_op_rework_block = (
                verdict.is_no_op_rework
                and not verdict.failed_required_checks
                and not stale_ci_verdict
            )
            if issue_number is not None and (is_merge_conflict_block or is_no_op_rework_block):
                if is_merge_conflict_block:
                    routed = self._route_janitor_gate_failure_to_rework(
                        pr,
                        issue_number,
                        attempts_key="conflict_rework_attempts",
                        max_attempts=self.config.review.max_conflict_rework_attempts,
                        reason="merge_conflict",
                        router=self._request_merge_conflict_rework,
                    )
                else:
                    routed = self._route_janitor_gate_failure_to_rework(
                        pr,
                        issue_number,
                        attempts_key="no_op_rework_attempts",
                        max_attempts=self.config.review.max_no_op_rework_attempts,
                        reason="no_op_rework",
                        router=self._request_no_op_rework_repair,
                    )
                if routed is not None:
                    return routed

            is_co_occurring_check_failure_block = (
                bool(verdict.failed_required_checks)
                and not verdict.is_check_failure_block
                and not is_merge_conflict_block
                and not verdict.is_no_op_rework
                and not verdict.infra_definitive_failed
            )
            if issue_number is not None and is_co_occurring_check_failure_block:
                transition(
                    self.gh,
                    self.config.labels,
                    issue_number,
                    "review_started",
                    state_path=self.paths.state_file,
                    repo=self.repo_root.name,
                    pr_number=pr_number,
                )
                co_occurring_failures = list(verdict.failures[:-1])
                summary = (
                    f"CI failed on {', '.join(verdict.failed_required_checks)}; push a fix. "
                    f"Also blocked by: {'; '.join(co_occurring_failures)}"
                )
                required_changes = (
                    _required_changes_from_checks(
                        checks, verdict.failed_required_checks, self.gh.check_run_annotations
                    )
                    + co_occurring_failures
                )
                log_event(
                    self.paths.state_file,
                    "review_dispatch_skipped_ci_red",
                    {
                        "pr_number": pr_number,
                        "issue_number": issue_number,
                        "failed_required_checks": list(verdict.failed_required_checks),
                        "co_occurring_failures": co_occurring_failures,
                        "co_occurring": True,
                    },
                    repo=self.repo_root.name,
                )
                return self.record_review(
                    pr_number,
                    "request_changes",
                    summary=summary,
                    reviewed_head=pr.get("headRefOid"),
                    required_changes=required_changes,
                    verdict_provenance="ci_gate_auto_reject",
                )

            (
                ci_run_never_created_head_sha,
                workflow_no_jobs_head_sha,
                stale_checks_attempts,
            ) = self._probe_ci_absence(pr, verdict, pr_state)

            with state_lock(self.paths.state_file):
                state = load_state(self.paths.state_file)
                existing_pr_state = state["prs"].get(str(pr_number), {})
                failures_changed = existing_pr_state.get("janitor_failures") != list(
                    verdict.failures
                )
                pr_state_update = {
                    **existing_pr_state,
                    "number": pr_number,
                    "issue_number": issue_number,
                    "status": "janitor_blocked",
                    "janitor_ok": False,
                    "janitor_failures": list(verdict.failures),
                    "check_rerun_attempts": verdict.check_rerun_attempts,
                    "is_missing_checks_only_block": verdict.is_missing_checks_only_block,
                }
                state = self._record_ci_absence_state(
                    state,
                    pr_state_update,
                    existing_pr_state,
                    pr,
                    verdict,
                    issue_number,
                    never_created_head=ci_run_never_created_head_sha,
                    workflow_no_jobs_head=workflow_no_jobs_head_sha,
                    attempts=stale_checks_attempts,
                )
                if failures_changed:
                    event_kind = "draft_pr_blocked" if verdict.is_draft else "janitor_gate"
                    state = self._record_event(
                        state,
                        event_kind,
                        {"pr_number": pr_number, "failures": list(verdict.failures)},
                    )
                save_state(self.paths.state_file, state)

            if issue_number is not None and workflow_no_jobs_head_sha is not None:
                return self._route_workflow_no_jobs(
                    pr, pr_number, issue_number, verdict, workflow_no_jobs_head_sha
                )

            stale_checks_head_sha = str(pr.get("headRefOid") or "") or None
            stale_checks_retrigger_in_scope = (
                issue_number is not None
                and stale_checks_head_sha is not None
                and pr_state_update.get("ci_run_never_created_head") == stale_checks_head_sha
                and bool(verdict.missing_required_checks)
            )
            if stale_checks_retrigger_in_scope:
                stale_checks_retrigger_result = self._attempt_stale_checks_retrigger(
                    pr,
                    pr_number=pr_number,
                    issue_number=issue_number,
                    head_sha=stale_checks_head_sha,
                    existing_pr_state=pr_state_update,
                )
                if stale_checks_retrigger_result is not None:
                    return stale_checks_retrigger_result

            return _CommandResult(
                False,
                f"janitor gate blocked PR #{pr_number}: " + "; ".join(verdict.failures),
                {
                    "pr": pr_number,
                    "issue": issue_number,
                    "janitor_ok": False,
                    "janitor_failures": list(verdict.failures),
                    "janitor_warnings": list(verdict.warnings),
                    "checks_unavailable": checks is None,
                    "is_no_op_rework": verdict.is_no_op_rework,
                },
            )
        if diff is None:
            return self._diff_unavailable_no_packet_result(pr_number, issue_number)
        pr_dir = self.paths.prs / f"pr-{pr_number}"
        pr_dir.mkdir(parents=True, exist_ok=True)
        pr_json = _slim_pr_json(pr)
        pr_json["prompt_template_sha"] = self._review_template_sha()
        _max_touched_lines = _max_touched_file_line_count(diff, self.repo_root)
        pr_json["review_turn_cap_structure_multiplier"] = structure_turn_cap_multiplier(
            _max_touched_lines, self.config.review_dispatch
        )
        pr_json["review_turn_cap_max_touched_lines"] = _max_touched_lines
        pr_json["packet_built_at"] = utc_now()
        self._write_json(pr_dir / "pr.json", pr_json)
        self._write_json(pr_dir / "checks.json", checks)
        diff_path = pr_dir / "diff.patch"
        diff_path.write_text(diff, encoding="utf-8")

        test_adequacy_section = ""
        test_adequacy_verdict = None
        if self.config.test_adequacy.enabled:
            if pr_commits is None:
                pr_commits = self.gh.pr_commits(pr_number) or []
            test_adequacy_verdict = check_test_adequacy(
                diff,
                pr,
                self.config.test_adequacy,
                [str((c.get("commit") or {}).get("message") or "") for c in pr_commits],
            )
            if not test_adequacy_verdict.ok:
                if issue_number is not None:
                    transition(
                        self.gh,
                        self.config.labels,
                        issue_number,
                        "review_started",
                        state_path=self.paths.state_file,
                        repo=self.repo_root.name,
                        pr_number=pr_number,
                    )
                summary = render_test_adequacy_summary(
                    test_adequacy_verdict, self.config.test_adequacy.exempt_marker
                )
                return self.record_review(
                    pr_number,
                    "request_changes",
                    summary=summary,
                    reviewed_head=pr.get("headRefOid"),
                    verdict_provenance="test_adequacy_auto_reject",
                )
            test_adequacy_section = render_test_adequacy_section(
                test_adequacy_verdict.facts, test_adequacy_verdict.warnings
            )

        static_probe_section = ""
        if self.config.coverage_probe.enabled:
            static_probe_verdict = run_static_probe(
                diff, self.repo_root, self.config.coverage_probe
            )
            static_probe_section = render_static_probe_section(static_probe_verdict)
            if static_probe_verdict.branch_findings or static_probe_verdict.unwired_findings:
                with state_lock(self.paths.state_file):
                    state = load_state(self.paths.state_file)
                    if static_probe_verdict.branch_findings:
                        state = self._record_event(
                            state,
                            # event-consumer: audit-only -- measurement-window telemetry for the
                            "coverage_probe_flagged",
                            {
                                "pr_number": pr_number,
                                "issue_number": issue_number,
                                "flagged_files": [
                                    f.filename for f in static_probe_verdict.branch_findings
                                ],
                            },
                            level="warning",
                        )
                    if static_probe_verdict.unwired_findings:
                        state = self._record_event(
                            state,
                            # event-consumer: audit-only -- measurement-window telemetry for the
                            "unwired_symbol",
                            {
                                "pr_number": pr_number,
                                "issue_number": issue_number,
                                "symbols": [
                                    f.symbol for f in static_probe_verdict.unwired_findings
                                ],
                            },
                            level="warning",
                        )
                    save_state(self.paths.state_file, state)

        containment_warnings = check_operator_containment(self.repo_root, diff, pr_number)
        merged_warnings = tuple(list(verdict.warnings) + list(containment_warnings))
        if test_adequacy_verdict is not None:
            merged_warnings = tuple(list(merged_warnings) + list(test_adequacy_verdict.warnings))
        prompt_path = pr_dir / "review-prompt.md"
        decision_path = pr_dir / "review-decision.json"
        diff_size_section = _diff_size_section(
            diff, self.config.review_dispatch.diff_line_threshold, diff_path
        )
        ci_status_section = _ci_status_section(
            checks, self.config.auto_merge.required_checks, pr_dir / "checks.json"
        )
        collect_gate_exemption_section = _collect_gate_exemption_section(
            checks,
            pr,
            self.config.labels.collect_gate_exempt,
            lambda job_id: _actions_job_log_text(self.gh, job_id),
        )
        _file_size_cap = self.config.review_dispatch.file_size_cap_lines
        over_cap_section = render_over_cap_section(
            _over_cap_file_findings(diff, self.repo_root, _file_size_cap)
            if _file_size_cap > 0
            else None
        )

        attachment_budget_section = self._build_attachment_budget_section(diff, pr_number)

        live_pr_for_commit = self.gh.pr_view(pr_number)
        live_head_for_commit = live_pr_for_commit.get("headRefOid")
        snapshot_head_for_commit = pr.get("headRefOid")
        if live_head_for_commit is None or live_head_for_commit != snapshot_head_for_commit:
            with state_lock(self.paths.state_file):
                state = load_state(self.paths.state_file)
                state = self._record_event(
                    state,
                    "review_packet_discarded_head_moved",
                    {
                        "pr_number": pr_number,
                        "issue_number": issue_number,
                        "snapshot_head_sha": snapshot_head_for_commit,
                        "live_head_sha": live_head_for_commit,
                    },
                    level="warning",
                )
                save_state(self.paths.state_file, state)
            return _CommandResult(
                False,
                f"PR #{pr_number}: head moved during packet build "
                f"({snapshot_head_for_commit} -> {live_head_for_commit!r}); "
                "discarding packet, will rebuild next pass",
                {
                    "pr": pr_number,
                    "issue": issue_number,
                    "reason": "head_moved_during_build",
                    "snapshot_head_sha": snapshot_head_for_commit,
                    "live_head_sha": live_head_for_commit,
                },
            )

        existing_decision = self._review_decision(pr_number)
        prior_reviewed_head_sha = existing_decision.get("reviewed_head_sha")
        is_round2_review = existing_decision.get("decision") not in (
            "pending",
            None,
            "missing",
        ) and bool(prior_reviewed_head_sha)
        prior_review_section = (
            self._build_prior_review_section(pr_dir, existing_decision, pr.get("headRefOid"))
            if is_round2_review
            else ""
        )
        round_facts = packet_round_facts(
            pr_dir, existing_decision, pr.get("headRefOid"), cfg=self.config.review_dispatch
        )

        series_context = None
        if issue and issue_may_be_series(issue):
            series_context = build_series_context(issue, self.gh.issue_list(state="open"))

        prompt = self._render(
            "review.md",
            {
                "pr_number": pr_number,
                "pr_title": pr.get("title", ""),
                "pr_url": pr.get("url", ""),
                "issue_number": issue_number or "UNKNOWN",
                "issue_title": issue.get("title", "UNKNOWN"),
                "issue_url": issue.get("url", ""),
                "pr_json_path": pr_dir / "pr.json",
                "diff_path": pr_dir / "diff.patch",
                "janitor_section": _janitor_section(merged_warnings),
                "test_adequacy_section": test_adequacy_section,
                "static_probe_section": static_probe_section,
                "series_units_section": render_series_units_section(series_context),
                "production_caller_rule": render_production_caller_rule(series_context),
                "diff_size_section": diff_size_section,
                "ci_status_section": ci_status_section,
                "collect_gate_exemption_section": collect_gate_exemption_section,
                "over_cap_section": over_cap_section,
                "attachment_budget_section": attachment_budget_section,
                "prior_review_section": prior_review_section,
                "incremental_review_procedure": round_facts.procedure,
            },
        )
        prompt_path.write_text(prompt, encoding="utf-8")
        decision_template = {
            "pr_number": pr_number,
            "issue_number": issue_number,
            "decision": "pending",
            "summary": "",
            "required_changes": [],
            "reviewed_at": None,
            "verdict_provenance": None,
        }
        dispatch_disabled = not self.config.review_dispatch.enabled
        with state_lock(self.paths.state_file):
            state = load_state(self.paths.state_file)
            _existing_pr_state = state["prs"].get(str(pr_number), {})
            live_decision = self._review_decision(pr_number)
            live_decision_value = live_decision.get("decision")
            live_reviewed_head_sha = live_decision.get("reviewed_head_sha")
            voided_stale_verdict, force_voided_verdict = classify_verdict_void(
                live_decision_value,
                live_reviewed_head_sha,
                pr.get("headRefOid"),
                force=force,
            )
            if not decision_path.exists() or voided_stale_verdict:
                if voided_stale_verdict:
                    record_decision(
                        pr_dir,
                        {
                            **live_decision,
                            "verdict_provenance": live_decision.get("verdict_provenance"),
                        },
                        None,
                        archive_round=True,
                    )
                record_decision(
                    pr_dir, decision_template, pr.get("headRefOid"), archive_round=False
                )
            state["prs"][str(pr_number)] = {
                **state["prs"].get(str(pr_number), {}),
                "number": pr_number,
                "url": pr.get("url"),
                "issue_number": issue_number,
                "prompt_path": str(prompt_path),
                "decision_path": str(decision_path),
                **({"decision": "pending"} if voided_stale_verdict else {}),
                **({} if dispatch_disabled else {"status": "reviewing"}),
                "janitor_ok": True,
                "janitor_failures": [],
                "is_missing_checks_only_block": False,
                "janitor_warnings": list(merged_warnings),
                "consecutive_failed_merge_attempts": 0,
                "check_rerun_attempts": verdict.check_rerun_attempts,
                **step(_existing_pr_state, PacketBuilt(pr.get("headRefOid"))).fields,
                "no_op_rework_attempts": 0,
                "no_op_rework_attempts_last_head": None,
                **round_facts.stamp,
                **(
                    {
                        "conflict_rework_attempts": 0,
                        "conflict_rework_attempts_last_head": None,
                    }
                    if str(pr.get("mergeable") or "").upper() == "MERGEABLE"
                    else {}
                ),
            }
            if issue_number is not None:
                _issue_key = str(issue_number)
                _issue_entry = state["issues"].get(_issue_key, {})
                state["issues"][_issue_key] = {**_issue_entry, "merge_alert": "OK"}
            if force_voided_verdict:
                state = append_event(
                    state,
                    "verdict_force_voided",
                    force_voided_event_payload(
                        live_decision, pr_number, issue_number, pr.get("headRefOid")
                    ),
                    state_path=self.paths.state_file,
                )
            state = append_event(
                state,
                "review_packet",
                {
                    "pr_number": pr_number,
                    "issue_number": issue_number,
                    "review_turn_cap_structure_multiplier": pr_json.get(
                        "review_turn_cap_structure_multiplier", 1
                    ),
                    "review_turn_cap_max_touched_lines": pr_json.get(
                        "review_turn_cap_max_touched_lines", 0
                    ),
                    **round_facts.stamp,
                },
                state_path=self.paths.state_file,
            )
            save_state(self.paths.state_file, state)
        label_error: dict[str, Any] | None = None
        if issue_number is not None:
            should_skip_transition = False
            with state_lock(self.paths.state_file):
                state = load_state(self.paths.state_file)
                pr_state = state["prs"].get(str(pr_number), {})
                resolved_decision = review_decision(pr_dir, None, pr.get("headRefOid"))
                if resolved_decision.decision == "request_changes" and not resolved_decision.stale:
                    should_skip_transition = True
                issue_state_now = (
                    state.get("issues", {}).get(str(issue_number), {})
                    if issue_number is not None
                    else None
                )
                if any(_escalation_flags(pr_state, issue_state_now)):
                    should_skip_transition = True

            if not should_skip_transition and not dispatch_disabled:
                result = transition(
                    self.gh,
                    self.config.labels,
                    issue_number,
                    "review_started",
                    state_path=self.paths.state_file,
                    repo=self.repo_root.name,
                    pr_number=pr_number,
                )
                if result.outcome != TransitionOutcome.APPLIED:
                    label_error = {
                        "edge": "review_started",
                        "outcome": result.outcome.value,
                        "add_failures": result.add_failures,
                        "remove_failures": result.remove_failures,
                    }
                    with state_lock(self.paths.state_file):
                        state = load_state(self.paths.state_file)
                        state["prs"][str(pr_number)]["label_error"] = label_error
                        save_state(self.paths.state_file, state)
        message = "review packet generated"
        if label_error:
            message += f" (label update failed: {label_error.get('outcome', label_error)})"
        return _CommandResult(
            True,
            message,
            {
                "pr": pr_number,
                "issue": issue_number,
                "prompt_path": str(prompt_path),
                "decision_path": str(decision_path),
                "label_error": label_error,
                "checks_unavailable": False,
            },
        )

    @_guard_state_lock
    @fleet_review_lock()
    def dispatch_reviews(
        self,
        limit: int | None = None,
        *,
        now: datetime | None = None,
        launch_lock: FleetLaunchLock | None = None,
    ) -> _CommandResult:
        resolved_now = now if now is not None else self.host.clock.now()
        reviews_dir = self._layout.reviews_dir

        sweep_result = self._run_review_reap_sweeps(resolved_now)
        verdict_result = sweep_result["verdict_result"]
        reconciled_verdicts = sweep_result["reconciled_verdicts"]
        recorded_verdicts = verdict_result.get("recorded", [])
        missed_verdicts = verdict_result.get("missed", [])

        repaired_labels = self._repair_escalated_labels()

        if not self.config.review_dispatch.enabled:
            return _CommandResult(
                True,
                "review dispatch disabled",
                {
                    "selected_count": 0,
                    "attempted_count": 0,
                    "failed_count": 0,
                    "launched_count": 0,
                    "disabled": True,
                    "recorded_verdicts": recorded_verdicts,
                    "missed_verdicts": missed_verdicts,
                    "reconciled_verdicts": reconciled_verdicts,
                    "escalated_labels_repaired": repaired_labels,
                },
            )

        if self.dry_run:
            quota_state = load_state_locked(self.paths.state_file)
            if is_reviewer_quota_exhausted(quota_state) and not is_reviewer_probe_ready(
                quota_state
            ):
                return _CommandResult(
                    True,
                    "review dispatch deferred: reviewer quota exhausted, probe not ready",
                    {
                        "selected_count": 0,
                        "attempted_count": 0,
                        "failed_count": 0,
                        "launched_count": 0,
                        "deferred_reason": "reviewer_quota_probe_backoff",
                        "recorded_verdicts": recorded_verdicts,
                        "missed_verdicts": missed_verdicts,
                        "reconciled_verdicts": reconciled_verdicts,
                    },
                )
            probe_mode_dry = bool(
                is_reviewer_quota_exhausted(quota_state) and is_reviewer_probe_ready(quota_state)
            )
            queue_result = self.review_queue()
            all_candidates = queue_result.data.get("queue", [])
            rescue_marked_dry: list[dict[str, Any]] = []
            candidates_dry: list[dict[str, Any]] = []
            for c in all_candidates:
                if quota_state.get("prs", {}).get(str(c["pr"]), {}).get("rescue_attempted"):
                    rescue_marked_dry.append(c)
                else:
                    candidates_dry.append(c)
            selection = _select_review_dispatch_candidates(
                candidates_dry,
                quota_state,
                self.config.review_dispatch,
                reviews_dir,
                self.paths.state_file,
                resolved_now,
                limit,
                probe_mode_dry,
                read_fleet_review_cap(self),
            )
            dry_selected: list[dict[str, Any]] = []
            dry_skipped_empty_diff: list[int] = []
            for c in selection.selected:
                diff_text = self._read_packet_diff(c["pr"])
                if diff_text is not None and not diff_text.strip():
                    dry_skipped_empty_diff.append(c["pr"])
                else:
                    dry_selected.append(c)
            dry_skipped_already_approved: list[int] = []
            dry_selected_after_approval: list[dict[str, Any]] = []
            for c in dry_selected:
                pr_dir = self.paths.prs / f"pr-{c['pr']}"
                resolved = review_decision(pr_dir, None, c.get("packet_head_sha"))
                if resolved.decision == "approved" and not resolved.stale and not resolved.missing:
                    dry_skipped_already_approved.append(c["pr"])
                else:
                    dry_selected_after_approval.append(c)
            dry_selected = dry_selected_after_approval
            return _CommandResult(
                True,
                f"dry-run: would dispatch {len(dry_selected)} reviewer(s)",
                {
                    "selected_count": len(dry_selected),
                    "attempted_count": len(dry_selected),
                    "failed_count": 0,
                    "launched_count": 0,
                    "deferred_count": len(all_candidates) - len(dry_selected),
                    "escalated_skipped": selection.escalated_skipped,
                    "skipped_empty_diff": dry_skipped_empty_diff,
                    "skipped_already_approved": dry_skipped_already_approved,
                    "merge_conflict_routed": [c["pr"] for c in selection.merge_conflict_routed],
                    "rescue_marked_excluded": [c["pr"] for c in rescue_marked_dry],
                    "recorded_verdicts": recorded_verdicts,
                    "missed_verdicts": missed_verdicts,
                    "reconciled_verdicts": reconciled_verdicts,
                    **selection.local_cap.report_fields(),
                    **selection.fleet_report_fields(),
                },
            )

        if not self.dry_run and recorded_verdicts:
            with state_lock(self.paths.state_file):
                state = load_state(self.paths.state_file)
                if is_reviewer_quota_exhausted(state):
                    state = clear_reviewer_quota(state)
                    state = {
                        **state,
                        "reviewer_quota": {
                            **(state.get("reviewer_quota") or {}),
                            "consecutive_probe_failures": 0,
                            "last_probe_cleared_at": self.host.clock.now()
                            .isoformat()
                            .replace("+00:00", "Z"),
                        },
                    }
                    self.write_gate.save_state(state)

        quota_alert: dict[str, Any] | None = None
        deferred = False
        role_sel, role_cfg = role_selection.resolve_reviewer(self.config)
        with state_lock(self.paths.state_file):
            state = load_state(self.paths.state_file)
            if role_sel.exhausted:
                deferred, probe_mode = True, False
            elif is_reviewer_quota_exhausted(state) and not role_selection.reviewer_window_covered(
                state, role_sel
            ):
                if not is_reviewer_probe_ready(state):
                    deferred = True
                    quota = state.get("reviewer_quota") or {}
                    if not quota.get("alerted_at") and self.config.notify.enabled:
                        self.write_gate.save_state(mark_reviewer_quota_alerted(state))
                        quota_alert = dict(quota)
                    probe_mode = False
                else:
                    probe_mode = True
            else:
                probe_mode = False
        if deferred:
            if quota_alert is not None:
                emit_digest(
                    self._layout.notify,
                    reviewer_quota_alert_digest(utc_now(), self.repo_root.name, quota_alert),
                )
            deferred_queue_result = self.review_queue()
            deferred_candidates = deferred_queue_result.data.get("queue", [])
            _deferred_normal, deferred_rescue_results = self._partition_rescue_candidates(
                deferred_candidates
            )
            reviewer_auth_blocked = role_sel.harness_auth_blocked
            return _CommandResult(
                True,
                "review dispatch deferred: reviewer harness auth blocked"
                if reviewer_auth_blocked
                else "review dispatch deferred: reviewer quota exhausted, probe not ready",
                {
                    "selected_count": 0,
                    "attempted_count": 0,
                    "failed_count": 0,
                    "launched_count": 0,
                    "deferred_reason": role_selection.REASON_HARNESS_AUTH_BLOCKED
                    if reviewer_auth_blocked
                    else "reviewer_quota_probe_backoff",
                    "recorded_verdicts": recorded_verdicts,
                    "missed_verdicts": missed_verdicts,
                    "reconciled_verdicts": reconciled_verdicts,
                    "rescue_review_results": deferred_rescue_results,
                    **(
                        role_sel.report_fields()
                        if reviewer_auth_blocked
                        else role_sel.chain_report_fields()
                    ),
                },
            )

        queue_result = self.review_queue()
        candidates = queue_result.data.get("queue", [])
        if not candidates:
            return _CommandResult(
                True,
                "review dispatch: no candidates",
                {
                    "selected_count": 0,
                    "attempted_count": 0,
                    "failed_count": 0,
                    "launched_count": 0,
                    "recorded_verdicts": recorded_verdicts,
                    "missed_verdicts": missed_verdicts,
                    "reconciled_verdicts": reconciled_verdicts,
                },
            )

        candidates, rescue_review_results = self._partition_rescue_candidates(candidates)
        if not candidates:
            return _CommandResult(
                True,
                f"review dispatch: {len(rescue_review_results)} rescue review(s) "
                "processed, no normal candidates",
                {
                    "selected_count": 0,
                    "attempted_count": 0,
                    "failed_count": 0,
                    "launched_count": 0,
                    "recorded_verdicts": recorded_verdicts,
                    "missed_verdicts": missed_verdicts,
                    "reconciled_verdicts": reconciled_verdicts,
                    "rescue_review_results": rescue_review_results,
                },
            )

        policy = ClaimPolicy.from_config(self.config.review_dispatch)
        lock_deferral = fleet_review_lock_deferral(self, launch_lock)
        if lock_deferral is not None:
            return _CommandResult(
                True,
                "review dispatch deferred: fleet_lock_held",
                fleet_lock_held_result_data(
                    lock_deferral,
                    recorded_verdicts=recorded_verdicts,
                    missed_verdicts=missed_verdicts,
                    reconciled_verdicts=reconciled_verdicts,
                    rescue_review_results=rescue_review_results,
                ),
            )
        selection_state = load_state_locked(self.paths.state_file)
        selection = _select_review_dispatch_candidates(
            candidates,
            selection_state,
            self.config.review_dispatch,
            reviews_dir,
            self.paths.state_file,
            resolved_now,
            limit,
            probe_mode,
            read_fleet_review_cap(self),
        )
        escalated_skipped = selection.escalated_skipped
        merge_conflict_routed = selection.merge_conflict_routed
        dispatchable = selection.dispatchable
        local_cap = selection.local_cap
        selected = selection.selected

        empty_diff_skips: list[EmptyDiffSkip] = []
        selected_with_diff: list[dict[str, Any]] = []
        for c in selected:
            diff_text = self._read_packet_diff(c["pr"])
            if diff_text is not None and not diff_text.strip():
                empty_diff_skips.append(
                    EmptyDiffSkip(
                        pr_number=c["pr"],
                        issue_number=c.get("issue"),
                        packet_head_sha=c.get("packet_head_sha")
                        or self._read_packet_head_oid(c["pr"]),
                    )
                )
            else:
                selected_with_diff.append(c)
        selected = selected_with_diff
        skipped_empty_diff = [skip.pr_number for skip in empty_diff_skips]
        empty_diff_label_edges: tuple[tuple[int, int], ...] = ()
        empty_diff_routed_prs: tuple[int, ...] = ()
        if empty_diff_skips:
            with state_lock(self.paths.state_file):
                route = route_empty_diff_prs(
                    load_state(self.paths.state_file),
                    empty_diff_skips,
                    write_gate=self.write_gate,
                )
                self.write_gate.save_state(route.state)
            empty_diff_label_edges = route.label_edges
            empty_diff_routed_prs = route.routed_prs

        skipped_already_approved: list[int] = []
        skipped_already_approved_issues: dict[int, int | None] = {}
        skipped_already_approved_heads: dict[int, str | None] = {}
        selected_not_approved: list[dict[str, Any]] = []
        for c in selected:
            pr_number = c["pr"]
            packet_head = c.get("packet_head_sha")
            pr_dir = self.paths.prs / f"pr-{pr_number}"
            resolved = review_decision(pr_dir, None, packet_head)
            if resolved.decision == "approved" and not resolved.stale and not resolved.missing:
                skipped_already_approved.append(pr_number)
                skipped_already_approved_issues[pr_number] = c.get("issue")
                skipped_already_approved_heads[pr_number] = packet_head
            else:
                selected_not_approved.append(c)
        selected = selected_not_approved
        if skipped_already_approved:
            with state_lock(self.paths.state_file):
                state = load_state(self.paths.state_file)
                for pr_number in skipped_already_approved:
                    state = self.write_gate.record_event(
                        state,
                        "review_dispatch_skipped_already_approved",
                        {
                            "pr_number": pr_number,
                            "issue_number": skipped_already_approved_issues.get(pr_number),
                            "reviewed_head_sha": skipped_already_approved_heads.get(pr_number),
                        },
                        level="warning",
                    )
                self.write_gate.save_state(state)

        escalated_for_labels: list[tuple[int, int | None]] = []
        escalated_skipped_set = set(escalated_skipped)
        merge_conflict_pr_set = {c["pr"] for c in merge_conflict_routed}
        with state_lock(self.paths.state_file):
            state = load_state(self.paths.state_file)
            changed = False
            for c in candidates:
                if c["pr"] in escalated_skipped_set or c["pr"] in merge_conflict_pr_set:
                    continue
                pr_key = str(c["pr"])
                pr_state = state["prs"].get(pr_key, {})
                if pr_state.get(
                    "review_dispatch_status"
                ) == "review_dispatch_dispatched" and _reviewer_pid_alive(pr_state):
                    continue
                attempt_count = int(pr_state.get("review_dispatch_attempt_count", 0))
                _turn_limit_streak = int(pr_state.get("review_turn_limit_miss_streak", 0))
                _escalation_reason = (
                    cap_reached(pr_state, policy)
                    if pr_state.get("status") != "escalated"
                    else None
                )
                if _escalation_reason is not None:
                    issue_num = pr_state.get("issue_number") or c.get("issue")
                    state = _escalate_issue(
                        state,
                        issue_num,
                        reason=_escalation_reason,
                        reason_class="mechanical",
                        pr_number=int(c["pr"]),
                        pr_extra=dict(step({}, CapExhausted(utc_now())).fields),
                    )
                    state = self.write_gate.append_event(
                        state,
                        "review_dispatch_escalated",
                        {
                            "pr_number": c["pr"],
                            "issue_number": issue_num,
                            "attempt_count": attempt_count,
                            "reason": _escalation_reason,
                            "turn_limit_miss_streak": _turn_limit_streak,
                        },
                    )
                    changed = True
                    escalated_for_labels.append((int(c["pr"]), issue_num))
            if changed:
                self.write_gate.save_state(state)

        if not self.dry_run:
            escalated_edge = _escalation_edge("escalated", "mechanical")
            escalated_label_outcomes: list[tuple[int, dict[str, Any] | None]] = []
            for _pr_num, issue_num in (*empty_diff_label_edges, *escalated_for_labels):
                if issue_num is None:
                    continue
                result = self.write_gate.transition(
                    self.gh, self.config.labels, int(issue_num), escalated_edge
                )
                if result.outcome != TransitionOutcome.APPLIED:
                    escalated_label_outcomes.append(
                        (
                            int(issue_num),
                            {
                                "edge": escalated_edge,
                                "outcome": result.outcome.value,
                                "add_failures": result.add_failures,
                                "remove_failures": result.remove_failures,
                            },
                        )
                    )
                else:
                    escalated_label_outcomes.append((int(issue_num), None))
            if escalated_label_outcomes:
                with state_lock(self.paths.state_file):
                    state = load_state(self.paths.state_file)
                    for issue_num, label_error in escalated_label_outcomes:
                        entry = state["issues"].get(str(issue_num), {})
                        state["issues"][str(issue_num)] = {
                            **(entry if isinstance(entry, dict) else {}),
                            "number": issue_num,
                            "label_error": label_error,
                        }
                    self.write_gate.save_state(state)

        merge_conflict_results: list[dict[str, Any]] = []
        if merge_conflict_routed and not self.dry_run:
            for c in merge_conflict_routed:
                pr_number = int(c["pr"])
                issue_num = c.get("issue")
                if issue_num is None:
                    continue
                pr = self.gh.pr_view(pr_number)
                if pr is None:
                    continue
                if not self._is_merge_conflict(pr):
                    continue
                routed = self._route_janitor_gate_failure_to_rework(
                    pr,
                    issue_num,
                    attempts_key="conflict_rework_attempts",
                    max_attempts=self.config.review.max_conflict_rework_attempts,
                    reason="merge_conflict",
                    router=self._request_merge_conflict_rework,
                )
                if routed is not None:
                    merge_conflict_results.append(
                        {
                            "pr": pr_number,
                            "issue": issue_num,
                            "routed_to_rework": routed.data.get("routed_to_rework", False),
                            "escalated": routed.data.get("escalated", False),
                            "rescue_dispatched": routed.data.get("rescue_dispatched", False),
                        }
                    )

        def _pr_head(pr_number: int) -> tuple[str, str] | str:
            pr = self.gh.pr_view(pr_number)
            if not pr:
                return f"PR #{pr_number} not found"

            branch = str(pr.get("headRefName", ""))
            if not branch:
                return "PR headRefName missing"

            head_sha = pr.get("headRefOid")
            if not head_sha:
                return "PR headRefOid missing"

            if ":" in branch:
                branch = branch.split(":", 1)[1]
            return branch, head_sha

        report = run_reviewer_dispatch(
            self,
            [ReviewSubject(c["pr"], c["issue"]) for c in selected],
            role_sel=role_sel,
            role_cfg=role_cfg,
            differences=DispatchDifferences(
                resolve_head=_pr_head,
                stamp_issue_number=True,
                quota=QuotaConsequence.REPO_BACKOFF,
                event_shape=DispatchEventShape.PR,
                event_extras=selection.fleet_report_fields(),
            ),
        )
        launched = list(report.launched)
        failed = list(report.failed)
        quota_hit = report.quota_hit

        ok = not failed and not quota_hit

        message = f"review dispatch: {len(launched)} launched, {len(failed)} failed"
        if recorded_verdicts or missed_verdicts:
            message += (
                f"; {len(recorded_verdicts)} verdict(s) recorded, {len(missed_verdicts)} missed"
            )
        if quota_hit:
            message = (
                f"review dispatch: reviewer quota hit after {len(launched)} "
                f"launched; will probe again later"
            )
        elif failed:
            message = (
                f"review dispatch completed with {len(failed)} failure(s): "
                f"{len(launched)} launched"
            )

        data: dict[str, Any] = {
            "selected_count": len(selected),
            "attempted_count": len(selected),
            "launched_count": len(launched),
            "failed_count": len(failed),
            "failed": failed,
            "quota_hit": quota_hit,
            "probe_mode": probe_mode,
            **role_sel.chain_report_fields(),
            "skipped_count": len(dispatchable) - len(selected),
            "deferred_count": len(candidates) - len(dispatchable),
            "escalated_skipped": escalated_skipped,
            "skipped_empty_diff": skipped_empty_diff,
            "empty_diff_operator_queued": list(empty_diff_routed_prs),
            "skipped_already_approved": skipped_already_approved,
            "merge_conflict_results": merge_conflict_results,
            "recorded_verdicts": recorded_verdicts,
            "missed_verdicts": missed_verdicts,
            "reconciled_verdicts": reconciled_verdicts,
            "rescue_review_results": rescue_review_results,
            "escalated_labels_repaired": repaired_labels,
        }
        data.update(local_cap.report_fields())
        data.update(selection.fleet_report_fields())
        return _CommandResult(ok, message, data)

    _UNESCALATE_PR_RESET_FIELDS = UNESCALATE_PR_RESET_FIELDS
    _UNESCALATE_ISSUE_RESET_FIELDS = UNESCALATE_ISSUE_RESET_FIELDS
    _REWORK_BUDGET_RESET_BY_ESCALATION_REASON = REWORK_BUDGET_RESET_BY_ESCALATION_REASON
    _ISSUE_BUDGET_RESET_BY_ESCALATION_REASON = ISSUE_BUDGET_RESET_BY_ESCALATION_REASON

    @_guard_state_lock
    def merge_ready(
        self,
        pr_number: int,
        *,
        merge: bool | None = None,
        merge_train_head: int | None = None,
    ) -> _CommandResult:
        if self.dry_run:
            return self._merge_ready_dry_run(
                pr_number, merge=merge, merge_train_head=merge_train_head
            )
        return run_merge_ready(
            self,
            pr_number,
            merge=merge,
            merge_train_head=merge_train_head,
            write_gate=self.write_gate,
        )

    @_guard_state_lock
    def loop(
        self,
        limit: int | None = None,
        *,
        merge: bool | None = None,
        now: datetime | None = None,
        deadline_exceeded: Callable[[], bool] | None = None,
    ) -> _CommandResult:
        return self._loop_impl(limit, merge=merge, now=now, deadline_exceeded=deadline_exceeded)


_DELEGATE_MODULES = discover_delegate_modules(_orchestration)
_install_delegates(OrchestratorApp, _DELEGATE_MODULES)

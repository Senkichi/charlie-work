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
    resolve_review_effort,
    run_quota_probe,  # noqa: F401  (deliberate re-export; used by moved L01 b3 delegates via _wf.)
)
from .api_worker import launch_api_worker  # noqa: F401  (deliberate re-export; see review_launch)
from .devin_shell import launch_devin_session  # noqa: F401  (deliberate re-export; see review_launch)
from .opencode_worker import launch_opencode_worker  # noqa: F401  (deliberate re-export; see review_launch)
from .checks import (
    summarize_checks,
)
from .config import (
    OrchestratorConfig,
    ReviewDispatchConfig,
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
# below marks a deliberate re-export, not a lint concession.
#
# Issue #1460: the attachment-budget dispatch clause and packet-section
# renderer live in `charlie_work.attachment_budget_prompt`, following the
# #1442 ratchet's prescribed remedy for over-cap files (extract + re-export
# through this facade block, matching the `.dispatch_selection` /
# `.escalation` / `.verdict_parsing` / `.rework_prompts` / `.ci_findings` /
# `.backlog_reachability` / `.stalled_review_reap` lineage above).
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
from .review_interdiff import (
    base_turn_cap,
    packet_round_facts,
    round_info_from_record,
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
from .throttle_signatures import (
    match_quota_tail,
    match_throttle_tail,
    parse_reset_clock_time,
)
from . import infra_rerun_refusal as _refusal
from . import markdown_guard
from .write_gate import WriteGate

# LOAD-BEARING RE-EXPORT — NOT AN UNUSED IMPORT. Do not delete; the `noqa`
# below marks a deliberate re-export, not a lint concession.
#
# issue #1283 Phase A: the dispatch-selection free-function family (candidate
# selection for fresh/rework dispatch and for review dispatch, plus the two
# frozen dataclasses those selectors return) now lives in
# `charlie_work.dispatch_selection`. Re-exported here, not re-declared, so
# every existing `charlie_work.workflow.<name>` import and monkeypatch target
# keeps resolving unchanged — the same pattern `config.py` uses for
# `RunnerAllocationConfig`.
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
# below marks a deliberate re-export, not a lint concession.
#
# issue #2899: the review-dispatch empty-diff gate's operator-queue exit route
# (the single writer plus the reason/marker names the de-escalation sweep
# shares) lives in `charlie_work.review_empty_diff_route`. Re-exported here,
# not re-declared, so every `charlie_work.workflow.<name>` import and
# monkeypatch target resolves — the same pattern the `.dispatch_selection`
# block above uses. The two constants are reached via `_wf.` by
# orchestration/state_mechanical.py (the de-escalation sweep's matching skip).
from .review_empty_diff_route import (  # noqa: F401  (deliberate re-export)
    EMPTY_DIFF_ESCALATION_REASON,
    EMPTY_DIFF_ROUTED_HEAD_FIELD,
    EmptyDiffSkip,
    route_empty_diff_prs,
)
from .no_op_rework_body import _body_content_sha256  # noqa: F401  (deliberate re-export; reached via _wf. by orchestration/state_record_review.py)
from .operator_gated_route import park_operator_gated_review

# LOAD-BEARING RE-EXPORT — NOT AN UNUSED IMPORT. Do not delete; the `noqa`
# below marks a deliberate re-export, not a lint concession.
#
# issue #2600: the attention-digest build/emit pipeline for the dispatch lanes
# (the stateful digest builder plus the notify-gated stalled-session probe and
# emit tails) now lives in `charlie_work.attention_digest`. Re-exported here,
# not re-declared, so every existing `charlie_work.workflow.<name>` import and
# monkeypatch target keeps resolving unchanged — the same pattern this file's
# own `.dispatch_selection` block above uses.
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
# below marks a deliberate re-export, not a lint concession.
#
# issue #1283 Phase A: the escalation free-function family (the shared
# escalation-flag check, the de-escalation skip-outcome builder, the
# escalate-issue mutator, and the escalated-label repair predicates) now
# lives in `charlie_work.escalation`. Re-exported here, not re-declared, so
# every existing `charlie_work.workflow.<name>` import and monkeypatch target
# keeps resolving unchanged — the same pattern `config.py` uses for
# `RunnerAllocationConfig` and this file's own `.dispatch_selection` block
# above.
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
# below marks a deliberate re-export, not a lint concession.
#
# Issue #2051: the live-worker cap-escalation deferral helpers
# (probe candidates through `issue_worker_liveness`, persist the
# once-per-worker `escalation_deferred_live_worker` marker+event) live in
# `charlie_work.live_worker_deferral` -- a new module rather than
# `.escalation`, which has no file-size headroom left for them. Re-exported
# here so `_wf.<name>` call sites and monkeypatch targets keep working.
from .live_worker_deferral import (  # noqa: F401  (deliberate re-export)
    _live_worker_cap_escalation_deferrals,
    _filter_cap_escalation_lanes_for_live_workers,
    _defer_cap_escalation_for_live_worker,
    _record_cap_escalation_deferrals,
    _defer_janitor_cap_escalation_for_live_worker,
)

# LOAD-BEARING RE-EXPORT — NOT AN UNUSED IMPORT. Do not delete; the `noqa`
# below marks a deliberate re-export, not a lint concession.
#
# issue #1283 Phase A: the reviewer-verdict-parsing free-function family
# (fenced-JSON extraction, stream-json event decoding, mtime-gated file
# fallback recovery, and reviewer-session-summary reconstruction), plus the
# frozen dataclass the summary function returns, now lives in
# `charlie_work.verdict_parsing`. Re-exported here, not re-declared, so
# every existing `charlie_work.workflow.<name>` import and monkeypatch target
# keeps resolving unchanged — the same pattern `config.py` uses for
# `RunnerAllocationConfig` and this file's own `.dispatch_selection` /
# `.escalation` blocks above.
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

# The reviewer-log throttle-tail helpers moved to verdict_log_extraction.py
# (verdict_parsing.py's file-size ratchet mark); re-exported here so
# `charlie_work.workflow.<name>` keeps resolving unchanged.
from .verdict_log_extraction import (  # noqa: F401  (deliberate re-export)
    _REVIEW_THROTTLE_TAIL_CHARS,
    _log_died_on_provider_error,
    _log_tail_throttled,
)

# LOAD-BEARING RE-EXPORT — NOT AN UNUSED IMPORT. Do not delete; the `noqa`
# below marks a deliberate re-export, not a lint concession.
#
# issue #1283 Phase A: the rework-prompt-rendering free-function family (the
# required-changes-section tiered renderer, the review-decision JSON reader
# and freshness comparison, the per-round retry/distinct-verdict archive
# numbering, and the pure-render / atomic-write split behind
# ``_write_rework_prompt``) now lives in `charlie_work.rework_prompts`.
# Re-exported here, not re-declared, so every existing
# `charlie_work.workflow.<name>` import and monkeypatch target keeps
# resolving unchanged — the same pattern `config.py` uses for
# `RunnerAllocationConfig` and this file's own `.dispatch_selection` /
# `.escalation` / `.verdict_parsing` blocks above.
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
# below marks a deliberate re-export, not a lint concession.
#
# issue #1283 Phase A: the CI-checks-findings free-function family (the
# CI-status packet section renderer, the dispatch-staleness detector, and
# the required-check-annotation-to-required-changes converter -- three
# call-graph-disconnected sub-clusters combined under one destination
# theme, see the module docstring) now lives in `charlie_work.ci_findings`.
# Re-exported here, not re-declared, so every existing
# `charlie_work.workflow.<name>` import and monkeypatch target keeps
# resolving unchanged — the same pattern `config.py` uses for
# `RunnerAllocationConfig` and this file's own `.dispatch_selection` /
# `.escalation` / `.verdict_parsing` / `.rework_prompts` blocks above.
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
# below marks a deliberate re-export, not a lint concession.
#
# issue #1283: the backlog-reachability free-function pair (the shared
# open-blocker check and the unfiltered-backlog reachability classifier that
# calls it) -- call-graph disconnected from every Phase-A family (A1-A5)
# above, extracted as its own standalone standard-shape PR per operator
# approval -- now lives in `charlie_work.backlog_reachability`. Re-exported
# here, not re-declared, so every existing `charlie_work.workflow.<name>`
# import and monkeypatch target keeps resolving unchanged — the same
# pattern `config.py` uses for `RunnerAllocationConfig` and this file's own
# `.dispatch_selection` / `.escalation` / `.verdict_parsing` /
# `.rework_prompts` / `.ci_findings` blocks above.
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

# Issue #1768: operator-queue impact measurement + edge-detection, extracted
# to its own module for the same reason ``backlog_reachability`` is (a
# standalone free-function family, disconnected from the other extracted
# families). Re-exported here so ``state_maintenance``'s ``_wf.`` access
# pattern and any monkeypatch targets keep working unchanged.
from .operator_queue_impact import (  # noqa: F401  (deliberate re-export)
    LOW_RATE_REMINDER_HOURS,
    OperatorQueueImpact,
    age_bucket_label,
    compute_operator_queue_impact,
    operator_queue_impact_signature,
    should_fire_operator_queue_impact,
)

# LOAD-BEARING RE-EXPORT — NOT AN UNUSED IMPORT. Do not delete; the `noqa`
# below marks a deliberate re-export, not a lint concession.
#
# issue #1283 Phase A, PR 6 of 6 (staged split): the stalled-review-reap
# free-function family (10 units -- see the module docstring for the full
# list and the corrected call-graph cohesion rationale; the 25-member
# dead-worker/session half is spun off to issue #1317) now lives in
# `charlie_work.stalled_review_reap`. Re-exported here, not re-declared, so
# every existing `charlie_work.workflow.<name>` import and monkeypatch
# target keeps resolving unchanged — the same pattern `config.py` uses for
# `RunnerAllocationConfig` and this file's own `.dispatch_selection` /
# `.escalation` / `.verdict_parsing` / `.rework_prompts` / `.ci_findings` /
# `.backlog_reachability` blocks above.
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


# LOAD-BEARING RE-EXPORT, NOT AN UNUSED IMPORT (issue #1317): the dead-worker
# family lives in `charlie_work.dead_worker_sweep`; every `workflow.<name>` import
# and monkeypatch target keeps resolving, as in the blocks above.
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


def _max_touched_file_line_count(diff: str, repo_root: Path) -> int:
    """Return the largest line count among files touched by ``diff`` (issue #1439).

    The review turn cap scales with the size of the files a diff touches, not
    the diff itself: a PR threading a 25k-line monolith costs the reviewer far
    more grep -> Read-window navigation than the diff's line count suggests.
    File sizes are read from ``repo_root`` (the orchestrator's checkout). For
    files not present there (e.g. newly added in the PR), the per-file added
    line count from the diff is used as the size -- a new file's size IS its
    added lines. Returns 0 for an empty diff.
    """
    _total, files = _diff_file_summary(diff)
    max_lines = 0
    for name, added, _deleted in files:
        if not name:
            continue
        candidate = name
        # Unified diff ``+++`` paths are prefixed with ``b/``; strip it so the
        # path resolves under ``repo_root``. A literal ``b/...`` file would be
        # vanishingly rare and only makes the lookup miss (falling back to the
        # added-line count), never reads the wrong file.
        if candidate.startswith("b/"):
            candidate = candidate[2:]
        path = repo_root / candidate
        line_count = 0
        if path.exists() and path.is_file():
            try:
                with path.open("r", encoding="utf-8", errors="replace") as handle:
                    line_count = sum(1 for _ in handle)
            except OSError:
                line_count = 0
        else:
            # New file (not present at repo_root): its size is the added lines.
            line_count = added
        if line_count > max_lines:
            max_lines = line_count
    return max_lines


def structure_turn_cap_multiplier(
    max_touched_file_lines: int, config: ReviewDispatchConfig
) -> int:
    """Structure-aware multiplier for the review turn cap (issue #1439).

    Returns ``turn_cap_large_file_multiplier`` (clamped to
    ``turn_cap_max_multiplier``) when ``max_touched_file_lines`` exceeds
    ``turn_cap_large_file_threshold``, else 1. A threshold of 0 disables the
    structure bonus (every diff uses the base cap).
    """
    threshold = config.turn_cap_large_file_threshold
    if threshold <= 0:
        return 1
    if max_touched_file_lines > threshold:
        return min(config.turn_cap_large_file_multiplier, config.turn_cap_max_multiplier)
    return 1


def resolve_review_turn_cap(
    base_max_turns: int,
    structure_multiplier: int,
    miss_streak: int,
    config: ReviewDispatchConfig,
) -> int:
    """Final reviewer turn cap after structure + miss-escalation (issue #1439).

    ``effective_multiplier = min(structure_multiplier + miss_streak,
    turn_cap_max_multiplier)``, clamped to a floor of 1.
    ``final_cap = base_max_turns * effective_multiplier``. A ``base_max_turns``
    of 0 (unlimited) stays 0.
    """
    if base_max_turns <= 0:
        return 0
    effective = min(
        max(structure_multiplier + miss_streak, 1),
        config.turn_cap_max_multiplier,
    )
    return base_max_turns * effective


def _diff_size_section(diff: str, threshold: int, diff_path: Path) -> str:
    """Return a prompt section warning about large diffs, or empty string.

    When the diff exceeds ``threshold`` content lines, this returns a Markdown
    section with a per-file summary and instructions to read the diff
    file-by-file rather than in one shot. When the diff is small or the
    threshold is 0, returns an empty string.
    """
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


# Fields the reviewer actually needs from pr.json. Excludes large fields that
# bloat the reviewer's context without aiding the review: ``comments`` (can be
# huge on active PRs), ``statusCheckRollup`` (separate checks.json is written),
# and ``createdAt``/``updatedAt`` (not used by the review rubric).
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
    """Return a copy of ``pr`` with only the fields the reviewer needs.

    Strips ``comments``, ``statusCheckRollup``, ``createdAt``, ``updatedAt``
    and other large fields that inflate the reviewer's token budget without
    aiding the review. The full PR data is not needed by the reviewer prompt
    (which references the file path, not inline content), and the reviewer
    reads the diff from ``diff.patch`` and checks from ``checks.json``.
    """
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
    """Return ``dispatch_failed_at`` entries inside the redispatch window."""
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


# No leading underscore: this is a deliberate cross-module wire contract
# with fleet_dispatch._add_launch_failures, which matches this prefix to
# exclude concurrency-deferred issues from launch-failure attention events.
# Matching the reason string (rather than cross-referencing the
# `deferred_by_concurrency` list) is deliberate: that list is truncated to
# _MAX_DEFERRED_CONCURRENCY_EXAMPLES entries in the persisted payload
# (issue #1005), but this `failures` map is not -- a set-membership check
# against the truncated list would silently re-report the 6th+ deferred
# issue as a genuine launch failure.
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
    """Decorator that turns StateLockBusy into a skipped CommandResult."""

    @functools.wraps(func)
    def wrapper(self: Any, *args: Any, **kwargs: Any) -> _CommandResult:
        try:
            return func(self, *args, **kwargs)
        except StateLockBusy:
            return _state_lock_busy_result("state lock held, skipped")

    return wrapper


def _summary_is_vacuous(summary: str) -> bool:
    """True when ``summary`` carries no reviewer content.

    Covers a blank/whitespace-only string, and the historical
    ``LEGACY_VACUOUS_SUMMARY`` placeholder (issue #784) that pre-#784
    cross-family code emitted for a verdict that was, in fact, content-free.
    This is the single definition of "there is nothing here to act on",
    used by ``record_review`` (write-time, issue #792): is there anything to
    derive from ``summary`` into ``required_changes`` when the caller
    didn't supply a structured list?

    Deliberately does *not* do anything smarter than an equality check
    against one known, exported constant -- a referent/keyword classifier
    over free-form reviewer prose was evaluated and rejected (issue #792)
    because it misclassified genuine, specific findings (e.g. architectural
    gaps with no file/line reference, or "CI failed on Lint; push a fix")
    as content-free. The only text this function is entitled to call
    vacuous is text our *own* code emitted as a known placeholder, not text
    a reviewer wrote that merely looks terse or unstructured.
    """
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
    """Render the $test_adequacy_section packet block from Tier-1 facts.

    Returns "" when facts is None (gate disabled — caller in review() passes
    None in that case) or when there is nothing to report. Mirrors the
    _janitor_section pattern: plain function, no I/O, safe to call every pass.
    """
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
    """Render a test-adequacy hard-fail verdict as actionable reviewer feedback.

    This summary is passed to record_review as the review summary, which is
    rendered into rework.md. It must read as actionable feedback, not a raw
    dataclass dump.

    Args:
        verdict: The hard-fail TestAdequacyVerdict (ok=False).
        exempt_marker: The exempt marker string from config (e.g., "Test-exempt:").

    Returns:
        A non-empty templated string with untested product files and exemption
        instruction.
    """
    facts = verdict.facts
    untested_files = facts.untested_product_files
    added_loc = facts.added_product_loc

    # Build file list with LOC counts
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
    """Render the $static_probe_section packet block from a StaticProbeVerdict.

    Returns "" when ``verdict`` is None (probe disabled -- the caller in
    review() passes None in that case), mirroring
    ``render_test_adequacy_section``'s disabled contract.

    When enabled, this ALWAYS renders visible text -- even with zero findings
    and zero warnings -- rather than "" for a clean pass. This mirrors
    render_test_adequacy_section's own behavior of never going silent once
    its gate is enabled (that function always shows its facts block
    regardless of whether there is a problem to report): an advisory probe
    that goes silent on a clean run is indistinguishable, from the rendered
    packet alone, from one that never ran at all (issue #1260/#1261 design
    item 7's "zero-reads-as-green" concern applies to the clean case too,
    not only to internal errors).
    """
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


# Maximum per-worktree skip entries carried in the persisted
# `worktrees_reclaimed` event payload. Same idiom as
# `_MAX_DEFERRED_CONCURRENCY_EXAMPLES`: a full count (`skipped_count`) alongside a
# truncated example list (`skipped_examples`), so a standing backlog of
# stuck worktrees doesn't re-emit the full list into events.db every
# interval, while a normal-sized backlog still carries every reason string
# through (issue #1012 -- clean_worktrees computes a distinct `reason` per
# skip but the event used to keep only `skipped_count`).
_MAX_SKIPPED_WORKTREE_EXAMPLES = 20

# Bound on concurrent `gh` subprocesses spawned by _prefetch_blocker_data() to
# warm the dependency cache across every ready issue. I/O-bound fan-out width,
# not a CPU budget; kept modest to stay clear of GitHub's secondary rate
# limits. See issue #870.
_MAX_PREFETCH_WORKERS = 8


# state.json key holding the one-time record of worker-PR merges that predate the
# #502 post-merge tripwire. Named here rather than inlined so the arming logic and
# the tests that pre-arm it cannot drift apart on a string literal.
UNAUTHORIZED_MERGE_BASELINE_KEY = "unauthorized_merge_baseline"

# state.json key holding the ongoing acknowledgment set for post-arming
# unauthorized-merge findings (issue #673). The baseline (#510) suppresses
# *pre-arming* history once; this set suppresses *post-arming* findings that a
# human or automated remediation has explicitly triaged, so a confirmed,
# already-actioned finding stops pinning ok=False on every subsequent pass.
# Like the baseline it is an explicit set of PR numbers (never a high-water
# mark) and is only ever populated by an explicit `charlie tripwire ack` action
# — the tripwire never auto-acknowledges, or it would defeat itself.
UNAUTHORIZED_MERGE_ACK_KEY = "unauthorized_merge_acknowledged"

# state.json key holding the durable first-detection record for post-arming
# unauthorized-merge findings (issue #933). A `{pr_number: {detected_at, head,
# issue, decision, ...}}` map, written the first time a finding is reported and
# not rewritten while the finding stays open, so the
# `unauthorized_merge_detected` event fires exactly once per PR instead of once
# per pass. `ack_unauthorized_merge` deletes the entry, so the map holds
# *currently-open announced findings* — bounded by the open set, not growing
# with every PR ever found, and a finding re-detected after its ack is withdrawn
# announces again instead of returning silently.
#
# Once-per-PR is the whole point. The tripwire re-detects the same unacked
# finding on every pass — that is the 21-pass ok=False streak #933 was filed on
# — so a per-pass event would be a second unbounded stream restating one fact
# indefinitely, which is the "a control that can never go quiet is not a
# control" failure the baseline and the ack set both exist to prevent.
#
# This is a *record*, not a suppressor: unlike the baseline and the ack set it
# is never consulted by `_apply_unauthorized_merge_baseline`, so a finding
# stays reported (and keeps pinning ok=False) until it is explicitly acked.
# Presence here silences the event, never the finding.
UNAUTHORIZED_MERGE_DETECTED_KEY = "unauthorized_merge_detected"


# Issue #934: an operator who legitimately adjudicates and merges a worker PR
# whose recorded review decision is stale, absent, or pending has no way to
# record that adjudication, so every legitimate operator merge becomes a
# tripwire finding. ``merge_authorize`` writes an ``authorized_override`` into
# the PR's ``review-decision.json``; the tripwire and ``merge-check`` treat an
# override whose ``authorized_sha`` matches the live head as explicit
# authorization. This helper extracts and validates that override from a
# decision dict so both consumers share one enforcement point.
#
# An override that does not name a non-empty SHA or a non-empty reason is not a
# valid override — it is treated as absent so the control never reads a
# malformed record as authorization. A control that can be silenced with an
# empty reason is no control, and an authorization that does not name the SHA
# it authorizes reintroduces the exact hole (#802/#804: rebase moved the head
# after the decision was recorded) the SHA-binding exists to close.


def _authorized_override_matches(decision: dict[str, Any], live_head_sha: str | None) -> bool:
    """Return ``True`` if ``decision`` carries a valid override for ``live_head_sha``.

    Shared by ``_detect_unauthorized_merges`` (the post-merge tripwire) and
    ``merge_check`` (the pre-merge preflight) so the two paths cannot drift on
    what counts as authorization. Both must answer the same question — "is
    there an explicit, SHA-bound, reason-bearing authorization for this head?"
    — or a merge that passes the preflight still trips the post-merge control.
    """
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


# Caps for the error detail carried in the `loop_completed` payload. The
# loop-body `errors` list is unbounded by construction — one entry per PR that
# raised — and this payload lands in both the capped 200-entry `events` array in
# state.json and the unlimited events.db, so a single bad pass could otherwise
# push dozens of full exception strings through both.
_LOOP_ERROR_MAX_PRS = 20
_LOOP_ERROR_MAX_DETAILS = 5
_LOOP_ERROR_DETAIL_CHARS = 300

# Cap for the issue-number list in the ``rework_issue_fetch_skipped`` event.
# A repo-wide gh outage can make every rework candidate's ``issue_view``
# fail in one pass; the list is capped so one such pass cannot push an
# unbounded payload through the 200-entry event ring.
_REWORK_ISSUE_FETCH_SKIPPED_MAX_ISSUES = 20
_REWORK_ISSUE_FETCH_SKIPPED_REASON_CHARS = 300
# Cap for the distinct-reason set. A single pass can mix failure modes that
# want opposite operator responses -- one issue 404'd because it was deleted
# (stop retrying), another timed out transiently (retry). Keeping only the
# first exception as ``reason`` (issue #970) collapses those into one
# representative and loses the distinction. This mirrors ``summarize_loop_errors``'
# ``max_details`` idiom: a small distinct set, capped with an explicit
# ``reasons_truncated`` count rather than silently dropped.
_REWORK_ISSUE_FETCH_SKIPPED_MAX_REASONS = 5


def _build_rework_issue_fetch_skip_payload(
    failures: list[tuple[int, Exception]],
    *,
    max_issue_numbers: int = _REWORK_ISSUE_FETCH_SKIPPED_MAX_ISSUES,
    reason_chars: int = _REWORK_ISSUE_FETCH_SKIPPED_REASON_CHARS,
    max_reasons: int = _REWORK_ISSUE_FETCH_SKIPPED_MAX_REASONS,
) -> dict[str, Any]:
    """Summarize per-issue ``gh.issue_view`` failures into a bounded payload.

    ``rework_issue_fetch_skipped`` is intentionally one event per pass, not
    one per issue, so a repo-wide ``gh`` outage does not emit N events for
    the same root cause. The issue list is capped with an explicit
    ``issue_numbers_truncated`` count so the record does not understate the
    number of affected issues. The reason uses the first exception as a
    representative root cause.

    ``reasons`` keeps up to ``max_reasons`` *distinct* ``(reason, error_type)``
    pairs (issue #970). A single pass can mix failure modes that want opposite
    operator responses -- one issue 404'd because it was deleted (stop
    retrying), another timed out transiently (retry) -- and a single
    representative ``reason`` collapses that distinction. Dedup is by
    ``(reason, error_type)`` so a repeated identical outage does not crowd out
    a rarer distinct one, matching ``summarize_loop_errors``' ``error_details``
    shape. ``reason``/``error_type`` are retained as the first representative
    for backward compatibility with the #940-style consumer that reads a
    single ``reason``.
    """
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

    # Distinct (reason, error_type) pairs, preserving first-seen order so the
    # representative above is always ``reasons[0]``. Dedup is on the truncated
    # reason text + class name, not the raw exception, so two exceptions with
    # the same message and class count as one root cause.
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
    """Summarize `_loop_body`'s `errors` list into a bounded event payload.

    `loop_completed` previously kept only `error_count`, so a pass that reported
    ``"loop completed with 1 PR error(s)"`` left no stored artifact naming *which*
    PR — diagnosing a live finding meant reading the detector source and
    re-deriving the candidate set by hand (issue #933).

    PR numbers are the cheap, high-value half and are emitted first and most
    generously; free-text detail is the expensive half and is truncated hard.
    Both are capped with an explicit ``*_truncated`` count rather than silently
    dropped, so a reader can always tell a complete list from an elided one — a
    silent cap would reproduce the same "the record understates the problem"
    failure this function exists to fix.

    The two ``*_truncated`` counts are over **different populations**, which the
    similar names hide: ``error_prs_truncated`` counts elided *distinct PRs*
    (deduped), while ``error_details_truncated`` counts elided *error entries*
    (not deduped — several entries can share one PR). So ``error_prs_truncated:
    6`` alongside ``error_details_truncated: 23`` is consistent, not a
    contradiction; they answer "how many more PRs" and "how many more failures".
    """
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


# ---------------------------------------------------------------------------
# Issue #1132: foreign_issue_ref self-heal helpers.
#
# ``_mark_foreign_issue_ref`` is an existing OrchestratorApp method (modified
# in-place for confirmation counting); these are module-level free functions
# because OrchestratorApp is at its attachment-point ceiling and cannot take
# new members. They operate on state.json under ``state_lock`` so they are
# safe to call from the per-PR loop body.
# ---------------------------------------------------------------------------


def _should_reprobe_foreign_marker(
    marker: dict[str, Any], now: datetime, reprobe_hours: int
) -> bool:
    """True if a parked ``foreign_issue_ref`` marker is old enough to re-probe.

    The cadence is measured from ``last_reprobe_at`` if present (the most
    recent re-probe), otherwise from ``detected_at`` (the original park
    time). A marker with no parseable timestamp is re-probed immediately —
    it predates the #1132 schema and its age is unknown.
    """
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
    """Remove the ``foreign_issue_ref`` marker from a PR's state entry.

    Returns True if a marker was present and removed, False otherwise.
    Used by the self-heal re-probe path (issue #1132): when a parked marker's
    issue now resolves via ``issue_view``, the marker is cleared so the next
    pass resumes per-PR processing instead of skipping.
    """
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
    """Reset the re-probe clock on an existing ``foreign_issue_ref`` marker.

    Called after a re-probe still raised ``GitHubNotFoundError`` (the issue is
    genuinely absent): ``last_reprobe_at`` is stamped so the next re-probe is
    gated from this point, not from the original park time. Preserves
    ``detected_at`` and ``confirmations``.
    """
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


# The two statuses that mark an issue as parked in the ``agent:human-needed``
# sink. Every escalation transition (``_escalate_issue``) sets one of these;
# the de-escalation sweep selects on the same pair (``_maybe_deescalate_mechanical``).
# Centralized so the sink census and the sweep cannot drift apart on what
# "in the sink" means. Issue #1083.
#
# Relocated to ``state.SINK_STATUSES`` (issue #1765) so ``unescalate()`` and
# both escalated-label self-heal sweeps (dispatch-side and reconcile-side)
# share this exact set instead of each keeping their own "escalated"-only
# literal. Kept as a module-level alias since this name predates the move
# and nothing outside this module needs to change.
_SINK_STATUSES: frozenset[str] = SINK_STATUSES

# Issue #1383: cross-pass infra_blocked escalation tracking. The
# OrchestratorApp instance is rebuilt per repo per pass (fleet_loop), so
# instance-level state cannot track "persistence across N passes." This
# module-level dict, keyed by repo_root string, survives across passes
# within the same supervisor process -- exactly the scope AC3 needs:
# "one operator escalation per window, not one per PR per pass." Each
# entry records the consecutive-pass count of infra_blocked observations,
# the datetime of the last ``infra_blocked_escalated`` emission (or None
# if none has been emitted yet), and the correlation_id of the pass that
# last incremented the counter (so multiple infra-blocked PRs encountered
# within the same ``review()`` pass increment the counter at most once).
# Reset to zero/None/None when a pass observes no infra_blocked PRs (the
# infra condition cleared).
_infra_blocked_window: dict[str, dict[str, Any]] = {}


def sink_census(state: dict[str, Any]) -> set[int]:
    """Return the set of issue numbers currently parked in the sink.

    The sink is the set of issues whose state entry carries a terminal
    ``status`` of ``"escalated"`` or ``"blocked"`` -- the in-state mirror of
    the escalation GitHub labels (``agent:human-needed`` for a judgment
    escalation, ``agent:operator-queue`` for a mechanical one since issue
    #1266; both share the same ``status`` value, so this census counts both
    without needing to know which). This is a point-in-time census read
    directly from ``state.json``'s ``issues`` map, deliberately not a
    GitHub-label query: it is cheap, deterministic, and matches the same
    source of truth the orchestrator's own de-escalation sweep selects
    candidates from, so the metric and the sweep agree on the population.

    Used by ``_loop_impl`` to compute the issue #1083 sink metric: a
    before/after diff around ``_loop_body`` yields arrivals
    (``after - before``), and the after-set size is the population.
    """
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
    """True when a ``state.json`` issue entry matches the operator-queue
    criteria: a mechanical escalation (``status == "escalated"`` and
    ``reason_class == "mechanical"``) -- the in-state mirror of the
    ``agent:operator-queue`` GitHub label (issue #1266). ``status ==
    "blocked"`` is never mechanical (``blocked`` is a reviewer verdict,
    always ``reason_class == "judgment"``), so a blocked entry never
    matches.

    Single point of enforcement for this predicate (issue #1768 review
    finding 3): both ``operator_queue_depth`` below and the ``charlie
    operator-queue`` CLI command (``orchestration.github_ops_operator_queue``)
    read it, instead of each re-declaring the same two-field check and
    risking the two drifting apart on what "the operator queue" means.
    """
    return entry.get("status") == "escalated" and entry.get("reason_class") == "mechanical"


def operator_queue_depth(state: dict[str, Any]) -> set[int]:
    """Return the set of issue numbers currently parked on the operator queue.

    Issue #1314 item 3. The operator queue is the subset of the sink
    (``sink_census``) matching ``is_operator_queue_issue`` -- narrower than
    the sink, which also includes judgment escalations
    (``agent:human-needed``) and reviewer-``blocked`` verdicts. Issue
    #1768's ``operator_queue_impact`` signal deliberately measures the
    broader sink, not this narrower set (the real "fresh-eyes" root that
    motivated #1768 is itself a judgment escalation), so a root that alert
    names may not appear in this function's result or in ``charlie
    operator-queue``'s listing -- look the issue number up directly.

    This is a point-in-time census read directly from ``state.json``'s
    ``issues`` map, deliberately not a GitHub-label query: it is cheap,
    deterministic, and matches the same source of truth the de-escalation
    sweep selects candidates from, so the gauge and the sweep agree on the
    population.
    """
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


# Issue #713: canonical key sets each prompt writer supplies to
# ``render_prompt`` -- the explicit ``values`` dict, excluding the dynamic
# ``$section_*`` partials ``section_variables`` discovers on disk. Used by
# ``check_prompt_template_drift`` to fail fast -- at supervisor startup and
# in CI -- when a repo-local flat whole-file override references a
# placeholder the writer no longer provides. This is the durable,
# structural fix for the bug class where a sibling repo's flat ``rework.md``
# override kept ``$review_summary`` after commit 5844c34 (PR #661) renamed
# the writer's slot to ``$dispatch_note`` / ``$required_changes_section``:
# ``render_prompt``'s strict mode catches the crash at dispatch time, but
# nothing caught it *before* dispatch, so it stayed live-armed on a running
# process until the next rework dispatch actually fired.
#
# The subset direction is deliberate: an override legitimately uses fewer
# placeholders than the writer supplies (a sibling repo's ``worker.md`` uses 6
# of these 8 worker keys), so the check fails only when the template reaches
# for a placeholder the writer never provides -- never when it merely
# ignores one the writer does. The reverse direction (every supplied key
# used) is not an error; at most a lint.
#
# Kept honest against the real writers by the registry-drift guard in
# ``tests/test_prompt_template_drift_check.py``, which monkeypatches
# ``render_prompt`` to capture the keys the writer actually passes and
# asserts these frozensets match exactly.
WORKER_PROMPT_KEYS: frozenset[str] = frozenset(
    # OrchestratorApp._write_worker_prompt -- the literal ``values`` dict
    # passed to ``self._render`` (see the writer below in this file).
    {
        "issue_number",
        "issue_title",
        "issue_url",
        "issue_body",
        "issue_body_block",
        "issue_comments",
        "branch_name",
        # Issue #1444: the module-map section, derived from the live tree at
        # packet build time by ``build_module_map``. Empty string when the map
        # could not be derived (fail-soft: omitted section + a
        # ``worker_module_map_failed`` warning event), never a dispatch
        # failure.
        "module_map",
        # Issue #1460: the attachment-point placement clause, gated on
        # `.attachment-budgets/` presence. Empty string when the marker
        # is absent or fails to load (fail-soft: omitted clause + a
        # ``worker_attachment_budget_failed`` warning event), never a
        # dispatch failure. Deliberately NOT added to REWORK_PROMPT_KEYS --
        # the rework lane receives budget findings via the review packet's
        # `$attachment_budget_section` instead.
        "attachment_budget",
        # The test command, resolved by ``prompt_test_command`` (config
        # override, else derived from the consumer's pyproject.toml, else a
        # pointer to the repository's own docs). Always supplied, never empty.
        # The step sentence and execution contract follow the command's form
        # (hand-picked, or ``ci-fleet test``).
        "targeted_test_command",
        "full_suite_command",
        "test_step_instruction",
        "test_execution_contract",
    }
)
REWORK_PROMPT_KEYS: frozenset[str] = frozenset(
    # _render_rework_prompt -- the literal ``values`` dict passed to
    # ``render_prompt`` (see the writer below in this file).
    {
        "pr_number",
        "pr_title",
        "pr_url",
        "issue_number",
        "dispatch_note",
        "dispatch_note_block",
        "required_changes_section",
        "branch_name",
        # Same resolution as the worker prompt's (``prompt_test_command``).
        "targeted_test_command",
        "full_suite_command",
        "test_step_instruction",
        "test_execution_contract",
    }
)

# Issue #1265: every writer of a review-decision verdict must say WHERE the
# decision came from. This is a distinct field from the pre-existing
# ``session_metrics.verdict_source`` (set in ``_reap_review_verdicts``,
# meaning "which parser found the reviewer's fenced verdict block" --
# log/events/file:{source}). ``verdict_provenance`` instead means "which
# mechanism produced this verdict at all" and is required (no default,
# anywhere) on every ``record_review`` call and on the two writers that
# bypass ``record_review`` entirely (``_update_approval_head``'s carry-
# forward patch, and the pending-reset template). Follows the same
# plain-string-checked-against-a-set convention ``record_review`` already
# uses for ``decision`` -- deliberately not an Enum type.
#
# Mapping (one call site can share a value; a value need not have exactly
# one call site -- ``carried_forward`` has none in ``record_review`` at all,
# it is stamped directly by ``_update_approval_head``):
#   ci_gate_auto_reject       -- review()'s CI-gate reject (sole failing
#                                check, and the co-occurring-janitor-failure
#                                variant added by #1258/#1286)
#   test_adequacy_auto_reject -- review()'s test-adequacy hard-gate reject
#                                (issue #179; a distinct mechanism from the
#                                CI gate, not folded into it)
#   fresh_llm_review          -- _reap_review_verdicts (a live reviewer's
#                                parsed verdict)
#   stranded_reconciliation   -- _reconcile_stranded_verdicts (issue #736: a
#                                completed on-disk verdict whose state write
#                                was lost, re-ingested from review-
#                                decision.json -- not a fresh decision)
#   rescue_review             -- rescue-tier review's approve
#   operator_manual           -- cli.py's ``charlie verdict`` command
#   carried_forward           -- _update_approval_head (never via
#                                record_review; stamped directly on the
#                                decision-file patch and all three
#                                verdict_carried_forward_* event payloads)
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

# Issue #1784 (job-cannon #1320 follow-up): the subset of
# ``VERDICT_PROVENANCE_VALUES`` that constitutes proof someone -- human or
# LLM -- actually examined content, as opposed to a deterministic gate
# auto-rejecting without reading anything. ``record_review``'s no-op-cap
# checkpoint reset (state_record_review.py) only fires for a
# ``request_changes`` verdict carrying one of these:
#   fresh_llm_review -- a live reviewer read the diff.
#   operator_manual  -- a human explicitly ran ``charlie verdict``.
# Deliberately excluded, and why -- fails CLOSED by design (an allowlist,
# not a denylist: a future provenance value defaults to untrusted, not
# trusted):
#   ci_gate_auto_reject/test_adequacy_auto_reject -- deterministic gates;
#     neither one is a reviewer reading the diff for genuine progress (the
#     concrete false-escalation-inversion bug this constant fixes was a
#     CI-red short-circuit resetting the counters on every sync-merge-only
#     head).
#   stranded_reconciliation -- re-labels whatever provenance the original,
#     now-lost verdict actually had (which could itself have been one of
#     the two gates above); this constant cannot see through that.
#   rescue_review -- only ever recorded for an "approved" decision (see
#     state_rescue.py), so it never reaches the request_changes branch this
#     constant gates; omitted rather than included-but-dead.
#   carried_forward -- never reaches record_review at all (see the mapping
#     comment above).
NO_OP_RESET_PROVENANCES: frozenset[str] = frozenset({"fresh_llm_review", "operator_manual"})


def check_prompt_template_drift(
    config: OrchestratorConfig, *, search_dirs: Sequence[Path] = ()
) -> list[PromptTemplateError]:
    """Static placeholder-subset check for every configured prompt template.

    For each template dispatch will render -- the configured worker/rework
    templates from ``DispatchConfig`` and ``ApiWorkerConfig`` -- resolve it the
    way dispatch would (repo-local override first, then the package default)
    and assert every ``$placeholder`` it references (after expanding the
    ``$section_*`` partials it pulls in) is a subset of the key set the
    corresponding writer supplies together with the section variables
    discovered on disk. Returns a list of :class:`PromptTemplateError` values,
    one per drifting template; an empty list means every configured template
    is safe to render.

    Pure static check: no dispatch, no worker, no network. It reads template
    and section files off disk only, so it runs at supervisor startup
    (``OrchestratorApp.__init__``) and in CI -- catching the #713 bug class
    (a flat override armed with a stale placeholder) before it can crash a
    live dispatch.

    A configured template name that resolves to no file (a typo, or a custom
    name neither the override nor the package ships) is skipped here: that is
    a separate config error dispatch surfaces as a ``FileNotFoundError``, not
    placeholder drift, and conflating the two would muddy the drift report.
    """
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
        # A partial inside a section variant is reachable only when that variant
        # is active, so a stale placeholder there would stay armed until the
        # matching consumer dispatches. Check the base set and every variant on disk.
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
    """Return True if a comment body *begins* with the orchestrator's provenance marker.

    Deliberately a prefix test, not a substring test. ``_comment_pr`` writes the
    marker as the literal first line, so a prefix check catches every comment this
    process posts -- and a substring check would catch strictly more than that, in
    the one direction that costs real findings.

    The extra case a substring check would swallow: GitHub's "Quote reply" inserts
    the *raw markdown* of the quoted comment, HTML comments included, as a
    blockquote above the reply. Quote-replying to one of our ``request_changes``
    comments is a natural way for a human to respond point by point, and the
    resulting body contains the marker without starting with it. Under a substring
    test that whole comment -- quote plus whatever new finding the human wrote
    below it -- is dropped from ``required_changes`` silently.

    Dropping a genuine human finding is worse than ingesting one of our own
    comments, so this predicate is written to fail toward ingestion.
    """
    body = item.get("body")
    return isinstance(body, str) and body.lstrip().startswith(ORCHESTRATOR_COMMENT_MARKER)


def _is_bot_comment(item: dict[str, Any]) -> bool:
    """Return True if a comment/review author is a GitHub App/bot account.

    Uses the API-supplied ``user.type``/``author.type`` or ``author.is_bot``
    discriminator. Does not rely on a hardcoded login list.

    This catches genuine GitHub Apps (Aviator, dependabot, ...) but *not* the
    orchestrator itself, which posts under a user token -- see
    ``ORCHESTRATOR_COMMENT_MARKER``.
    """
    user = item.get("user")
    if isinstance(user, dict) and user.get("type") == "Bot":
        return True
    author = item.get("author")
    if isinstance(author, dict):
        if author.get("type") == "Bot" or author.get("is_bot") is True:
            return True
    return False


def _gh_api_list(gh: GitHubLike, path: str) -> list[dict[str, Any]]:
    """Call ``gh api --paginate <path>`` and return a list, swallowing errors."""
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
    """Fetch an Actions job's plaintext log via ``gh api`` (issue #1686).

    ``repos/{owner}/{repo}/actions/jobs/{id}/logs`` is the read-only channel
    the collect-gate exemption evidence rides: the gate prints a
    ``COLLECT-GATE-EXEMPTION`` marker to stdout, the Actions job log
    preserves it, and the review packet parses it back out. ``{owner}`` and
    ``{repo}`` are literal ``gh api`` placeholders substituted from the
    checkout remote -- the same pattern ``fleet_registry.py`` already uses.
    The endpoint redirects to a signed download URL, which ``gh api``
    follows automatically.

    Returns ``None`` on any failure (endpoint needs ``actions: read``, which
    the orchestrator token already holds for ``actions_job``) -- the caller
    renders "evidence unavailable" rather than treating a missing log as a
    waiver.
    """
    result = gh.run(
        ["api", f"repos/{{owner}}/{{repo}}/actions/jobs/{job_id}/logs"],
        allow_failure=True,
    )
    if isinstance(result, GitHubRunResult):
        return result.value if result.ok and isinstance(result.value, str) else None
    return result if isinstance(result, str) else None


def _commit_timestamp(gh: GitHubLike, sha: str | None) -> str | None:
    """Return the committer-date ISO 8601 timestamp of commit ``sha``, or None.

    Wraps ``gh.commit(sha)`` (``gh api repos/{owner}/{repo}/commits/{sha}``) and
    reads ``commit.committer.date`` -- the moment the commit landed on the
    branch, which is what the external-findings upper bound (issue #998) needs
    to compare against comment timestamps. The author date is user-settable and
    can be backdated, so it is *not* used as the cutoff; the committer date is
    the GitHub-recorded landing time.

    Errors are returned as ``None``, never raised -- consistent with this
    repo's errors-as-values invariant. A ``None`` return tells
    ``_collect_external_findings`` to skip the upper bound entirely (fail
    toward ingestion): losing a genuine human finding is the expensive
    direction of this filter, and a missing commit timestamp must not silently
    drop comments.
    """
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
    # Fall back to the author date only if the committer date is entirely
    # absent -- rare, but a squash with a crafted author/committer split could
    # leave committer empty. Author date is less authoritative (settable) but
    # still bounds the comment window better than no cutoff at all.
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
    """Collect non-bot human feedback from the three external PR surfaces.

    Fetches issue-level comments, review bodies, and inline review comments.
    Returns a flat list of markdown bodies ready to be folded into
    ``review-decision.json`` at record time.

    Three provenance/content filters apply, and they are deliberately
    different in kind:

    * **Bots** are excluded by author (``user.type == "Bot"``) -- GitHub Apps
      such as Aviator have their own identity, so identity is a sound
      discriminator for them.
    * **The orchestrator's own comments** are excluded by *body marker*, not by
      author. The orchestrator posts through a user token, so its comments are
      indistinguishable by identity from a genuine human review by the same
      person, and filtering on that login would drop exactly the findings #950
      exists to ingest. See ``ORCHESTRATOR_COMMENT_MARKER``.
    * **Reviewer-session crash summaries** are excluded by *body content*
      (issue #1269, W12): ``_extract_review_session_summary`` posts these
      when a reviewer dies without a verdict, and every one predating the
      ``ORCHESTRATOR_COMMENT_MARKER`` stamp (added #1242/55cecd9) carries no
      marker for the filter above to catch -- they were ingested as if they
      were genuine human findings. See ``body_has_crash_signature``. This
      filter only stops *new* ingestion; already-persisted poisoned records
      are cleaned separately, at render time, by
      ``rework_prompts._render_required_changes_section``.

    ``since``, when given, is the previous round's *upper* bound -- the
    ``before`` timestamp that round persisted in ``review-decision.json``
    (falling back to that round's ``reviewed_at`` only when no ``before`` was
    recorded; see ``record_review``'s contiguity note). An item timestamped
    at or before ``since`` was already visible -- either surfaced in a prior
    round's ``required_changes`` or predating review entirely -- so it is
    skipped. This is what stops a rework loop from re-ingesting the same stale
    findings on every round: without it, ``_write_rework_prompt`` buries the
    one new finding under the full comment history every time.

    ``before``, when given, is the *current* round's ``reviewed_head_sha``
    committer-date timestamp (see ``_commit_timestamp``). An item timestamped
    strictly after ``before`` is skipped. This is the upper bound that closes
    issue #998: a worker's own rework reply ("Reworked in <sha>, here is what
    I changed") is machine-generated, posted through the worker's path (no
    ``ORCHESTRATOR_COMMENT_MARKER``), and -- critically -- posted *after* the
    rework commit it describes, which is exactly the head the reviewer is now
    reading. Cutting ingestion off at that head's commit time drops the reply
    without any cooperation from the worker's posting path, and it also stops
    findings the worker has already addressed from being re-presented every
    round. The same account/``type=User`` constraint that defeated an
    identity-based fix in #997 applies here too, so the cutoff is temporal,
    not by author: a genuine human comment posted *before* the reviewed head
    is still ingested (asserted positively by
    ``test_worker_rework_reply_is_not_ingested_as_external_finding``).

    Contiguity contract: ``since`` and ``before`` together partition the
    comment timeline into per-round half-open windows ``(since, before]``, and
    the next round's ``since`` is this round's persisted ``before``. A comment
    in the gap ``(before, reviewed_at]`` -- posted after the reviewed head
    landed but before the verdict was written -- is excluded by ``before``
    this round and recovered by ``since`` next round. Deriving ``since`` from
    ``reviewed_at`` instead would drop such a comment forever (it satisfies
    ``item_dt <= reviewed_at``), violating the fail-toward-ingestion
    invariant. This is pinned by
    ``test_human_comment_in_before_to_reviewed_at_gap_surfaces_next_round``.

    GitHub's list endpoints disagree on which field carries the timestamp --
    issue comments and inline review comments use ``created_at``, top-level
    review bodies use ``submitted_at`` -- so both are checked per item. An
    item with neither field (or an unparsable one) is never skipped by either
    bound: losing a genuine finding is the expensive direction of this filter
    (see ``test_human_quote_reply_to_orchestrator_comment_is_still_ingested``).
    Likewise, if ``before`` cannot be parsed (or the commit timestamp could
    not be resolved at the call site) the upper bound is not applied -- the
    filter fails toward ingestion, never toward silent suppression.

    Issue #1269 (W12): the three surfaces are walked and combined into one
    list first, and *that* combined list is deduplicated by exact-string
    equality (``dict.fromkeys``, first-occurrence order preserved) at the
    end -- the end-position dedup is required precisely because duplicates
    are cross-surface, not just within one: a reviewer-session crash summary
    is frequently reposted byte-for-byte across issue comments and review
    bodies within the same round (the crash-recovery path posts to more
    than one surface), so deduplicating each surface independently before
    combining would miss exactly the duplicates this exists to catch. Exact
    equality only, no whitespace normalization beyond the existing
    ``.strip()`` above: two genuinely different findings that happen to
    share a substring must stay distinct.
    """
    bodies: list[str] = []
    owner_repo = "{owner}/{repo}"

    surfaces = (
        # A PR is also an issue, so issue-level comments live here.
        f"repos/{owner_repo}/issues/{pr_number}/comments",
        # Top-level PR review bodies.
        f"repos/{owner_repo}/pulls/{pr_number}/reviews",
        # Inline review comments on specific diff lines.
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

    # Issue #1269 (W12): collapse exact-duplicate bodies (see docstring
    # above). dict.fromkeys preserves first-occurrence order in O(n).
    return list(dict.fromkeys(bodies))


# Issue #1268 (W11), item 2: bound how much verdict prose a single
# ``record_review`` events.db row can carry. events.db is append-only and
# unbounded (unlike the capped in-memory events ring), so unbounded reviewer
# prose would grow the DB file without limit; the round-K archive (above) is
# the full-text source of truth, this is an observability-only copy. A
# distinct helper from ``_truncate_reason`` deliberately: that one has
# existing callers depending on its 200-char/``"..."`` contract, and
# retuning it for a 16KB/``"...truncated"`` use would risk their behavior.
_EVENT_TEXT_MAX_BYTES = 16 * 1024
_EVENT_TRUNCATE_MARKER = "...truncated"


def _truncate_for_event(text: str, max_bytes: int = _EVENT_TEXT_MAX_BYTES) -> str:
    """Truncate ``text`` to at most ``max_bytes`` UTF-8 bytes for an event payload.

    Byte-based, not character-based -- the budget is a DB-row-size concern,
    and reviewer prose is not guaranteed ASCII. ``errors="ignore"`` on the
    final decode can drop a partial multi-byte character sitting exactly at
    the cut boundary, so the truncated result's encoded length is only
    guaranteed to be ``<= max_bytes``, not exactly equal to it.
    """
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    marker_bytes = _EVENT_TRUNCATE_MARKER.encode("utf-8")
    keep = max(0, max_bytes - len(marker_bytes))
    return encoded[:keep].decode("utf-8", errors="ignore") + _EVENT_TRUNCATE_MARKER


def _format_stale_base_alarm_message(pr_number: int, attempts: int, reason: str) -> str:
    """Human-readable alarm message for an approved PR whose base is not current."""
    pass_str = "pass" if attempts == 1 else "passes"
    if reason == "base_stale":
        detail = "base is stale"
    elif reason == "compare_unavailable":
        detail = "base freshness comparison unavailable"
    else:
        detail = f"base is not current (reason: {reason})"
    return f"PR #{pr_number} approved but {detail} for {attempts} consecutive {pass_str}"


def _is_rerun_already_running_error(error: str) -> bool:
    """Return True if a ``gh run rerun`` error means the run is still in progress.

    Kept as the ``_wf.`` seam its callers use; the classifier itself lives in
    ``infra_rerun_refusal.is_rerun_already_running`` (shared with the aggregate heal lane).
    """
    return _refusal.is_rerun_already_running(error)


def _try_reap_blocked_foreign_writer(
    failed_result: Any,
    config: OrchestratorConfig,
    state_file: Path,
    issue_number: int,
    sessions_dir: Path,
) -> bool:
    """Attempt to reap an idle foreign writer at the blocked-environment cap.

    Issue #1423: when the ``blocked_environment_at`` counter exhausts the
    ``max_auto_redispatch`` cap for a ``worktree_foreign_writer`` failure,
    the default action is to escalate the issue to a human. But a writer that
    was active on earlier passes and has since gone idle is a zombie the fleet
    itself launched and forgot — escalating it wastes a human's attention on
    a process the stall detector would have reaped if it could see it.

    This helper reads the marker from the failed dispatch's worktree path and
    delegates to ``_reap_idle_foreign_writer`` (the single enforcement point
    for every reap-candidate guard + the activity probe + kill path). When the
    writer is idle past the threshold, it is reaped and the caller resets the
    counter instead of escalating. When the writer is still active, the caller
    escalates as before — escalation is reserved for a writer that is alive
    *and* active.

    Issue #1443 finding 2: the pid is no longer read from ``failed_result``.
    ``_reap_idle_foreign_writer`` derives it from the marker (single source of
    truth) so the pid can never disagree with the ``process_start_time``
    fingerprint passed to ``kill_process_tree``. ``failed_result`` is used
    only to locate the worktree path and confirm the failure kind.

    Issue #1443 review: ``sessions_dir`` is a required parameter (no default).
    Every production caller passes it explicitly; removing the default converts
    a silently-disabled own-live-session guard into an immediate ``TypeError``
    if a future call site drops or reorders the argument — the exact bug shape
    #1443 was filed to fix.

    Returns ``True`` when the writer was reaped, ``False`` otherwise (including
    when the failed result is not a foreign-writer block or the marker is gone).
    """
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
    """Return True if any PR for ``issue_number`` is open besides ``exclude_pr_number``.

    Used by ``unescalate`` to decide whether a terminal PR on GitHub is the
    *only* PR for the issue (issue #1391): when it is, the issue can be
    dropped to baseline in the same call instead of requiring a second
    ``unescalate --issue N`` to take the no-live-PR path. "Open" here means
    the state.json status is not ``merged`` or ``closed`` — the same
    predicate the PR resolution at the top of ``unescalate`` uses.
    """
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
        # Production composition only; tests use the ``fake_host`` fixture.
        self._host = host
        # Issue #2766: ``--ignore-pause`` for this process -- the worker launch
        # gate (fleet_pause.launch_pause_fields) stands down for a deliberate one-shot.
        self.ignore_pause = ignore_pause
        self.repo_root = repo_root
        self.paths = paths
        self.config = config
        # Single resolved view of every sentinel-style state-child config
        # value (devin.sessions_dir/session_manifest/session_results,
        # review_dispatch.reviews_dir, notify.file_path, claude_code.worktrees_dir)
        # -- see paths.resolved_layout. Safe to cache once: self.config is
        # assigned only here, never reassigned on a live instance.
        self._layout = resolved_layout(config, repo_root)
        self.gh = gh
        self.dry_run = dry_run
        self.write_gate = WriteGate(
            dry_run=self.dry_run, state_path=self.paths.state_file, repo=self.repo_root.name
        )
        self.fleet_dir_override = fleet_dir_override
        markdown_guard.bind_state_path(self.paths.state_file, self.repo_root.name)
        # Issue #1363: config_freshness's "exactly once per change" semantics
        # need a mtime cache that outlives a single pass but not the process
        # -- an in-memory dict on the (per-process, per-repo) app instance is
        # exactly that. Fresh at supervisor startup by design: an edit that
        # landed before this instance's first pass is not "stale since load"
        # for THIS instance, only an edit after.
        self._preflight_config_mtimes: dict[str, float] = {}
        # Make the event ring cap config-driven (issue #525).
        _state.EVENT_RING_SIZE = config.runtime.event_ring_size
        self.prompt_dirs: tuple[Path, ...] = prompt_override_dirs(config, repo_root)
        self.paths.ensure()

        # Issue #713: fail fast at startup if any configured prompt template
        # (repo-local override or package default) references a placeholder its
        # writer does not supply. A flat whole-file override that drifted out of
        # sync -- e.g. a stale ``$review_summary`` after the writer renamed it to
        # ``$dispatch_note`` -- would otherwise stay live-armed until the next
        # dispatch crashes with an uncaught PromptTemplateError (which is not
        # caught anywhere in src/). This mirrors the gh field-list self-check
        # below: a pure static gate that runs before any dispatch/review work.
        drift_errors = check_prompt_template_drift(self.config, search_dirs=self.prompt_dirs)
        if drift_errors:
            raise PromptOverrideDriftError(drift_errors)

        # Startup self-check: validate gh --json field lists against the
        # installed CLI. Fail fast before any dispatch/review/merge work.
        if isinstance(self.gh, GitHub):
            self.gh.validate_field_lists()

    @property
    def host(self) -> HostPorts:
        """Explicit ``host=`` if given, else the active ports, read at access time."""
        return self._host if self._host is not None else _host_current()

    @_guard_state_lock
    def status(self, *, use_cache: bool = True) -> _CommandResult:
        if use_cache and (cached := status_snapshot.read_status_snapshot(self)) is not None:
            return cached
        issues = self.gh.issue_list(self.config.labels.ready)
        # Issue #3118 (ADR-0010): the status snapshot is the foreman layer's
        # only issue source, and a foreman-owned issue is not always Ready —
        # a filed-but-unarmed issue carries only its ``foreman:<name>``
        # ownership label. Include every open issue carrying a
        # foreman-prefix label in the snapshot's ``issues`` list so a
        # foreman's Collect step sees its full owned set. The prefix comes
        # from LabelConfig; the foreman package is deliberately never
        # imported here (the import-direction test enforces that boundary).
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

        # Warm the blocker/dependency cache for every ready issue concurrently
        # before the serial per-issue lookups below run. See
        # _prefetch_blocker_data's docstring and issue #870: this is what
        # turns O(N) serial `gh` calls into one parallel batch.
        self._prefetch_blocker_data(issues + foreman_owned)

        # Check for blocked issues (dependency gate)
        truly_available, blocked_issues, _open_blockers_by_issue = self._filter_blocked_issues(
            available_issues
        )

        # Check for stalled sessions (read-only for status/roll-call)
        sessions_dir = self._layout.sessions_dir
        stalled_entries = _detect_stalled_sessions(sessions_dir, self.config)

        # Build workers list with health classification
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

        # Observe runner pool if feature is enabled
        runners_data = None
        if self.config.runner_scaling.enabled:
            from ci_fleet.charlie_work_adapter import format_runner_pool_state, observe_runner_pool

            try:
                # No state_dir here, so nothing is written either way today --
                # threaded anyway so the call site stays honest if one is ever
                # added, and so the dry-run call-site guard stays a bright line.
                pool_state = observe_runner_pool(
                    self.gh.ci_fleet_client(), self.config.runner_scaling, dry_run=self.gh.dry_run
                )
                runners_data = format_runner_pool_state(pool_state)
            except Exception:
                # Don't fail status() if runner observation fails
                runners_data = None

        # Issue #1766 review: `linked_prs` and `unlinked_prs` must resolve a
        # PR's issue with the SAME validator the merge lane itself uses
        # (`reap_loop._loop_body`'s `branch_validator`), or a stale
        # `agent/issue-709-...` branch (#1229) can resolve differently on
        # each side -- appearing in both lists, or in neither, instead of
        # exactly one.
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
        # Issue #1766: the merge lane's per-PR loop skips
        # any open PR with no resolvable linked issue before it ever touches
        # `linked_prs` above -- such a PR is otherwise invisible to every
        # operator-facing surface. This is the "current set at any time"
        # view (the edge-triggered `pr_unlinked_skipped` event is the
        # complementary transition log); reads only this call's own already-
        # fetched `prs` and `state["prs"]`, so it adds no GitHub calls.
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
            # Issue #944: ready_issue_count above is the ready-FILTERED count,
            # so "0 ready issues" and "0 issues at all" print identically. This
            # is the unfiltered view: how big the backlog really is and which
            # gate is rejecting it.
            # len(issues) with no OPEN filter is correct HERE and would be a bug
            # in _dispatch_impl: this method's query (above) is
            # issue_list(labels.ready) with no state, and GitHubClient defaults
            # to state="open" (github.py: `effective_state = state or "open"`),
            # so `issues` is already open-only. _dispatch_impl passes
            # state="all" and must therefore count OPEN itself, or closed
            # ready-labelled issues would inflate the count and report
            # consistent=False on every healthy pass.
            "backlog_reachability": classify_backlog_reachability(
                self.gh,
                self.config,
                operator_claimed,
                ready_open_count=len(issues),
                # Issue #1337: model the merged-PR mention-only dispatch
                # exclusion so a mention-covered issue bins as
                # ``mention_covered_awaiting_operator`` instead of
                # ``dispatchable``. Fail-open fetch via
                # fetch_merged_prs_fail_open (a merged_pr_list failure
                # leaves the map empty -- the classifier is advisory).
                mention_covered=compute_mention_coverage_map(
                    issues,
                    fetch_merged_prs_fail_open(self.gh),
                    self,
                ),
            ),
            "snapshot_written_at": None,
            "cache_age_seconds": None,
        }

        # Add runners section if feature is enabled and observation succeeded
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
        """Generate a review packet for a PR.

        ``force`` (issue #2081, ``why-charlie-hate --force-rereview``) voids a
        terminal verdict even when it is pinned to the live head: the verdict is
        archived into the rounds archive, the pending stub overwrites it, and a
        ``verdict_force_voided`` event names the voided decision and head.

        When config.test_adequacy.enabled, this method may itself issue a
        request_changes verdict and advance/terminate the rework loop (previously
        only record_review/verdict did this). When disabled (default), the method
        never mutates decision state and always returns a packet.

        Args:
            pr_number: The PR number to review.

        Returns:
            CommandResult with ok=True if a packet was generated, or ok=False if
            the review was blocked (janitor gate, test-adequacy gate) or the PR
            was not found. Three ok=True returns carry NO packet and callers
            that gate a status->"reviewing" flip on ``ok`` must additionally
            exclude them via the data flags: ``routed_to_rework`` (the
            janitor-gate conflict/no-op-rework route re-requests rework with
            no packet), ``closed_unmerged_converged`` (issue #558: a
            CLOSED-unmerged PR is converged to state status "closed" at the
            janitor gate -- the PR is dead, not a fresh-packet candidate),
            and ``escalation_deferred_live_worker`` (issue #2051: the janitor
            cap router deferred the escalation because a live worker still
            holds the issue -- no packet and no routing; the worker may still
            be committing). A refused janitor-gate return also carries
            ``is_no_op_rework`` -- True only when the unchanged-diff
            no-op gate caused the refusal (issue #2034). See
            ``_route_rework_candidate_to_review`` and the dead-worker orphan
            sweep for the canonical gating pattern.
        """
        pr = self.gh.pr_view(pr_number)
        if not pr:
            return _CommandResult(False, f"PR #{pr_number} was not found", {})
        issue_number = linked_issue_number(
            pr,
            is_cross_repository=pr.get("isCrossRepository"),
            branch_prefix=self.config.dispatch.branch_prefix,
            branch_issue_validator=self._make_branch_issue_validator(),
        )

        # Issue #2763: the defence-in-depth backstop for the ownership gate.
        # `_loop_body` and `review_queue` already route a PR the fleet does not
        # own to `pr_unlinked_skipped`, so reaching here means an operator-
        # invoked review or a caller that bypassed them. Refuse before ANY
        # packet write, label transition or state mutation -- a PR that merely
        # names an issue with a closing keyword is a human's work, not the
        # pipeline's. A PR with no resolvable linked issue is out of scope
        # (it has no issue to own it and keeps its existing behaviour).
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
                    # actionable signal for the same PR is the edge-triggered
                    # `pr_unlinked_skipped` (reason: not_fleet_owned), which the
                    # merge lane emits on every pass.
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

        # Issue #617: dry-run must short-circuit before the escalation check,
        # the packet writes (pr.json, checks.json, diff.patch, review-prompt.md,
        # review-decision.json), and the rework-budget counter resets
        # (review_dispatch_attempt_count=0, no_op_rework_attempts=0,
        # status="reviewing") -- all of which mutate state.json or packet files
        # and were reachable because review() had no top-level dry_run gate (the
        # flag only reached the nested _cross_family_for_pr call). Mirror
        # _dispatch_impl's top-of-function dry-run short-circuit: return the
        # computed plan, touch nothing. A preview that overwrites a terminal
        # verdict with "pending" or silently extends a PR's retry budget is
        # worse than the bug it replaces, so this gate is a single early return
        # before any branch that has an escalation or state-write arm.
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

        # Escalation is terminal: once a PR or its linked issue is marked
        # escalated, no further review packet generation or label transitions should
        # occur until a human explicitly de-escalates. This prevents a later loop()
        # pass from clobbering the agent:human-needed label with a review_started
        # transition (issue #384), and it protects PRs that have no resolvable linked
        # issue (cross-repo/fork PRs or branches outside the configured prefix) from
        # falling through to the janitor gate and losing their escalated marker.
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
            # Refresh (but never act on) janitor diagnostics while escalated.
            # PRs #1397/#1443 (a sibling repo, 2026-07-27) sat with janitor_ok/
            # janitor_failures frozen at hours-stale values because this early
            # return prevented run_janitor from ever re-running once the
            # LINKED ISSUE escalated -- caused there by an unrelated dead
            # rework-worker session, not by the janitor's own verdict. A
            # since-cleared merge conflict or a since-green CI run stayed
            # reported as failing until an operator ran unescalate(), because
            # nothing else re-observes reality for an escalated PR.
            # Escalation must stay terminal for every side effect --status,
            # labels, routing, attempt counters-- only unescalate() may re-arm
            # those (see its docstring) -- so this recomputes janitor_ok/
            # janitor_failures for visibility ONLY, reusing the same
            # dedup'd write/event pattern the janitor gate itself uses
            # (cost-spirals.md Finding 2) so an unrepaired PR doesn't
            # re-log identical failures every pass while escalated either.
            escalated_checks = self.gh.pr_checks(pr_number)
            escalated_diff = self.gh.pr_diff(pr_number)
            escalated_verdict = None
            known_ci_run_never_created_head = None
            # Issue #2281: fetched before the state_lock -- gh calls must
            # never run under it, and the no-op gate's exemption-claim
            # escape only needs the commit list when a request_changes
            # verdict + enabled adequacy gate make the escape live.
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

            # A sibling repo, 2026-08-06/07: GitHub Actions silently created no
            # workflow run for pushed heads; detection added so the janitor
            # gate distinguishes "CI never started" from "CI failed". An
            # escalated PR returns from this early branch before the
            # non-escalated janitor-gate block below ever runs -- and a PR
            # stuck 4+ days behind a missing-checks failure (the exact
            # condition this detects) is itself a strong escalation
            # candidate, so the detector must be reachable from here too, not
            # only the non-escalated path. Deliberately called OUTSIDE the
            # state_lock above: it makes a `gh api` call, and the state lock
            # must never span external I/O (mopup-rate-limit-lock-contention)
            # -- a stalled/rate-limited call would otherwise hold the lock
            # against every other writer. `known_ci_run_never_created_head`
            # short-circuits the call once this exact head has already been
            # recorded, so a PR that stays escalated for days doesn't re-query
            # Actions every single pass forever.
            ci_run_never_created_head_sha = None
            if escalated_verdict is not None:
                ci_run_never_created_head_sha = self._detect_ci_run_never_created(
                    pr,
                    escalated_verdict,
                    known_head=known_ci_run_never_created_head,
                )
            # `escalated_verdict is not None` is runtime-redundant here (the
            # only way ci_run_never_created_head_sha is non-None is if it was
            # set above and that branch requires escalated_verdict to be set
            # too) but Pyright's narrowing doesn't carry across the two `if`
            # blocks, so escalated_verdict.missing_required_checks below reads
            # as reportOptionalMemberAccess without it. Spelling out the
            # correlation documents why the two are never non-None one
            # without the other.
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

            # Issue #776: escalation must stay terminal for the reason that
            # caused it, but must not become a one-way door that ALSO blocks
            # an unrelated, independently-capped remediation -- e.g. a dead
            # request-changes-fix worker exhausting the unrelated watchdog
            # redispatch cap used to permanently wall off a PR that
            # separately developed a merge conflict, with no path back short
            # of a human running `charlie unescalate` (real corpus: issues
            # #592/#648/#606). A merge-conflict or no-op-rework janitor
            # failure is routed through the SAME attempts_key-capped wrapper
            # the non-escalated janitor gate below uses
            # (_route_janitor_gate_failure_to_rework); that wrapper's own
            # rework_pending check does not treat "escalated" as in-flight,
            # so it re-derives its own dispatch/escalate decision from
            # conflict_rework_attempts/no_op_rework_attempts -- a cap that is
            # untouched by (and therefore still fresh after) an escalation
            # from a different lane, but already exhausted -- so still
            # correctly refused -- if THIS lane is what escalated the issue
            # previously. This never re-litigates the original verdict or
            # reason for escalation: only these two deterministic,
            # zero-token checks are attempted here; packet generation and the
            # LLM reviewer remain skipped below.
            if issue_number is not None and escalated_verdict is not None:
                is_merge_conflict_block = str(
                    pr.get("mergeable") or ""
                ).upper() == "CONFLICTING" or (
                    str(pr.get("mergeStateStatus") or "").upper() == "DIRTY"
                )
                # Issue #1111: mirror the non-escalated path's stale-CI-verdict
                # suppression — a request_changes verdict citing only required
                # checks that are green now must not burn no_op_rework_attempts
                # (the predicate itself refuses escalated decisions, so this is
                # a no-op for verdicts recorded as escalated).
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
        # Issue #1383: reclassify fleet-wide infra failures (Actions budget /
        # runner outage) as INFRA_BLOCKED at the data boundary, BEFORE the
        # janitor gate / rework-routing decision. A budget-failed check has a
        # FAILURE conclusion (not CANCELLED/INFRA_FAILURE), so without this
        # enrichment it lands in summary.failed and is routed to rework --
        # burning no-op rework caps on a healthy PR. Enriching here is the
        # single point of enforcement; the janitor and merge_ready both see
        # the reclassified checks.
        checks_unavailable = checks is None
        if not checks_unavailable:
            checks = self._enrich_checks_infra_blocked(
                checks, self.config.auto_merge.required_checks
            )
            # Issue #2540: resolve workflow run ids for required checks whose
            # link is the app-assigned .../runs/<id> check-run shape, so the
            # flake-aware debounce and the infra-rerun driver see a run id
            # instead of treating the first failure as definitive.
            checks = self._enrich_checks_run_ids(checks, self.config.auto_merge.required_checks)

        # Load PR state for no-op rework detection (only if PR has verdict history)
        pr_state = None
        if str(pr_number) in state.get("prs", {}):
            with state_lock(self.paths.state_file):
                state = load_state(self.paths.state_file)
                pr_state = state["prs"].get(str(pr_number), {})

        # Fetch diff for patch-id based no-op rework detection (issue #222)
        # This is needed before the janitor gate to detect actual content changes
        # Issue #1807: a None here is a *fetch failure*, not an empty diff
        # -- the #1807 gate below refuses to build a packet from it.
        diff = self.gh.pr_diff(pr_number)

        # Deterministic janitor gate BEFORE any packet spend: an
        # obviously-not-ready PR (draft, conflicting, red CI, no issue link)
        # must cost zero review tokens. Most failures don't move labels — they
        # are the worker's/CI's to fix. A definitive required-check failure on
        # a linked-issue PR is routed to rework so the worker can push a fix.
        # Issue #1598: pass the bound issue's live labels so the janitor can
        # surface a human-merge-label warning in the verdict. Only fetched
        # when human_merge_labels is configured (default empty → skipped).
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
        # Issue #2281: the no-op gate's exemption-claim escape needs the
        # PR's commit list -- fetched only when a request_changes verdict
        # and an enabled adequacy gate make the escape live, so the common
        # pass spends no extra REST call. Reused below by check_test_adequacy.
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
            self.config,
            pr_state=pr_state,
            repo_root=self.repo_root,
            pr_diff=diff,
            review_decision=gate_decision,
            issue_labels=_hm_issue_labels,
            pr_commits=pr_commits,
        )

        # Issue #1116: the stale-CI skip let a reworked-but-unchanged PR
        # through the gate it was permanently wedged behind. Record it so the
        # packet-rebuild -> fresh-review sequence that follows is attributable
        # to the skip rather than looking like a spontaneous unblock. Dedup on
        # the head sha (mirroring the failures_changed / draft_hold_reason
        # pattern elsewhere in this function): the gate re-passes on every
        # poll while the PR waits on review-dispatch capacity, and only the
        # first pass per head is signal (cost-spirals.md Finding 2).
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

        # Issue #820: reconcile the operator merge-hold marker for the #818
        # draft-auto-ready actuator unconditionally, on every review() pass
        # for this PR -- not only when we're about to act on it below --
        # so the stored reason can never go stale from a *different*
        # branch (packet success further down, a co-occurring second
        # failure routed to the general janitor_blocked path, a merge-
        # conflict/no-op-rework/flake-rerun branch, ...) that doesn't
        # revisit the held branch and therefore wouldn't otherwise touch
        # this field. A marker only cleared by its own branch needs a
        # clear-site at every other exit from review() -- miss one and the
        # dedup below silently stops re-firing after a lift/re-park cycle
        # that passed through one of those other branches in between.
        # Reconciling here once, unconditionally, is the single point of
        # truth instead.
        #
        # Semantics mirror merge_ready's mergequeue-handoff hold check:
        # PR-label-or-issue-label, with an unavailable/degraded check
        # failing safe (treated the same as "held", never as "no hold").
        # `issue` was already fetched unconditionally above for packet
        # building, so this adds no extra `gh` calls.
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
            # Issue #558: a PR that is CLOSED (unmerged) on GitHub is dead --
            # every other janitor failure is moot. Converge the state PR
            # entry to "closed" at this boundary (single-point-of-enforcement)
            # so the janitor stops re-fetching and re-evaluating it every
            # pass. The reconcile rule (closed_unmerged_pr_state_converged)
            # is the idempotent backstop for entries the janitor gate never
            # observes (e.g. a PR that closed between passes, or one never
            # routed through review()). MERGED PRs are left to
            # merged_outside_orchestrator's reconcile rule. The linked
            # issue's disposition is left to the existing closed-unmerged
            # issue-side handling.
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

            # Auto-ready otherwise-mergeable draft PRs (issue #818): a draft
            # is an externally-imposed state like any other the fleet
            # reconciles (base movement, flaky checks, ...). When draft is
            # the ONLY janitor failure -- every other gate already passed --
            # call `gh pr ready` and defer the actual review to the next
            # poll, mirroring the flake-rerun debounce below: trigger a
            # cheap, idempotent, self-correcting actuator rather than
            # mutating this frozen verdict and continuing same-pass. Errors
            # come back as values (GitHubRunResult.ok/.error), never
            # exceptions, so a failed `gh pr ready` must NOT be treated as
            # success -- the PR stays janitor_blocked and is not routed
            # toward merge.
            if verdict.is_draft_only_block:
                # Issue #820: an operator can park a PR by drafting it, which
                # is indistinguishable from the externally-imposed draft state
                # #818 was written to auto-clear. `draft_hold_reason` /
                # `draft_hold_reason_changed` were already computed and
                # reconciled into state unconditionally above (single point
                # of truth -- see the comment there for why a branch-local
                # clear was insufficient); this only decides whether to act
                # on the already-current value.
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
                # `gh pr ready` failed: park as janitor_blocked (same as the
                # pre-fix behavior) plus a dedicated error field so repeated
                # identical failures dedupe instead of re-firing the event
                # every pass -- the underlying `verdict.failures` is constant
                # ("PR is a draft") regardless of the actuator's outcome, so
                # the existing failures_changed dedup below would never fire
                # on its own for this class of park.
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
            if autofixed is not None:  # #2108: body-only Lint failure, workers can't edit it
                return autofixed
            # Issue #2920: a check only the operator can clear is not a code failure --
            # no rerun, request_changes or worker round can change it. Park it.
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
            # Flake-aware debounce (issue #391): if the only blocker is a failed
            # required check and we have not yet retried the Actions run for this
            # head, trigger one automatic `gh run rerun --failed` and defer rework
            # routing until the next poll. Any rerun-API error is surfaced as an
            # event and we fall through to the existing rework/janitor-block path.
            if verdict.rerun_run_ids:
                rerun_errors: list[str] = []
                triggered_run_ids: list[int] = []
                for run_id in verdict.rerun_run_ids:
                    result = self.gh.run(
                        ["run", "rerun", str(run_id), "--failed"], allow_failure=True
                    )
                    if isinstance(result, GitHubRunResult):
                        if result.ok:
                            triggered_run_ids.append(run_id)
                        else:
                            rerun_errors.append(
                                result.error or f"gh run rerun {run_id} exited {result.returncode}"
                            )
                    elif isinstance(result, str):
                        # Dry-run returns a descriptive string; treat as success.
                        triggered_run_ids.append(run_id)
                    else:
                        rerun_errors.append(
                            f"unexpected result from gh run rerun {run_id}: {result!r}"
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
                            # rerun (the action already happened); flake_rerun_failed/escalated
                            # are the actionable siblings and are separately consumed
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

                # Rerun API error: record it, but do not consume the attempt.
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

                # Issue #992: a refusal because the containing run is still in
                # progress is a retry-later signal, not a reason to route the
                # PR to rework. The attempt stays unconsumed (we did not write
                # check_rerun_attempts above), so a later pass can retry once
                # the run completes.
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

            # Infra-failure auto-rerun + escalation (issue #841): a job-level
            # `timeout-minutes` kill is an infra failure (CANCELLED on the
            # self-hosted-era runners, possibly TIMED_OUT on hosted runners),
            # which summarize_checks correctly buckets into infra_failed
            # (blocks merge via CheckSummary.ready) via _classify_check_run --
            # both conclusions route to the infra bucket, so the rerun path
            # matches regardless of which runner reports. But nothing before
            # this retried or escalated it -- classify_check_failures only
            # iterates summary.failed (a code push can't fix an infra kill), so
            # an infra-failed PR sat blocked forever behind only a diagnostic
            # merge_failed_attempt_alarm event. The mechanics themselves moved
            # into _drive_infra_rerun_or_escalate (issue #1912) so
            # merge_ready()'s carried-forward-verdict lane drives the identical
            # rerun/escalate sequence -- the two lanes share one
            # implementation so they cannot drift apart again.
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

            # Issue #1383: infra_blocked required checks (fleet-wide Actions
            # budget/runner outage) are held without dispatching rework and
            # without burning rework/no-op attempt counters. The PR is not
            # transitioned to review_started (there is nothing for the worker
            # to fix), no request_changes verdict is recorded, and the
            # check-failure rework route below is skipped entirely. A distinct
            # ``check_infra_blocked`` warning event is emitted per affected PR
            # so the heartbeat consumer (AC4) and the cross-pass escalation
            # tracker can see it. The operator-facing
            # ``infra_blocked_escalated`` error event is emitted at most once
            # per ``escalation_window_minutes`` window across ALL affected PRs
            # (AC3), not once per PR per pass -- tracked in the module-level
            # ``_infra_blocked_window`` dict because the app instance is
            # rebuilt per pass.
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
                # Cross-pass persistence tracking + windowed escalation.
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
                # Issue #1383: increment at most once per loop pass (per
                # correlation_id), not once per infra-blocked PR encountered
                # within review(). Without this gate, N concurrent
                # infra-blocked PRs in one pass would reach
                # persistence_passes=N in a single pass and fire
                # ``infra_blocked_escalated`` immediately, contradicting AC3
                # ("persistence across N passes, not per PR per pass"). The
                # same correlation_id-dedup pattern is used by the
                # reset-on-clear logic in ``_loop_impl``. When no correlation
                # context is active (direct ``review()`` calls outside
                # ``loop()``, e.g. in tests), ``cid`` is None and each call
                # increments -- matching the pre-fix direct-call behavior.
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
                # Issue #771: name the failure, not just the check. Populated
                # from the failing check run(s)' GitHub annotations when
                # available, falling back to the check's own run link when
                # there are no annotations; degrades all the way to [] only
                # when GitHub gave us neither, in which case record_review's
                # summary-only fallback still renders the message above via
                # _render_required_changes_section.
                required_changes = _required_changes_from_checks(
                    checks, verdict.failed_required_checks, self.gh.check_run_annotations
                )
                # Issue #1258: dedicated provenance for the CI-red
                # short-circuit -- record_review() itself only logs a
                # decision-agnostic "record_review" event, with nothing
                # naming this as the deterministic janitor gate rather than
                # a human/LLM verdict. Additive: the short-circuit's own
                # return/routing above is unchanged.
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

            # Merge-conflict and no-op-rework janitor failures used to have no
            # remediation path at all: only is_check_failure_block (above)
            # routed to rework, so a conflicting or diff-unchanged PR fell
            # straight through to the janitor_blocked branch below, which has
            # zero readers anywhere in the codebase (pr-lifecycle.md
            # "janitor_blocked zero readers" finding) -- it just re-logged the
            # identical failure every pass, forever (cost-spirals.md Finding
            # 1: ~700 identical events across 5 PRs in a 19h window). Route
            # both into the same rework machinery the check-failure path
            # uses, decision-agnostic -- the existing merge_ready conflict
            # rework route requires an approved decision (a conflicting
            # branch needs a rebase regardless of its review verdict) -- each
            # bounded by its own small attempt cap so a PR whose rework keeps
            # failing to make progress escalates to a human instead of
            # looping forever.
            is_merge_conflict_block = str(pr.get("mergeable") or "").upper() == "CONFLICTING" or (
                str(pr.get("mergeStateStatus") or "").upper() == "DIRTY"
            )
            # Excludes the case where a required check is ALSO still failing:
            # that combination already has an established, deliberate
            # non-routing behavior (test_janitor_required_check_failure_noop_
            # does_not_reroute, issue #376) -- re-requesting a rework whose
            # only signal is "same diff as last time" while CI is still red
            # is not obviously more productive than waiting, and changing
            # that existing invariant is out of this fix's scope. This only
            # newly routes the PURE no-op-rework case (no co-occurring check
            # failure), which previously had no consumer at all.
            #
            # Issue #1111: ALSO excluded is the stale-CI-verdict case — the
            # request_changes verdict's only findings cite required checks
            # that are all green right now (a transient failure the reviewer
            # saw has recovered on the same content). Routing rework there is
            # a guaranteed no-op that burns no_op_rework_attempts toward a
            # manufactured human escalation; review_queue() re-queues the PR
            # for a fresh review instead, so this pass just waits.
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
                # None: a rework for this issue is already pending, so there is
                # nothing to route -- fall through to the janitor_blocked
                # bookkeeping below and wait for the pending cycle.

            # Issue #1258: a required check can fail alongside a janitor
            # failure that is neither the sole failure (is_check_failure_block
            # above already routes that) nor a bare merge conflict (already
            # routed above via _route_janitor_gate_failure_to_rework). That
            # combination used to fall straight through to the passive
            # janitor_blocked bookkeeping below -- neither reviewed nor
            # routed to rework, silently re-logging the same failure set
            # forever (the same "zero readers" dead end issue #765/#776 fixed
            # for the merge-conflict/no-op-rework cases). Route it through
            # the same record_review(request_changes) machinery the
            # sole-failure short-circuit above uses, decision-agnostic, with
            # required_changes/summary naming BOTH the failing check(s) and
            # the co-occurring janitor failure(s) so a rework worker sees the
            # whole picture in one pass.
            #
            # is_merge_conflict_block is excluded: without it, a
            # conflict+red-check PR whose merge-conflict rework is already
            # pending (routed returned None just above) would ALSO get
            # routed through here -- a double-dispatch regression, not a
            # fix.
            #
            # verdict.is_no_op_rework (the raw flag, NOT is_no_op_rework_block)
            # is also excluded, and this exclusion is load-bearing, not
            # redundant with is_no_op_rework_block above: is_no_op_rework_block
            # itself structurally requires `not verdict.failed_required_checks`
            # and so can never be True here -- but the underlying
            # `verdict.is_no_op_rework` flag CAN still be True with a
            # co-occurring required-check failure (same diff pushed again
            # while CI is still red), and that exact combination is
            # test_janitor_required_check_failure_noop_does_not_reroute's
            # issue #376 invariant: re-requesting a rework whose only signal
            # is "same diff as last time" is not productive while CI is
            # still red, and changing that is out of this fix's scope. A
            # PR in that state still stalls in janitor_blocked below after
            # this diff -- an accepted carve-out, not an oversight.
            #
            # verdict.infra_definitive_failed is also excluded: an
            # infra-failed required check (CANCELLED/TIMED_OUT job-level
            # kill, issue #841) co-occurring with a genuine required-check
            # failure has its OWN dedicated remediation path (infra-rerun +
            # escalation, above) that this branch must not shadow or
            # double-dispatch against -- there is no code-fix rework for an
            # infra kill, so routing it through record_review(request_
            # changes) as if a code push could fix it would be a
            # mis-classification, not a fix.
            # test_janitor_mixed_genuine_failure_and_infra_failure_routes_to_rework_not_infra_rerun
            # (issue #847, pre-existing) pins this exact combination falling
            # through to janitor_blocked untouched, unchanged by this diff.
            # infra_definitive_failed is populated here whenever an
            # infra_failed required check co-occurs with a genuine
            # failed_required_checks entry, regardless of whether the infra
            # check's run id is parseable: is_infra_failure_block requires
            # `not failed_required_checks`, so it is always False in that
            # combination, which forces classify_infra_failures'
            # record_attempts=False path -- every infra_failed name lands in
            # definitive_failed (never rerun_run_ids) on this pass. Checking
            # infra_definitive_failed alone is therefore sufficient; it is
            # never empty here while infra_rerun_run_ids is non-empty.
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
                # verdict.failures always ends with the "Required check(s)
                # failed: ..." message when failed_required_checks is
                # truthy (janitor.run_janitor appends it last, nothing after
                # it) -- so failures[:-1] is exactly the co-occurring
                # janitor failure text(s), independent of which check(s)
                # _check_body/_check_title_conventional/etc. produced.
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

            # See _detect_ci_run_never_created for why this check exists
            # (a sibling repo measured 11 PRs stuck 4+ days behind an ambiguous
            # "Required check(s) missing" janitor failure). Detection lives
            # entirely in that method; the retrigger policy below (issue
            # #1274, W17) is this method's follow-up.
            # Issue #1681: the same detector also classifies the terminal
            # ``workflow_no_jobs`` head (runs exist, all completed, no jobs);
            # retrigger cannot fix that, so it routes to rework below.
            (
                ci_run_never_created_head_sha,
                workflow_no_jobs_head_sha,
                stale_checks_attempts,
            ) = self._probe_ci_absence(pr, verdict, pr_state)

            with state_lock(self.paths.state_file):
                state = load_state(self.paths.state_file)
                existing_pr_state = state["prs"].get(str(pr_number), {})
                # Dedup (cost-spirals.md Finding 2): the janitor gate re-runs
                # every pass and an unrepaired PR produces byte-identical
                # failures for many hours (699 identical events for 5 PRs in
                # a 19h window) -- only log a fresh event when the failure
                # set actually changes from what's already on record.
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
                    # Issue #1133: structured flag so _is_dead_blocker can
                    # distinguish the transient "checks not reported yet"
                    # population from durably-stuck janitor_blocked PRs without
                    # parsing failure-message text.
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
                    # Issue #818: a draft co-occurring with another real
                    # failure (e.g. draft + empty body) is not auto-readied
                    # -- `is_draft_only_block` is False -- but the park is
                    # still worth distinguishing from routine janitor_gate
                    # bookkeeping so it's surfaced by heartbeat_check.py's
                    # check_draft_pr_blocked_events (issue #1366) rather than
                    # only a manual `gh pr list` sweep.
                    event_kind = "draft_pr_blocked" if verdict.is_draft else "janitor_gate"
                    state = self._record_event(
                        state,
                        event_kind,
                        {"pr_number": pr_number, "failures": list(verdict.failures)},
                    )
                save_state(self.paths.state_file, state)

            # Issue #1274 (W17): follow-up retrigger policy for the detection
            # above. `_detect_ci_run_never_created` dedupes per (pr, head_sha)
            # -- once a head is recorded (`pr_state_update["ci_run_never_created_head"]`
            # just above, which carries forward across passes via its
            # `**existing_pr_state` spread regardless of whether THIS pass's
            # own detector call fired), it returns None on every later pass
            # for that SAME head -- the ordinary steady state (no new
            # commits, checks still absent). Gating retrigger eligibility on
            # this pass's live detector return alone would make the feature
            # inert after its first pass, so read the marker that was just
            # persisted above (which already reflects either this pass's own
            # fresh positive or an earlier pass's) instead. Combine it with
            # the LIVE "still missing" signal (`verdict.missing_required_checks`,
            # recomputed fresh every pass by `run_janitor` regardless of the
            # detector's own dedup) to decide whether a retrigger is in scope
            # at all this pass. Deliberately NOT gated on
            # `is_missing_checks_only_block` (binding comment item 5 on issue
            # #1274): a retriggered run is harmless alongside an unrelated
            # co-occurring janitor failure (merge conflict, empty body, ...)
            # and gives the rework loop real signal -- the three PRs this
            # item exists to fix (#1186/#1192/#1214) all carry a co-occurring
            # failure.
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
                    # Issue #2034: True only when the unchanged-diff no-op gate
                    # caused this refusal -- the no-op drain's discriminator.
                    "is_no_op_rework": verdict.is_no_op_rework,
                },
            )
        # Issue #1807: no packet from a fetch-failure None (the delegate
        # module owns the #1251 empty-diff skip-forever rationale).
        if diff is None:
            return self._diff_unavailable_no_packet_result(pr_number, issue_number)
        pr_dir = self.paths.prs / f"pr-{pr_number}"
        pr_dir.mkdir(parents=True, exist_ok=True)
        # Issue #592: stamp the digest of the resolved review template +
        # referenced section partials into pr.json so a future template edit
        # is detectable as packet staleness alongside a head-SHA change.
        # Without this, a static-head PR keeps being handed a packet rendered
        # from the old template indefinitely -- the orchestrator never
        # regenerates because headRefOid is treated as the packet's only input.
        pr_json = _slim_pr_json(pr)
        pr_json["prompt_template_sha"] = self._review_template_sha()
        # Issue #1439: stamp the structure-aware turn-cap multiplier into the
        # packet so the reviewer launch reads a structure-aware budget instead
        # of the flat ``review_max_turns``. The multiplier (not the absolute
        # cap) is stored so the dispatch path can re-derive the final cap from
        # the live ``review_max_turns`` config + the per-PR miss streak at
        # launch time -- a packet may outlive a config edit, and the base cap
        # is config's to own.
        _max_touched_lines = _max_touched_file_line_count(diff, self.repo_root)
        pr_json["review_turn_cap_structure_multiplier"] = structure_turn_cap_multiplier(
            _max_touched_lines, self.config.review_dispatch
        )
        pr_json["review_turn_cap_max_touched_lines"] = _max_touched_lines
        # Issue #3182: stamp the build time so the same-head packet skip can
        # tell "packet predates the verdict-voiding unescalation" from
        # "packet already rebuilt after it". A body drift on a packet that
        # postdates the void is an unrelated edit and rebuilds nothing;
        # the same drift on a pre-void packet must reach the fresh review.
        pr_json["packet_built_at"] = utc_now()
        self._write_json(pr_dir / "pr.json", pr_json)
        self._write_json(pr_dir / "checks.json", checks)
        diff_path = pr_dir / "diff.patch"
        diff_path.write_text(diff, encoding="utf-8")

        # Tier 1 test-adequacy hard gate (issue #179)
        test_adequacy_section = ""
        test_adequacy_verdict = None
        if self.config.test_adequacy.enabled:
            # Issue #2220: commit trailers are the exemption channel a worker
            # can actually write (no GitHub token => no PR-body edits).
            # Reuse the list already fetched for the no-op escape (issue
            # #2281) when one was taken this pass.
            if pr_commits is None:
                pr_commits = self.gh.pr_commits(pr_number) or []
            test_adequacy_verdict = check_test_adequacy(
                diff,
                pr,
                self.config.test_adequacy,
                [str((c.get("commit") or {}).get("message") or "") for c in pr_commits],
            )
            if not test_adequacy_verdict.ok:
                # Same terminal label set as an LLM request_changes:
                # {in_progress} -> review_started -> {in_progress,pr_open,reviewing}
                #               -> rework_requested (inside record_review) -> {in_progress,pr_open,needs_rework}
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
            # Gate passed while enabled: add Tier-2 packet section (issue #180)
            test_adequacy_section = render_test_adequacy_section(
                test_adequacy_verdict.facts, test_adequacy_verdict.warnings
            )

        # Static diff-coverage / unwired-symbol probe (issues #1260/#1261).
        # Advisory-only, never blocking -- see CoverageProbeConfig's docstring.
        # Computed in the same packet-build phase as the Tier-1/2 test-adequacy
        # gate above, on the same diff text already in hand; no PR-branch
        # checkout is created for this (see diff_coverage_probe module docstring).
        static_probe_section = ""
        if self.config.coverage_probe.enabled:
            static_probe_verdict = run_static_probe(
                diff, self.repo_root, self.config.coverage_probe
            )
            static_probe_section = render_static_probe_section(static_probe_verdict)
            if static_probe_verdict.branch_findings or static_probe_verdict.unwired_findings:
                # These two kinds are the substrate for the 2-week
                # false-positive measurement window -- a flag that isn't
                # logged can't be measured.
                with state_lock(self.paths.state_file):
                    state = load_state(self.paths.state_file)
                    if static_probe_verdict.branch_findings:
                        state = self._record_event(
                            state,
                            # event-consumer: audit-only -- measurement-window telemetry for the
                            # false-positive rate (see comment above), not consumed downstream by design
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
                            # false-positive rate (see comment above), not consumed downstream by design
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

        # Run containment check for worker edits leaked into operator checkout
        containment_warnings = check_operator_containment(self.repo_root, diff, pr_number)
        # Merge containment warnings with janitor warnings
        merged_warnings = tuple(list(verdict.warnings) + list(containment_warnings))
        # If test-adequacy gate is enabled and passed, merge its warnings too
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
        # Issue #1686: collect-gate exemption evidence for the reviewed head.
        # ``checks`` is the PR's head-pinned check list (``gh pr checks``
        # describes ``pr["headRefOid"]``); the builder locates the gate job
        # through it and reads the job log's exemption marker via the
        # injected fetcher (same seam as _required_changes_from_checks).
        collect_gate_exemption_section = _collect_gate_exemption_section(
            checks,
            pr,
            self.config.labels.collect_gate_exempt,
            lambda job_id: _actions_job_log_text(self.gh, job_id),
        )
        # Issue #1445: over-cap file-addition finding. Advisory-only, never
        # blocking -- the rubric line in review.md flags an over-cap addition
        # as a REPORTABLE FINDING and this probe surfaces the concrete files.
        # ``file_size_cap_lines`` of 0 (default) disables the probe: the section
        # renders "" (rubric prose stays present), mirroring the
        # ``coverage_probe.enabled=False`` disabled contract.
        _file_size_cap = self.config.review_dispatch.file_size_cap_lines
        over_cap_section = render_over_cap_section(
            _over_cap_file_findings(diff, self.repo_root, _file_size_cap)
            if _file_size_cap > 0
            else None
        )

        # Issue #1460: attachment-budget review-packet section. Cheap gate
        # first -- most PRs touch neither `.attachment-budgets/` nor a
        # baselined host file, so the reconstruct/build path below is
        # skipped for them entirely (section renders "").
        attachment_budget_section = self._build_attachment_budget_section(diff, pr_number)

        # Issue #1036: compare-and-swap the head immediately before committing
        # this packet's outputs (prompt + decision). ``pr`` was snapshotted
        # once, at the top of this method, and everything since -- diff
        # fetch, janitor, containment check -- can take minutes (385s
        # observed in production). The stale-verdict reset a
        # few lines below used to compare a recorded verdict's pinned head
        # against that same build-start snapshot with `!=`, which is
        # symmetric and has the wrong sign whenever the SNAPSHOT is the
        # stale side: a verdict recorded mid-build at the genuinely current
        # head was voided because it disagreed with an old snapshot, not
        # because it was actually behind.
        #
        # A directional (ancestry) fix on the reset alone is not enough --
        # verified against this same method's control flow: ``pr`` also
        # feeds ``_build_prior_review_section`` and the ``review.md`` render
        # below, so sparing only the reset would commit a current-head
        # verdict next to a prompt describing an older diff, with nothing in
        # state recording that mismatch. So this re-reads the live head and,
        # if it no longer matches the snapshot (or can't be read at all --
        # fail closed), discards the WHOLE packet: neither the prompt nor
        # the decision reset is written, no label/status transition fires,
        # and the existing verdict (if any) is left exactly as it was. The
        # next pass rebuilds the packet against the then-current head. A
        # verdict pinned to the (unchanged) live head is therefore never
        # touched by this method in the same pass that would otherwise have
        # voided it -- which is what "preserve a verdict pinned to a
        # descendant of the snapshot" reduces to once the snapshot itself is
        # kept fresh at commit time.
        #
        # Issue #1072: this guard covers ONLY the packet-commit tail exit
        # (the prompt + decision write below). The two earlier verdict-
        # writing exits -- the CI-required-check-failure block and the
        # Tier-1 test-adequacy hard gate -- return through record_review()
        # before reaching this point. The same head-moved invariant is now
        # enforced for those exits (and every other record_review() caller)
        # by the compare-and-swap guard pushed into record_review() itself,
        # so the invariant holds by construction for all verdict writes from
        # this method, not just the one this guard happens to sit on.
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

        # Single read of review-decision.json, BEFORE rendering: used to build
        # the round-2 $prior_review_section below. The stale-verdict reset a
        # few lines down re-reads the file inside the state lock (issue #1340:
        # the outside-lock read here may be stale w.r.t. a concurrent
        # record_review, and the reset write must be atomic with the state
        # write). Previously that reset was the only reader, and it ran after
        # the prompt was already rendered — so a prior round's
        # verdict/summary/required_changes were on disk at render time but
        # never surfaced to the reviewer.
        existing_decision = self._review_decision(pr_number)
        prior_reviewed_head_sha = existing_decision.get("reviewed_head_sha")
        # Issue #632 defect 3: a terminal verdict on disk must reach the
        # reviewer even when the head has NOT moved (a PR parked on
        # agent:human-needed, or an operator-corrected verdict). The old gate
        # required prior_reviewed_head_sha != headRefOid, so a same-head
        # re-review rendered an empty $prior_review_section and the corrected
        # findings were invisible. _build_prior_review_section adapts its
        # wording to the same-head vs moved-head case.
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
        # Issue #2837: resolve this packet's round kind (first / incremental /
        # fallback) and measure the interdiff the builder just wrote, so the
        # dispatch side can pin the incremental turn budget, mirror the kind
        # into the dispatch events, and stamp the record. None (unstamped)
        # under the incremental_review kill switch.
        round_facts = packet_round_facts(
            pr_dir, existing_decision, pr.get("headRefOid"), cfg=self.config.review_dispatch
        )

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
                "diff_size_section": diff_size_section,
                "ci_status_section": ci_status_section,
                "collect_gate_exemption_section": collect_gate_exemption_section,
                "over_cap_section": over_cap_section,
                "attachment_budget_section": attachment_budget_section,
                "prior_review_section": prior_review_section,
                # Issue #2837: the incremental procedure for a round-2+ packet
                # with an archive-built interdiff; "" (renders away) otherwise.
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
            # Issue #1265: an explicit None sentinel, not an omitted key --
            # "pending" is not a verdict yet, so it has no provenance to
            # report, but the key's presence keeps the no-default contract
            # structurally checkable (a bypass writer that forgets the key
            # entirely looks identical to one that never considered it).
            "verdict_provenance": None,
        }
        # Issue #868: review_dispatch.enabled gates whether landing this PR in
        # "reviewing" is safe. Disabled means dispatch_reviews()'s launch+reap
        # machinery never services this state (its own internal gate skips
        # it too), so stamping "reviewing"/agent:reviewing here would strand
        # the PR under a label nothing runs to clear. The packet itself is
        # still written either way — only the state/label transition is
        # gated, so a human can still read the prompt manually.
        dispatch_disabled = not self.config.review_dispatch.enabled
        with state_lock(self.paths.state_file):
            state = load_state(self.paths.state_file)
            # Issue #1351: the dispatch attempt counter is reset only for a
            # genuinely new head, not on every packet write. ``review()`` is
            # called every loop pass for a PR stuck on a stale
            # ``decision``/``reviewed_head_sha`` pair (the ``already_approved``
            # branch with ``head_matches=False``), so an unconditional reset
            # raced with ``dispatch_reviews()``'s claim-time increment and the
            # counter oscillated 1->0->1->0... never reaching
            # ``max_review_dispatch_attempts`` -- the cap was silently inert and
            # reviewers re-dispatched indefinitely with no escalation.
            # ``review_dispatch_attempt_last_head`` baselines the head the
            # current attempt count is counting against, mirroring the
            # ``no_op_rework_attempts_last_head`` /
            # ``conflict_rework_attempts_last_head`` pattern: the counter resets
            # only when the packetized head advances past it.
            _existing_pr_state = state["prs"].get(str(pr_number), {})
            _packet_head = pr.get("headRefOid")
            _prior_attempt_last_head = _existing_pr_state.get("review_dispatch_attempt_last_head")
            _fresh_dispatch_cycle = (
                _prior_attempt_last_head is None or _prior_attempt_last_head != _packet_head
            )
            _preserved_attempt_count = int(
                _existing_pr_state.get("review_dispatch_attempt_count", 0)
            )
            # Issue #1340: the pending-reset decision-file write is inside the
            # state lock, and when a stale-head terminal verdict is voided the
            # state.json ``decision`` field is cleared in the same locked
            # section, so the file and state can never diverge (file "pending"
            # while state carries the stale decision).
            # The ``existing_decision`` read at line ~9429 was outside any lock
            # and may be stale w.r.t. a concurrent record_review; re-read the
            # on-disk decision here, inside the lock. The #1036 compare-and-swap
            # above already proved the PR head is stable, so the only concurrent
            # writer of this file is record_review, which holds this same lock.
            live_decision = self._review_decision(pr_number)
            live_decision_value = live_decision.get("decision")
            live_reviewed_head_sha = live_decision.get("reviewed_head_sha")
            # A verdict is pinned to a specific head. If the PR has moved on,
            # the old verdict is void and must not survive into the new packet.
            # This applies to all terminal decisions (approved, request_changes,
            # blocked), not just approvals: a request_changes on an old head is
            # equally stale when the head has advanced, and carrying forward its
            # summary/required_changes misleads the reviewer into re-issuing the
            # same verdict without examining the new diff.
            #
            # Only a real terminal decision (approved/request_changes/blocked)
            # on disk can be voided. ``_review_decision`` returns
            # ``{"decision": "missing"}`` for both a missing file and a
            # corrupt/unreadable one (issue #1362's ``review_decision``
            # collapses both into one sentinel) -- that is not a terminal
            # verdict, so it never triggers the void path -- the fresh-
            # template write below handles the missing-file case, and a
            # corrupt file is left for a human rather than silently
            # overwritten (mirroring the original code's ``else`` branch,
            # which only reset on a real terminal decision).
            voided_stale_verdict, force_voided_verdict = classify_verdict_void(
                live_decision_value,
                live_reviewed_head_sha,
                pr.get("headRefOid"),
                force=force,
            )
            if not decision_path.exists() or voided_stale_verdict:
                if voided_stale_verdict:
                    # Issue #1695: preserve the verdict being voided in the
                    # rounds archive before the pending stub overwrites the
                    # flat file. record_review archives every verdict it
                    # records, but _update_approval_head's carry-forward
                    # re-pin deliberately writes flat-only
                    # (archive_round=False) -- a carried-forward verdict
                    # exists ONLY here, so overwriting it would destroy the
                    # sole copy. Routing the resolved payload through the
                    # single writer archives it under _next_round_number's
                    # dedup: a verbatim re-archive of the highest round is a
                    # retry onto that round, while a carried-forward payload
                    # (reviewed_head_sha is a compare key) mints the next
                    # round. ``head_sha=None`` leaves the payload's own
                    # reviewed_head_sha untouched -- re-stamping it to the
                    # live head here would fabricate a verdict pin that was
                    # never recorded. ``verdict_provenance`` is re-stated
                    # explicitly (the write-site provenance scan, issue
                    # #1265): a verdict that predates the contract archives
                    # with an explicit None rather than omitting the key --
                    # the same sentinel convention as the pending stub
                    # below.
                    record_decision(
                        pr_dir,
                        {
                            **live_decision,
                            "verdict_provenance": live_decision.get("verdict_provenance"),
                        },
                        None,
                        archive_round=True,
                    )
                # Issue #1362 Stage 2: routed through the single writer so the
                # placeholder is head-stamped like every other verdict --
                # ``reviewed_head_sha`` lets a "pending" that is actually
                # pinned to a dead head be told apart from a genuinely
                # unreviewed current head (the mechanism the issue exists
                # for). ``pr`` is the head snapshot already validated
                # unchanged by the compare-and-swap guard above this block.
                # ``archive_round=False``: a pending placeholder is not a
                # reviewer round -- it carries no decision/summary content,
                # so archiving it would mint a content-free round ahead of
                # the first real verdict (and, on the rework path, before
                # every subsequent verdict whenever the head moves and the
                # packet is rebuilt), shifting round numbers and polluting
                # ``_build_prior_review_section``'s rendered history with
                # phantom "Round N (decision: pending)" entries that never
                # came from a reviewer. This is the flat-file head-stamp
                # only; the reader still resolves it correctly since it
                # reads the flat file first.
                record_decision(
                    pr_dir, decision_template, pr.get("headRefOid"), archive_round=False
                )
            # Merge-update, never replace: wholesale assignment here used to erase
            # recorded review decisions on repeated review()/loop() passes
            # (production-confirmed, pr-497).
            state["prs"][str(pr_number)] = {
                **state["prs"].get(str(pr_number), {}),
                "number": pr_number,
                "url": pr.get("url"),
                "issue_number": issue_number,
                "prompt_path": str(prompt_path),
                "decision_path": str(decision_path),
                # Issue #1340: when the decision file was just voided back to
                # "pending" (stale head), mirror that into state.json so the two
                # stores agree on the decision. Without this, state.json
                # retained the stale ``decision`` while the file said
                # "pending" -- a file-trusting consumer (the packet-current skip
                # in loop()) saw "pending" while state-trusting paths acted on
                # the stale verdict. ``reviewed_head_sha`` is intentionally
                # NOT cleared: ``_route_rework_candidate_to_review`` uses it
                # to detect whether ``review()`` recorded a new decision vs.
                # just wrote a fresh pending packet, and clearing it would
                # break that detection (issue #339).
                **({"decision": "pending"} if voided_stale_verdict else {}),
                **({} if dispatch_disabled else {"status": "reviewing"}),
                "janitor_ok": True,
                "janitor_failures": [],
                "is_missing_checks_only_block": False,
                "janitor_warnings": list(merged_warnings),
                "consecutive_failed_merge_attempts": 0,
                "check_rerun_attempts": verdict.check_rerun_attempts,
                # Issue #1351: reset the dispatch attempt counter only when
                # the packet is for a genuinely new head. Rebuilding the
                # packet for the same head (e.g. a stale already_approved /
                # head_matches=False loop that calls review() every pass) must
                # NOT zero the counter -- otherwise review()'s reset races
                # with dispatch_reviews()'s claim-time increment and
                # max_review_dispatch_attempts never fires. The companion
                # ``review_dispatch_attempt_last_head`` baselines the head the
                # count is against (mirroring no_op/conflict_rework_attempts_
                # last_head); the counter resets only when the head advances.
                "review_dispatch_attempt_count": (
                    0 if _fresh_dispatch_cycle else _preserved_attempt_count
                ),
                "review_dispatch_attempt_last_head": _packet_head,
                # Reset the unreadable-log streak: a new packet is a new
                # review cycle, so a prior persistent-unreadable condition
                # must not carry forward and immediately count against the
                # fresh attempt budget (issue #1069).
                "review_log_unreadable_streak": 0,
                "review_api_error_streak": 0,  # issue #1808
                # Issue #1439: reset the turn-limit miss streak on a fresh
                # dispatch cycle (new head). A same-head rebuild must NOT zero
                # it -- mirroring review_dispatch_attempt_count's same-head
                # preservation (issue #1351) -- or the cap-aware backstop
                # never converges and a PR that keeps hitting the turn limit
                # on the same head redispatches forever at the base cap.
                "review_turn_limit_miss_streak": (
                    0
                    if _fresh_dispatch_cycle
                    else int(_existing_pr_state.get("review_turn_limit_miss_streak", 0))
                ),
                # A clean janitor pass ends the no-op-rework epoch (the
                # janitor's no-op check passing means content actually
                # moved): without this reset, attempts consumed by a long-
                # resolved stall would count against a genuinely new,
                # unrelated one weeks later and escalate it prematurely (the
                # counters are merge-carried forward by every other write to
                # this record).
                "no_op_rework_attempts": 0,
                "no_op_rework_attempts_last_head": None,
                # Issue #2837: this packet's round kind + interdiff size, for
                # the dispatch-side turn-budget pin and the event mirror;
                # absent under the kill switch (round_facts.kind None).
                **round_facts.stamp,
                # The conflict epoch resets only on an AFFIRMATIVE mergeable
                # signal: GitHub reports mergeable UNKNOWN/null for a window
                # after every push while it recomputes, and the janitor's
                # conflict check only fails on CONFLICTING/DIRTY -- so a
                # clean pass during that window is not evidence the conflict
                # was resolved, and resetting on it would let a flapping PR
                # relitigate its attempt cap forever.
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
                    # Issue #1439: structure-aware turn cap stamped into the
                    # packet, mirrored into the event for auditability.
                    "review_turn_cap_structure_multiplier": pr_json.get(
                        "review_turn_cap_structure_multiplier", 1
                    ),
                    "review_turn_cap_max_touched_lines": pr_json.get(
                        "review_turn_cap_max_touched_lines", 0
                    ),
                    # Issue #2837: the round kind + measured interdiff size,
                    # per-packet audit mirror of the dispatch-side event.
                    **round_facts.stamp,
                },
                state_path=self.paths.state_file,
            )
            save_state(self.paths.state_file, state)
        # GitHub label side effects are best-effort and isolated: the durable
        # packet above is the authority; a label failure is reported, not fatal.
        label_error: dict[str, Any] | None = None
        if issue_number is not None:
            # Optimization: skip review_started transition if the PR has an unaddressed
            # request_changes decision and the head SHA hasn't changed (nothing new to review).
            # This avoids pointless packet churn and prevents the transition from stripping
            # the needs_rework label from budget-deferred rework candidates.
            should_skip_transition = False
            with state_lock(self.paths.state_file):
                state = load_state(self.paths.state_file)
                pr_state = state["prs"].get(str(pr_number), {})
                # Issue #1362 Stage 1: single review-decision reader instead
                # of state.json's decision/reviewed_head_sha fields.
                resolved_decision = review_decision(pr_dir, None, pr.get("headRefOid"))
                if resolved_decision.decision == "request_changes" and not resolved_decision.stale:
                    should_skip_transition = True
                # Issue #384, re-checked here and not only at the top of
                # review(): the `review_started` edge removes every workflow
                # label it is not adding, `human_needed` included. The guard at
                # the head of this method reads state before any of review()'s
                # own work, so it cannot see an escalation applied *during* this
                # pass -- issue #1099's now-deleted cross-family regen-budget
                # escalation (role-config phase 2, track A) used to do exactly
                # that, from a mid-review call a few hundred lines above.
                # Without this re-read an escalating pass would apply
                # `human_needed` and then strip it moments later, leaving the
                # issue escalated in state with no label on GitHub: the
                # #586/#594 escalated-without-label shape, reintroduced from
                # inside the pass rather than from the next one.
                #
                # The sibling mid-review escalation (the infra-rerun cap) avoids
                # this by returning immediately. This path cannot -- the model
                # already ran and its packet is worth writing -- so it suppresses
                # the label edge instead. Enforced at the boundary for *any*
                # mid-review escalation, so the next one added here inherits
                # the fix.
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

    # Deliberately NOT @_guard_state_lock: that decorator returns a CommandResult
    # on StateLockBusy, and this method returns a plain dict that gets embedded in
    # dispatch_reviews' payload. Its only caller IS @_guard_state_lock-decorated,
    # so a busy lock here propagates up and skips the whole pass -- which is the
    # right granularity anyway.

    @_guard_state_lock
    @fleet_review_lock()
    def dispatch_reviews(
        self,
        limit: int | None = None,
        *,
        now: datetime | None = None,
        launch_lock: FleetLaunchLock | None = None,
    ) -> _CommandResult:
        """Launch reviewer sessions concurrently for queued PRs.

        Issue #370: a deterministic loop stage that turns ``review_queue()```
        into launched, sidecar-tracked reviewer processes. Reviewers are
        launched through whichever harness ``self.config.reviewer.harness``
        names (issue #1513: claude-code, devin-shell, or api -- the
        ``review_launch._REVIEW_LAUNCHERS`` table); there is no provider-rate-limit
        governor here — only an optional local-only process cap
        (``max_local_review_processes``) to protect the host from too many
        concurrent reviewer worktrees.

        ``launch_lock`` (issue #2084) is supplied by ``@fleet_review_lock``: a
        pending fleet-launch-lock handle (no-op while
        ``fleet.global_max_concurrent_reviews`` is 0) realized just before
        candidate selection, held through claim -> launch, released by the
        decorator on every exit path (same shape as the worker lanes).

        The double-dispatch protection is a two-phase claim on
        ``state["prs"][pr]``: this method writes ``review_dispatch_pending``,
        launches outside the lock, then upgrades to ``review_dispatch_dispatched``
        or ``review_dispatch_failed``. Overlapping passes see the pending claim
        and skip until it goes stale. A reviewer that dies without a verdict is
        freed by ``_detect_and_handle_stalled_reviews`` after the stale-claim
        timeout, making the PR re-dispatchable.

        ``now`` (issue #828) is the injectable clock for this entire pass: it
        is resolved once below and forwarded to every ``is_claim_stale`` check
        this method drives, directly (via ``_is_review_dispatchable``) and
        indirectly (via ``_detect_and_handle_stalled_reviews``), instead of
        each one independently racing the wall clock. Defaults to
        ``datetime.now(UTC)`` when omitted, so production behavior is
        byte-identical; tests can freeze it and assert exact equality instead
        of a wall-clock-tolerance proximity check.
        """
        resolved_now = now if now is not None else self.host.clock.now()
        reviews_dir = self._layout.reviews_dir

        # Run the verdict-reaper and orphan/stalled sweeps BEFORE the quota
        # gate so dead reviewers are reaped and stale claims are freed even
        # during throttle periods. Without this ordering, a quota deferral
        # returns early and leaves dead reviewer claims stuck — blocking
        # re-dispatch after the quota resets. In dry-run mode we skip
        # these sweeps to stay read-only.
        #
        # Issue #868: these sweeps must ALSO run ahead of the
        # ``review_dispatch.enabled`` gate below, for the same reason —
        # disabling dispatch must not disable the cleanup a *previously*
        # dispatched (or previously stamped-reviewing) claim still needs. A
        # dead reviewer's claim that goes stale while the flag happens to be
        # off must still be freed, or it stays stuck even after the flag is
        # re-enabled (the reap is what makes it re-dispatchable). Before this
        # fix these sweeps sat below the ``enabled`` early return and were
        # unreachable whenever dispatch was disabled.
        #
        # The block itself lives in ``_run_review_reap_sweeps`` so the
        # standalone ``reap-reviews`` operator command (issue #1874) runs the
        # identical sweep set — same five sweeps, same order — without
        # duplicating the sequence here.
        sweep_result = self._run_review_reap_sweeps(resolved_now)
        verdict_result = sweep_result["verdict_result"]
        reconciled_verdicts = sweep_result["reconciled_verdicts"]
        recorded_verdicts = verdict_result.get("recorded", [])
        missed_verdicts = verdict_result.get("missed", [])

        # Issue #1088: this MUST stay above the ``review_dispatch.enabled`` early
        # return below. The sweep it drives is #586's, and #586's whole purpose is
        # that an escalated PR cannot sit invisible on GitHub -- a guarantee that
        # has nothing to do with whether new reviewers are being launched. Placing
        # it below the gate (where its input set used to be built) is what made it
        # dead code in every deployed fleet. The reaper sweeps immediately above
        # are the existing precedent for real work happening on this side of the
        # gate.
        repaired_labels = self._repair_escalated_labels()

        if not self.config.review_dispatch.enabled:
            # Issue #868 part 3: this is a real no-op for LAUNCHING new
            # reviewers, but the reaper sweeps above may still have done real
            # work (freeing a stale claim). Carry that through explicitly
            # instead of returning a bare ``ok=True`` that reads identically
            # to "nothing happened at all" — and mark ``disabled`` so a
            # caller doesn't have to string-match the message to tell this
            # apart from a real dispatch pass.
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
                    # Issue #736: stranded-verdict reconciliation runs above
                    # the gate, so its results are reported on the disabled
                    # path for the same reason #868 reports the reaper results
                    # here -- this is the ONLY path the reconciliation runs on
                    # in a deployed fleet with dispatch disabled.
                    "reconciled_verdicts": reconciled_verdicts,
                    # Issue #1088: reported on the disabled path for the same
                    # reason #868 reports the reaper results here -- this is the
                    # ONLY path the sweep runs on in a deployed fleet, so a
                    # payload that omitted it would make the fix unobservable
                    # from the outside and indistinguishable from the dead code
                    # it replaces.
                    "escalated_labels_repaired": repaired_labels,
                },
            )

        # Issue #617: dry-run must short-circuit BEFORE the quota-alert marker
        # write, the rescue partition, and the attempt-cap escalation block --
        # all of which mutate state.json (or fire a real emit_digest) and sat
        # strictly before the old dry-run gate at the bottom of this method.
        # Mirror _dispatch_impl's top-of-function dry-run short-circuit: compute
        # the would-be selection read-only and return the plan, touching
        # nothing. A preview that escalates or writes a quota-alert marker is
        # worse than the bug it replaces, so this gate is a single early return,
        # not a branch inside the escalation arm.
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
            # Issue #617 rework: exclude rescue-marked PRs from the dry-run
            # candidate computation via a read-only state check, NOT a call
            # to _partition_rescue_candidates (which has real side effects:
            # it runs cross-family reviews, records verdicts, and escalates).
            # A rescue-marked PR must never appear in the preview as a normal
            # dispatch/escalation candidate — the real branch routes it
            # through _process_rescue_review instead.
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
            # Issue #1251: mirror the real path's empty-diff pre-flight gate
            # in the dry-run preview so the two cannot diverge. Read-only:
            # no events emitted, no state mutation.
            dry_selected: list[dict[str, Any]] = []
            dry_skipped_empty_diff: list[int] = []
            for c in selection.selected:
                diff_text = self._read_packet_diff(c["pr"])
                if diff_text is not None and not diff_text.strip():
                    dry_skipped_empty_diff.append(c["pr"])
                else:
                    dry_selected.append(c)
            # Issue #1131: mirror the real path's already-approved pre-claim
            # gate in the dry-run preview so the two cannot diverge. Read-only:
            # no events emitted, no state mutation.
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

        # Clear the reviewer quota if any verdicts were recorded from dead
        # reviewers. This is the only proof the quota window is actually open:
        # a process that merely *started* can still die seconds later from an
        # asynchronous session-limit kill. Run before the quota gate so a
        # successful reap clears the throttle and lets the pass proceed.
        # (recorded_verdicts/missed_verdicts are computed above, ahead of the
        # disabled-gate return, so issue #868's disabled payload can report
        # them too.)
        if not self.dry_run and recorded_verdicts:
            with state_lock(self.paths.state_file):
                state = load_state(self.paths.state_file)
                if is_reviewer_quota_exhausted(state):
                    state = clear_reviewer_quota(state)
                    # A recorded verdict is proof the provider let a real
                    # review through -- reset the probe backoff so the next
                    # outage starts from the configured base interval again
                    # instead of carrying forward an exponentially-grown one.
                    # Stamp the same recovery marker a green flat probe would,
                    # so a later dead-reviewer reap sweep can suppress backoff
                    # from a throttle signature that predates this recovery
                    # (issue #662). Use microsecond precision for sub-second
                    # comparisons against a dead session's log mtime.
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

        # System-wide reviewer quota gate. If the quota is exhausted and we are
        # not yet due to probe again, defer without touching any PR state.
        # When the probe window opens, only one reviewer is launched until the
        # probe succeeds, at which point the global quota is cleared.
        quota_alert: dict[str, Any] | None = None
        deferred = False
        # Issue #2086: reviewer chain vs the fleet quota ledger (see role_selection).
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
                    # Quota deferral is by design, but it must never be silent:
                    # an exhaustion episode that outlives its probe window
                    # stalls the review lane fleet-wide. Alert once per
                    # episode (marker cleared with the quota record on probe
                    # success). The digest is emitted after the lock releases —
                    # sinks may do network I/O.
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
            # Rescue tier (issue #555): the quota gate above governs Claude-
            # family reviewer launches only. Rescue reviews run on the
            # cross-family (Devin) adapter via _process_rescue_review and do
            # not consume Claude quota, so a Claude quota deferral must not
            # freeze them. Still compute the queue and process the rescue
            # partition here; the deferred result below covers normal
            # candidates only, unchanged from before this fix.
            deferred_queue_result = self.review_queue()
            deferred_candidates = deferred_queue_result.data.get("queue", [])
            _deferred_normal, deferred_rescue_results = self._partition_rescue_candidates(
                deferred_candidates
            )
            # Issue #2810: a chain exhausted by a dead harness credential is its
            # own deferral, not a quota backoff -- the operator reads the cause.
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
                    # A length-1 chain reports nothing by default; a dead credential
                    # still needs its retry time (``chain_retry_at``).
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

        # Rescue tier (issue #555): a rescue-marked PR's review must run
        # through the cross-family rescue reviewer (_process_rescue_review),
        # never a normal same-family Claude reviewer -- the exit-to-human-on-
        # request_changes rule only holds if this replaces, rather than
        # precedes, the normal dispatch below. Partitioned out here, before
        # any of the normal claim/quota machinery runs on these PRs. Routing
        # keys on the durable rescue_attempted marker alone (never on
        # self.config.rescue.enabled -- see _partition_rescue_candidates).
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

        # Issue #617 rework: the PR-selection logic (escalated-skip,
        # merge-conflict routing, dispatchable-list construction,
        # local/concurrent cap computation) is shared with the dry-run branch
        # via _select_review_dispatch_candidates, so the two copies cannot
        # diverge. The read-only selection runs first; the attempt-cap
        # escalation (which mutates state) runs separately below. At-cap PRs
        # are filtered by _is_review_dispatchable regardless of whether they
        # have already been escalated, so the dispatchable list is stable
        # across the escalation mutation.
        #
        # Route merge-conflicting PRs to rework instead of dispatching a
        # reviewer (issue #1497): a CONFLICTING PR sitting in
        # ``agent:reviewing`` with a current packet would otherwise be
        # dispatched every pass, but the reviewer's verdict cannot merge —
        # and if the PR never reaches the merge lane (e.g. no verdict is
        # ever recorded), ``review()``'s own janitor-gate conflict route
        # never runs either, so the PR sits in ``agent:reviewing`` forever
        # with zero dispatch events. Routing here mirrors ``review()``'s
        # janitor-gate merge-conflict path
        # (``_route_janitor_gate_failure_to_rework`` with
        # ``reason="merge_conflict"``), including the same attempt cap and
        # escalation to ``agent:human-needed``.
        max_attempts = self.config.review_dispatch.max_review_dispatch_attempts
        # Issue #1439: backstop cap on consecutive turn-limit misses.
        max_turn_limit_misses = self.config.review_dispatch.max_consecutive_turn_limit_misses
        # Issue #586's repair set used to be collected here, from the PRs this
        # candidate loop skipped. Issue #1088: that made the sweep unreachable,
        # because this loop runs below the ``review_dispatch.enabled`` early
        # return and both deployed fleets run that flag false -- the set was
        # always empty. The repair now derives its own subjects from state in
        # ``_repair_escalated_labels()``, called above that early return.
        # Issue #2084: realize the fleet lock after the lock-free sweeps, before
        # the fleet count is read; held through claim -> launch (caller releases).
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

        # Issue #1251: pre-flight empty-diff gate. A PR whose diff.patch is
        # empty (zero-file diff vs base) must not burn a paid reviewer
        # session reviewing nothing. The packet build (review()) already
        # fetches and writes diff.patch; an empty patch is the signal. Skip
        # dispatch for these PRs. review_dispatch_attempt_count is NOT
        # incremented -- an empty diff is not a review attempt and must not
        # walk toward escalation. Do not auto-close the PR from this path;
        # closing is a separate judgment (the #1221 fix owns the
        # duplicate-PR lifecycle). A missing diff.patch is NOT treated as
        # empty -- that is a missing packet (a different problem), not a
        # zero-delta PR.
        #
        # Issue #2899: the skip needs an exit. ``route_empty_diff_prs``
        # (review_empty_diff_route.py -- the single writer; see its docstring
        # for the head-scoped marker and the de-escalation sweep's matching
        # skip) escalates the issue to the operator queue once per packet
        # head; the label edge for fresh routes rides the batch below.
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

        # Issue #1131: re-check the decision file at claim time. review_queue's
        # snapshot can be stale when a dispatch pass interleaves with an
        # operator unescalate->approve->merge: the queue was built before the
        # approved verdict was recorded, so an already-approved PR reaches
        # claim time looking reviewable (unescalation cleared
        # ``review_dispatch_status`` and removed ``agent:human-needed``, and
        # ``_is_review_dispatchable`` keys off those, not the decision file).
        # Skip any PR whose decision file now records an approval for the head
        # this pass would review -- launching a fresh paid reviewer is
        # redundant, and a late request_changes from that reviewer clobbers
        # the merge-authorizing decision file (issue #1131). Mirrors the
        # empty-diff gate above: a read-only pre-claim filter that emits an
        # event and never increments ``review_dispatch_attempt_count`` (an
        # already-approved PR is not a review attempt). ``packet_head_sha`` is
        # the head the reviewer would read; for every queued candidate
        # review_queue already verified it equals the live head, so an
        # approval pinned to it is an approval for the live head.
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

        # Escalate PRs whose dispatch attempt count has reached the cap.
        # These PRs are stuck (every reviewer died without a verdict) and
        # must not be re-dispatched indefinitely. Mark them escalated so a
        # human can intervene, mirroring the rework-cycle escalation pattern.
        # The shared helper already classified escalated-skip and
        # merge-conflict-routed PRs read-only; this loop only considers the
        # remaining candidates, skipping live in-flight reviewers (issue
        # #573) so a mid-session verdict is not orphaned. Escalation gate
        # (issue #575): an already-escalated PR is in ``escalated_skipped``
        # and skipped here too, so an issue escalated by an independent path
        # does not get a second bogus "max_review_dispatch_attempts_exceeded"
        # escalation on top of it.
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
                    # Never escalate over a LIVE in-flight reviewer (issue
                    # #573): the cap can be reached by attempts that predate
                    # the current launch (e.g. quota deaths whose rollback
                    # decrement was bypassed), and killing the claim
                    # mid-review orphans the imminent verdict — the reaper
                    # only records verdicts for dispatched claims. Let the
                    # review finish: a recorded verdict resets the counter;
                    # a death is dispositioned by the stalled sweep, after
                    # which the cap escalates honestly on a dead claim.
                    continue
                attempt_count = int(pr_state.get("review_dispatch_attempt_count", 0))
                # Issue #1439: a PR whose consecutive turn-limit miss streak
                # has reached the backstop cap escalates with a distinct
                # reason so the diagnosis points at "reviewer ran out of
                # navigation budget on a monolith" rather than the generic
                # "every reviewer died without a verdict". Both reasons route
                # to ``agent:human-needed`` via the same mechanical edge below.
                _turn_limit_streak = int(pr_state.get("review_turn_limit_miss_streak", 0))
                _escalation_reason: str | None = None
                if (
                    max_turn_limit_misses > 0
                    and _turn_limit_streak >= max_turn_limit_misses
                    and pr_state.get("status") != "escalated"
                ):
                    _escalation_reason = "max_consecutive_turn_limit_misses_exceeded"
                elif attempt_count >= max_attempts and pr_state.get("status") != "escalated":
                    _escalation_reason = "max_review_dispatch_attempts_exceeded"
                if _escalation_reason is not None:
                    issue_num = pr_state.get("issue_number") or c.get("issue")
                    state = _escalate_issue(
                        state,
                        issue_num,
                        reason=_escalation_reason,
                        reason_class="mechanical",
                        pr_number=int(c["pr"]),
                        pr_extra={
                            "review_dispatch_status": "review_dispatch_failed",
                            "review_dispatch_failed_at": utc_now(),
                            "review_dispatch_pending_at": None,
                            "review_dispatched_at": None,
                            "reviewer_pid": None,
                            "reviewer_process_start_time": None,
                        },
                    )
                    state = self.write_gate.append_event(
                        state,
                        "review_dispatch_escalated",
                        {
                            "pr_number": c["pr"],
                            "issue_number": issue_num,
                            "attempt_count": attempt_count,
                            "reason": _escalation_reason,
                            # Issue #1439: surface the streak that drove the
                            # turn-limit backstop escalation for diagnosis.
                            "turn_limit_miss_streak": _turn_limit_streak,
                        },
                    )
                    changed = True
                    escalated_for_labels.append((int(c["pr"]), issue_num))
            if changed:
                self.write_gate.save_state(state)

        # Apply the human-needed label edge for each fresh escalation, outside
        # the state lock (transition() makes GitHub API calls). This was the
        # one escalation call site that skipped the label edge entirely,
        # leaving PRs escalated in state.json but invisible on GitHub
        # (pr-lifecycle.md: PRs 548/540/531 live escalated-without-label).
        # Mirrors the dead-rework-session sibling: label_error is recorded on
        # the issue entry when the transition does not fully apply. On success
        # label_error is explicitly set to None so the self-heal loop below
        # can distinguish "edge applied and verified" from "edge never
        # attempted" (absent key, e.g. a pre-#556 escalation).
        # Gated by dry_run: --dry-run must not perform live GitHub label
        # mutations or state.json writes (review finding on PR #670).
        if not self.dry_run:
            # Issue #1266: every producer feeding escalated_for_labels above
            # escalates with reason_class="mechanical" (max_review_dispatch_
            # attempts_exceeded is a process-attempt-cap limit, never a
            # judgment call), so the edge is resolved once for the batch.
            # Issue #2899: the empty-diff gate's operator-queue routes land
            # through the same mechanical edge, so they ride this batch too.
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

        # Issue #1497: route merge-conflicting candidates to rework outside the
        # state lock. ``_route_janitor_gate_failure_to_rework`` acquires its own
        # ``state_lock`` and calls ``transition()`` (GitHub API), so it cannot
        # run inside the critical section above. This mirrors ``review()``'s
        # janitor-gate merge-conflict path exactly — same ``reason``,
        # same ``attempts_key``, same ``max_attempts`` cap, same escalation to
        # ``agent:human-needed`` when the cap is exceeded — so a CONFLICTING PR
        # discovered by either path converges to the same state. The method is
        # idempotent: if a rework is already pending it returns ``None`` (no-op),
        # and if the lane's own cap already escalated it returns ``None`` too.
        # Gated by dry_run: --dry-run must not perform live GitHub label
        # mutations or state.json writes (same gate as the escalation label
        # edge above).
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
                # Re-check mergeable from the fresh pr_view: pr_list's
                # ``mergeable`` can be UNKNOWN (GitHub computes it
                # asynchronously), and the conflict may have resolved between
                # the queue build and now. ``mergeStateStatus == "DIRTY"`` from
                # pr_list is already a reliable signal, but pr_view's
                # ``mergeable`` is the authoritative reading.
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

        # Claim the selected PRs as pending before launching. This is the only
        # place that writes review_dispatch_pending; the upgrade happens after
        # each launch so a crash between claim and upgrade is recoverable via
        # the stale-claim timeout. Named distinctly from `now`/`resolved_now`
        # above (issue #828's injectable clock) -- this is a write-time stamp,
        # not a staleness-comparison read, and utc_now() returns a formatted
        # string rather than a datetime.
        claim_stamp = utc_now()
        with state_lock(self.paths.state_file):
            state = load_state(self.paths.state_file)
            review_effort_assignments: list[dict[str, Any]] = []
            # Single source of truth for the review_effort experiment arm:
            # resolved ONCE here at claim time and threaded through to the
            # launch call below via resolved_review_effort, so the launch
            # uses exactly this value instead of re-deriving it (agreement
            # by construction, not by convention).
            resolved_review_efforts: dict[int, str] = {}
            # Issue #1439: resolve the structure-aware turn cap ONCE here at
            # claim time (mirroring resolved_review_efforts) and thread it
            # through to the launch call below, so the cap the reviewer runs
            # with is the cap recorded on the claim -- not a re-derivation that
            # could diverge if the miss streak changes between claim and launch.
            resolved_review_turn_caps: dict[int, int] = {}
            # Issue #2837: this packet's round kind + measured interdiff
            # size, resolved once at claim time (mirroring the effort/cap
            # resolution above) and threaded through the claim event.
            resolved_round_info: dict[int, dict[str, Any]] = {}
            for candidate in selected:
                pr_number = candidate["pr"]
                pr_state = state["prs"].get(str(pr_number), {})
                attempt_count = int(pr_state.get("review_dispatch_attempt_count", 0))
                review_effort_used, review_effort_arm = resolve_review_effort(
                    pr_number, role_cfg.reviewer, self.config.claude_code
                )
                resolved_review_efforts[pr_number] = review_effort_used
                # Issue #1439: read the structure multiplier stamped into the
                # packet at build time (review()) and the per-PR turn-limit
                # miss streak, then resolve the final cap. A missing packet
                # (e.g. a pre-#1439 packet) yields multiplier 1 -- the base
                # cap, preserving the pre-fix flat budget.
                _structure_mult = self._read_packet_turn_cap_multiplier(pr_number)
                _miss_streak = int(pr_state.get("review_turn_limit_miss_streak", 0))
                # Issue #2837: an incremental round (the packet rendered the
                # archive-built PR-relative interdiff and its procedure) runs
                # the smaller base budget; every other kind keeps the flat
                # ``review_max_turns``. The #1439 escalation multiplies on top.
                resolved_round_info[pr_number] = round_info_from_record(pr_state)
                _resolved_cap = resolve_review_turn_cap(
                    base_turn_cap(pr_state, self.config.review_dispatch),
                    _structure_mult,
                    _miss_streak,
                    self.config.review_dispatch,
                )
                resolved_review_turn_caps[pr_number] = _resolved_cap
                state["prs"][str(pr_number)] = {
                    **pr_state,
                    "number": pr_number,
                    "issue_number": candidate["issue"],
                    "review_dispatch_status": "review_dispatch_pending",
                    "review_dispatch_pending_at": claim_stamp,
                    "review_dispatched_at": None,
                    "review_dispatch_failed_at": None,
                    "reviewer_pid": None,
                    "reviewer_process_start_time": None,
                    "review_dispatch_attempt_count": attempt_count + 1,
                    "review_turn_limit_summary_posted": False,
                    "review_miss_summary_posted": False,
                    "review_effort_arm": review_effort_arm,
                    "review_effort_used": review_effort_used,
                    # Issue #1439: record the resolved cap on the dispatch
                    # record so the launch and any post-mortem read the same
                    # value without re-deriving it.
                    "review_turn_cap": _resolved_cap,
                }
                review_effort_assignments.append(
                    {
                        "pr_number": pr_number,
                        "review_effort_arm": review_effort_arm,
                        "review_effort_used": review_effort_used,
                        "review_turn_cap": _resolved_cap,
                        # Issue #2837: round kind + measured interdiff size,
                        # so each dispatch is splittable by kind and the
                        # incremental saving is measurable.
                        **resolved_round_info[pr_number],
                    }
                )
            if selected:
                state = self.write_gate.append_event(
                    state,
                    "review_dispatch_claim",
                    {
                        "pr_numbers": [c["pr"] for c in selected],
                        "count": len(selected),
                        "review_effort_assignments": review_effort_assignments,
                        **selection.fleet_report_fields(),
                    },
                )
            self.write_gate.save_state(state)

        # Launch reviewers concurrently: each launch is non-blocking (subprocess.Popen),
        # so this loop quickly spawns all selected processes. Worktree creation
        # is synchronous per-PR but independent across PRs.
        launched: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        quota_hit = False
        # Captured at the moment a launch-time quota hit is detected so the
        # provider's named reset time (issue #612) can be parsed from it
        # after the loop and used for the fleet-wide backoff target.
        quota_hit_error: str | None = None
        # Issue #1513: which harness launches reviewers is now a config knob,
        # not always claude-code. ``_adapter_settings`` is the existing
        # single point that resolves an adapter-specific worker_env (and, for
        # "api", the ApiWorkerConfig) -- reused here rather than
        # re-deriving that resolution for reviewer dispatch. Its
        # worker_model/venv_source fields are NOT reused: both are tuned for
        # worker dispatch's routed-fallback case and venv_source is moot for
        # a review checkout (create_review_checkout never materializes a
        # venv), so the reviewer's model is resolved from
        # ``self.config.reviewer.model`` below instead, exactly as before.
        reviewer_harness = role_cfg.reviewer.harness  # issue #2086: the selected chain entry
        reviewer_adapter_settings = self._adapter_settings(adapter=reviewer_harness)
        for candidate in selected:
            pr_number = candidate["pr"]
            issue_number = candidate["issue"]
            pr_dir = self.paths.prs / f"pr-{pr_number}"
            prompt_path = pr_dir / "review-prompt.md"
            try:
                if not prompt_path.exists():
                    failed.append(
                        {
                            "pr": pr_number,
                            "error": "review-prompt.md not found",
                        }
                    )
                    continue

                pr = self.gh.pr_view(pr_number)
                if not pr:
                    failed.append({"pr": pr_number, "error": f"PR #{pr_number} not found"})
                    continue

                branch = str(pr.get("headRefName", ""))
                if not branch:
                    failed.append({"pr": pr_number, "error": "PR headRefName missing"})
                    continue

                head_sha = pr.get("headRefOid")
                if not head_sha:
                    failed.append({"pr": pr_number, "error": "PR headRefOid missing"})
                    continue

                # Cross-repo PRs are never linked for lifecycle purposes by
                # linked_issue_number, so the only way we see one here is an
                # unexpected state; strip an owner prefix defensively.
                if ":" in branch:
                    branch = branch.split(":", 1)[1]

                prompt_text = prompt_path.read_text(encoding="utf-8")
                # Reviewers never use worktrees_dir/venv_source — those key
                # the worker's branch-slug worktree, which create_review_checkout
                # (routed to via review=True + head_sha) never touches. Only
                # repo_root/sessions_dir/env/materialize_dirs/review/head_sha
                # are meaningful for a reviewer launch. The harness's own
                # worker-tuning command-template override (e.g.
                # ``claude_code.command``/``devin.shell_command``) is
                # deliberately NOT forwarded here: each launch function
                # hard-pins its own read-only command template for
                # ``review=True`` regardless of what is passed for
                # ``command_template``, so passing one through would be
                # misleading dead code (PR #397 round-2 review, extended to
                # devin-shell by issue #1513).
                #
                # `config` IS forwarded (unlike the above): launch_claude_worker
                # falls back to a bare default OrchestratorConfig() whenever
                # config is omitted, which was silently discarding every
                # review-only pin (review_effort, review_max_turns, and the
                # review_effort experiment) at the one real dispatch_reviews()
                # launch site — the effort/max-turns pins only ever worked in
                # direct launch_claude_worker(config=...) unit tests, never in
                # an actual dispatch pass. adapters.py's worker-dispatch path
                # (_run_claude_code_adapter) already forwards config the same
                # way.
                record = self.host.launch.launch(
                    reviewer_harness,
                    pr_number=pr_number,
                    branch=branch,
                    prompt_path=prompt_path,
                    prompt_text=prompt_text,
                    head_sha=head_sha,
                    repo_root=self.repo_root,
                    reviews_dir=reviews_dir,
                    review_checkouts=self._layout.review_checkouts,
                    legacy_review_checkouts=self._layout.legacy_review_checkouts,
                    config=role_cfg,
                    worker_env=reviewer_adapter_settings.worker_env,
                    materialize_dirs=self.config.dispatch.materialize_dirs,
                    # The review_effort experiment arm was already resolved
                    # once, above, at claim time (and persisted to state/
                    # telemetry) -- pass it through so the launcher uses this
                    # value directly instead of re-resolving it. Ignored by
                    # the devin-shell launcher (no such CLI concept there).
                    resolved_review_effort=resolved_review_efforts.get(pr_number),
                    # Issue #1439: structure-aware turn cap resolved at claim
                    # time from the packet's structure multiplier + the per-PR
                    # miss streak. Overrides the flat ``review_max_turns`` so a
                    # PR threading a monolith gets a raised budget and a
                    # turn-limit miss escalates the next dispatch's cap.
                    # Ignored by the devin-shell launcher (no such CLI concept
                    # there).
                    max_turns_override=resolved_review_turn_caps.get(pr_number),
                    # Issue TBD (role-config Phase 1): without this, every
                    # claude-code reviewer launch would fall back to
                    # launch_claude_worker's own default model resolution,
                    # which is resolved_config.worker.model (see
                    # _apply_model_pin's caller in claude_code.py) -- so a
                    # worker/reviewer split configuration (different
                    # worker.model vs reviewer.model) would resolve correctly
                    # on the config object but never actually change which
                    # model the reviewer launches with. Passing
                    # resolved_config.reviewer.model explicitly here as
                    # model_override is the single enforcement point (used
                    # verbatim by the devin-shell launcher too; ignored by
                    # the api launcher, which always pins the provider's own
                    # model).
                    model_override=role_cfg.reviewer.model or None,
                    api_worker_config=reviewer_adapter_settings.api_worker_config,
                )
                if record.error or record.pid is None:
                    error_text = record.error or "launch returned no pid"
                    # A quota failure is a global condition, not a per-PR
                    # failure. Stop the pass immediately so the next probe can
                    # retry once the usage window resets.
                    if record.error and (
                        match_throttle_tail(
                            record.error,
                            self.config.runtime.throttle_error_markers,
                        )[0]
                        # Issue #1684: quota exhaustion is a throttle
                        # outcome too — the structured
                        # "cognition.ai/errorKind": "resource_exhausted"
                        # trailer wins over provider prose drift.
                        or match_quota_tail(
                            record.error,
                            self.config.runtime.quota_error_markers,
                        )
                    ):
                        quota_hit = True
                        quota_hit_error = record.error
                        break
                    failed.append({"pr": pr_number, "error": error_text})
                else:
                    launched.append(
                        {
                            "pr": pr_number,
                            "issue": issue_number,
                            "pid": record.pid,
                            "process_start_time": record.process_start_time,
                        }
                    )
            except (OSError, GitHubError, ValueError) as exc:
                failed.append({"pr": pr_number, "error": f"{type(exc).__name__}: {exc}"})
        role_selection.after_review_launch(
            reviews_dir, self.write_gate, role_sel, [x["pr"] for x in launched]
        )

        # Upgrade claims outside the launch loop. Successful launches become
        # review_dispatch_dispatched. A quota failure rolls back the claim so
        # the PR is not wedged by a global condition; it remains dispatchable
        # once quota is available. Non-quota failures become
        # review_dispatch_failed.
        with state_lock(self.paths.state_file):
            state = load_state(self.paths.state_file)
            launched_prs = {x["pr"] for x in launched}
            failed_prs = {x["pr"] for x in failed}
            for candidate in selected:
                pr_number = candidate["pr"]
                issue_number = candidate["issue"]
                pr_state = state["prs"].get(str(pr_number), {})
                if pr_number in launched_prs:
                    launch_info = next(x for x in launched if x["pr"] == pr_number)
                    state["prs"][str(pr_number)] = {
                        **pr_state,
                        "number": pr_number,
                        "issue_number": issue_number,
                        "review_dispatch_status": "review_dispatch_dispatched",
                        "review_dispatched_at": utc_now(),
                        "review_dispatch_pending_at": None,
                        "review_dispatch_failed_at": None,
                        # A successful launch supersedes any earlier failure:
                        # without this reset the last error string is carried
                        # forward verbatim by the **pr_state spread forever.
                        "review_dispatch_error": None,
                        "reviewer_pid": launch_info["pid"],
                        "reviewer_process_start_time": launch_info["process_start_time"],
                    }
                elif pr_number in failed_prs:
                    fail_info = next(x for x in failed if x["pr"] == pr_number)
                    failed_state = {
                        **pr_state,
                        "number": pr_number,
                        "issue_number": issue_number,
                        "review_dispatch_status": "review_dispatch_failed",
                        "review_dispatch_failed_at": utc_now(),
                        "review_dispatch_pending_at": None,
                        "review_dispatched_at": None,
                        "reviewer_pid": None,
                        "reviewer_process_start_time": None,
                    }
                    failed_state["review_dispatch_error"] = fail_info["error"]
                    state["prs"][str(pr_number)] = failed_state
                else:
                    # Quota failure (or not reached due to break) — roll back
                    # the pending claim so the PR stays dispatchable. Also
                    # decrement the attempt counter: no reviewer actually ran,
                    # so this global condition must not consume the per-PR
                    # dispatch attempt budget (3 quota hits would otherwise
                    # escalate a PR that was never reviewed).
                    rolled_back = without_review_dispatch_claim(pr_state)
                    attempt_count = int(pr_state.get("review_dispatch_attempt_count", 0))
                    if attempt_count > 0:
                        rolled_back["review_dispatch_attempt_count"] = attempt_count - 1
                    state["prs"][str(pr_number)] = rolled_back

            if quota_hit:
                now_dt = self.host.clock.now()
                # Issue #612: parse the provider's named reset clock time
                # from the launch error (e.g. "resets 1:20am
                # (America/Los_Angeles)") so the backoff targets the stated
                # reset instead of a fixed quota_reset_hours guess.
                reset_at = (
                    parse_reset_clock_time(quota_hit_error, now_dt) if quota_hit_error else None
                )
                state, quota_record = _set_reviewer_quota_exhausted_with_backoff(
                    state,
                    self.config,
                    now_dt,
                    reset_at=reset_at,
                    adapter_kind=role_selection.selection_adapter_kind(role_sel),
                    # The hit lands on the entry selection launched (#2279):
                    # stamp it so a fallback's window can never pin the
                    # recovered primary on the same adapter.
                    harness=role_sel.entry.harness if role_sel.entry is not None else None,
                    model=role_sel.entry.model if role_sel.entry is not None else None,
                )
                role_selection.record_launch_quota_hit(
                    role_sel, quota_record.get("throttled_until")
                )
                # Distinct, queryable event for a launch-time quota hit
                # (issue #612): mirrors the stalled-sweep event so a quota
                # exhaustion is diagnosable from either detection path.
                #
                # Routed through self.write_gate (issue #1264, W6 PR2) rather
                # than a bare append_event: this whole block sits under
                # ``with state_lock(...)`` with no local dry_run check of its
                # own -- the only thing keeping it from running under
                # dry_run=True today is the exhaustive early return several
                # hundred lines above, in a different branch of this same
                # method. Gate-internal checking makes that protection
                # structural instead of relying on the distant guard staying
                # correct (R7).
                state = self.write_gate.append_event(
                    state,
                    "review_quota_exhausted",
                    {
                        "throttled_until": quota_record.get("throttled_until"),
                        "probe_after": quota_record.get("probe_after"),
                        "reset_at": quota_record.get("reset_at"),
                        "consecutive_probe_failures": quota_record.get(
                            "consecutive_probe_failures"
                        ),
                        "source": "launch_quota_hit",
                    },
                )

            state = self.write_gate.append_event(
                state,
                "review_dispatch",
                {
                    "launched": [x["pr"] for x in launched],
                    "failed": [x["pr"] for x in failed],
                    "quota_hit": quota_hit,
                    # Issue #2837: per-selected-PR round kind + measured
                    # interdiff size, the dispatch-side measurement pair for
                    # the incremental-review saving.
                    "review_round_kinds": {
                        str(pr): info["review_round_kind"]
                        for pr, info in resolved_round_info.items()
                    },
                    "review_interdiff_counts": {
                        str(pr): {
                            "files": info["review_interdiff_files"],
                            "lines": info["review_interdiff_lines"],
                        }
                        for pr, info in resolved_round_info.items()
                    },
                    **selection.fleet_report_fields(),
                },
            )
            self.write_gate.save_state(state)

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
            # Issue #2899: the zero-diff PRs whose operator-queue route fired
            # THIS pass (fresh routes only; already-routed heads and
            # escalated-skipped PRs carry no data). Empty on every pass
            # after the first for a given head.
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

    # Re-arm field sets live in unescalate_reset_fields.py (extracted under the
    # #1442 ratchet); the aliases keep ``self._...`` call sites and tests intact.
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
        """Evaluate one PR and act on the verdict; the stages live in ``merge_path``.

        The dry-run gate stays here, above any state lock: under ``--dry-run`` the
        GitHub client's synthetic stubs make ``merge_pr`` / ``add_pr_label`` look
        successful, and the live path would record a merge that never happened
        (issue #614). The preview returns the computed verdict without persisting.
        """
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
        # ``now`` (issue #822, extended #828) is this pass's injectable clock.
        # ``_loop_body`` forwards it, unresolved, to every cadence-gated lane
        # that samples wall-clock time: dead-session throttle classification
        # (``_classify_dead_sessions_and_update_throttle_state``), the
        # stalled-session reaper (``_detect_and_handle_stalled_sessions``),
        # and the quota-probe/worktree-reclaim/drift-reconcile schedulers
        # (``_maybe_probe_quota_recovery``, ``_maybe_reclaim_worktrees``,
        # ``_maybe_reconcile_drift``). Each callee independently defaults to
        # ``datetime.now(UTC)`` when it receives None, so production behavior
        # is byte-identical when this argument is omitted (as all current
        # production callers do); tests can freeze one ``now`` and assert
        # exact equality instead of a wall-clock-tolerance proximity check.
        # ``deadline_exceeded`` (issue #1948) is an optional cooperative
        # in-pass deadline predicate threaded from ``fleet_loop``'s pass
        # budget into ``_loop_body``'s sub-phase-boundary yield checks;
        # ``None`` (every non-fleet caller) disables them entirely.
        return self._loop_impl(limit, merge=merge, now=now, deadline_exceeded=deadline_exceeded)


# Track 2 Phase B delegation install (#1631, umbrella #1582). Every submodule of
# `charlie_work.orchestration` contributes its top-level `def`s as delegates on
# `OrchestratorApp`; later leaves add submodules there without editing this line.
# At L00 the package is empty, so `_DELEGATE_MODULES` is empty and the install is
# a no-op -- `OrchestratorApp`'s lexical member surface is unchanged.
_DELEGATE_MODULES = discover_delegate_modules(_orchestration)
_install_delegates(OrchestratorApp, _DELEGATE_MODULES)

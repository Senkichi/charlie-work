from __future__ import annotations

from types import MappingProxyType
from typing import Any

import charlie_work.workflow as _wf
from charlie_work.command_result import CommandResult
from charlie_work.dispatch_deferral import records_deferral
from charlie_work import layout
from charlie_work.ci_absence import CiAbsence, runs_terminally_without_jobs
from charlie_work.ci_headroom import ci_headroom_available
from charlie_work.concurrency_governor_result import ConcurrencyGovernorResult
from charlie_work.fleet_harness_caps import (
    effective_harness_caps,
    has_live_cap,
    leading_remote_harnesses,
)
from charlie_work.fleet_paths import fleet_dir
from charlie_work.fleet_registry import registered_state_dirs, try_acquire_fleet_lock
from charlie_work.github import GitHubError, GraphQLBudgetError
from charlie_work.harnesses import HARNESS_REGISTRY
from charlie_work.host_load import measure_host_load
from charlie_work.instrumentation import log_event
from charlie_work.janitor import JanitorVerdict
from charlie_work.live_session_count import host_live_count
from charlie_work.safe_ref import require_valid_sha
from charlie_work.state import StateLockBusy
from charlie_work.worker_launch_gate import acquire_fleet_launch_lock
from charlie_work.dead_worker_sweep.effects_pr import _safe_repo_slug
from charlie_work.dead_worker_sweep.effects_rework import _is_pr_updated_at_older_than


def _detect_ci_absence(
    self,
    pr: dict[str, Any],
    verdict: JanitorVerdict,
    *,
    known_head: str | None = None,
    reprobe_known_head: bool = False,
) -> CiAbsence | None:
    if not verdict.missing_required_checks:
        return None
    grace_minutes = self.config.auto_merge.ci_run_never_created_grace_minutes
    if grace_minutes <= 0:
        return None
    raw_head_sha = str(pr.get("headRefOid") or "") or None
    if raw_head_sha is None:
        return None
    try:
        head_sha = require_valid_sha(raw_head_sha, context="_detect_ci_absence head_sha")
    except ValueError:
        return None
    if known_head is not None and known_head == head_sha and not reprobe_known_head:
        return None
    if not _is_pr_updated_at_older_than(pr, self.host.clock.now(), grace_minutes):
        return None
    head_runs = self.gh.workflow_runs_for_head(head_sha)
    if head_runs is None:
        return None
    if len(head_runs) == 0:
        return CiAbsence(kind="never_created", head_sha=head_sha)
    if runs_terminally_without_jobs(head_runs):
        return CiAbsence(kind="workflow_no_jobs", head_sha=head_sha)
    return None


def _detect_ci_run_never_created(
    self,
    pr: dict[str, Any],
    verdict: JanitorVerdict,
    *,
    known_head: str | None = None,
) -> str | None:
    absence = self._detect_ci_absence(pr, verdict, known_head=known_head)
    if absence is not None and absence.kind == "never_created":
        return absence.head_sha
    return None


def _apply_concurrency_governor(
    self,
    dispatch_limit: int,
    *,
    live_count: int | None = None,
    apply_open_pr_backpressure: bool = False,
) -> ConcurrencyGovernorResult:
    max_concurrent = self.config.dispatch.max_concurrent_sessions
    fleet_max = self.config.fleet.global_max_concurrent_sessions
    open_pr_max = self.config.dispatch.max_open_agent_prs if apply_open_pr_backpressure else 0
    ci_headroom_ratio = (
        self.config.dispatch.ci_capacity_headroom_ratio if apply_open_pr_backpressure else 0.0
    )
    host_load_max = self.config.dispatch.host_load_max_pytest_processes
    host_load_max_trees = self.config.dispatch.host_load_max_pytest_trees
    original_dispatch_limit = dispatch_limit
    available_slots = dispatch_limit
    clamped = False
    clamped_by: str | None = None
    fleet_live_count = 0
    open_pr_count = 0
    ci_headroom: int | None = None
    host_load_reading = None

    if max_concurrent > 0 or ci_headroom_ratio > 0:
        if live_count is None:
            sessions_dir = self._layout.sessions_dir
            live_count = self.host.sessions.live_workers(sessions_dir, self.paths.state_file)

    if max_concurrent > 0:
        available_slots = max(0, max_concurrent - (live_count or 0))
        if available_slots < dispatch_limit:
            dispatch_limit = available_slots
            clamped = True
            clamped_by = "max_concurrent"

    harness_caps = effective_harness_caps(self.config)
    harness_live_counts: dict[str, int] = {}
    live_by_kind: dict[str, int] = {}
    if fleet_max > 0 or has_live_cap(harness_caps):
        fleet_total, live_by_kind, _skipped_repos = (
            self.host.sessions.fleet_live_workers_with_adapter_kinds(self.fleet_dir_override)
        )
        fleet_live_count = host_live_count(fleet_total, live_by_kind)

    if fleet_max > 0:
        fleet_available = max(0, fleet_max - fleet_live_count)
        if fleet_available < dispatch_limit:
            dispatch_limit = fleet_available
            clamped = True
            clamped_by = "fleet_max"

    if harness_caps:
        harness_live_counts = {
            harness: live_by_kind.get(HARNESS_REGISTRY[harness].adapter_kind, 0)
            for harness in harness_caps
        }

    if open_pr_max > 0 or ci_headroom_ratio > 0:
        branch_prefix = self.config.dispatch.branch_prefix
        open_pr_count = sum(
            1
            for pr in self.gh.pr_list()
            if str(pr.get("headRefName") or "").startswith(branch_prefix)
        )

    if open_pr_max > 0:
        open_pr_available = max(0, open_pr_max - open_pr_count)
        if open_pr_available < dispatch_limit:
            if not self.dry_run:
                log_event(
                    self.paths.state_file,
                    "dispatch_backpressure",
                    {
                        "open_pr_count": open_pr_count,
                        "max_open_agent_prs": open_pr_max,
                        "requested_limit": original_dispatch_limit,
                        "clamped_limit": open_pr_available,
                    },
                    repo=self.repo_root.name,
                )
            dispatch_limit = open_pr_available
            clamped = True
            clamped_by = "open_pr_max"

    if ci_headroom_ratio > 0:
        fleet_state_path = layout.state_file_path(fleet_dir(override=self.fleet_dir_override))
        ci_headroom = ci_headroom_available(
            _safe_repo_slug(self.gh),
            headroom_ratio=ci_headroom_ratio,
            fleet_state_path=fleet_state_path,
            min_in_flight_demand=(live_count or 0) + open_pr_count,
            diagnostic_state_path=self.paths.state_file,
            diagnostic_repo=self.repo_root.name,
        )
        if ci_headroom is not None and ci_headroom < dispatch_limit:
            if not self.dry_run:
                log_event(
                    self.paths.state_file,
                    "dispatch_backpressure",
                    {
                        "clamped_by": "ci_headroom",
                        "ci_headroom": ci_headroom,
                        "ci_headroom_ratio": ci_headroom_ratio,
                        "requested_limit": original_dispatch_limit,
                        "clamped_limit": ci_headroom,
                    },
                    repo=self.repo_root.name,
                )
            dispatch_limit = ci_headroom
            clamped = True
            clamped_by = "ci_headroom"

    if (host_load_max > 0 or host_load_max_trees > 0) and dispatch_limit > 0:
        host_load_reading = measure_host_load(
            diagnostic_state_path=self.paths.state_file,
            diagnostic_repo=self.repo_root.name,
            scope_paths=(
                self.paths.root,
                self._layout.worktrees,
                *registered_state_dirs(self.fleet_dir_override),
                *self._layout.host_io_scope_paths(),
            ),
        )
        host_load_limit: int | None = None
        host_load_term: str | None = None
        if host_load_reading is not None:
            if host_load_max > 0 and (host_load_reading.pytest_process_count > host_load_max):
                host_load_limit = 0
                host_load_term = "pytest_processes"
            elif host_load_max_trees > 0:
                tree_headroom = max(0, host_load_max_trees - host_load_reading.pytest_tree_count)
                if tree_headroom < dispatch_limit:
                    host_load_limit = tree_headroom
                    host_load_term = "pytest_trees"
            if host_load_limit is not None:
                if not self.dry_run:
                    log_event(
                        self.paths.state_file,
                        "dispatch_backpressure",
                        {
                            "clamped_by": "host_load",
                            "host_load_term": host_load_term,
                            "host_load_pytest_processes": host_load_reading.pytest_process_count,
                            "host_load_pytest_trees": host_load_reading.pytest_tree_count,
                            "host_load_max_pytest_processes": host_load_max,
                            "host_load_max_pytest_trees": host_load_max_trees,
                            "requested_limit": original_dispatch_limit,
                            "clamped_limit": host_load_limit,
                        },
                        repo=self.repo_root.name,
                    )
                dispatch_limit = host_load_limit
                clamped = True
                clamped_by = "host_load"

    return ConcurrencyGovernorResult(
        clamped=clamped,
        max_concurrent=max_concurrent,
        live_count=live_count or 0,
        available_slots=available_slots,
        dispatch_limit=dispatch_limit,
        fleet_live_count=fleet_live_count,
        fleet_max=fleet_max,
        open_pr_count=open_pr_count,
        open_pr_max=open_pr_max,
        ci_headroom=ci_headroom,
        ci_headroom_ratio=ci_headroom_ratio,
        host_load_max_pytest_processes=host_load_max,
        host_load_max_pytest_trees=host_load_max_trees,
        host_load_pytest_processes=(
            host_load_reading.pytest_process_count if host_load_reading is not None else None
        ),
        host_load_pytest_trees=(
            host_load_reading.pytest_tree_count if host_load_reading is not None else None
        ),
        clamped_by=clamped_by,
        harness_caps=harness_caps,
        harness_live_counts=MappingProxyType(harness_live_counts),
        requested_limit=original_dispatch_limit,
        remote_free=sum(
            max(0, harness_caps.get(harness, 0) - harness_live_counts.get(harness, 0))
            for harness in leading_remote_harnesses(self.config)
        ),
    )


@records_deferral("dispatch")
def dispatch(
    self,
    limit: int | None = None,
    *,
    only_issues: str | None = None,
    stalled_entries: list[dict[str, int]] | None = None,
) -> CommandResult:
    try:
        _wf._log_worker_census(self._layout.sessions_dir)
    except Exception:
        import logging

        logging.getLogger(__name__).warning("worker census failed", exc_info=True)
    finalized: set[int] = set()
    merged_pr_outcome: _wf._MergedPRListOutcome = _wf._MergedPRListOutcome()
    try:
        finalized, ready_issues, merged_pr_outcome = self._finalize_externally_merged_issues()
    except StateLockBusy:
        return _wf._state_lock_busy_result(
            "dispatch deferred: state lock held",
            selected_count=0,
            deferred_reason="state_lock_busy",
        )

    merged_prs_for_result: list[dict[str, Any]] | None = (
        merged_pr_outcome.items
        if merged_pr_outcome.called and merged_pr_outcome.error is None
        else None
    )

    launch_lock = acquire_fleet_launch_lock(self, acquire=try_acquire_fleet_lock)
    try:
        result = self._dispatch_impl(
            limit,
            only_issues=only_issues,
            stalled_entries=stalled_entries,
            ready_issues=ready_issues,
            merged_prs=merged_pr_outcome,
            launch_lock=launch_lock,
        )
        data = dict(result.data)
        if finalized:
            data["merged_pr_closed_issue_numbers"] = sorted(
                set(data.get("merged_pr_closed_issue_numbers", [])) | finalized
            )
            data["merged_pr_referenced_issue_numbers"] = sorted(
                set(data.get("merged_pr_referenced_issue_numbers", [])) | finalized
            )
        return CommandResult(result.ok, result.message, data)
    except StateLockBusy:
        return _wf._state_lock_busy_result(
            "dispatch deferred: state lock held",
            selected_count=0,
            deferred_reason="state_lock_busy",
            merged_prs=merged_prs_for_result,
            merged_pr_closed_issue_numbers=sorted(finalized),
            merged_pr_referenced_issue_numbers=sorted(finalized),
        )
    except GraphQLBudgetError as exc:
        return CommandResult(
            True,
            "dispatch deferred: GraphQL rate limit below threshold",
            {
                "selected_count": 0,
                "deferred_reason": "graphql_rate_limit",
                "graphql_remaining": exc.remaining,
                "graphql_reset": exc.reset_at,
                "graphql_threshold": exc.threshold,
                "merged_prs": merged_prs_for_result,
                "merged_pr_closed_issue_numbers": sorted(finalized),
                "merged_pr_referenced_issue_numbers": sorted(finalized),
            },
        )
    except GitHubError as exc:
        return CommandResult(
            True,
            f"dispatch deferred: GitHub API error ({exc})",
            {
                "selected_count": 0,
                "deferred_reason": "github_error",
                "github_error": str(exc),
                "merged_prs": merged_prs_for_result,
                "merged_pr_closed_issue_numbers": sorted(finalized),
                "merged_pr_referenced_issue_numbers": sorted(finalized),
            },
        )
    finally:
        launch_lock.release()


def _probe_ci_absence(
    self,
    pr: dict[str, Any],
    verdict: JanitorVerdict,
    pr_state: dict[str, Any] | None,
) -> tuple[str | None, str | None, int]:
    pr_state = pr_state or {}
    raw_attempts = pr_state.get("stale_checks_retrigger_attempts")
    attempts = raw_attempts if isinstance(raw_attempts, int) else 0
    cached_no_jobs_head = pr_state.get("workflow_no_jobs_head")
    if (
        cached_no_jobs_head
        and verdict.missing_required_checks
        and str(pr.get("headRefOid") or "") == cached_no_jobs_head
    ):
        return None, cached_no_jobs_head, attempts
    absence = self._detect_ci_absence(
        pr,
        verdict,
        known_head=pr_state.get("ci_run_never_created_head"),
        reprobe_known_head=pr_state.get("ci_absence_probed_attempts") != attempts,
    )
    kind = absence.kind if absence is not None else None
    head_sha = absence.head_sha if absence is not None else None
    return (
        head_sha if kind == "never_created" else None,
        head_sha if kind == "workflow_no_jobs" else None,
        attempts,
    )


def _record_ci_absence_state(
    self,
    state: dict[str, Any],
    pr_state_update: dict[str, Any],
    existing_pr_state: dict[str, Any],
    pr: dict[str, Any],
    verdict: JanitorVerdict,
    issue_number: int | None,
    *,
    never_created_head: str | None,
    workflow_no_jobs_head: str | None,
    attempts: int,
) -> dict[str, Any]:
    pr_number = pr_state_update["number"]
    pr_state_update["ci_absence_probed_attempts"] = attempts
    no_jobs_new = (
        workflow_no_jobs_head is not None
        and existing_pr_state.get("workflow_no_jobs_head") != workflow_no_jobs_head
    )
    never_created_new = (
        never_created_head is not None
        and existing_pr_state.get("ci_run_never_created_head") != never_created_head
    )
    if workflow_no_jobs_head is not None:
        pr_state_update["workflow_no_jobs_head"] = workflow_no_jobs_head
    if never_created_head is not None:
        pr_state_update["ci_run_never_created_head"] = never_created_head
    state["prs"][str(pr_number)] = pr_state_update

    def payload(head: str | None) -> dict[str, Any]:
        return {
            "pr_number": pr_number,
            "issue_number": issue_number,
            "head_sha": head,
            "branch": pr.get("headRefName"),
            "missing_checks": list(verdict.missing_required_checks),
        }

    if no_jobs_new:
        state = self._record_event(state, "workflow_no_jobs", payload(workflow_no_jobs_head))
    if never_created_new:
        state = self._record_event(state, "ci_run_never_created", payload(never_created_head))
    return state


def _route_workflow_no_jobs(
    self,
    pr: dict[str, Any],
    pr_number: int,
    issue_number: int,
    verdict: JanitorVerdict,
    head_sha: str,
) -> Any:
    self.write_gate.transition(
        self.gh,
        self.config.labels,
        issue_number,
        "review_started",
        pr_number=pr_number,
    )
    missing = ", ".join(verdict.missing_required_checks)
    diagnostic = (
        f"workflow file invalid: run completed with no jobs created for head "
        f"{head_sha}; required check(s) {missing} can never "
        f"report for this head. Fix the workflow file and push."
    )
    return self.record_review(
        pr_number,
        "request_changes",
        summary=diagnostic,
        reviewed_head=pr.get("headRefOid"),
        required_changes=[diagnostic],
        verdict_provenance="ci_gate_auto_reject",
    )

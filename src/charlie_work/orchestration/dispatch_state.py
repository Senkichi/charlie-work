from __future__ import annotations

from dataclasses import asdict
from functools import partial
from typing import Any

import charlie_work.workflow as _wf
from charlie_work.command_result import CommandResult
from charlie_work import worker_fate
import charlie_work.worker_launch_outcome as worker_launch_outcome
from charlie_work.dispatch_empty_pass import (
    _dispatch_deferral_result,
    _dispatch_staleness_bookkeeping,
    nothing_to_dispatch,
)
from charlie_work.dispatch_exclusions import scan_state_cache_exclusions
from charlie_work.worker_launch_gate import (
    FleetLaunchLock,
    WorkerLaunchDeferral,
    _launch_workers,
    issue_worker_launch_permit,
)
from charlie_work.adapters import SessionRequest, cleanup_stale_session_tmp_files
from charlie_work.backlog_reachability import (
    classify_backlog_reachability,
    resolve_dispatch_mention_coverage,
)
from charlie_work.citation_check import CitationVerdict
from charlie_work.cross_repo_gate import (
    CrossRepoGateResult,
    cross_repo_gate,
    cross_repo_scope_gate,
)
from charlie_work.dead_worker_sweep.effects_pr import _dispatching_repo_name
from charlie_work.dead_worker_sweep.effects_sessions import (
    _detect_stalled_sessions,
)
from charlie_work.dispatch_selection import (
    _MAX_DEFERRED_CONCURRENCY_EXAMPLES,
    _select_dispatch_candidates,
)
from charlie_work.live_session_count import WORKER_LANE, _ghost_pid_alive
import charlie_work.fleet_provider_throttle as fleet_provider_throttle
from charlie_work.escalation import _escalate_issue, _escalation_edge
from charlie_work.fleet_registry import managed_repo_names, managed_repo_roots
from charlie_work.github import label_names
from charlie_work.github_capabilities.cross_repo_blockers import blocker_refs
from charlie_work.labels import TransitionOutcome
from charlie_work.state import (
    clear_escalation,
    clear_escalation_on_issue_prs,
    escalation_reason_class,
    operator_claimed_issues,
)


def _dispatch_impl(
    self,
    limit: int | None = None,
    *,
    only_issues: str | None = None,
    stalled_entries: list[dict[str, int]] | None = None,
    ready_issues: list[dict[str, Any]] | None = None,
    merged_prs: _wf._MergedPRListOutcome | None = None,
    launch_lock: FleetLaunchLock,
) -> CommandResult:
    if ready_issues is None:
        issues = self.gh.issue_list(
            labels=[self.config.labels.ready],
            state="all",
        )
    else:
        issues = ready_issues
    dispatch_limit = limit if limit is not None else self.config.dispatch.default_limit
    open_ready_issue_count = sum(
        1 for issue in issues if str(issue.get("state") or "OPEN").upper() == "OPEN"
    )
    operator_claimed_ready: list[int] = []

    def _resolve_merged_prs(
        outcome: _wf._MergedPRListOutcome | None,
    ) -> list[dict[str, Any]]:
        if outcome is None or not outcome.called:
            return self.gh.merged_pr_list() if issues else []
        if outcome.error is not None and issues:
            raise outcome.error
        return outcome.items if issues else []

    self._prefetch_blocker_data(issues)

    mention_covered, _fetched_merged_prs = resolve_dispatch_mention_coverage(
        issues, merged_prs, self.gh, self
    )
    if _fetched_merged_prs is not None:
        merged_prs = _wf._MergedPRListOutcome(_fetched_merged_prs, called=True)
    backlog_reachability = classify_backlog_reachability(
        self.gh,
        self.config,
        operator_claimed_issues(_wf.load_state_locked(self.paths.state_file)),
        ready_open_count=open_ready_issue_count,
        mention_covered=mention_covered,
    )

    sessions_dir = self._layout.sessions_dir
    cleanup_stale_session_tmp_files(sessions_dir)

    if stalled_entries is None:
        stalled_entries = _wf._detect_and_handle_stalled_sessions(
            sessions_dir,
            self.paths.state_file,
            self.config,
            write_gate=self.write_gate,
        )

    if not self.dry_run and not open_ready_issue_count:
        resolved_merged_prs = _resolve_merged_prs(merged_prs)
        merged_pr_bookkeeping_pending = False
        if issues:
            bound_probe, mention_probe, *_ = self._merged_pr_referenced_issue_numbers(
                issues, resolved_merged_prs
            )
            merged_pr_bookkeeping_pending = bool(bound_probe or mention_probe)
        if not merged_pr_bookkeeping_pending:
            return nothing_to_dispatch(
                self,
                issues=issues,
                dispatch_limit=dispatch_limit,
                merged_prs=merged_prs,
                resolved_merged_prs=resolved_merged_prs,
                backlog_reachability=backlog_reachability,
                stalled_entries=stalled_entries,
                launch_lock=launch_lock,
            )

    permit = issue_worker_launch_permit(
        self,
        dispatch_limit,
        apply_open_pr_backpressure=True,
        launch_lock=launch_lock,
        remote_budget=True,
    )

    merged_prs_for_tripwire: list[dict[str, Any]] | None = (
        merged_prs.items
        if merged_prs is not None and merged_prs.called and merged_prs.error is None
        else None
    )

    if isinstance(permit, WorkerLaunchDeferral):
        return _dispatch_deferral_result(
            permit,
            merged_prs_for_tripwire=merged_prs_for_tripwire,
            launch_lock=launch_lock,
        )
    gov = permit.governor
    dispatch_limit = permit.max_launches

    resume = fleet_provider_throttle.decide_for_app(self, selection=permit.role_selection)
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
    dispatch_limit = resume.cap_limit(dispatch_limit)

    if self.dry_run:
        launch_lock.release()
        selected_issue_numbers: list[int] = []
        skipped_issue_numbers: list[int] = []
        stalled_entries = _detect_stalled_sessions(sessions_dir, self.config)
        stalled_issues = {entry["issue"] for entry in stalled_entries}
        live_worker_issues = self.host.sessions.live_issue_numbers(sessions_dir)
        prs = self.gh.pr_list()
        resolved_merged_prs = _resolve_merged_prs(merged_prs)
        (
            merged_pr_bound_issue_numbers,
            merged_pr_mention_only_issue_numbers,
            _,
            _,
            merged_pr_mention_details_by_issue,
        ) = self._merged_pr_referenced_issue_numbers(issues, resolved_merged_prs)
        merged_pr_issue_numbers = (
            merged_pr_bound_issue_numbers | merged_pr_mention_only_issue_numbers
        )
        pr_by_issue = {}
        branch_validator = self._make_branch_issue_validator()
        for pr in prs:
            issue_number = _wf.linked_issue_number(
                pr,
                is_cross_repository=pr.get("isCrossRepository"),
                branch_prefix=self.config.dispatch.branch_prefix,
                branch_issue_validator=branch_validator,
            )
            if issue_number is not None:
                if issue_number not in pr_by_issue or int(pr["number"]) < int(
                    pr_by_issue[issue_number]["number"]
                ):
                    pr_by_issue[issue_number] = pr

        with _wf.state_lock(self.paths.state_file):
            state = _wf.load_state(self.paths.state_file)
            now = self.host.clock.now()
            exclusions = scan_state_cache_exclusions(
                state.get("issues", {}),
                open_pr_issues=pr_by_issue.keys(),
                live_worker_issues=live_worker_issues,
                worker_alive=lambda entry: _ghost_pid_alive(entry, WORKER_LANE),
                claim_stale=_wf.is_claim_stale,
                recent_failed_attempts=lambda entry: _wf._recent_dispatch_failed_attempts(
                    entry, now, self.config.watchdog.redispatch_window_minutes
                ),
                max_auto_redispatch=self.config.watchdog.max_auto_redispatch,
            )
            live_dispatched = exclusions.live_dispatched
            dispatch_blocked = exclusions.dispatch_blocked
            issues_with_open_tracked_prs = set(pr_by_issue.keys())
            _already_flagged_dry = {
                int(num)
                for num, entry in state.get("issues", {}).items()
                if isinstance(entry, dict) and entry.get("merged_pr_mention_flagged_at")
            }
            rearmed_mention_issues, _ = self._mention_rearmed_issue_numbers(
                merged_pr_mention_only_issue_numbers,
                issues,
                state,
                _already_flagged_dry,
            )
            merged_pr_issue_numbers = merged_pr_bound_issue_numbers | (
                merged_pr_mention_only_issue_numbers - rearmed_mention_issues
            )
            operator_claimed = operator_claimed_issues(state)
        candidates = [
            issue
            for issue in issues
            if self._is_dispatchable(issue, operator_claimed)
            and int(issue["number"]) not in live_dispatched
            and int(issue["number"]) not in stalled_issues
            and int(issue["number"]) not in issues_with_open_tracked_prs
            and int(issue["number"]) not in merged_pr_issue_numbers
            and int(issue["number"]) not in dispatch_blocked
        ]

        candidates, blocked_issues, _open_blockers_by_issue = self._filter_blocked_issues(
            candidates
        )

        candidates = self._order_dispatch_candidates(candidates)

        (
            selected,
            skipped_issue_numbers,
            deferred_by_concurrency_full,
            deferred_by_concurrency_count,
        ) = _select_dispatch_candidates(
            candidates,
            dispatch_limit,
            state,
            self._branch_name,
            only_issues=only_issues,
        )
        deferred_by_concurrency = deferred_by_concurrency_full[:_MAX_DEFERRED_CONCURRENCY_EXAMPLES]
        selected_issue_numbers = [int(issue["number"]) for issue in selected]

        session_requests: list[SessionRequest] = []
        full_issues: dict[int, dict[str, Any]] = {}
        dry_run_cross_repo_escalated: dict[int, str] = {}
        dry_run_cross_repo_overridden: list[int] = []
        fleet_repos = managed_repo_names(self.fleet_dir_override)
        fleet_repo_roots = managed_repo_roots(self.fleet_dir_override)
        dispatching_repo_name = _dispatching_repo_name(self.gh, self.repo_root)
        for issue_number in selected_issue_numbers:
            full_issue = self.gh.issue_view(issue_number)
            full_issues[issue_number] = full_issue
            branch_name = self._branch_name(full_issue)

            if self.config.labels.cross_repo_override in label_names(full_issue):
                dry_run_cross_repo_overridden.append(issue_number)
            else:
                gate_result = cross_repo_gate(
                    str(full_issue.get("body") or ""),
                    self.repo_root,
                    fleet_repo_roots,
                    dispatching_repo_name,
                )
                if not gate_result.passed:
                    dry_run_cross_repo_escalated[issue_number] = gate_result.reason
                    continue

                scope_result = cross_repo_scope_gate(
                    str(full_issue.get("title") or ""),
                    str(full_issue.get("body") or ""),
                    dispatching_repo_name,
                    fleet_repos,
                )
                if not scope_result.passed:
                    dry_run_cross_repo_escalated[issue_number] = scope_result.reason
                    continue

            prompt_path = self._write_worker_prompt(full_issue, dry_run=True)

            recovery_record: dict[str, Any] | None = None
            prev_entry = state.get("issues", {}).get(str(issue_number), {})
            prev_branch = prev_entry.get("branch_name")
            if prev_branch == branch_name and prev_entry.get("status") == "dispatched":
                recovery_record = prev_entry

            session_requests.append(
                SessionRequest.for_issue(
                    full_issue, issue_number, prompt_path, branch_name, recovery=recovery_record
                )
            )

        data = {
            "selected_count": len(session_requests),
            "attempted_count": len(session_requests),
            "failed_count": 0,
            "skipped_issue_numbers": skipped_issue_numbers,
            "deferred_by_concurrency": deferred_by_concurrency,
            "deferred_by_concurrency_count": deferred_by_concurrency_count,
            "merged_prs": resolved_merged_prs,
            "merged_pr_referenced_issue_numbers": sorted(merged_pr_issue_numbers),
            "merged_pr_mention_only_issue_numbers": sorted(merged_pr_mention_only_issue_numbers),
            "merged_pr_mention_rearmed_issue_numbers": sorted(rearmed_mention_issues),
            "merged_pr_mention_details": merged_pr_mention_details_by_issue,
            "label_errors": [],
            "cross_repo_escalated_issue_numbers": sorted(dry_run_cross_repo_escalated),
            "cross_repo_override_issue_numbers": sorted(dry_run_cross_repo_overridden),
            "sessions": [asdict(request) for request in session_requests],
            "dispatch_results": [],
            "blocked": [
                {"issue": issue_number, "blockers": blocker_refs(blockers)}
                for issue_number, blockers in sorted(blocked_issues.items())
            ],
            "stalled": stalled_entries,
        }
        if gov.any_term_enabled:
            data.update(gov.report_fields())
        return CommandResult(
            True,
            f"dry-run: would dispatch {len(session_requests)} issue(s)",
            data,
        )

    selected_issue_numbers: list[int] = []
    skipped_issue_numbers: list[int] = []
    stalled_issues = {entry["issue"] for entry in stalled_entries}
    live_worker_issues = self.host.sessions.live_issue_numbers(sessions_dir)
    prs = self.gh.pr_list()
    resolved_merged_prs = _resolve_merged_prs(merged_prs)
    (
        merged_pr_bound_issue_numbers,
        merged_pr_mention_only_issue_numbers,
        merged_pr_bound_pr_numbers,
        _,
        merged_pr_mention_details_by_issue,
    ) = self._merged_pr_referenced_issue_numbers(issues, resolved_merged_prs)
    merged_pr_issue_numbers = merged_pr_bound_issue_numbers | merged_pr_mention_only_issue_numbers

    issue_by_number = {int(issue["number"]): issue for issue in issues}
    finalize_limit = self.config.dispatch.finalize_limit

    def _finalization_order(issue_numbers: set[int]) -> list[int]:
        return sorted(
            issue_numbers,
            key=lambda n: (issue_by_number.get(n, {}).get("createdAt", ""), n),
        )

    finalizable_bound_issue_numbers = _finalization_order(merged_pr_bound_issue_numbers)[
        :finalize_limit
    ]
    finalizable_mention_issue_numbers = _finalization_order(merged_pr_mention_only_issue_numbers)[
        :finalize_limit
    ]

    pr_by_issue = {}
    branch_validator = self._make_branch_issue_validator()
    for pr in prs:
        issue_number = _wf.linked_issue_number(
            pr,
            is_cross_repository=pr.get("isCrossRepository"),
            branch_prefix=self.config.dispatch.branch_prefix,
            branch_issue_validator=branch_validator,
        )
        if issue_number is not None:
            if issue_number not in pr_by_issue or int(pr["number"]) < int(
                pr_by_issue[issue_number]["number"]
            ):
                pr_by_issue[issue_number] = pr

    closed_merged_pr_issues: set[int] = set()
    for issue_number in finalizable_bound_issue_numbers:
        _wf.transition(
            self.gh,
            self.config.labels,
            issue_number,
            "merged",
            state_path=self.paths.state_file,
            repo=self.repo_root.name,
            pr_number=int(pr_by_issue[issue_number]["number"])
            if issue_number in pr_by_issue
            else None,
        )
        if self.gh.close_issue(issue_number):
            closed_merged_pr_issues.add(issue_number)

    mention_state = _wf.load_state_locked(self.paths.state_file)
    already_flagged_mention_issues = {
        int(num)
        for num, entry in mention_state.get("issues", {}).items()
        if isinstance(entry, dict) and entry.get("merged_pr_mention_flagged_at")
    }
    newly_flagged_mention_issues = [
        n for n in finalizable_mention_issue_numbers if n not in already_flagged_mention_issues
    ]
    mention_flag_results = [
        (
            issue_number,
            _wf.transition(
                self.gh,
                self.config.labels,
                issue_number,
                "merged_pr_mention_flagged",
                state_path=self.paths.state_file,
                repo=self.repo_root.name,
            ),
        )
        for issue_number in newly_flagged_mention_issues
    ]
    stamped_mention_issues = [
        issue_number for issue_number, result in mention_flag_results if result.ok
    ]

    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        for issue_number in closed_merged_pr_issues:
            _issue_key = str(issue_number)
            _issue_entry = state["issues"].get(_issue_key, {})
            state["issues"][_issue_key] = _wf._merged_issue_fields(_issue_entry, issue_number)
        if closed_merged_pr_issues:
            state = _wf.append_event(
                state,
                # event-consumer: audit-only -- records the issue-status "closed" mutation
                "dispatch_merged_pr_references_closed",
                {"issue_numbers": sorted(closed_merged_pr_issues)},
                state_path=self.paths.state_file,
            )
            _wf.save_state(self.paths.state_file, state)
        for pr_number in merged_pr_bound_pr_numbers:
            _pr_key = str(pr_number)
            _pr_entry = state["prs"].get(_pr_key, {})
            _bound_pr_state = {
                **_pr_entry,
                "status": "merged",
                "merged": True,
            }
            if _pr_entry.get("status") != "merged":
                _bound_pr_state["merged_at"] = _wf.utc_now()
            state["prs"][_pr_key] = _bound_pr_state
        if merged_pr_bound_pr_numbers:
            _wf.save_state(self.paths.state_file, state)
        for issue_number in stamped_mention_issues:
            _issue_key = str(issue_number)
            _issue_entry = state["issues"].get(_issue_key, {})
            state["issues"][_issue_key] = {
                **_issue_entry,
                "number": issue_number,
                "merged_pr_mention_flagged_at": _wf.utc_now(),
                "reason_class": escalation_reason_class("judgment"),
            }
        if stamped_mention_issues:
            mentioning_prs = {
                str(issue_number): merged_pr_mention_details_by_issue.get(issue_number, [])
                for issue_number in stamped_mention_issues
            }
            state = _wf.append_event(
                state,
                "dispatch_merged_pr_mention_flagged",
                {
                    "issue_numbers": stamped_mention_issues,
                    "mentioning_prs": mentioning_prs,
                    "merged_at_unknown": sorted(
                        issue_number
                        for issue_number in stamped_mention_issues
                        if any(
                            detail.get("merged_at_unknown")
                            for detail in mentioning_prs[str(issue_number)]
                        )
                    ),
                },
                state_path=self.paths.state_file,
            )
            _wf.save_state(self.paths.state_file, state)
        rearmed_mention_issues, newly_rearmed_mention_issues = self._mention_rearmed_issue_numbers(
            merged_pr_mention_only_issue_numbers,
            issues,
            state,
            already_flagged_mention_issues,
        )
        state = self._stamp_mention_rearm(state, newly_rearmed_mention_issues)
        merged_pr_issue_numbers = merged_pr_bound_issue_numbers | (
            merged_pr_mention_only_issue_numbers - rearmed_mention_issues
        )
        now = self.host.clock.now()
        exclusions = scan_state_cache_exclusions(
            state.get("issues", {}),
            open_pr_issues=pr_by_issue.keys(),
            live_worker_issues=live_worker_issues,
            worker_alive=lambda entry: _ghost_pid_alive(entry, WORKER_LANE),
            claim_stale=_wf.is_claim_stale,
            recent_failed_attempts=lambda entry: _wf._recent_dispatch_failed_attempts(
                entry, now, self.config.watchdog.redispatch_window_minutes
            ),
            max_auto_redispatch=self.config.watchdog.max_auto_redispatch,
        )
        live_dispatched = exclusions.live_dispatched
        dispatch_blocked = exclusions.dispatch_blocked
        operator_claimed = operator_claimed_issues(state)
        ready_issue_numbers = {int(issue["number"]) for issue in issues}
        operator_claimed_ready = sorted(operator_claimed & ready_issue_numbers)
        issues_with_open_tracked_prs = set(pr_by_issue.keys())
        candidates = [
            issue
            for issue in issues
            if self._is_dispatchable(issue, operator_claimed)
            and int(issue["number"]) not in live_dispatched
            and int(issue["number"]) not in stalled_issues
            and int(issue["number"]) not in issues_with_open_tracked_prs
            and int(issue["number"]) not in merged_pr_issue_numbers
            and int(issue["number"]) not in dispatch_blocked
        ]
        if operator_claimed_ready:
            state = _wf.append_event(
                state,
                # event-consumer: audit-only -- records a skip already enforced by the
                "dispatch_skip_operator_claimed",
                {"issue_numbers": operator_claimed_ready},
                state_path=self.paths.state_file,
            )
            _wf.save_state(self.paths.state_file, state)

    candidates, blocked_issues, open_blockers_by_issue = self._filter_blocked_issues(candidates)

    candidates = self._order_dispatch_candidates(candidates)

    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)

        if blocked_issues:
            for issue_number, raw_blockers in blocked_issues.items():
                blockers = blocker_refs(raw_blockers)
                issue_key = str(issue_number)
                issue_entry = state["issues"].get(issue_key, {})
                if not isinstance(issue_entry, dict):
                    issue_entry = {}
                if issue_entry.get("last_skip_blocked_blockers") != blockers:
                    issue_entry = {
                        **issue_entry,
                        "number": issue_number,
                        "last_skip_blocked_blockers": blockers,
                    }
                    state["issues"][issue_key] = issue_entry
                    state = self._record_event(
                        state,
                        "dispatch_skip_blocked",
                        {"issue": issue_number, "blockers": blockers},
                    )

                open_blockers = open_blockers_by_issue.get(issue_number, [])
                dead_blockers = sorted(
                    b for b in open_blockers if self._is_dead_blocker(b, state, pr_by_issue)
                )
                chain_dead = bool(open_blockers) and dead_blockers == sorted(open_blockers)
                dead_blockers = blocker_refs(dead_blockers)
                previously_alerted = issue_entry.get("chain_dead_alerted_blockers")
                if chain_dead and previously_alerted != dead_blockers:
                    state["issues"][issue_key] = {
                        **issue_entry,
                        "number": issue_number,
                        "chain_dead_alerted_blockers": dead_blockers,
                    }
                    state = self._record_event(
                        state,
                        "dispatch_blocked_chain_dead",
                        {"issue": issue_number, "chain_root": dead_blockers},
                    )
                elif not chain_dead and previously_alerted is not None:
                    state["issues"][issue_key] = {
                        **issue_entry,
                        "number": issue_number,
                        "chain_dead_alerted_blockers": None,
                    }
            _wf.save_state(self.paths.state_file, state)

        (
            selected,
            skipped_issue_numbers,
            deferred_by_concurrency_full,
            deferred_by_concurrency_count,
        ) = _select_dispatch_candidates(
            candidates,
            dispatch_limit,
            state,
            self._branch_name,
            only_issues=only_issues,
        )
        deferred_by_concurrency = deferred_by_concurrency_full[:_MAX_DEFERRED_CONCURRENCY_EXAMPLES]
        selected_issue_numbers = [int(issue["number"]) for issue in selected]
        previous_entries: dict[int, dict[str, Any]] = {}
        for issue_number in selected_issue_numbers:
            previous_entries[issue_number] = state["issues"].get(str(issue_number), {})
        for issue_number in selected_issue_numbers:
            entry = {
                **state["issues"].get(str(issue_number), {}),
                "number": issue_number,
                "status": "dispatch_pending",
                "dispatch_pending_at": _wf.utc_now(),
            }
            entry.pop("orphan_flagged_at", None)
            entry.pop("orphan_drift_fingerprint", None)
            entry.pop("orphan_drift_at", None)
            _wf.clear_dead_worker_failure_kind(entry)
            state["issues"][str(issue_number)] = entry
        _wf.save_state(self.paths.state_file, state)
    session_requests: list[SessionRequest] = []
    full_issues: dict[int, dict[str, Any]] = {}
    citation_drift_stamps: dict[int, tuple[str, list[CitationVerdict]]] = {}
    cross_repo_escalated: dict[int, CrossRepoGateResult] = {}
    cross_repo_overridden: list[int] = []
    fleet_repos = managed_repo_names(self.fleet_dir_override)
    fleet_repo_roots = managed_repo_roots(self.fleet_dir_override)
    dispatching_repo_name = _dispatching_repo_name(self.gh, self.repo_root)
    for issue_number in selected_issue_numbers:
        full_issue = self.gh.issue_view(issue_number)
        full_issues[issue_number] = full_issue
        branch_name = self._branch_name(full_issue)

        if self.config.labels.cross_repo_override in label_names(full_issue):
            cross_repo_overridden.append(issue_number)
        else:
            gate_result = cross_repo_gate(
                str(full_issue.get("body") or ""),
                self.repo_root,
                fleet_repo_roots,
                dispatching_repo_name,
            )
            if not gate_result.passed:
                cross_repo_escalated[issue_number] = gate_result
                continue

            scope_result = cross_repo_scope_gate(
                str(full_issue.get("title") or ""),
                str(full_issue.get("body") or ""),
                dispatching_repo_name,
                fleet_repos,
            )
            if not scope_result.passed:
                cross_repo_escalated[issue_number] = scope_result
                continue

        prompt_path = self._write_worker_prompt(full_issue)

        citation_drift_stamps.update(
            self._check_issue_citations(issue_number, full_issue, previous_entries)
        )

        recovery_record: dict[str, Any] | None = None
        prev_entry = previous_entries.get(issue_number, {})
        prev_branch = prev_entry.get("branch_name")
        if prev_branch == branch_name and prev_entry.get("status") == "dispatched":
            recovery_record = prev_entry

        session_requests.append(
            SessionRequest.for_issue(
                full_issue, issue_number, prompt_path, branch_name, recovery=recovery_record
            )
        )
    manifest_path = self._layout.session_manifest
    results_path = self._layout.session_results
    dispatch_results = _launch_workers(self, permit, self._adapter_settings(), session_requests)
    fleet_provider_throttle.note_probe_from_results(self, resume, dispatch_results)
    launch_lock.release()
    successful_issue_numbers = {result.issue_number for result in dispatch_results if result.ok}
    live_worker_issue_numbers: set[int] = set()
    phantom_live_worker_issue_numbers: set[int] = set()
    for result in dispatch_results:
        if result.ok or result.failure_kind != "live_worker_redispatch_averted":
            continue
        if (
            result.pid is not None
            and result.pid > 0
            and self.host.probe.is_alive(result.pid, result.process_start_time)
        ):
            live_worker_issue_numbers.add(result.issue_number)
        else:
            phantom_live_worker_issue_numbers.add(result.issue_number)
    failed_issue_numbers = {
        result.issue_number
        for result in dispatch_results
        if not result.ok
        and result.issue_number not in live_worker_issue_numbers
        and result.issue_number not in phantom_live_worker_issue_numbers
    }
    foreign_writer_issue_numbers = {
        result.issue_number
        for result in dispatch_results
        if not result.ok and result.failure_kind == "worktree_foreign_writer"
    }
    manual = self.config.worker.harness == "manual"
    label_errors: list[int] = []
    label_error_failures: dict[int, str] = {}
    record_label_error = partial(
        worker_launch_outcome.record_label_error,
        self.write_gate,
        label_errors=label_errors,
        label_error_failures=label_error_failures,
    )
    phantom_fates: dict[int, list[worker_fate.WorkerFate]] = {}
    phantom_prechecks: dict[int, Any] = {}
    for request in session_requests:
        if request.issue_number in phantom_live_worker_issue_numbers:
            phantom_prechecks[request.issue_number] = self._precheck_phantom_live_worker(
                request,
                full_issues[request.issue_number],
                sessions_dir,
                previous_entries.get(request.issue_number, {}),
                on_fate=lambda fate: worker_fate.collect_fate(phantom_fates, fate),
            )

    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        for request in session_requests:
            full_issue = full_issues[request.issue_number]
            ok = request.issue_number in successful_issue_numbers
            is_live_worker = request.issue_number in live_worker_issue_numbers
            is_phantom_live_worker = request.issue_number in phantom_live_worker_issue_numbers
            prev_entry = state["issues"].get(str(request.issue_number), {})
            entry = worker_launch_outcome.launch_base_entry(
                prev_entry,
                issue_number=request.issue_number,
                title=full_issue.get("title"),
                url=full_issue.get("url"),
                branch_name=request.branch_name,
                prompt_path=request.prompt_path,
            )
            if ok:
                status = "manifest_written" if manual else "dispatched"
                dispatched_at = _wf.utc_now()
                worker_launch_outcome.record_successful_launch(
                    entry,
                    status=status,
                    dispatched_at=dispatched_at,
                    result=next(
                        (r for r in dispatch_results if r.issue_number == request.issue_number),
                        None,
                    ),
                )
                entry.pop("dispatch_failed_at", None)
                clear_escalation(entry)
                clear_escalation_on_issue_prs(state, request.issue_number)
            elif is_live_worker:
                status = "dispatched"
                dispatched_at = prev_entry.get("dispatched_at") or _wf.utc_now()
                entry.pop("orphan_flagged_at", None)
                entry.pop("orphan_drift_fingerprint", None)
                entry.pop("orphan_drift_at", None)
                entry.pop("dispatch_failed_at", None)
                _wf.clear_dead_worker_failure_kind(entry)
                clear_escalation(entry)
                clear_escalation_on_issue_prs(state, request.issue_number)
            elif is_phantom_live_worker:
                status, dispatched_at, state = self._route_phantom_live_worker(
                    state,
                    request,
                    full_issue,
                    sessions_dir,
                    precheck=phantom_prechecks[request.issue_number],
                )
                entry.pop("orphan_flagged_at", None)
                entry.pop("orphan_drift_fingerprint", None)
                entry.pop("orphan_drift_at", None)
                entry.pop("dispatch_failed_at", None)
                _wf.clear_dead_worker_failure_kind(entry)
                clear_escalation(entry)
                clear_escalation_on_issue_prs(state, request.issue_number)
                entry.pop("worker_pid", None)
                entry.pop("worker_process_start_time", None)
            else:
                now = self.host.clock.now()
                failed_result = next(
                    (r for r in dispatch_results if r.issue_number == request.issue_number),
                    None,
                )
                window_minutes = self.config.watchdog.redispatch_window_minutes
                outcome = worker_launch_outcome.record_failed_launch(
                    self.write_gate,
                    state,
                    entry,
                    failed_result=failed_result,
                    issue_number=request.issue_number,
                    now=now,
                    window_minutes=window_minutes,
                    max_auto_redispatch=self.config.watchdog.max_auto_redispatch,
                    max_reaps=self.config.watchdog.max_foreign_writer_reaps,
                    try_reap=lambda: _wf._try_reap_blocked_foreign_writer(
                        failed_result,
                        self.config,
                        self.paths.state_file,
                        request.issue_number,
                        sessions_dir,
                    ),
                    recent_attempts=lambda attempts: _wf._recent_dispatch_failed_attempts(
                        {"dispatch_failed_at": attempts}, now, window_minutes
                    ),
                    rework=False,
                    save_inline=False,
                    clear_stale_escalation=True,
                    escalation_carries_entry=True,
                    z_stamps=False,
                    restored_status="dispatch_failed",
                    previous_status="dispatch_pending",
                    cap_reason="dispatch_failed_cap_exceeded",
                )
                state = outcome.state
                status = outcome.status
                dispatched_at = None
                reason_class = outcome.reason_class
                entry = dict(outcome.entry) if reason_class is not None else outcome.entry
            entry["status"] = status
            entry["dispatched_at"] = dispatched_at
            drift_stamp = citation_drift_stamps.get(request.issue_number)
            if drift_stamp is not None:
                fp, drift_verdicts = drift_stamp
                entry["citation_drift_fingerprint"] = fp
                if fp:
                    entry["citation_drift_flagged_at"] = _wf.utc_now()
                    state = self._record_event(
                        state,
                        "dispatch_citation_drift_flagged",
                        {
                            "issue": request.issue_number,
                            "drifted_citations": [
                                {
                                    "citation": v.citation.raw,
                                    "path": v.citation.path,
                                    "line": v.citation.line,
                                    "end_line": v.citation.end_line,
                                    "status": v.status.value,
                                    "resolved_path": v.resolved_path.replace("\\", "/")
                                    if v.resolved_path
                                    else None,
                                    "candidates": list(v.candidates) if v.candidates else None,
                                }
                                for v in drift_verdicts
                            ],
                        },
                    )
                else:
                    entry.pop("citation_drift_flagged_at", None)
            state["issues"][str(request.issue_number)] = entry
            _wf.save_state(self.paths.state_file, state)
            if ok or is_live_worker:
                target = "queued" if manual else "dispatched"
                result = _wf.transition(
                    self.gh,
                    self.config.labels,
                    request.issue_number,
                    target,
                    state_path=self.paths.state_file,
                    repo=self.repo_root.name,
                )
                record_label_error(state, entry, result, request.issue_number, target)
                if is_live_worker:
                    result = next(
                        (r for r in dispatch_results if r.issue_number == request.issue_number),
                        None,
                    )
                    state = _wf.append_event(
                        state,
                        "live_worker_redispatch_averted",
                        {
                            "issue_number": request.issue_number,
                            "branch_name": request.branch_name,
                            "pid": result.pid if result else None,
                            "process_start_time": result.process_start_time if result else None,
                            "probe_result": result.error if result else None,
                        },
                        state_path=self.paths.state_file,
                    )
                    _wf.save_state(self.paths.state_file, state)
            elif status == "escalated":
                edge = _escalation_edge("redispatch_escalated", reason_class)
                result = _wf.transition(
                    self.gh,
                    self.config.labels,
                    request.issue_number,
                    edge,
                    state_path=self.paths.state_file,
                    repo=self.repo_root.name,
                )
                record_label_error(state, entry, result, request.issue_number, edge)

        for issue_number, gate_result in sorted(cross_repo_escalated.items()):
            reason = gate_result.reason
            prev_entry = state["issues"].get(str(issue_number), {})
            entry = {
                **prev_entry,
                "number": issue_number,
                "title": full_issues.get(issue_number, {}).get("title"),
                "url": full_issues.get(issue_number, {}).get("url"),
            }
            entry.pop("dispatch_pending_at", None)
            entry.pop("label_error", None)
            state = _escalate_issue(
                state,
                issue_number,
                reason=reason,
                reason_class="mechanical",
                issue_extra=entry,
            )
            state = _wf.append_event(
                state,
                "dispatch_cross_repo_escalated",
                {
                    "issue_number": issue_number,
                    "reason": reason,
                    "neutral_paths": list(gate_result.neutral_paths),
                    "missing_paths": list(gate_result.missing_paths),
                    "found_in_repo": gate_result.found_in_repo,
                },
                state_path=self.paths.state_file,
            )
            _wf.save_state(self.paths.state_file, state)
            edge = _escalation_edge("redispatch_escalated", "mechanical")
            result = _wf.transition(
                self.gh,
                self.config.labels,
                issue_number,
                edge,
                state_path=self.paths.state_file,
                repo=self.repo_root.name,
            )
            if result.outcome != TransitionOutcome.APPLIED:
                escalated_entry = state["issues"].get(str(issue_number), {})
                state["issues"][str(issue_number)] = escalated_entry
                record_label_error(state, escalated_entry, result, issue_number, edge)

        for issue_number in sorted(cross_repo_overridden):
            state = _wf.append_event(
                state,
                "dispatch_cross_repo_gate_overridden",
                {"issue_number": issue_number},
                state_path=self.paths.state_file,
            )
            _wf.save_state(self.paths.state_file, state)

        dispatch_alert_transitions: dict[int, dict[str, Any]] = {}
        live_worker_redispatch_averted: list[dict[str, Any]] = []
        for request in session_requests:
            prev_alert = previous_entries.get(request.issue_number, {}).get("dispatch_alert")
            result = next(
                (r for r in dispatch_results if r.issue_number == request.issue_number),
                None,
            )
            is_live_worker = request.issue_number in live_worker_issue_numbers
            if is_live_worker:
                dispatch_alert_transitions[request.issue_number] = {
                    "adapter_kind": result.adapter if result else "unknown",
                    "health": "DISPATCH_AVERTED",
                    "last_log_line": None,
                    "pid": result.pid if result else None,
                    "terminal_tool": None,
                    "terminal_reason": result.error if result else None,
                }
                live_worker_redispatch_averted.append(
                    {
                        "issue_number": request.issue_number,
                        "branch_name": request.branch_name,
                        "pid": result.pid if result else None,
                        "process_start_time": result.process_start_time if result else None,
                        "probe_result": result.error if result else None,
                        "adapter_kind": result.adapter if result else "unknown",
                    }
                )
            elif prev_alert == "DISPATCH_AVERTED":
                dispatch_alert_transitions[request.issue_number] = {
                    "adapter_kind": result.adapter if result else "unknown",
                    "health": "OK",
                    "last_log_line": None,
                    "pid": result.pid if result else None,
                    "terminal_tool": None,
                    "terminal_reason": None,
                }

        for issue_number in foreign_writer_issue_numbers:
            result = next((r for r in dispatch_results if r.issue_number == issue_number), None)
            branch_name = next(
                (r.branch_name for r in session_requests if r.issue_number == issue_number),
                None,
            )
            state = _wf.append_event(
                state,
                "worktree_foreign_writer",
                {
                    "issue_number": issue_number,
                    "branch_name": branch_name,
                    "pid": result.pid if result else None,
                    "probe_result": result.error if result else None,
                },
                state_path=self.paths.state_file,
            )
            _wf.save_state(self.paths.state_file, state)
        dispatch_failure_map = _wf._build_failure_map(
            dispatch_results,
            failed_issue_numbers,
            deferred_by_concurrency_full,
            dispatch_limit,
            extra_failures=label_error_failures,
        )
        state, dispatch_staleness_for_event = _dispatch_staleness_bookkeeping(
            self,
            state,
            successful_issue_numbers=successful_issue_numbers,
            backlog_reachability=backlog_reachability,
        )
        state = _wf.append_event(
            state,
            "dispatch",
            {
                "issue_numbers": sorted(successful_issue_numbers),
                "live_worker_issue_numbers": sorted(live_worker_issue_numbers),
                "phantom_live_worker_issue_numbers": sorted(phantom_live_worker_issue_numbers),
                "failed_issue_numbers": sorted(failed_issue_numbers),
                "foreign_writer_issue_numbers": sorted(foreign_writer_issue_numbers),
                "cross_repo_escalated_issue_numbers": sorted(cross_repo_escalated),
                "cross_repo_override_issue_numbers": sorted(cross_repo_overridden),
                "label_errors": sorted(label_errors),
                "skipped_issue_numbers": skipped_issue_numbers,
                "deferred_by_concurrency": deferred_by_concurrency,
                "deferred_by_concurrency_count": deferred_by_concurrency_count,
                "merged_pr_referenced_issue_numbers": sorted(merged_pr_issue_numbers),
                "merged_pr_closed_issue_numbers": sorted(closed_merged_pr_issues),
                "merged_pr_flagged_issue_numbers": sorted(newly_flagged_mention_issues),
                "merged_pr_mention_rearmed_issue_numbers": sorted(newly_rearmed_mention_issues),
                "failures": dispatch_failure_map,
                **launch_lock.event_fields(),
                "backlog_reachability": backlog_reachability,
                "dispatch_staleness": dispatch_staleness_for_event,
                "concurrency_governor": {
                    "clamped": gov.clamped,
                    "dispatch_limit": gov.dispatch_limit,
                    **gov.report_fields(),
                },
            },
            state_path=self.paths.state_file,
        )
        _wf.save_state(self.paths.state_file, state)
    worker_fate.report_stale_evidence(
        self.paths.state_file, phantom_fates, write_gate=self.write_gate
    )

    result_dicts = [result.to_dict() for result in dispatch_results]
    message = "dispatch complete"
    if failed_issue_numbers:
        entries = ", ".join(
            f"#{issue} ({dispatch_failure_map[issue]})" for issue in sorted(failed_issue_numbers)
        )
        message = f"dispatch failures: {entries}"
    elif live_worker_issue_numbers:
        message = "dispatch completed with live worker redispatch averted"
    if skipped_issue_numbers:
        message += f" (skipped non-dispatchable: {skipped_issue_numbers})"
    if label_errors:
        message += f" (launched but label write failed: {sorted(label_errors)})"
    if phantom_live_worker_issue_numbers:
        message += (
            f" (reaped phantom live worker slots: {sorted(phantom_live_worker_issue_numbers)})"
        )
    if cross_repo_escalated:
        message += f" (cross-repo escalated: {sorted(cross_repo_escalated)})"
    if cross_repo_overridden:
        message += f" (cross-repo gate overridden: {sorted(cross_repo_overridden)})"
    data = {
        "selected_count": len(successful_issue_numbers),
        "attempted_count": len(session_requests),
        "failed_count": len(failed_issue_numbers),
        "failures": dispatch_failure_map,
        "live_worker_count": len(live_worker_issue_numbers),
        "phantom_live_worker_count": len(phantom_live_worker_issue_numbers),
        "phantom_live_worker_issue_numbers": sorted(phantom_live_worker_issue_numbers),
        "foreign_writer_count": len(foreign_writer_issue_numbers),
        "cross_repo_escalated_issue_numbers": sorted(cross_repo_escalated),
        "cross_repo_override_issue_numbers": sorted(cross_repo_overridden),
        "skipped_issue_numbers": skipped_issue_numbers,
        "deferred_by_concurrency": deferred_by_concurrency,
        "deferred_by_concurrency_count": deferred_by_concurrency_count,
        "merged_prs": resolved_merged_prs,
        "merged_pr_referenced_issue_numbers": sorted(merged_pr_issue_numbers),
        "merged_pr_closed_issue_numbers": sorted(closed_merged_pr_issues),
        "merged_pr_flagged_issue_numbers": sorted(newly_flagged_mention_issues),
        "merged_pr_mention_rearmed_issue_numbers": sorted(newly_rearmed_mention_issues),
        "merged_pr_mention_details": merged_pr_mention_details_by_issue,
        "label_errors": sorted(label_errors),
        "session_manifest": str(manifest_path),
        "session_results": str(results_path),
        "sessions": [asdict(request) for request in session_requests],
        "dispatch_results": result_dicts,
        "live_worker_redispatch_averted": live_worker_redispatch_averted,
        "stalled": stalled_entries,
        "blocked": [
            {"issue": issue_number, "blockers": blocker_refs(blockers)}
            for issue_number, blockers in sorted(blocked_issues.items())
        ],
        "operator_claimed_ready": sorted(operator_claimed_ready),
        "backlog_reachability": backlog_reachability,
    }
    if gov.any_term_enabled:
        data.update(gov.report_fields())

    _wf._emit_stalled_session_digest(self, stalled_entries)

    _wf._emit_attention_digest(self, dispatch_alert_transitions, state_field="dispatch_alert")

    return CommandResult(
        not failed_issue_numbers,
        message,
        data,
    )

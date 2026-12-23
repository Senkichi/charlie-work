from __future__ import annotations

from dataclasses import asdict
from functools import partial
from typing import TYPE_CHECKING, Any, Iterable

from charlie_work.adapters import (
    SessionDispatchResult,
    SessionRequest,
    manifest_adapter_label,
    write_session_results,
)
import charlie_work.fleet_provider_throttle as fleet_provider_throttle
from charlie_work.github import GitHubError
from charlie_work.no_op_rework_body import _request_changes_body_drifted
from charlie_work.restart_intensity import Moment, judge_redispatch, restart_caps
from charlie_work.state import StateLockBusy
import charlie_work.worker_launch_outcome as worker_launch_outcome
from charlie_work.worker_fate import persisted_failure
from charlie_work.worktree import worktree_ahead_of_sha
import charlie_work.superseded_worker_reap as superseded_worker_reap
import charlie_work.workflow as _wf
from charlie_work.command_result import CommandResult
from charlie_work.dispatch_empty_pass import (
    _rework_deferral_result,
    nothing_to_dispatch_rework,
)
from charlie_work.worker_launch_gate import (
    FleetLaunchLock,
    WorkerLaunchDeferral,
    _launch_workers,
    issue_worker_launch_permit,
)

if TYPE_CHECKING:
    from charlie_work.worker import IssueWorkerLiveness


def _dispatch_rework_impl(
    self,
    limit: int | None = None,
    *,
    only_issues: str | None = None,
    stalled_entries: list[dict[str, int]] | None = None,
    launch_lock: FleetLaunchLock,
) -> CommandResult:
    if self.config.worker.harness == "manual":
        data = {"adapter": "manual", "selected_count": 0}
        data.update(operator_claimed_skipped=[], worker_death_escalated=[])
        return CommandResult(True, "rework dispatch skipped for manual adapter", data)

    sessions_dir = self._layout.sessions_dir
    _wf.cleanup_stale_session_tmp_files(sessions_dir)
    if stalled_entries is None:
        _wf._detect_and_handle_stalled_sessions(
            sessions_dir,
            self.paths.state_file,
            self.config,
            write_gate=self.write_gate,
        )

    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)

    operator_claimed = _wf.operator_claimed_issues(state)
    operator_claimed_skipped: list[int] = []

    prs = self.gh.pr_list()
    pr_by_issue: dict[int, dict[str, Any]] = {}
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

    import logging

    logger = logging.getLogger(__name__)
    rework_issues: list[dict[str, Any]] = []
    failed_issue_fetches: list[tuple[int, Exception]] = []
    for number, entry in state.get("issues", {}).items():
        if not isinstance(entry, dict):
            continue
        if entry.get("status") == "rework_requested":
            issue_number = int(number)
            if issue_number in operator_claimed:
                operator_claimed_skipped.append(issue_number)
                continue
            if issue_number not in pr_by_issue:
                continue
            try:
                full_issue = self.gh.issue_view(issue_number)
                rework_issues.append(full_issue)
            except GitHubError as exc:
                failed_issue_fetches.append((issue_number, exc))
                continue

    if failed_issue_fetches:
        payload = _wf._build_rework_issue_fetch_skip_payload(failed_issue_fetches)
        logger.warning(
            "rework dispatch skipped fetching %d issue(s) this pass: %s",
            len(failed_issue_fetches),
            payload["reason"],
        )
        if not self.dry_run:
            try:
                with _wf.state_lock(self.paths.state_file):
                    event_state = _wf.load_state(self.paths.state_file)
                    event_state = self._record_event(
                        event_state,
                        "rework_issue_fetch_skipped",
                        payload,
                    )
                    _wf.save_state(self.paths.state_file, event_state)
            except (OSError, ValueError, StateLockBusy) as write_exc:
                logger.warning("could not record rework_issue_fetch_skipped: %s", write_exc)

    rework_limit = limit if limit is not None else self.config.dispatch.default_limit

    if not self.dry_run and not rework_issues:
        return nothing_to_dispatch_rework(
            self,
            rework_limit=rework_limit,
            operator_claimed_skipped=operator_claimed_skipped,
            launch_lock=launch_lock,
        )

    permit = issue_worker_launch_permit(self, rework_limit, launch_lock=launch_lock)
    if isinstance(permit, WorkerLaunchDeferral):
        return _rework_deferral_result(
            self,
            permit,
            operator_claimed_skipped=operator_claimed_skipped,
            launch_lock=launch_lock,
        )
    gov = permit.governor
    rework_limit = permit.max_launches

    resume = fleet_provider_throttle.decide_for_app(self, selection=permit.role_selection)
    if resume.deferred:
        data = {"adapter": self.config.worker.harness, "selected_count": 0}
        data.update(gov.report_fields() if gov.any_term_enabled else {})
        data["operator_claimed_skipped"] = sorted(operator_claimed_skipped)
        data["worker_death_escalated"] = []
        return resume.deferred_result("rework dispatch", data)
    rework_limit = resume.cap_limit(rework_limit)

    if self.dry_run:
        launch_lock.release()
        dry_candidates = [issue for issue in rework_issues if int(issue["number"]) in pr_by_issue]

        dry_head_check_state = _wf.load_state_locked(self.paths.state_file)
        dry_routed_to_review: list[int] = []
        dry_head_indeterminate: list[int] = []
        dry_no_op_rework_escalated: list[int] = []
        dry_worker_death_escalated: list[int] = []
        dry_blocked_environment_escalated: list[int] = []
        dry_filtered_candidates: list[dict[str, Any]] = []
        for issue in dry_candidates:
            issue_number = int(issue["number"])
            pr_data = pr_by_issue[issue_number]
            pr_number = int(pr_data["number"])
            live_head_sha = pr_data.get("headRefOid")
            pr_state = dry_head_check_state.get("prs", {}).get(str(pr_number), {})
            reviewed_head_sha = pr_state.get("reviewed_head_sha")

            dry_issue_entry_pre = dry_head_check_state.get("issues", {}).get(str(issue_number), {})
            if isinstance(dry_issue_entry_pre, dict):
                dry_prior_blocked = _wf._windowed_blocked_environment_at(
                    dry_issue_entry_pre,
                    window_minutes=self.config.watchdog.redispatch_window_minutes,
                )
                if len(dry_prior_blocked) >= self.config.watchdog.max_auto_redispatch:
                    dry_blocked_environment_escalated.append(issue_number)
                    continue

            if not reviewed_head_sha:
                dry_filtered_candidates.append(issue)
                continue
            if not live_head_sha:
                dry_head_indeterminate.append(issue_number)
                continue
            if live_head_sha == reviewed_head_sha:
                if _request_changes_body_drifted(self._review_decision(pr_number), pr_data):
                    if self._rework_candidate_conflict_blocked(pr_data, pr_number):
                        dry_filtered_candidates.append(issue)
                    else:
                        dry_routed_to_review.append(issue_number)
                    continue
                issue_entry = dry_head_check_state.get("issues", {}).get(str(issue_number), {})
                if (
                    isinstance(issue_entry, dict)
                    and not persisted_failure(issue_entry).is_throttle
                ):
                    prior_redispatch = _wf._windowed_redispatch_at(
                        issue_entry,
                        window_minutes=self.config.watchdog.redispatch_window_minutes,
                    )
                    prior_deaths = _wf._windowed_worker_death_at(
                        issue_entry,
                        window_minutes=self.config.watchdog.redispatch_window_minutes,
                    )
                    no_op_count = max(0, len(prior_redispatch) - len(prior_deaths))
                    if no_op_count >= self.config.watchdog.max_auto_redispatch:
                        dry_no_op_rework_escalated.append(issue_number)
                        continue
                    if (
                        _wf._paired_death_count(
                            redispatch_at=prior_redispatch, worker_death_at=prior_deaths
                        )
                        >= self.config.watchdog.max_auto_redispatch
                    ):
                        dry_worker_death_escalated.append(issue_number)
                        continue
                dry_filtered_candidates.append(issue)
                continue

            reviewed_patch_id = pr_state.get("reviewed_patch_id")
            diff = self.gh.pr_diff(pr_number)
            live_patch_id = _wf._calculate_patch_id(diff) if diff else ""
            if not reviewed_patch_id or not live_patch_id:
                dry_head_indeterminate.append(issue_number)
                continue
            if live_patch_id == reviewed_patch_id:
                dry_filtered_candidates.append(issue)
                continue
            if self._rework_candidate_conflict_blocked(pr_data, pr_number):
                dry_filtered_candidates.append(issue)
                continue
            dry_routed_to_review.append(issue_number)

        dry_candidates = dry_filtered_candidates

        (
            (
                dry_no_op_rework_escalated,
                dry_worker_death_escalated,
                dry_blocked_environment_escalated,
            ),
            dry_live_worker_deferrals,
        ) = _wf._filter_cap_escalation_lanes_for_live_workers(
            (
                (dry_no_op_rework_escalated, "no_op_rework_cap_exceeded"),
                (dry_worker_death_escalated, "worker_death_loop"),
                (dry_blocked_environment_escalated, "dispatch_blocked_environment"),
            ),
            issues=dry_head_check_state.get("issues", {}),
            sessions_dir=sessions_dir,
            config=self.config,
            now=self.host.clock.now(),
        )

        (
            dry_selected,
            dry_deferred_by_concurrency_full,
            dry_deferred_by_concurrency,
            dry_deferred_by_concurrency_count,
        ) = _wf._select_rework_candidates(dry_candidates, rework_limit, only_issues=only_issues)

        dry_session_requests: list[SessionRequest] = []
        dry_skipped_issue_numbers: list[int] = []
        dry_missing_prompt_failures: dict[int, str] = {}
        dry_rescue_issue_numbers: set[int] = set()
        for issue in dry_selected:
            issue_number = int(issue["number"])
            full_issue = self.gh.issue_view(issue_number)
            pr = pr_by_issue[issue_number]
            pr_number = int(pr["number"])
            branch_name = pr.get("headRefName", "")
            rework_prompt_path = self.paths.prs / f"pr-{pr_number}" / "rework-prompt.md"
            if not rework_prompt_path.exists():
                dry_skipped_issue_numbers.append(issue_number)
                dry_missing_prompt_failures[issue_number] = (
                    f"missing rework prompt: {rework_prompt_path}"
                )
                continue
            pr_state_for_rescue = dry_head_check_state.get("prs", {}).get(str(pr_number), {})
            if pr_state_for_rescue.get("rescue_attempted"):
                dry_rescue_issue_numbers.add(issue_number)
            dry_session_requests.append(
                SessionRequest.for_issue(
                    full_issue, issue_number, rework_prompt_path, branch_name, rework=True
                )
            )

        data = {
            "adapter": self.config.worker.harness,
            "selected_count": len(dry_session_requests),
            "attempted_count": len(dry_session_requests),
            "failed_count": 0,
            "failures": _wf._build_failure_map(
                [],
                set(),
                dry_deferred_by_concurrency_full,
                rework_limit,
                extra_failures=dry_missing_prompt_failures,
            ),
            "deferred_by_concurrency": dry_deferred_by_concurrency,
            "deferred_by_concurrency_count": dry_deferred_by_concurrency_count,
            "skipped_issue_numbers": sorted(dry_skipped_issue_numbers),
            "sessions": [asdict(request) for request in dry_session_requests],
            "dispatch_results": [],
            "routed_to_review": sorted(dry_routed_to_review),
            "skipped_head_indeterminate": sorted(dry_head_indeterminate),
            "operator_claimed_skipped": sorted(operator_claimed_skipped),
            "no_op_rework_escalated": sorted(dry_no_op_rework_escalated),
            "worker_death_escalated": sorted(dry_worker_death_escalated),
            "blocked_environment_escalated": sorted(dry_blocked_environment_escalated),
            "escalation_deferred_live_worker": sorted(dry_live_worker_deferrals),
            "rescue_issue_numbers": sorted(dry_rescue_issue_numbers),
        }
        if gov.any_term_enabled:
            data.update(gov.report_fields())
        return CommandResult(
            True,
            f"dry-run: would dispatch rework for {len(dry_session_requests)} issue(s)",
            data,
        )

    candidates = [issue for issue in rework_issues if int(issue["number"]) in pr_by_issue]

    head_check_state = _wf.load_state_locked(self.paths.state_file)
    routed_to_review: list[int] = []
    head_indeterminate: list[int] = []
    no_op_rework_escalated: list[int] = []
    worker_death_escalated: list[int] = []
    salvaged_to_review: list[int] = []
    blocked_environment_escalated: list[int] = []
    filtered_candidates = []
    for issue in candidates:
        issue_number = int(issue["number"])
        pr_data = pr_by_issue[issue_number]
        pr_number = int(pr_data["number"])
        live_head_sha = pr_data.get("headRefOid")
        pr_state = head_check_state.get("prs", {}).get(str(pr_number), {})
        reviewed_head_sha = pr_state.get("reviewed_head_sha")

        issue_entry_pre = head_check_state.get("issues", {}).get(str(issue_number), {})
        if isinstance(issue_entry_pre, dict):
            prior_blocked = _wf._windowed_blocked_environment_at(
                issue_entry_pre,
                window_minutes=self.config.watchdog.redispatch_window_minutes,
            )
            if len(prior_blocked) >= self.config.watchdog.max_auto_redispatch:
                max_reaps = self.config.watchdog.max_foreign_writer_reaps
                prior_reaps = _wf._windowed_foreign_writer_reaps(
                    issue_entry_pre,
                    window_minutes=self.config.watchdog.redispatch_window_minutes,
                )
                reap_cap_ok = len(prior_reaps) < max_reaps
                branch_pre = str(pr_data.get("headRefName") or "")
                if branch_pre and reap_cap_ok:
                    wt_path_pre = _wf.worktree_path_for_branch(
                        self.repo_root, branch_pre, self._layout.worktrees
                    )
                    marker_pre = _wf.read_worktree_marker(wt_path_pre)
                    if marker_pre is not None and _wf._reap_idle_foreign_writer(
                        wt_path_pre,
                        marker_pre,
                        self.config,
                        sessions_dir,
                        state_file=self.paths.state_file,
                        issue_number=issue_number,
                    ):
                        with _wf.state_lock(self.paths.state_file):
                            state = _wf.load_state(self.paths.state_file)
                            issue_entry = state["issues"].get(str(issue_number), {})
                            if isinstance(issue_entry, dict):
                                reap_event = worker_launch_outcome.stamp_pre_claim_reap(
                                    issue_entry,
                                    prior_reaps=_wf._windowed_foreign_writer_reaps(
                                        issue_entry,
                                        window_minutes=self.config.watchdog.redispatch_window_minutes,
                                    ),
                                    now_iso=self.host.clock.now()
                                    .isoformat()
                                    .replace("+00:00", "Z"),
                                    issue_number=issue_number,
                                    pid=marker_pre.get("pid"),
                                    blocked_environment_count=len(prior_blocked),
                                )
                                state["issues"][str(issue_number)] = issue_entry
                                state = _wf.append_event(  # event-consumer: audit-only -- records a pre-escalation foreign-writer reap (issue #1423) already enforced by the blocked_environment_at reset and foreign_writer_reaps counter; consumed by tests/test_charlie_work.py regression tests.
                                    state,
                                    "dispatch_blocked_environment_reaped",
                                    reap_event,
                                    state_path=self.paths.state_file,
                                )
                                _wf.save_state(self.paths.state_file, state)
                        filtered_candidates.append(issue)
                        continue
                blocked_environment_escalated.append(issue_number)
                continue

        if not reviewed_head_sha:
            filtered_candidates.append(issue)
            continue
        if not live_head_sha:
            head_indeterminate.append(issue_number)
            continue
        if live_head_sha == reviewed_head_sha:
            if _request_changes_body_drifted(self._review_decision(pr_number), pr_data):
                if self._rework_candidate_conflict_blocked(pr_data, pr_number):
                    filtered_candidates.append(issue)
                else:
                    routed_to_review.append(issue_number)
                continue
            issue_entry = head_check_state.get("issues", {}).get(str(issue_number), {})
            if isinstance(issue_entry, dict) and not persisted_failure(issue_entry).is_throttle:
                prior_redispatch = _wf._windowed_redispatch_at(
                    issue_entry,
                    window_minutes=self.config.watchdog.redispatch_window_minutes,
                )
                prior_deaths = _wf._windowed_worker_death_at(
                    issue_entry,
                    window_minutes=self.config.watchdog.redispatch_window_minutes,
                )
                no_op_count = max(0, len(prior_redispatch) - len(prior_deaths))
                if no_op_count >= self.config.watchdog.max_auto_redispatch:
                    no_op_rework_escalated.append(issue_number)
                    continue
                if (
                    _wf._paired_death_count(
                        redispatch_at=prior_redispatch, worker_death_at=prior_deaths
                    )
                    >= self.config.watchdog.max_auto_redispatch
                ):
                    if self._salvage_rework_stranded_commits(issue_number, pr_data, issue_entry):
                        salvaged_to_review.append(issue_number)
                        continue
                    worker_death_escalated.append(issue_number)
                    continue
            filtered_candidates.append(issue)
            continue

        reviewed_patch_id = pr_state.get("reviewed_patch_id")
        diff = self.gh.pr_diff(pr_number)
        live_patch_id = _wf._calculate_patch_id(diff) if diff else ""
        if not reviewed_patch_id or not live_patch_id:
            head_indeterminate.append(issue_number)
            continue
        if live_patch_id == reviewed_patch_id:
            filtered_candidates.append(issue)
            continue

        if self._rework_candidate_conflict_blocked(pr_data, pr_number):
            filtered_candidates.append(issue)
            continue

        routed_to_review.append(issue_number)

    candidates = filtered_candidates
    confirmed_routed_to_review: list[int] = []
    review_blocked_retry: list[int] = []
    for routed_issue_number in routed_to_review:
        routed_pr_number = int(pr_by_issue[routed_issue_number]["number"])
        reviewed_head_sha_before = (
            head_check_state.get("prs", {}).get(str(routed_pr_number), {}).get("reviewed_head_sha")
        )
        routed, _review_result = self._route_rework_candidate_to_review(
            routed_issue_number, routed_pr_number, reviewed_head_sha_before
        )
        if routed:
            confirmed_routed_to_review.append(routed_issue_number)
        else:
            review_blocked_retry.append(routed_issue_number)
    routed_to_review = confirmed_routed_to_review

    salvaged_confirmed: list[int] = []
    salvaged_blocked: list[int] = []
    for salvaged_issue_number in salvaged_to_review:
        salvaged_pr_number = int(pr_by_issue[salvaged_issue_number]["number"])
        reviewed_head_sha_before = (
            head_check_state.get("prs", {})
            .get(str(salvaged_pr_number), {})
            .get("reviewed_head_sha")
        )
        routed, _review_result = self._route_rework_candidate_to_review(
            salvaged_issue_number, salvaged_pr_number, reviewed_head_sha_before
        )
        if routed:
            salvaged_confirmed.append(salvaged_issue_number)
        else:
            salvaged_blocked.append(salvaged_issue_number)
    routed_to_review.extend(salvaged_confirmed)
    review_blocked_retry.extend(salvaged_blocked)

    live_worker_deferrals: dict[int, tuple[str, IssueWorkerLiveness]]
    (
        (no_op_rework_escalated, worker_death_escalated, blocked_environment_escalated),
        live_worker_deferrals,
    ) = _wf._filter_cap_escalation_lanes_for_live_workers(
        (
            (no_op_rework_escalated, "no_op_rework_cap_exceeded"),
            (worker_death_escalated, "worker_death_loop"),
            (blocked_environment_escalated, "dispatch_blocked_environment"),
        ),
        issues=head_check_state.get("issues", {}),
        sessions_dir=sessions_dir,
        config=self.config,
        now=self.host.clock.now(),
    )
    if live_worker_deferrals:
        _wf._record_cap_escalation_deferrals(live_worker_deferrals, write_gate=self.write_gate)

    if no_op_rework_escalated:
        with _wf.state_lock(self.paths.state_file):
            state = _wf.load_state(self.paths.state_file)
            for issue_number in no_op_rework_escalated:
                entry = state.get("issues", {}).get(str(issue_number), {})
                if not isinstance(entry, dict):
                    entry = {}
                current_status = entry.get("status")
                if current_status == "escalated":
                    continue
                redispatch_at = _wf._windowed_redispatch_at(
                    entry,
                    window_minutes=self.config.watchdog.redispatch_window_minutes,
                ) + [self.host.clock.now().isoformat().replace("+00:00", "Z")]
                state = _wf._escalate_issue(
                    state,
                    issue_number,
                    reason="redispatch_cap_exceeded",
                    reason_class="mechanical",
                    issue_extra={
                        "redispatch_at": redispatch_at,
                        "dispatched_at": None,
                    },
                )
                state = _wf.append_event(
                    state,
                    "session_failed_escalated",
                    {
                        "issue_number": issue_number,
                        "previous_status": "rework_requested",
                        "reason": "no_op_rework_cap_exceeded",
                        "redispatch_count": len(redispatch_at),
                    },
                    state_path=self.paths.state_file,
                )
            _wf.save_state(self.paths.state_file, state)
        self._apply_redispatch_escalated_edges(no_op_rework_escalated)

    if worker_death_escalated:
        stranded_counts: dict[int, int | None] = {}
        for issue_number in worker_death_escalated:
            pr_data = pr_by_issue.get(issue_number)
            if pr_data is None:
                stranded_counts[issue_number] = None
                continue
            live_head = pr_data.get("headRefOid")
            if not live_head:
                stranded_counts[issue_number] = None
                continue
            issue_entry = head_check_state.get("issues", {}).get(str(issue_number), {})
            branch = issue_entry.get("branch_name") if isinstance(issue_entry, dict) else None
            if not branch:
                stranded_counts[issue_number] = None
                continue
            wt_path = _wf.worktree_path_for_branch(self.repo_root, branch, self._layout.worktrees)
            ahead, _err = worktree_ahead_of_sha(wt_path, live_head)
            stranded_counts[issue_number] = ahead
        with _wf.state_lock(self.paths.state_file):
            state = _wf.load_state(self.paths.state_file)
            for issue_number in worker_death_escalated:
                entry = state.get("issues", {}).get(str(issue_number), {})
                if not isinstance(entry, dict):
                    entry = {}
                current_status = entry.get("status")
                if current_status == "escalated":
                    continue
                prior_deaths = _wf._windowed_worker_death_at(
                    entry,
                    window_minutes=self.config.watchdog.redispatch_window_minutes,
                )
                issue_extra: dict[str, Any] = {
                    "worker_death_at": prior_deaths,
                    "dispatched_at": None,
                }
                stranded = stranded_counts.get(issue_number)
                if stranded is not None:
                    issue_extra["stranded_commits"] = stranded
                state = _wf._escalate_issue(
                    state,
                    issue_number,
                    reason="worker_death_loop",
                    reason_class="mechanical",
                    issue_extra=issue_extra,
                )
                event_payload: dict[str, Any] = {
                    "issue_number": issue_number,
                    "previous_status": "rework_requested",
                    "reason": "worker_death_loop",
                    "worker_death_count": len(prior_deaths),
                }
                if stranded is not None:
                    event_payload["stranded_commits"] = stranded
                state = _wf.append_event(
                    state,
                    "session_failed_escalated",
                    event_payload,
                    state_path=self.paths.state_file,
                )
            _wf.save_state(self.paths.state_file, state)
        self._apply_redispatch_escalated_edges(worker_death_escalated)

    if blocked_environment_escalated:
        with _wf.state_lock(self.paths.state_file):
            state = _wf.load_state(self.paths.state_file)
            for issue_number in blocked_environment_escalated:
                entry = state.get("issues", {}).get(str(issue_number), {})
                if not isinstance(entry, dict):
                    entry = {}
                current_status = entry.get("status")
                if current_status == "escalated":
                    continue
                prior_blocked = _wf._windowed_blocked_environment_at(
                    entry,
                    window_minutes=self.config.watchdog.redispatch_window_minutes,
                )
                state = _wf._escalate_issue(
                    state,
                    issue_number,
                    reason="dispatch_blocked_environment",
                    reason_class="mechanical",
                    issue_extra={
                        "blocked_environment_at": prior_blocked,
                        "dispatched_at": None,
                    },
                )
                state = _wf.append_event(
                    state,
                    "session_failed_escalated",
                    {
                        "issue_number": issue_number,
                        "previous_status": "rework_requested",
                        "reason": "dispatch_blocked_environment",
                        "blocked_environment_count": len(prior_blocked),
                    },
                    state_path=self.paths.state_file,
                )
            _wf.save_state(self.paths.state_file, state)
        self._apply_redispatch_escalated_edges(blocked_environment_escalated)

    (
        selected,
        deferred_by_concurrency_full,
        deferred_by_concurrency,
        deferred_by_concurrency_count,
    ) = _wf._select_rework_candidates(candidates, rework_limit, only_issues=only_issues)

    if not selected:
        data = {
            "adapter": self.config.worker.harness,
            "selected_count": 0,
            "failures": _wf._build_failure_map(
                [], set(), deferred_by_concurrency_full, rework_limit
            ),
            "deferred_by_concurrency": deferred_by_concurrency,
            "deferred_by_concurrency_count": deferred_by_concurrency_count,
            "routed_to_review": sorted(routed_to_review),
            "skipped_head_indeterminate": sorted(head_indeterminate),
            "review_blocked_retry": sorted(review_blocked_retry),
            "operator_claimed_skipped": sorted(operator_claimed_skipped),
            "no_op_rework_escalated": sorted(no_op_rework_escalated),
            "worker_death_escalated": sorted(worker_death_escalated),
            "salvaged_to_review": sorted(salvaged_to_review),
            "blocked_environment_escalated": sorted(blocked_environment_escalated),
            "escalation_deferred_live_worker": sorted(live_worker_deferrals),
        }
        if gov.any_term_enabled:
            data.update(gov.report_fields())
        return CommandResult(
            True,
            "no rework candidates found",
            data,
        )

    selected_issue_numbers: list[int] = []
    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        selected = [
            issue
            for issue in selected
            if state["prs"].get(str(pr_by_issue[int(issue["number"])]["number"]), {}).get("status")
            != "escalated"
        ]
        live_dispatched = set()
        for number, entry in state.get("issues", {}).items():
            if not isinstance(entry, dict):
                continue
            status = entry.get("status")
            if status == "dispatched":
                live_dispatched.add(int(number))
            elif status == "dispatch_pending" and not _wf.is_claim_stale(
                entry.get("dispatch_pending_at")
            ):
                live_dispatched.add(int(number))
        selected = [issue for issue in selected if int(issue["number"]) not in live_dispatched]
        selected_issue_numbers = [int(issue["number"]) for issue in selected]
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

    if not selected_issue_numbers:
        data = {
            "adapter": self.config.worker.harness,
            "selected_count": 0,
            "failures": _wf._build_failure_map(
                [], set(), deferred_by_concurrency_full, rework_limit
            ),
            "deferred_by_concurrency": deferred_by_concurrency,
            "deferred_by_concurrency_count": deferred_by_concurrency_count,
            "routed_to_review": sorted(routed_to_review),
            "skipped_head_indeterminate": sorted(head_indeterminate),
            "review_blocked_retry": sorted(review_blocked_retry),
            "operator_claimed_skipped": sorted(operator_claimed_skipped),
            "no_op_rework_escalated": sorted(no_op_rework_escalated),
            "worker_death_escalated": sorted(worker_death_escalated),
            "salvaged_to_review": sorted(salvaged_to_review),
            "blocked_environment_escalated": sorted(blocked_environment_escalated),
            "escalation_deferred_live_worker": sorted(live_worker_deferrals),
        }
        if gov.any_term_enabled:
            data.update(gov.report_fields())
        return CommandResult(
            True,
            "all rework candidates already dispatched",
            data,
        )

    first_selected_issue_number = selected_issue_numbers[0]
    first_rework_pr_number = (
        int(pr_by_issue[first_selected_issue_number]["number"])
        if first_selected_issue_number in pr_by_issue
        else None
    )

    session_requests: list[SessionRequest] = []
    full_issues: dict[int, dict[str, Any]] = {}
    skipped_issue_numbers: list[int] = []
    missing_prompt_failures: dict[int, str] = {}
    rescue_issue_numbers: set[int] = set()
    rescue_state_snapshot = _wf.load_state_locked(self.paths.state_file)
    for issue_number in selected_issue_numbers:
        full_issue = self.gh.issue_view(issue_number)
        full_issues[issue_number] = full_issue
        pr = pr_by_issue[issue_number]
        pr_number = int(pr["number"])
        branch_name = pr.get("headRefName", "")
        rework_prompt_path = self.paths.prs / f"pr-{pr_number}" / "rework-prompt.md"
        if not rework_prompt_path.exists():
            skipped_issue_numbers.append(issue_number)
            missing_prompt_failures[issue_number] = f"missing rework prompt: {rework_prompt_path}"
            continue
        decision_path = self.paths.prs / f"pr-{pr_number}" / "review-decision.json"
        note_path = self.paths.prs / f"pr-{pr_number}" / "rework-dispatch-note.txt"
        try:
            dispatch_note = note_path.read_text(encoding="utf-8") if note_path.exists() else None
        except (OSError, UnicodeDecodeError):
            dispatch_note = None
        if dispatch_note is not None and decision_path.exists():
            try:
                current_brief: str | None = rework_prompt_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                current_brief = None
            expected_brief = _wf._render_rework_prompt(
                self.paths.state_file,
                pr,
                issue_number,
                dispatch_note,
                self.config,
                repo_root=self.repo_root,
            )
            if expected_brief != current_brief:
                verdict_newer = _wf._is_verdict_newer_than_brief(decision_path, rework_prompt_path)
                self._write_rework_prompt(pr, issue_number, dispatch_note)
                _wf.log_event(
                    self.paths.state_file,
                    "rework_brief_regenerated",
                    {
                        "pr_number": pr_number,
                        "issue_number": issue_number,
                        "reason": "verdict_newer" if verdict_newer else "renderer_drift",
                    },
                    repo=self.repo_root.name,
                )
        elif _wf._is_verdict_newer_than_brief(decision_path, rework_prompt_path):
            self._write_rework_prompt(pr, issue_number, "")
        pr_state_for_rescue = rescue_state_snapshot.get("prs", {}).get(str(pr_number), {})
        if pr_state_for_rescue.get("rescue_attempted"):
            rescue_issue_numbers.add(issue_number)
        session_requests.append(
            SessionRequest.for_issue(
                full_issue, issue_number, rework_prompt_path, branch_name, rework=True
            )
        )

    if not session_requests:
        no_session_failure_map = _wf._build_failure_map(
            [],
            set(),
            deferred_by_concurrency_full,
            rework_limit,
            extra_failures=missing_prompt_failures,
        )
        with _wf.state_lock(self.paths.state_file):
            state = _wf.load_state(self.paths.state_file)
            for issue_number in skipped_issue_numbers:
                full_issue = full_issues[issue_number]
                entry = {
                    **state["issues"].get(str(issue_number), {}),
                    "number": issue_number,
                    "title": full_issue.get("title"),
                    "url": full_issue.get("url"),
                    "status": "rework_requested",
                    "dispatched_at": None,
                }
                entry.pop("dispatch_pending_at", None)
                entry.pop("label_error", None)
                state["issues"][str(issue_number)] = entry
            state = _wf.append_event(
                state,
                "dispatch_rework",
                {
                    "pr_number": first_rework_pr_number,
                    "issue_numbers": [],
                    "failed_issue_numbers": [],
                    "skipped_issue_numbers": sorted(skipped_issue_numbers),
                    "deferred_by_concurrency": deferred_by_concurrency,
                    "deferred_by_concurrency_count": deferred_by_concurrency_count,
                    "label_errors": [],
                    "operator_claimed_skipped": sorted(operator_claimed_skipped),
                    "failures": no_session_failure_map,
                    **launch_lock.event_fields(),
                    "concurrency_governor": {
                        "clamped": gov.clamped,
                        "dispatch_limit": gov.dispatch_limit,
                        **gov.report_fields(),
                    },
                },
                state_path=self.paths.state_file,
            )
            _wf.save_state(self.paths.state_file, state)
        data = {
            "adapter": self.config.worker.harness,
            "selected_count": 0,
            "failures": no_session_failure_map,
            "deferred_by_concurrency": deferred_by_concurrency,
            "deferred_by_concurrency_count": deferred_by_concurrency_count,
            "routed_to_review": sorted(routed_to_review),
            "skipped_head_indeterminate": sorted(head_indeterminate),
            "review_blocked_retry": sorted(review_blocked_retry),
            "operator_claimed_skipped": sorted(operator_claimed_skipped),
            "no_op_rework_escalated": sorted(no_op_rework_escalated),
            "worker_death_escalated": sorted(worker_death_escalated),
            "salvaged_to_review": sorted(salvaged_to_review),
            "blocked_environment_escalated": sorted(blocked_environment_escalated),
            "escalation_deferred_live_worker": sorted(live_worker_deferrals),
        }
        if gov.any_term_enabled:
            data.update(gov.report_fields())
        return CommandResult(
            True,
            "no valid rework prompts found",
            data,
        )

    manifest_path = self._layout.session_manifest
    results_path = self._layout.session_results
    launchable_requests, superseded_blocked_results = (
        superseded_worker_reap._reap_superseded_workers_for_launch(
            session_requests,
            rescue_state_snapshot.get("issues", {}),
            sessions_dir,
            repo_root=self.repo_root,
            worktrees_dir=self._layout.worktrees,
            adapter_label=lambda request: (
                "claude-code"
                if request.issue_number in rescue_issue_numbers
                else self.config.worker.harness
            ),
            write_gate=self.write_gate,
        )
    )

    normal_requests = [
        r for r in launchable_requests if r.issue_number not in rescue_issue_numbers
    ]
    rescue_requests = [r for r in launchable_requests if r.issue_number in rescue_issue_numbers]
    dispatch_results: list[SessionDispatchResult] = list(superseded_blocked_results)
    if normal_requests:
        normal_results = _launch_workers(self, permit, self._adapter_settings(), normal_requests)
        dispatch_results.extend(normal_results)
        fleet_provider_throttle.note_probe_from_results(self, resume, normal_results)
    if rescue_requests:
        dispatch_results.extend(
            _launch_workers(self, permit, self._rescue_adapter_settings(), rescue_requests)
        )
    if normal_requests and rescue_requests:
        combined_kinds = {self.config.worker.harness}
        combined_kinds.add("claude-code")
        _wf.write_session_manifest(
            manifest_path, launchable_requests, adapter=manifest_adapter_label(combined_kinds)
        )
    write_session_results(results_path, dispatch_results)
    launch_lock.release()

    successful_issue_numbers = {result.issue_number for result in dispatch_results if result.ok}
    failed_issue_numbers = {result.issue_number for result in dispatch_results if not result.ok}

    label_errors: list[int] = []
    label_error_failures: dict[int, str] = {}
    record_label_error = partial(
        worker_launch_outcome.record_label_error,
        self.write_gate,
        label_errors=label_errors,
        label_error_failures=label_error_failures,
    )
    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        for issue_number in skipped_issue_numbers:
            full_issue = full_issues[issue_number]
            entry = {
                **state["issues"].get(str(issue_number), {}),
                "number": issue_number,
                "title": full_issue.get("title"),
                "url": full_issue.get("url"),
                "status": "rework_requested",
                "dispatched_at": None,
            }
            entry.pop("dispatch_pending_at", None)
            entry.pop("label_error", None)
            state["issues"][str(issue_number)] = entry
        for request in session_requests:
            full_issue = full_issues[request.issue_number]
            ok = request.issue_number in successful_issue_numbers
            entry = worker_launch_outcome.launch_base_entry(
                state["issues"].get(str(request.issue_number), {}),
                issue_number=request.issue_number,
                title=full_issue.get("title"),
                url=full_issue.get("url"),
                branch_name=request.branch_name,
                prompt_path=request.prompt_path,
            )
            if ok:
                status = "dispatched"
                worker_launch_outcome.record_successful_launch(
                    entry,
                    status=status,
                    dispatched_at=_wf.utc_now(),
                    result=next(
                        (r for r in dispatch_results if r.issue_number == request.issue_number),
                        None,
                    ),
                )
                dispatched_pr = pr_by_issue.get(request.issue_number)
                if dispatched_pr is not None:
                    dispatched_pr_number = int(dispatched_pr["number"])
                    pr_state = state.get("prs", {}).get(str(dispatched_pr_number), {})
                    if pr_state:
                        state["prs"][str(dispatched_pr_number)] = {
                            **pr_state,
                            "last_rework_failure_kind": None,
                            "last_rework_was_startup_death": False,
                        }
            if ok:
                now = self.host.clock.now()
                redispatch_at = _wf._windowed_redispatch_at(
                    entry, window_minutes=self.config.watchdog.redispatch_window_minutes
                ) + [now.isoformat().replace("+00:00", "Z")]
                if (
                    judge_redispatch(
                        len(redispatch_at),
                        restart_caps(self.config.watchdog),
                        moment=Moment.AFTER_THIS_ATTEMPT,
                    )
                    is not None
                ):
                    state = _wf._escalate_issue(
                        state,
                        request.issue_number,
                        reason="redispatch_cap_exceeded",
                        reason_class="mechanical",
                        issue_extra={**entry, "redispatch_at": redispatch_at},
                    )
                    entry = state["issues"][str(request.issue_number)]
                    _wf.save_state(self.paths.state_file, state)
                    edge = _wf._escalation_edge("redispatch_escalated", "mechanical")
                    result = _wf.transition(
                        self.gh,
                        self.config.labels,
                        request.issue_number,
                        edge,
                        state_path=self.paths.state_file,
                        repo=self.repo_root.name,
                    )
                    record_label_error(state, entry, result, request.issue_number, edge)
                    continue
                else:
                    entry["redispatch_at"] = redispatch_at
                    state["issues"][str(request.issue_number)] = entry
                    _wf.save_state(self.paths.state_file, state)
                    result = _wf.transition(
                        self.gh,
                        self.config.labels,
                        request.issue_number,
                        "rework_dispatched",
                        state_path=self.paths.state_file,
                        repo=self.repo_root.name,
                        pr_number=(
                            int(pr_by_issue[request.issue_number]["number"])
                            if request.issue_number in pr_by_issue
                            else None
                        ),
                    )
                    record_label_error(
                        state, entry, result, request.issue_number, "rework_dispatched"
                    )
            else:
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
                    now=self.host.clock.now(),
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
                    recent_attempts=None,
                    rework=True,
                    save_inline=True,
                    clear_stale_escalation=False,
                    escalation_carries_entry=False,
                    z_stamps=True,
                    restored_status="rework_requested",
                    previous_status="rework_requested",
                    cap_reason="redispatch_cap_exceeded",
                )
                state = outcome.state
                entry = outcome.entry
                if outcome.reason_class is not None:
                    edge = _wf._escalation_edge("redispatch_escalated", outcome.reason_class)
                    result = _wf.transition(
                        self.gh,
                        self.config.labels,
                        request.issue_number,
                        edge,
                        state_path=self.paths.state_file,
                        repo=self.repo_root.name,
                    )
                    record_label_error(state, entry, result, request.issue_number, edge)
        rework_failure_map = _wf._build_failure_map(
            dispatch_results,
            failed_issue_numbers,
            deferred_by_concurrency_full,
            rework_limit,
            extra_failures={**missing_prompt_failures, **label_error_failures},
        )
        state = _wf.append_event(
            state,
            "dispatch_rework",
            {
                "pr_number": first_rework_pr_number,
                "issue_numbers": sorted(successful_issue_numbers),
                "failed_issue_numbers": sorted(failed_issue_numbers),
                "skipped_issue_numbers": sorted(skipped_issue_numbers),
                "deferred_by_concurrency": deferred_by_concurrency,
                "deferred_by_concurrency_count": deferred_by_concurrency_count,
                "label_errors": sorted(label_errors),
                "operator_claimed_skipped": sorted(operator_claimed_skipped),
                "failures": rework_failure_map,
                **launch_lock.event_fields(),
                "concurrency_governor": {
                    "clamped": gov.clamped,
                    "dispatch_limit": gov.dispatch_limit,
                    **gov.report_fields(),
                },
            },
            state_path=self.paths.state_file,
        )
        _wf.save_state(self.paths.state_file, state)

    result_dicts = [result.to_dict() for result in dispatch_results]
    message = "rework dispatch complete"
    if failed_issue_numbers:
        entries = ", ".join(
            f"#{issue} ({rework_failure_map[issue]})" for issue in sorted(failed_issue_numbers)
        )
        message = f"rework dispatch failures: {entries}"
    if label_errors:
        message += f" (launched but label write failed: {sorted(label_errors)})"
    data = {
        "selected_count": len(successful_issue_numbers),
        "attempted_count": len(session_requests),
        "failed_count": len(failed_issue_numbers),
        "failures": rework_failure_map,
        "deferred_by_concurrency": deferred_by_concurrency,
        "deferred_by_concurrency_count": deferred_by_concurrency_count,
        "label_errors": sorted(label_errors),
        "session_manifest": str(manifest_path),
        "session_results": str(results_path),
        "sessions": [asdict(request) for request in session_requests],
        "dispatch_results": result_dicts,
        "routed_to_review": sorted(routed_to_review),
        "skipped_head_indeterminate": sorted(head_indeterminate),
        "review_blocked_retry": sorted(review_blocked_retry),
        "operator_claimed_skipped": sorted(operator_claimed_skipped),
        "no_op_rework_escalated": sorted(no_op_rework_escalated),
        "worker_death_escalated": sorted(worker_death_escalated),
        "salvaged_to_review": sorted(salvaged_to_review),
        "blocked_environment_escalated": sorted(blocked_environment_escalated),
        "escalation_deferred_live_worker": sorted(live_worker_deferrals),
    }
    if gov.any_term_enabled:
        data.update(gov.report_fields())

    _wf._emit_stalled_session_digest(self, _wf._detect_stalled_sessions_for_notify(self))

    return CommandResult(
        not failed_issue_numbers,
        message,
        data,
    )


def _apply_redispatch_escalated_edges(self, issue_numbers: Iterable[int]) -> None:
    for issue_number in issue_numbers:
        self.write_gate.transition(
            self.gh,
            self.config.labels,
            issue_number,
            _wf._escalation_edge("redispatch_escalated", "mechanical"),
        )

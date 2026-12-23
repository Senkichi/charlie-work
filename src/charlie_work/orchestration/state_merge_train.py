from __future__ import annotations

from dataclasses import asdict
from typing import Any

from charlie_work.github import GitHubError
import charlie_work.host_routing as host_routing
import charlie_work.workflow as _wf
from charlie_work.command_result import CommandResult


def _merge_train_candidates(
    self,
    prs: list[dict[str, Any]] | None = None,
    exclude_pr_number: int | None = None,
) -> list[tuple[str, int, dict[str, Any], dict[str, Any], str]]:
    if prs is None:
        prs = self.gh.pr_list()

    branch_prefix = self.config.dispatch.branch_prefix
    human_merge_labels = self.config.dispatch.human_merge_labels
    state_prs = (
        _wf.load_state_locked(self.paths.state_file).get("prs", {})
        if self.config.auto_merge.mergequeue_label
        else {}
    )
    candidates: list[tuple[str, int, dict[str, Any], dict[str, Any], str]] = []
    for pr in prs:
        pr_number = int(pr.get("number", 0))
        if pr_number == exclude_pr_number:
            continue
        if pr.get("isCrossRepository"):
            continue
        head = str(pr.get("headRefName") or "")
        if not head.startswith(branch_prefix):
            continue
        if (state_prs.get(str(pr_number)) or {}).get("status") == "mergequeue":
            continue
        decision = self._review_decision(pr_number)
        if decision.get("decision") != "approved":
            continue
        reviewed_head_sha = decision.get("reviewed_head_sha")
        live_head_sha = pr.get("headRefOid")
        if reviewed_head_sha is None or live_head_sha != reviewed_head_sha:
            continue
        if human_merge_labels and self._pr_bound_issue_has_human_merge_label(pr, branch_prefix):
            continue
        reviewed_at = decision.get("reviewed_at") or pr.get("updatedAt") or ""
        candidates.append((str(reviewed_at), pr_number, pr, decision, head))

    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates


def _merge_deferred_stale_base_result(
    self,
    pr_number: int,
    issue_number: int | None,
    decision: dict[str, Any],
    base_ref: str | None,
    head_sha: str | None,
    reason: str = "base_stale",
) -> CommandResult:
    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        existing = state["prs"].get(str(pr_number), {})
        new_stale_base_deferrals = int(existing.get("consecutive_stale_base_deferrals", 0)) + 1
        threshold = self.config.auto_merge.failed_attempt_alarm
        stale_base_alarm = threshold > 0 and new_stale_base_deferrals == threshold
        stale_base_warning: str | None = None
        if stale_base_alarm:
            stale_base_warning = _wf._format_stale_base_alarm_message(
                pr_number, new_stale_base_deferrals, reason
            )
            state = _wf.append_event(
                state,
                "merge_deferred_stale_base_alarm",
                {
                    "pr_number": pr_number,
                    "issue_number": issue_number,
                    "base_ref": base_ref,
                    "head_sha": head_sha,
                    "reason": reason,
                    "attempts": new_stale_base_deferrals,
                    "threshold": threshold,
                    "message": stale_base_warning,
                },
                state_path=self.paths.state_file,
            )
        state = _wf.append_event(
            state,
            "merge_deferred_stale_base",
            {
                "pr_number": pr_number,
                "issue_number": issue_number,
                "base_ref": base_ref,
                "head_sha": head_sha,
                "reason": reason,
            },
            state_path=self.paths.state_file,
        )
        state["prs"][str(pr_number)] = {
            **existing,
            "number": pr_number,
            "issue_number": issue_number,
            "consecutive_stale_base_deferrals": new_stale_base_deferrals,
        }
        _wf.save_state(self.paths.state_file, state)
    return CommandResult(
        True,
        f"PR #{pr_number} base is stale; merge deferred until base is current",
        {
            "pr": pr_number,
            "issue": issue_number,
            "can_merge": False,
            "auto_merge_enabled": self.config.auto_merge.enabled,
            "merged": False,
            "merge_output": None,
            "branch_deleted": None,
            "review_decision": decision,
            "checks": asdict(_wf.summarize_checks([], self.config.auto_merge.required_checks)),
            "checks_unavailable": False,
            "label_error": None,
            "update_open_prs_results": None,
            "cancel_superseded_runs_results": None,
            "containment_warnings": [],
            "stale_base": True,
            "consecutive_failed_merge_attempts": existing.get(
                "consecutive_failed_merge_attempts", 0
            ),
            "consecutive_stale_base_deferrals": new_stale_base_deferrals,
            "merge_attempt_alarm": stale_base_alarm,
            "merge_attempt_warning": stale_base_warning,
            "merge_conflict": False,
        },
    )


def _finalize_externally_merged_issues(
    self,
    ready_issues: list[dict[str, Any]] | None = None,
) -> tuple[set[int], list[dict[str, Any]], _wf._MergedPRListOutcome]:
    if ready_issues is None:
        ready_issues = self.gh.issue_list(
            labels=[self.config.labels.ready],
            state="all",
        )
    ready_issues = host_routing.local_issues(ready_issues, self.config)
    closed_ready = [
        issue for issue in ready_issues if str(issue.get("state") or "OPEN").upper() == "CLOSED"
    ]
    if not closed_ready:
        return set(), ready_issues, _wf._MergedPRListOutcome()

    finalize_limit = self.config.dispatch.finalize_limit
    if finalize_limit <= 0:
        return set(), ready_issues, _wf._MergedPRListOutcome()

    merged_pr_outcome = _wf._MergedPRListOutcome()
    try:
        merged_prs = self.gh.merged_pr_list()
    except GitHubError as exc:
        merged_pr_outcome = _wf._MergedPRListOutcome([], exc, called=True)
        merged_prs = []
    else:
        merged_pr_outcome = _wf._MergedPRListOutcome(merged_prs, called=True)
    (
        bound_issue_numbers,
        mention_only_issue_numbers,
        _bound_pr_numbers,
        _mention_pr_numbers_by_issue,
        _mention_pr_details_by_issue,
    ) = self._merged_pr_referenced_issue_numbers(closed_ready, merged_prs)

    unbound_issues = [
        issue for issue in closed_ready if int(issue["number"]) not in bound_issue_numbers
    ]

    def _finalization_order(issue: dict[str, Any]) -> tuple[str, int]:
        return (str(issue.get("createdAt") or ""), int(issue["number"]))

    candidates = sorted(unbound_issues, key=_finalization_order)[:finalize_limit]

    issue_pr_map: dict[int, list[dict[str, Any]]] = {}
    closed_unmerged_ready_issues: set[int] = set()
    consecutive_failures = 0
    for issue in candidates:
        if consecutive_failures >= 3:
            break
        issue_number = int(issue["number"])
        merged_prs = self.gh.merged_prs_for_issue(
            issue_number,
            self.config.dispatch.branch_prefix,
        )
        if not getattr(merged_prs, "ok", True):
            consecutive_failures += 1
            continue
        consecutive_failures = 0
        if merged_prs:
            issue_pr_map[issue_number] = list(merged_prs)
        elif issue_number not in mention_only_issue_numbers:
            closed_unmerged_ready_issues.add(issue_number)

    if issue_pr_map or closed_unmerged_ready_issues:
        with _wf.state_lock(self.paths.state_file):
            state = _wf.load_state(self.paths.state_file)
            for issue_number, prs in issue_pr_map.items():
                issue_key = str(issue_number)
                issue_entry = state["issues"].get(issue_key, {})
                state["issues"][issue_key] = _wf._merged_issue_fields(issue_entry, issue_number)
                for pr in prs:
                    pr_number = int(pr["number"])
                    pr_key = str(pr_number)
                    pr_entry = state["prs"].get(pr_key, {})
                    _new_pr_state = {
                        **pr_entry,
                        "number": pr_number,
                        "status": "merged",
                        "merged": True,
                        "issue_number": issue_number,
                    }
                    if pr_entry.get("status") != "merged":
                        _new_pr_state["merged_at"] = _wf.utc_now()
                    state["prs"][pr_key] = _new_pr_state
            if issue_pr_map:
                state = self._record_event(
                    state,
                    "finalize_externally_merged",
                    {
                        "issue_numbers": sorted(issue_pr_map.keys()),
                        "pr_numbers": sorted(
                            {int(pr["number"]) for prs in issue_pr_map.values() for pr in prs}
                        ),
                    },
                )
            for issue_number in closed_unmerged_ready_issues:
                issue_key = str(issue_number)
                issue_entry = state["issues"].get(issue_key, {})
                state["issues"][issue_key] = {
                    **issue_entry,
                    "number": issue_number,
                    "status": "closed",
                }
            if closed_unmerged_ready_issues:
                state = self._record_event(
                    state,
                    "dispatch_closed_unmerged_ready_stripped",
                    {"issue_numbers": sorted(closed_unmerged_ready_issues)},
                )
            _wf.save_state(self.paths.state_file, state)

    for issue_number in issue_pr_map:
        merged_prs = issue_pr_map[issue_number]
        _wf.transition(
            self.gh,
            self.config.labels,
            issue_number,
            "merged",
            state_path=self.paths.state_file,
            repo=self.repo_root.name,
            pr_number=(int(merged_prs[0]["number"]) if merged_prs else None),
            cause="finalize_externally_merged",
        )
        self.gh.close_issue(issue_number)

    for issue_number in closed_unmerged_ready_issues:
        _wf.transition(
            self.gh,
            self.config.labels,
            issue_number,
            "closed_unmerged",
            state_path=self.paths.state_file,
            repo=self.repo_root.name,
        )

    finalized: set[int] = set(issue_pr_map.keys())
    removed = finalized | closed_unmerged_ready_issues
    remaining = [issue for issue in ready_issues if int(issue["number"]) not in removed]
    return finalized, remaining, merged_pr_outcome

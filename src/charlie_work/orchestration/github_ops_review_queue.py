from __future__ import annotations

import charlie_work.workflow as _wf
from charlie_work.command_result import CommandResult
from charlie_work.fleet_ownership import pr_fleet_owned
from typing import Any
from charlie_work.no_op_rework_body import _request_changes_body_drifted
from charlie_work.state import StateLockBusy


def review_queue(self) -> CommandResult:
    prs = self.gh.pr_list()
    queue: list[dict[str, Any]] = []

    branch_validator = self._make_branch_issue_validator()
    ownership_state: dict[str, Any] = {}
    if prs and self.config.review.require_fleet_ownership:
        try:
            ownership_state = _wf.load_state_locked(self.paths.state_file)
        except StateLockBusy:
            ownership_state = {}
    for pr in prs:
        issue_number = _wf.linked_issue_number(
            pr,
            is_cross_repository=pr.get("isCrossRepository"),
            branch_prefix=self.config.dispatch.branch_prefix,
            branch_issue_validator=branch_validator,
        )
        if issue_number is None:
            continue
        if not pr_fleet_owned(self.gh, self.config, pr, issue_number, ownership_state):
            continue

        pr_number = int(pr["number"])
        pr_dir = self.paths.prs / f"pr-{pr_number}"
        prompt_path = pr_dir / "review-prompt.md"
        if not prompt_path.exists():
            continue

        packet_head_sha = self._read_packet_head_oid(pr_number)
        live_head_sha = pr.get("headRefOid")
        if live_head_sha is None:
            continue

        decision = self._review_decision(pr_number)
        decision_value = decision.get("decision")
        reviewed_head_sha = decision.get("reviewed_head_sha")
        body_drifted = _request_changes_body_drifted(decision, pr)

        if decision_value in ("approved", "request_changes", "blocked"):
            if reviewed_head_sha == live_head_sha:
                if decision_value == "request_changes" and self._is_stale_ci_request_changes(
                    pr_number, decision
                ):
                    if packet_head_sha == live_head_sha and self._packet_template_current(
                        pr_number
                    ):
                        self._emit_stale_ci_verdict_requeued(
                            pr_number,
                            issue_number,
                            reviewed_head_sha,
                            live_head_sha,
                            decision.get("required_changes"),
                        )
                        queue.append(
                            {
                                "pr": pr_number,
                                "issue": issue_number,
                                "packet_head_sha": packet_head_sha,
                                "decision": "stale",
                                "reviewed_head_sha": reviewed_head_sha,
                                "mergeable": pr.get("mergeable"),
                                "mergeStateStatus": pr.get("mergeStateStatus"),
                            }
                        )
                    continue
                if body_drifted:
                    if packet_head_sha == live_head_sha and self._packet_template_current(
                        pr_number
                    ):
                        self._emit_request_changes_body_changed_requeued(
                            pr_number, issue_number, decision, pr
                        )
                        queue.append(
                            {
                                "pr": pr_number,
                                "issue": issue_number,
                                "packet_head_sha": packet_head_sha,
                                "decision": "stale",
                                "reviewed_head_sha": reviewed_head_sha,
                                "mergeable": pr.get("mergeable"),
                                "mergeStateStatus": pr.get("mergeStateStatus"),
                            }
                        )
                    continue
                if (
                    not self.dry_run
                    and decision_value == "request_changes"
                    and not decision.get("escalated")
                ):
                    self._reroute_stranded_request_changes(pr, issue_number, decision)
                continue

            check = self._check_carry_forward(pr_number, decision)
            if (
                check.carry_forward
                and decision_value == "request_changes"
                and self._is_stale_ci_request_changes(pr_number, decision)
            ):
                self._emit_stale_ci_verdict_requeued(
                    pr_number,
                    issue_number,
                    reviewed_head_sha,
                    live_head_sha,
                    decision.get("required_changes"),
                )
            elif check.carry_forward and body_drifted:
                self._emit_request_changes_body_changed_requeued(
                    pr_number, issue_number, decision, pr
                )
            elif check.carry_forward:
                if not self.dry_run:
                    try:
                        self._update_approval_head(
                            pr_number,
                            decision,
                            live_head_sha,
                            old_head=reviewed_head_sha,
                            issue_number=issue_number,
                            tier=check.tier or "patch-id",
                            new_patch_id=check.live_patch_id,
                            new_signature=check.live_signature,
                        )
                    except StateLockBusy:
                        pass
                continue

            if packet_head_sha is None or packet_head_sha != live_head_sha:
                continue
            if not self._packet_template_current(pr_number):
                continue

            queue.append(
                {
                    "pr": pr_number,
                    "issue": issue_number,
                    "packet_head_sha": packet_head_sha,
                    "decision": "stale",
                    "reviewed_head_sha": reviewed_head_sha,
                    "mergeable": pr.get("mergeable"),
                    "mergeStateStatus": pr.get("mergeStateStatus"),
                }
            )
        elif decision_value in ("pending", "missing"):
            if packet_head_sha is None or packet_head_sha != live_head_sha:
                continue
            if not self._packet_template_current(pr_number):
                continue

            queue.append(
                {
                    "pr": pr_number,
                    "issue": issue_number,
                    "packet_head_sha": packet_head_sha,
                    "decision": decision_value
                    if decision_value in ("pending", "missing")
                    else "missing",
                    "reviewed_head_sha": None,
                    "mergeable": pr.get("mergeable"),
                    "mergeStateStatus": pr.get("mergeStateStatus"),
                }
            )

    queue = self._sort_review_queue_by_dependency_depth(queue)
    return CommandResult(
        True,
        f"review queue: {len(queue)} PR(s) awaiting verdict",
        {"queue": queue},
    )

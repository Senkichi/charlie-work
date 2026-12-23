from __future__ import annotations

import charlie_work.workflow as _wf
from typing import Any
from charlie_work.github import GitHubError


def _update_open_agent_prs(self, merged_pr_number: int) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    mode = self.config.auto_merge.update_branch_strategy
    if mode == "off":
        return results

    if mode == "front_of_train":
        try:
            candidates = self._merge_train_candidates(exclude_pr_number=merged_pr_number)
        except GitHubError as exc:
            return [{"error": f"pr_list failed: {exc}"}]

        if not candidates:
            return results

        _, pr_number, pr, decision, head = candidates[0]
        base_current = self._is_base_current(pr)
        if base_current is None:
            return [
                {
                    "pr_number": pr_number,
                    "head_ref": head,
                    "updated": False,
                    "skipped_reason": "compare_unavailable",
                }
            ]
        if not self._should_update_pr_branch(pr, base_current):
            return [
                {
                    "pr_number": pr_number,
                    "head_ref": head,
                    "updated": False,
                    "skipped_reason": "up-to-date",
                }
            ]

        old_head = pr.get("headRefOid")
        if not self.gh.pr_update_branch(pr_number):
            return [
                {
                    "pr_number": pr_number,
                    "head_ref": head,
                    "updated": False,
                    "error": "pr_update_branch failed",
                }
            ]

        new_head = self._verify_synced_head(pr_number, old_head)
        if new_head is None:
            return [
                {
                    "pr_number": pr_number,
                    "head_ref": head,
                    "updated": False,
                    "error": "post-sync head verification failed",
                }
            ]
        if new_head == old_head:
            return [
                {
                    "pr_number": pr_number,
                    "head_ref": head,
                    "updated": False,
                    "skipped_reason": "up-to-date",
                }
            ]

        approval_carried = self._update_approval_head(
            pr_number,
            decision,
            new_head,
            old_head=old_head,
            issue_number=_wf.linked_issue_number(
                pr,
                is_cross_repository=pr.get("isCrossRepository"),
                branch_prefix=self.config.dispatch.branch_prefix,
            ),
        )
        return [
            {
                "pr_number": pr_number,
                "head_ref": head,
                "updated": True,
                "new_head": new_head,
                "approval_carry_forward": approval_carried,
            }
        ]

    try:
        prs = self.gh.pr_list_with_checks()
    except GitHubError as exc:
        return [{"error": f"pr_list failed: {exc}"}]
    branch_prefix = self.config.dispatch.branch_prefix
    required_checks = self.config.auto_merge.required_checks

    for pr in prs:
        pr_number = int(pr.get("number", 0))
        if pr_number == merged_pr_number:
            continue

        if pr.get("isCrossRepository"):
            continue

        head = str(pr.get("headRefName") or "")
        if not head.startswith(branch_prefix):
            continue

        decision = self._review_decision(pr_number)
        decision_value = decision.get("decision")
        if decision_value in {"request_changes", "blocked"} or decision.get("escalated"):
            results.append(
                {
                    "pr_number": pr_number,
                    "head_ref": head,
                    "updated": False,
                    "skipped_reason": "not_approved",
                }
            )
            continue

        if decision_value == "approved":
            reviewed_head_sha = decision.get("reviewed_head_sha")
            live_head_sha = pr.get("headRefOid")
            if reviewed_head_sha is not None and live_head_sha == reviewed_head_sha:
                results.append(
                    {
                        "pr_number": pr_number,
                        "head_ref": head,
                        "updated": False,
                        "skipped_reason": "approved-pending-ship",
                    }
                )
                continue

        status_rollup = pr.get("statusCheckRollup")
        if status_rollup and required_checks:
            has_pending_required = False
            for check in status_rollup:
                check_name = check.get("name") or check.get("context")
                if check_name in required_checks:
                    status = check.get("status") or check.get("state", "")
                    if status.upper() != "COMPLETED" and status.upper() not in {
                        "SUCCESS",
                        "FAILURE",
                        "ERROR",
                    }:
                        has_pending_required = True
                        break

            if has_pending_required:
                results.append(
                    {
                        "pr_number": pr_number,
                        "head_ref": head,
                        "updated": False,
                        "skipped_reason": "pending-required-checks",
                    }
                )
                continue

        base_ref = pr.get("baseRefName") or self.config.runners.default_branch
        if not self._is_base_freshness_required(base_ref):
            results.append(
                {
                    "pr_number": pr_number,
                    "head_ref": head,
                    "updated": False,
                    "skipped_reason": "base_freshness_not_required",
                }
            )
            continue

        base_current = self._is_base_current(pr)
        if base_current is None:
            results.append(
                {
                    "pr_number": pr_number,
                    "head_ref": head,
                    "updated": False,
                    "skipped_reason": "compare_unavailable",
                }
            )
            continue
        if not self._should_update_pr_branch(pr, base_current):
            results.append(
                {
                    "pr_number": pr_number,
                    "head_ref": head,
                    "updated": False,
                    "skipped_reason": "up-to-date",
                }
            )
            continue

        success = self.gh.pr_update_branch(pr_number)
        results.append(
            {
                "pr_number": pr_number,
                "head_ref": head,
                "updated": success,
            }
        )

    return results

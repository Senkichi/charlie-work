from __future__ import annotations

from typing import Any

import charlie_work.workflow as _wf
from charlie_work.labels import TransitionOutcome
from charlie_work.local_lane import (
    LocalMergeOutcome,
    branch_head_sha,
    local_base_branch,
    merge_branch_into_base,
    resolve_ref_sha,
    worktree_for_branch,
)
from charlie_work.safe_path import contains
from charlie_work.state import without_review_dispatch_claim
from charlie_work.worktree import (
    remove_review_checkout,
    remove_worktree,
    review_checkout_kwargs,
)

LOCAL_SUITE_PASSED_FIELDS = (
    "local_suite_passed_head",
    "local_suite_passed_base",
)


def _local_gate_passed_pairing_current(
    self, record: dict[str, Any], *, live_head: str | None = None
) -> bool:
    passed_head = record.get("local_suite_passed_head")
    passed_base = record.get("local_suite_passed_base")
    if not passed_head or not passed_base:
        return False
    branch = str(record.get("branch") or record.get("headRefName") or "")
    base_ref = str(record.get("baseRefName") or local_base_branch(self.repo_root) or "HEAD")
    branch_tip = live_head if live_head is not None else branch_head_sha(self.repo_root, branch)
    return bool(branch) and (
        branch_tip == passed_head and resolve_ref_sha(self.repo_root, base_ref) == passed_base
    )


def _local_gate_finalize_merge(
    self,
    *,
    pr_key: str,
    record: dict[str, Any],
    entry: dict[str, Any],
    branch: str,
    base_ref: str,
    live_head: str,
    decision: dict[str, Any],
    recovered_head: str | None = None,
) -> bool:
    pr_number = int(pr_key)
    issue_number = int(record.get("issue_number") or pr_number)
    worktrees_dir = self._layout.worktrees
    if recovered_head is None:
        outcome = merge_branch_into_base(
            self.repo_root, base_ref, branch, worktrees_dir=worktrees_dir
        )
    else:
        outcome = LocalMergeOutcome(
            status="merged",
            fast_forward=True,
            merged_sha=recovered_head,
            detail=f"fast-forwarded {base_ref!r} to {recovered_head[:12]}",
        )
    if outcome.status == "deferred":
        entry["outcome"] = "deferred"
        entry["detail"] = outcome.detail
        self._local_gate_event(
            "local_merge_deferred",
            {
                "pr_number": pr_number,
                "issue_number": issue_number,
                "detail": outcome.detail,
                "retry": "merge_only",
            },
        )
        return True
    if outcome.status in ("conflict", "error"):
        self._local_gate_update(pr_key, {field: None for field in LOCAL_SUITE_PASSED_FIELDS})
    if outcome.status == "conflict":
        entry["outcome"] = "conflict"
        entry["conflicted_paths"] = list(outcome.conflicted_paths)
        entry["routed_to"] = self._local_route_merge_rework(
            pr_number,
            issue_number,
            record,
            decision,
            reason="merge_conflict",
            note=(
                f"Merging {branch!r} into the base branch {base_ref!r} "
                f"conflicted ({len(outcome.conflicted_paths)} path(s)). "
                "Merge the base into your branch and resolve the "
                "conflicts. The code changes are already approved; do not "
                "re-litigate the review."
            ),
        )
        return False
    if outcome.status == "error":
        entry["outcome"] = "error"
        entry["detail"] = outcome.detail
        self._local_merge_error_escalate(pr_number, issue_number, branch, outcome.detail)
        return False

    gate_head = record.get("local_suite_head")
    merged_sha = outcome.merged_sha or gate_head or live_head
    entry["outcome"] = "merged" if outcome.status == "merged" else "already_merged"
    entry["fast_forward"] = outcome.fast_forward
    entry["merged_sha"] = merged_sha
    worktree_path = worktree_for_branch(self.repo_root, branch)
    if worktree_path is not None and contains(worktrees_dir, worktree_path):
        remove_worktree(
            self.repo_root,
            worktree_path,
            force=True,
            branch=(branch if self.config.auto_merge.delete_branch else None),
        )
    remove_review_checkout(
        self.repo_root,
        pr_number,
        reviews_dir=self._layout.reviews_dir,
        **review_checkout_kwargs(
            self._layout.reviews_dir,
            self._layout.review_checkouts,
            self._layout.legacy_review_checkouts,
        ),
    )
    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        pr_state = state["prs"].get(pr_key, {})
        state["prs"][pr_key] = {
            **without_review_dispatch_claim(pr_state),
            "number": pr_number,
            "local": True,
            "status": "merged",
            "merged_at": _wf.utc_now(),
            "merged_sha": merged_sha,
            "merge_method": "ff" if outcome.fast_forward else "no-ff",
            "local_merge_conflict_rework_attempts": 0,
            "local_suite_failed_rework_attempts": 0,
            "local_suite_resync_count": 0,
            "local_suite_orphan_count": 0,
            "local_suite_infra_relaunch_count": 0,
            "local_merge_rework_reason": None,
            "local_gate_abort_streak": 0,
            "local_gate_abort_streak_patch_id": None,
            **{field: None for field in LOCAL_SUITE_PASSED_FIELDS},
        }
        issue_entry = state["issues"].get(str(issue_number), {})
        state["issues"][str(issue_number)] = _wf._merged_issue_fields(issue_entry, issue_number)
        state = self._record_event(
            state,
            "merge_succeeded",
            {
                "pr_number": pr_number,
                "issue_number": issue_number,
                "local": True,
                "fast_forward": outcome.fast_forward,
                "merged_sha": merged_sha,
                "detail": outcome.detail,
            },
        )
        self.write_gate.save_state(state)
    transition_result = self.write_gate.transition(
        self.gh, self.config.labels, issue_number, "merged"
    )
    if transition_result.outcome != TransitionOutcome.APPLIED:
        entry["label_error"] = {
            "edge": "merged",
            "outcome": transition_result.outcome.value,
        }
    try:
        self.gh.close_issue(issue_number)
    except Exception:
        entry["close_error"] = True
    return False

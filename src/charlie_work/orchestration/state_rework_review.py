from __future__ import annotations

from typing import Any

import charlie_work.workflow as _wf
from charlie_work.command_result import CommandResult
from charlie_work import rework_outcome as _rework_outcome


def _route_rework_candidate_to_review(
    self,
    issue_number: int,
    pr_number: int,
    reviewed_head_sha_before: str | None,
) -> tuple[bool, CommandResult]:
    _rework_outcome.apply_rework_worker_outcome(
        self.gh,
        repo_root=self.repo_root,
        worktrees_dir=self._layout.worktrees,
        sessions_dir=self._layout.sessions_dir,
        state_file=self.paths.state_file,
        write_gate=self.write_gate,
        issue_number=issue_number,
        pr_number=pr_number,
    )
    review_result = self.review(pr_number)
    routed = False
    routed_to_rework = bool(review_result.data.get("routed_to_rework"))
    closed_unmerged_converged = bool(review_result.data.get("closed_unmerged_converged"))
    escalation_deferred_live_worker = bool(
        review_result.data.get("escalation_deferred_live_worker")
    )
    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        pr_state = state["prs"].get(str(pr_number), {})
        entry = state["issues"].get(str(issue_number), {})
        decision_unchanged = pr_state.get("reviewed_head_sha") == reviewed_head_sha_before
        if (
            review_result.ok
            and not routed_to_rework
            and not closed_unmerged_converged
            and not escalation_deferred_live_worker
            and decision_unchanged
            and isinstance(entry, dict)
            and entry.get("status") == "rework_requested"
        ):
            state["issues"][str(issue_number)] = {**entry, "status": "reviewing"}
            routed = True
        state = _wf.append_event(
            state,
            "rework_already_pushed",
            {
                "issue_number": issue_number,
                "pr_number": pr_number,
                "review_ok": review_result.ok,
                "routed": routed,
            },
            state_path=self.paths.state_file,
        )
        _wf.save_state(self.paths.state_file, state)
    return routed, review_result


def _salvage_rework_stranded_commits(
    self,
    issue_number: int,
    pr_data: dict[str, Any],
    issue_entry: dict[str, Any],
) -> bool:
    live_head = pr_data.get("headRefOid")
    if not live_head:
        return False
    branch = issue_entry.get("branch_name") if isinstance(issue_entry, dict) else None
    if not branch:
        return False
    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        fresh_entry = state["issues"].get(str(issue_number), {})
        if not isinstance(fresh_entry, dict) or fresh_entry.get("status") != "rework_requested":
            return False
    wt_path = _wf.worktree_path_for_branch(self.repo_root, branch, self._layout.worktrees)
    result = _wf.salvage_push_stranded_commits(
        self.repo_root,
        branch,
        wt_path,
        base_ref=self.config.dispatch.base_ref,
        dry_run=self.write_gate.dry_run,
    )
    if not result.pushed:
        return False
    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        state = self.write_gate.append_event(
            state,
            "rework_stranded_commits_salvaged",
            {
                "issue_number": issue_number,
                "previous_status": "rework_requested",
                "new_status": "rework_requested",
                "reason": "death_loop_salvaged",
                "commit_count": result.commit_count,
                "old_remote_sha": result.old_remote_sha,
                "new_remote_sha": result.new_remote_sha,
            },
        )
        self.write_gate.save_state(state)
    return True


def _handle_stranded_closed_issue(
    self,
    pr: dict[str, Any],
    issue_number: int,
    issue: dict[str, Any],
) -> None:
    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        issues = state.setdefault("issues", {})
        issue_entry = issues.get(str(issue_number), {})
        issue_entry["stranded_skip_closed"] = True
        if issue_entry.get("status") != "closed":
            issue_entry["status"] = "closed"
        issues[str(issue_number)] = issue_entry
        state = self._record_event(
            state,
            "stranded_request_changes_skipped_issue_closed",
            {
                "pr_number": int(pr["number"]),
                "issue_number": issue_number,
                "head_sha": pr.get("headRefOid"),
            },
        )
        self.write_gate.save_state(state)
    self.write_gate.apply_issue_labels(
        self.gh,
        self.config.labels,
        issue_number,
        remove=sorted(_wf.label_names(issue) & self.config.labels.active),
        to_state="closed",
        pr_number=int(pr["number"]),
        cause="closed_unmerged",
    )

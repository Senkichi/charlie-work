from __future__ import annotations

from typing import Any

from charlie_work.local_lane import branch_diff
from charlie_work.orchestration.local_merge_gate import LOCAL_SUITE_CLAIM_FIELDS


def _local_finalize_landed(
    self,
    *,
    pr_key: str,
    record: dict[str, Any],
    entry: dict[str, Any],
    branch: str,
    base_ref: str,
    live_head: str,
    decision: dict[str, Any],
) -> bool:
    pr_number = int(pr_key)
    issue_number = int(record.get("issue_number") or pr_number)
    pid = record.get("local_suite_pid")
    killed: list[int] = []
    if isinstance(pid, int) and pid > 0:
        killed = self.write_gate.kill_process_tree(
            pid, record.get("local_suite_process_start_time")
        )
    self._local_gate_update(
        pr_key,
        {field: None for field in LOCAL_SUITE_CLAIM_FIELDS},
    )
    deferred = self._local_gate_finalize_merge(
        pr_key=pr_key,
        record={**record, **{field: None for field in LOCAL_SUITE_CLAIM_FIELDS}},
        entry=entry,
        branch=branch,
        base_ref=base_ref,
        live_head=live_head,
        decision=decision,
    )
    if entry.get("outcome") in ("merged", "already_merged"):
        self._local_gate_event(
            "local_review_skipped_landed",
            {
                "pr_number": pr_number,
                "issue_number": issue_number,
                "branch": branch,
                "base_ref": base_ref,
                "head_sha": live_head,
                "killed_pids": killed,
                "outcome": entry.get("outcome"),
                "merged_sha": entry.get("merged_sha"),
            },
        )
    return deferred


def _local_landed_or_closed_skip(
    self,
    *,
    pr_key: str,
    record: dict[str, Any],
    issue_number: int,
    issue_live: bool,
    branch: str,
    base_ref: str,
    head: str,
) -> dict[str, Any] | None:
    live_diff = branch_diff(self.repo_root, base_ref, branch)
    landed = live_diff == "" and not issue_live
    if landed and not self.config.auto_merge.enabled:
        return {"issue": issue_number, "reason": "landed_auto_merge_off"}
    if landed:
        entry: dict[str, Any] = {"issue": issue_number, "pr": int(pr_key)}
        self._local_finalize_landed(
            pr_key=pr_key,
            record=record,
            entry=entry,
            branch=branch,
            base_ref=base_ref,
            live_head=head,
            decision=self._review_decision(int(pr_key)),
        )
        return {
            "issue": issue_number,
            "reason": "landed",
            "outcome": entry.get("outcome"),
        }
    if not live_diff:
        issue_state = str(self.gh.issue_view(issue_number).get("state") or "")
        if issue_state.upper() == "CLOSED":
            self._local_gate_event(
                "local_review_skipped_issue_closed",
                {
                    "issue_number": issue_number,
                    "pr_number": int(pr_key),
                    "branch": branch,
                    "base_ref": base_ref,
                },
                level="warning",
            )
            return {"issue": issue_number, "reason": "issue_closed"}
    return None

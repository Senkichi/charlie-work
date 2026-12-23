from __future__ import annotations

from typing import Any


def _local_gate_attach_failed(
    self, pr_number: int, issue_number: int, entry: dict[str, Any], branch: str, reason: str
) -> bool:
    entry["outcome"] = "error"
    entry["detail"] = f"could not attach a worktree for {branch!r}"
    if reason != "new":
        detail = f"{entry['detail']} on a {reason} relaunch of the merge gate for pr-{pr_number}"
        self._local_merge_error_escalate(pr_number, issue_number, branch, detail)
    return False

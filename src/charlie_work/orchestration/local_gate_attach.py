"""Worktree-attach failure handling for a local merge-gate launch."""

from __future__ import annotations

from typing import Any


def _local_gate_attach_failed(
    self, pr_number: int, issue_number: int, entry: dict[str, Any], branch: str, reason: str
) -> bool:
    """A gate launch could not attach the branch worktree; nothing is in flight.

    A first launch (``reason="new"``) retries on the next pass. A relaunch has
    already cleared its claim, so a retry would hide the attach failure in an
    ordinary ``"new"`` launch: escalate instead.
    """
    entry["outcome"] = "error"
    entry["detail"] = f"could not attach a worktree for {branch!r}"
    if reason != "new":
        detail = f"{entry['detail']} on a {reason} relaunch of the merge gate for pr-{pr_number}"
        self._local_merge_error_escalate(pr_number, issue_number, branch, detail)
    return False

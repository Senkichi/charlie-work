from __future__ import annotations

from pathlib import Path
from typing import Any

import charlie_work.workflow as _wf
from charlie_work.command_result import CommandResult


def _record_event(
    self,
    state: dict[str, Any],
    kind: str,
    payload: dict[str, Any],
    *,
    level: str | None = None,
) -> dict[str, Any]:
    return self.write_gate.record_event(state, kind, payload, level=level)


def _resolve(self, value: str) -> Path:
    return self.repo_root / value


def merge_check(self, pr_number: int) -> CommandResult:
    pr = self.gh.pr_view(pr_number)
    if not isinstance(pr, dict) or not pr:
        return CommandResult(
            False,
            f"PR #{pr_number}: cannot read PR from GitHub — refusing to authorize",
            {"pr": pr_number, "authorized": False, "reason": "pr_unreadable"},
        )
    if str(pr.get("state", "")).upper() == "MERGED":
        return CommandResult(
            False,
            f"PR #{pr_number} is already merged — nothing to authorize",
            {"pr": pr_number, "authorized": False, "reason": "already_merged"},
        )

    live_head_sha = pr.get("headRefOid")
    decision = self._review_decision(pr_number)
    decision_value = decision.get("decision")
    reviewed_head_sha = decision.get("reviewed_head_sha")
    base = {
        "pr": pr_number,
        "decision": decision_value,
        "reviewed_head_sha": reviewed_head_sha,
        "live_head_sha": live_head_sha,
    }

    if not live_head_sha:
        return CommandResult(
            False,
            f"PR #{pr_number}: no live head sha — refusing to authorize",
            {**base, "authorized": False, "reason": "no_live_head"},
        )
    if _wf._authorized_override_matches(decision, live_head_sha):
        override = decision["authorized_override"]
        return CommandResult(
            True,
            f"PR #{pr_number}: authorized by operator override at head "
            f"{live_head_sha} (by {override.get('by') or 'unknown'})",
            {
                **base,
                "authorized": True,
                "reason": "authorized_override",
                "authorized_by": override.get("by"),
                "authorized_at": override.get("authorized_at"),
                "authorized_sha": override.get("authorized_sha"),
            },
        )
    if decision_value == "missing":
        return CommandResult(
            False,
            f"PR #{pr_number}: no readable review-decision.json — not authorized",
            {**base, "authorized": False, "reason": "no_decision"},
        )
    if decision_value != "approved":
        return CommandResult(
            False,
            f"PR #{pr_number}: recorded decision is {decision_value!r}, not 'approved'",
            {**base, "authorized": False, "reason": "not_approved"},
        )
    if reviewed_head_sha != live_head_sha:
        return CommandResult(
            False,
            (
                f"PR #{pr_number}: approved at {reviewed_head_sha} but head is now "
                f"{live_head_sha} — re-review required"
            ),
            {**base, "authorized": False, "reason": "head_moved"},
        )
    return CommandResult(
        True,
        f"PR #{pr_number}: approved at current head {live_head_sha}",
        {**base, "authorized": True, "reason": "approved_at_head"},
    )


def _record_review_or_error(
    self,
    review_result: CommandResult,
    errors: list[dict[str, Any]],
    reviews: list[dict[str, Any]],
) -> bool:
    if review_result.data.get("checks_unavailable"):
        errors.append({"pr": review_result.data.get("pr"), "error": review_result.message})
        return True
    reviews.append(review_result.data)
    return False


def _record_merge_or_error(
    self,
    merge_result: CommandResult,
    errors: list[dict[str, Any]],
    merges: list[dict[str, Any]],
) -> None:
    if (
        merge_result.data.get("checks_unavailable")
        or merge_result.data.get("merge_hold_check_unavailable")
        or merge_result.data.get("human_block_check_unavailable")
    ):
        errors.append({"pr": merge_result.data.get("pr"), "error": merge_result.message})
    else:
        merges.append(merge_result.data)

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .escalation import _escalate_issue
from .state import SINK_STATUSES

if TYPE_CHECKING:
    from .write_gate import WriteGate

EMPTY_DIFF_ESCALATION_REASON = "empty_diff_zero_file"
"""``escalation_reason`` the route stamps; the sweep's skip branch keys on it."""

EMPTY_DIFF_ROUTED_HEAD_FIELD = "empty_diff_operator_queued_head_sha"
"""PR-record field holding the packet head the route fired for."""


@dataclass(frozen=True)
class EmptyDiffSkip:
    pr_number: int
    issue_number: int | None
    packet_head_sha: str | None


@dataclass(frozen=True)
class EmptyDiffRouteOutcome:
    state: dict[str, Any]
    routed_prs: tuple[int, ...]
    label_edges: tuple[tuple[int, int], ...]


def route_empty_diff_prs(
    state: dict[str, Any],
    skips: Iterable[EmptyDiffSkip],
    *,
    write_gate: WriteGate,
) -> EmptyDiffRouteOutcome:
    state.setdefault("issues", {})
    state.setdefault("prs", {})
    routed_prs: list[int] = []
    label_edges: list[tuple[int, int]] = []
    for skip in skips:
        pr_number = skip.pr_number
        pr_state = state["prs"].get(str(pr_number), {})
        issue_num = pr_state.get("issue_number") or skip.issue_number
        issue_state = state["issues"].get(str(issue_num), {}) if issue_num is not None else {}
        if pr_state.get("status") in SINK_STATUSES or issue_state.get("status") in SINK_STATUSES:
            continue
        if skip.packet_head_sha and (
            pr_state.get(EMPTY_DIFF_ROUTED_HEAD_FIELD) == skip.packet_head_sha
        ):
            continue
        state = _escalate_issue(
            state,
            issue_num,
            reason=EMPTY_DIFF_ESCALATION_REASON,
            reason_class="mechanical",
            pr_number=pr_number,
        )
        if skip.packet_head_sha:
            state["prs"][str(pr_number)] = {
                **state["prs"].get(str(pr_number), {}),
                "number": pr_number,
                EMPTY_DIFF_ROUTED_HEAD_FIELD: skip.packet_head_sha,
            }
        state = write_gate.append_event(
            state,
            "review_dispatch_escalated",
            {
                "pr_number": pr_number,
                "issue_number": issue_num,
                "attempt_count": int(pr_state.get("review_dispatch_attempt_count", 0)),
                "reason": EMPTY_DIFF_ESCALATION_REASON,
                "packet_head_sha": skip.packet_head_sha,
            },
        )
        if issue_num is not None:
            label_edges.append((int(pr_number), int(issue_num)))
        routed_prs.append(int(pr_number))
    return EmptyDiffRouteOutcome(
        state=state,
        routed_prs=tuple(routed_prs),
        label_edges=tuple(label_edges),
    )

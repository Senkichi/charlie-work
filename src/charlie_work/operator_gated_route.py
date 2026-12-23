from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .escalation import _escalate_issue, _escalation_edge, _record_issue_label_error
from .github import label_names
from .labels import TransitionOutcome
from .state import SINK_STATUSES, load_state, state_lock

if TYPE_CHECKING:
    from .config import DispatchConfig, LabelConfig, OrchestratorConfig
    from .github import GitHubLike
    from .janitor import JanitorVerdict
    from .write_gate import WriteGate

OPERATOR_GATED_ESCALATION_REASON = "operator_gated_check_failed"
"""``escalation_reason`` the route stamps and the ``review_dispatch_escalated`` reason."""


@dataclass(frozen=True)
class OperatorGatedRouteOutcome:
    routed: bool
    label_error: dict[str, Any] | None = None


def is_operator_gated_failure(
    dispatch: DispatchConfig,
    failed_checks: Iterable[str],
    issue_labels: Collection[str] | None,
) -> bool:
    gated = set(dispatch.operator_gated_checks)
    failed = set(failed_checks)
    if not gated or not failed or not failed <= gated or issue_labels is None:
        return False
    return bool(set(dispatch.human_merge_labels) & set(issue_labels))


def route_operator_gated_pr(
    *,
    state_file: Path,
    write_gate: WriteGate,
    gh: GitHubLike,
    labels: LabelConfig,
    pr_number: int,
    issue_number: int,
    failed_checks: Iterable[str],
    head_sha: str | None,
) -> OperatorGatedRouteOutcome:
    failed = list(failed_checks)
    with state_lock(state_file):
        state = load_state(state_file)
        state.setdefault("issues", {})
        state.setdefault("prs", {})
        pr_state = state["prs"].get(str(pr_number), {})
        issue_state = state["issues"].get(str(issue_number), {})
        if pr_state.get("status") in SINK_STATUSES or issue_state.get("status") in SINK_STATUSES:
            return OperatorGatedRouteOutcome(routed=False)
        state = _escalate_issue(
            state,
            issue_number,
            reason=OPERATOR_GATED_ESCALATION_REASON,
            reason_class="mechanical",
            pr_number=pr_number,
        )
        state = write_gate.append_event(
            state,
            "review_dispatch_escalated",
            {
                "pr_number": pr_number,
                "issue_number": issue_number,
                "attempt_count": int(pr_state.get("review_dispatch_attempt_count", 0)),
                "reason": OPERATOR_GATED_ESCALATION_REASON,
                "failed_required_checks": failed,
                "head_sha": head_sha,
            },
        )
        write_gate.save_state(state)

    edge = _escalation_edge("escalated", "mechanical")
    result = write_gate.transition(
        gh,
        labels,
        issue_number,
        edge,
        pr_number=pr_number,
        cause=OPERATOR_GATED_ESCALATION_REASON,
    )
    if result.outcome == TransitionOutcome.APPLIED:
        return OperatorGatedRouteOutcome(routed=True)
    _record_issue_label_error(state_file, write_gate, issue_number, edge, result)
    return OperatorGatedRouteOutcome(
        routed=True,
        label_error={
            "edge": edge,
            "outcome": result.outcome.value,
            "add_failures": result.add_failures,
            "remove_failures": result.remove_failures,
        },
    )


@dataclass(frozen=True)
class OperatorGatedReviewExit:
    message: str
    data: dict[str, Any]


def park_operator_gated_review(
    *,
    config: OrchestratorConfig,
    state_file: Path,
    write_gate: WriteGate,
    gh: GitHubLike,
    pr: dict[str, Any],
    pr_number: int,
    issue: Any,
    issue_number: int | None,
    verdict: JanitorVerdict,
) -> OperatorGatedReviewExit | None:
    if issue_number is None or not verdict.is_check_failure_block:
        return None
    issue_labels = label_names(issue) if isinstance(issue, dict) and "labels" in issue else None
    if not is_operator_gated_failure(
        config.dispatch, verdict.failed_required_checks, issue_labels
    ):
        return None
    routed = route_operator_gated_pr(
        state_file=state_file,
        write_gate=write_gate,
        gh=gh,
        labels=config.labels,
        pr_number=pr_number,
        issue_number=issue_number,
        failed_checks=verdict.failed_required_checks,
        head_sha=pr.get("headRefOid"),
    )
    checks = ", ".join(verdict.failed_required_checks)
    outcome = "issue parked on the operator queue" if routed.routed else "already escalated"
    return OperatorGatedReviewExit(
        message=f"PR #{pr_number} held by operator-gated check(s) {checks}; {outcome}",
        data={
            "pr": pr_number,
            "issue": issue_number,
            "operator_gated": True,
            "escalated": routed.routed,
            "label_error": routed.label_error,
            "checks_unavailable": False,
        },
    )

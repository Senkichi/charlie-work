from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .checks import _CheckClassification, _classify_check_run, summarize_checks
from .collect_only_gate import COLLECT_ONLY_GATE_CHECK_NAME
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

COLLECT_GATE_EXEMPTION_NEEDED_ESCALATION_REASON = "collect_gate_exemption_needed"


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


def is_collect_gate_exemption_needed(
    labels: LabelConfig,
    failed_checks: Iterable[str],
    issue: Any,
    pr: Any,
) -> bool:
    exempt_label = labels.collect_gate_exempt
    if not exempt_label or set(failed_checks) != {COLLECT_ONLY_GATE_CHECK_NAME}:
        return False
    if not isinstance(issue, dict) or "body" not in issue:
        return False
    body = issue.get("body")
    if not isinstance(body, str):
        return False
    if not isinstance(pr, dict) or "labels" not in pr:
        return False
    return exempt_label in body and exempt_label not in label_names(pr)


class CollectGateExemptionRouteDecision(Enum):
    NOT_APPLICABLE = "not_applicable"
    WAIT = "wait"
    PARK = "park"
    EXISTING_PATH = "existing_path"


def decide_collect_gate_exemption_route(
    *,
    labels: LabelConfig,
    required_checks: Iterable[str],
    failed_checks: Iterable[str],
    missing_required_checks: Iterable[str],
    has_other_janitor_failures: bool,
    checks: list[dict[str, Any]] | None,
    issue: Any,
    pr: Any,
) -> CollectGateExemptionRouteDecision:
    failed = tuple(failed_checks)
    if not is_collect_gate_exemption_needed(labels, failed, issue, pr):
        return CollectGateExemptionRouteDecision.NOT_APPLICABLE
    if has_other_janitor_failures:
        return CollectGateExemptionRouteDecision.EXISTING_PATH
    required = tuple(required_checks)
    summary = summarize_checks(checks, required)
    others_passed = all(
        name in summary.passed for name in required if name != COLLECT_ONLY_GATE_CHECK_NAME
    )
    if others_passed:
        return CollectGateExemptionRouteDecision.PARK
    active_run = any(
        _classify_check_run(check) in {_CheckClassification.PENDING, _CheckClassification.EMPTY}
        for check in checks or ()
    )
    if active_run and (tuple(missing_required_checks) or summary.pending):
        return CollectGateExemptionRouteDecision.WAIT
    return CollectGateExemptionRouteDecision.EXISTING_PATH


def route_collect_gate_exemption_needed_pr(
    *,
    state_file: Path,
    write_gate: WriteGate,
    gh: GitHubLike,
    labels: LabelConfig,
    pr_number: int,
    issue_number: int,
    failed_checks: Iterable[str],
    head_sha: str | None,
    issue: Any,
    pr: Any,
) -> OperatorGatedRouteOutcome | None:
    failed = tuple(failed_checks)
    if not is_collect_gate_exemption_needed(labels, failed, issue, pr):
        return None
    return route_operator_gated_pr(
        state_file=state_file,
        write_gate=write_gate,
        gh=gh,
        labels=labels,
        pr_number=pr_number,
        issue_number=issue_number,
        failed_checks=failed,
        head_sha=head_sha,
        escalation_reason=COLLECT_GATE_EXEMPTION_NEEDED_ESCALATION_REASON,
    )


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
    escalation_reason: str = OPERATOR_GATED_ESCALATION_REASON,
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
            reason=escalation_reason,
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
                "reason": escalation_reason,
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
        cause=escalation_reason,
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
    checks: list[dict[str, Any]] | None = None,
) -> OperatorGatedReviewExit | None:
    if issue_number is None:
        return None
    issue_labels = label_names(issue) if isinstance(issue, dict) and "labels" in issue else None
    operator_gated = verdict.is_check_failure_block and is_operator_gated_failure(
        config.dispatch, verdict.failed_required_checks, issue_labels
    )
    collect_gate_exemption_needed = False
    if operator_gated:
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
    else:
        decision = decide_collect_gate_exemption_route(
            labels=config.labels,
            required_checks=config.auto_merge.required_checks,
            failed_checks=verdict.failed_required_checks,
            missing_required_checks=verdict.missing_required_checks,
            has_other_janitor_failures=(verdict.has_failures_besides_missing_checks),
            checks=checks,
            issue=issue,
            pr=pr,
        )
        if decision is CollectGateExemptionRouteDecision.WAIT:
            return OperatorGatedReviewExit(
                message=(
                    f"PR #{pr_number} waits for required checks to settle before "
                    f"parking for operator-applied label {config.labels.collect_gate_exempt}"
                ),
                data={
                    "pr": pr_number,
                    "issue": issue_number,
                    "operator_gated": False,
                    "collect_gate_exemption_needed": True,
                    "collect_gate_exemption_wait": True,
                    "escalated": False,
                    "label_error": None,
                    "checks_unavailable": checks is None,
                },
            )
        if decision is not CollectGateExemptionRouteDecision.PARK:
            return None
        collect_routed = route_collect_gate_exemption_needed_pr(
            state_file=state_file,
            write_gate=write_gate,
            gh=gh,
            labels=config.labels,
            pr_number=pr_number,
            issue_number=issue_number,
            failed_checks=verdict.failed_required_checks,
            head_sha=pr.get("headRefOid"),
            issue=issue,
            pr=pr,
        )
        if collect_routed is None:
            return None
        collect_gate_exemption_needed = True
        routed = collect_routed
    failed_names = ", ".join(verdict.failed_required_checks)
    outcome = "issue parked on the operator queue" if routed.routed else "already escalated"
    if collect_gate_exemption_needed:
        message = (
            f"PR #{pr_number} waits for operator-applied label "
            f"{config.labels.collect_gate_exempt}; {outcome}"
        )
    else:
        message = f"PR #{pr_number} held by operator-gated check(s) {failed_names}; {outcome}"
    return OperatorGatedReviewExit(
        message=message,
        data={
            "pr": pr_number,
            "issue": issue_number,
            "operator_gated": True,
            "collect_gate_exemption_needed": collect_gate_exemption_needed,
            "collect_gate_exemption_wait": False,
            "escalated": routed.routed,
            "label_error": routed.label_error,
            "checks_unavailable": False,
        },
    )

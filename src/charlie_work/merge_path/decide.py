from __future__ import annotations

from dataclasses import asdict, replace
from types import MappingProxyType
from typing import Any, Mapping

from .model import (
    MERGEQUEUE_WEDGED_REVOKE,
    Accounting,
    AccountingFacts,
    Admission,
    AdmissionFacts,
    BranchFacts,
    BranchGate,
    BranchStop,
    EffectResults,
    EventSpec,
    FactNotGathered,
    GateInputs,
    Hold,
    HoldFacts,
    MergePlan,
    PlanKind,
    Readiness,
    ReadinessFacts,
    StageKind,
    SyncOutcome,
    Unavailable,
    VerdictFact,
)
from .mergequeue import (
    is_already_in_mergequeue,
    merge_entry,
    merge_hold_read_needed,
    mergequeue_re_add_pending,
    mergequeue_stamp_needs_now,
    requeue_accounting,
    requeue_gate,
)
from .alarm_text import alarm_warning
from .human_block import human_block_gate
from .readiness_gates import decide_revert, deescalates
from .rules import (
    CHECK_ROUTE_EXCLUDED_STATUSES,
    CONFLICT_REWORK_IN_FLIGHT_STATUSES,
    CONFLICT_ROUTE_EXCLUDED_STATUSES,
    is_pending_only,
    readiness_no_ci_stall,
)

_SYNC_STRATEGIES = frozenset({"front_of_train", "broadcast"})
_CARRY_FORWARD_FROM_REVOKE = "stale_head_pending_carry_forward"
_SELF_REVOKE_REASONS = frozenset({_CARRY_FORWARD_FROM_REVOKE, MERGEQUEUE_WEDGED_REVOKE})
SYNC_STRATEGIES = _SYNC_STRATEGIES


def is_head_moved(verdict: VerdictFact, live_head_sha: str | None) -> bool:
    reviewed = verdict.reviewed_head_sha
    return reviewed is None or live_head_sha != reviewed


def needs_carry_forward(verdict: VerdictFact, live_head_sha: str | None) -> bool:
    return verdict.approved and is_head_moved(verdict, live_head_sha) and bool(live_head_sha)


def decide_admission(
    f: AdmissionFacts,
    *,
    observed_carry_forward: bool = False,
    preview_unknown_live_head_proceeds: bool = False,
) -> Admission:
    persisted = f.persisted
    if persisted is not None and persisted.status == "merged":
        return Admission(kind=PlanKind.SKIP)
    if not f.pr_found:
        return Admission(kind=PlanKind.NOT_FOUND)

    label = f.config.mergequeue_label
    prior_status = persisted.status if persisted is not None else None
    reverted = bool(label and prior_status == "mergequeue" and label not in f.live_labels)
    revoked_reason = persisted.mergequeue_revoked_reason if persisted is not None else None
    self_revoked = bool(reverted and revoked_reason in _SELF_REVOKE_REASONS)
    base = Admission(
        kind=StageKind.PROCEED,
        approved=f.verdict.approved,
        mergequeue_label_reverted=reverted,
        self_revoked_stale_head=self_revoked,
        mergequeue_revoked_reason=revoked_reason,
    )
    if not f.verdict.approved:
        return base

    head_moved = is_head_moved(f.verdict, f.live_head_sha)
    base = replace(base, head_moved=head_moved)
    if not head_moved or observed_carry_forward:
        return base

    if f.live_head_sha:
        if f.carry_forward is None:
            raise FactNotGathered("carry_forward is needed: approved, head moved, live head known")
        if f.carry_forward:
            return replace(base, carry_forward_needed=True)
    elif preview_unknown_live_head_proceeds:
        return base

    escalated = f.pr_escalated or f.issue_escalated
    dispatch_enabled = f.config.review_dispatch_enabled
    return replace(
        base,
        kind=PlanKind.REQUEST_REWORK,
        escalated=escalated,
        stamp_reviewing=not escalated and dispatch_enabled,
        transition_review_started=not escalated
        and f.issue_number is not None
        and dispatch_enabled,
        record_head_moved=not escalated,
    )


def branch_precheck(f: BranchFacts) -> tuple[BranchGate | None, bool, bool]:
    adm = f.admission
    strategy = f.config.update_branch_strategy
    sync_failed = False
    merge_conflict = False

    if f.conflict_cap_stop:
        return (
            BranchGate(
                kind=PlanKind.HOLD,
                admission=adm,
                stop=BranchStop.CONFLICT_CAP_EXCEEDED,
                merge_conflict=f.merge_conflict,
            ),
            f.merge_conflict,
            False,
        )

    if f.merge_conflict:
        if f.issue_status in CONFLICT_REWORK_IN_FLIGHT_STATUSES:
            return (
                BranchGate(
                    kind=PlanKind.WAIT,
                    admission=adm,
                    stop=BranchStop.CONFLICT_IN_FLIGHT,
                    merge_conflict=True,
                ),
                True,
                False,
            )
        if f.issue_status == "blocked":
            return (
                BranchGate(
                    kind=PlanKind.HOLD,
                    admission=adm,
                    stop=BranchStop.CONFLICT_BLOCKED,
                    merge_conflict=True,
                ),
                True,
                False,
            )
        merge_conflict = True
        sync_failed = True

    if strategy == "front_of_train":
        head_param = f.train_head_param
        if head_param is not None:
            if head_param != f.pr_number:
                return _not_train_head(adm, merge_conflict), merge_conflict, sync_failed
        elif isinstance(f.train_head, Unavailable):
            sync_failed = True
        elif f.train_head is not None and f.train_head != f.pr_number:
            return _not_train_head(adm, merge_conflict), merge_conflict, sync_failed
    return None, merge_conflict, sync_failed


def decide_branch(f: BranchFacts, sync: SyncOutcome | None = None) -> BranchGate:
    adm = f.admission
    if not adm.approved:
        return BranchGate(kind=StageKind.PROCEED, admission=adm)

    cfg = f.config
    strategy = cfg.update_branch_strategy
    stop, merge_conflict, sync_failed = branch_precheck(f)
    if stop is not None:
        return stop

    already_in_mergequeue = is_already_in_mergequeue(f.persisted, adm)

    gated = False
    if not sync_failed and strategy != "off":
        if f.base_currency_gated is None:
            raise FactNotGathered("base_currency_gated is needed: strategy is not 'off'")
        gated = f.base_currency_gated

    if sync is SyncOutcome.FAILED:
        sync_failed = True

    if sync is None and not sync_failed and gated and strategy in _SYNC_STRATEGIES:
        if not already_in_mergequeue:
            if f.should_update_branch is None:
                raise FactNotGathered("should_update_branch is needed before a branch sync")
            if f.should_update_branch:
                return BranchGate(
                    kind=StageKind.PROCEED,
                    admission=adm,
                    merge_conflict=merge_conflict,
                    sync_failed=False,
                    request_sync=True,
                    already_in_mergequeue=False,
                )

    if not sync_failed and gated:
        if not f.base_current_read:
            raise FactNotGathered("base_current is needed: the base-currency gate applies")
        if f.base_current is not True:
            reason = "compare_unavailable" if f.base_current is None else "base_stale"
            return BranchGate(
                kind=PlanKind.WAIT,
                admission=adm,
                stop=BranchStop.STALE_BASE,
                merge_conflict=merge_conflict,
                sync_failed=False,
                already_in_mergequeue=already_in_mergequeue,
                stale_base_reason=reason,
            )

    return BranchGate(
        kind=StageKind.PROCEED,
        admission=adm,
        merge_conflict=merge_conflict,
        sync_failed=sync_failed,
        already_in_mergequeue=already_in_mergequeue,
    )


def _not_train_head(adm: Admission, merge_conflict: bool) -> BranchGate:
    return BranchGate(
        kind=PlanKind.WAIT,
        admission=adm,
        stop=BranchStop.NOT_TRAIN_HEAD,
        merge_conflict=merge_conflict,
    )


def decide_readiness(f: ReadinessFacts) -> Readiness:
    branch = f.branch
    approved = branch.admission.approved
    cfg = f.config
    summary = f.checks
    sync_failed = branch.sync_failed

    verdict = decide_revert(
        approved=approved,
        sync_failed=sync_failed,
        revert=f.revert,
        issue_number=f.issue_number,
        issue_status=f.issue_status,
    )
    sync_failed = verdict.sync_failed
    detected = verdict.detected
    undetermined = verdict.undetermined
    route_revert = verdict.route

    pending_only = is_pending_only(summary)
    stall_window = (
        not f.checks_unavailable
        and approved
        and not sync_failed
        and not summary.ready
        and not pending_only
        and f.issue_number is not None
        and readiness_no_ci_stall(
            check_names_seen=f.check_names_seen,
            updated_at=f.pr_updated_at,
            now=f.now,
            required_checks=cfg.required_checks,
            minutes=cfg.readiness_no_ci_minutes,
        )
    )
    stall = stall_window and f.issue_status not in CHECK_ROUTE_EXCLUDED_STATUSES

    infra_eligible = not (
        (not approved and cfg.require_approved_review)
        or sync_failed
        or f.issue_number is None
        or f.is_draft
        or not summary.infra_failed
        or summary.failed
        or summary.missing
        or summary.unavailable
        or summary.infra_blocked
        or f.pr_escalated
        or f.issue_escalated
    )

    kind: PlanKind | StageKind = StageKind.PROCEED
    if stall:
        kind = PlanKind.REQUEST_REWORK
    elif infra_eligible:
        kind = PlanKind.RERUN_OR_ESCALATE

    deescalate = deescalates(
        cfg,
        f.issue_number,
        f.human_merge_hold,
        f.human_merge_check_unavailable,
        f.issue_status,
        f.issue_reason_class,
    )
    gate = GateInputs(
        summary_ready=summary.ready,
        approved=approved,
        require_approved_review=cfg.require_approved_review,
        sync_failed=sync_failed,
    )
    return Readiness(
        kind=kind,
        gate=gate,
        branch=branch,
        issue_number=f.issue_number,
        summary=summary,
        checks_unavailable=f.checks_unavailable,
        pending_only=pending_only,
        cross_pr_revert_detected=detected,
        cross_pr_revert_undetermined=undetermined,
        cross_pr_revert_reason=f.revert_reason,
        route_cross_pr_revert=route_revert,
        readiness_stall=stall,
        infra_eligible=infra_eligible,
        deescalate=deescalate,
        human_merge_hold=f.human_merge_hold,
        human_merge_check_unavailable=f.human_merge_check_unavailable,
        containment_warnings=f.containment_warnings,
    )


def decide_merge(readiness: Readiness, holds: HoldFacts) -> MergePlan:
    cfg = holds.config
    gate = readiness.gate
    can_merge = gate.can_merge
    adm = readiness.branch.admission
    summary = readiness.summary
    human_hold = readiness.human_merge_hold
    human_unavailable = readiness.human_merge_check_unavailable

    escalated_merge_hold, enter = merge_entry(readiness, holds)
    should_merge = holds.should_merge
    label = cfg.mergequeue_label
    read_merge_hold = merge_hold_read_needed(readiness, holds)
    if read_merge_hold and holds.merge_hold is None and not holds.merge_hold_unavailable:
        raise FactNotGathered("merge_hold is needed: a mergequeue hand-off is possible")
    merge_hold = read_merge_hold and holds.merge_hold is True
    merge_hold_unavailable = read_merge_hold and holds.merge_hold_unavailable
    human_block = human_block_gate(enter, holds)

    re_add_pending = mergequeue_re_add_pending(readiness, holds)
    requeue = requeue_gate(readiness, holds, re_add_pending=re_add_pending)
    requeue_capped = requeue.capped
    requeue_rework = requeue.rework

    action_hand_off = re_add_pending and not requeue_capped
    action_merge = enter and not label and not human_block.held
    action_human_merge = human_hold and can_merge and should_merge and not escalated_merge_hold

    threshold = cfg.failed_attempt_alarm
    debounced = False
    if threshold > 0 and not can_merge:
        prior = int(holds.persisted.failed_attempts) if holds.persisted is not None else 0
        debounced = prior + 1 >= threshold
    issue_bound = readiness.issue_number is not None
    approved = gate.approved
    merge_conflict = readiness.branch.merge_conflict

    conflict_rework = (
        merge_conflict
        and approved
        and not can_merge
        and not readiness.pending_only
        and issue_bound
        and holds.issue_status not in CONFLICT_ROUTE_EXCLUDED_STATUSES
        and debounced
    )
    check_failure_rework = (
        not merge_conflict
        and not readiness.cross_pr_revert_detected
        and approved
        and not can_merge
        and bool(summary.failed)
        and issue_bound
        and holds.issue_status not in CHECK_ROUTE_EXCLUDED_STATUSES
        and debounced
    )
    if (conflict_rework or check_failure_rework) and (
        action_merge or action_hand_off or action_human_merge
    ):
        raise AssertionError("rework routes and merge/hand-off actions are exclusive")

    held: set[Hold] = set()
    if escalated_merge_hold:
        held.add(Hold.ESCALATED)
    if human_hold:
        held.add(Hold.HUMAN_MERGE)
    if human_unavailable:
        held.add(Hold.HUMAN_MERGE_UNAVAILABLE)
    if merge_hold:
        held.add(Hold.MERGE_HOLD)
    if merge_hold_unavailable:
        held.add(Hold.MERGE_HOLD_UNAVAILABLE)
    if readiness.cross_pr_revert_undetermined:
        held.add(Hold.REVERT_UNDETERMINED)
    if readiness.checks_unavailable:
        held.add(Hold.CHECKS_UNAVAILABLE)
    if requeue_capped:
        held.add(Hold.REQUEUE_CAPPED)
    held |= human_block.holds

    kind: PlanKind
    if readiness.kind is not StageKind.PROCEED:
        kind = PlanKind(readiness.kind)
    elif action_merge:
        kind = PlanKind.MERGE
    elif action_hand_off:
        kind = PlanKind.HAND_OFF
    elif action_human_merge:
        kind = PlanKind.ESCALATE
    elif conflict_rework or check_failure_rework or requeue_rework:
        kind = PlanKind.REQUEST_REWORK
    elif held:
        kind = PlanKind.HOLD
    else:
        kind = PlanKind.NONE

    return MergePlan(
        kind=kind,
        readiness=readiness,
        escalated_merge_hold=escalated_merge_hold,
        should_merge=should_merge,
        action_merge=action_merge,
        action_hand_off=action_hand_off,
        action_human_merge=action_human_merge,
        read_merge_hold=read_merge_hold,
        merge_hold=merge_hold,
        merge_hold_unavailable=merge_hold_unavailable,
        read_human_block=human_block.read_needed,
        human_block=human_block.blocked,
        human_block_unavailable=human_block.unavailable,
        human_block_source=human_block.source,
        reset_failed_attempts_on_hand_off=not adm.mergequeue_label_reverted,
        holds=frozenset(held),
        conflict_rework=conflict_rework,
        check_failure_rework=check_failure_rework,
        mergequeue_requeues=requeue.requeues,
        mergequeue_requeue_capped=requeue_capped,
        requeue_rework=requeue_rework,
    )


def _frozen(data: Mapping[str, Any]) -> Mapping[str, Any]:
    return MappingProxyType(dict(data))


def decide_accounting(
    plan: MergePlan, results: EffectResults, facts: AccountingFacts
) -> Accounting:
    readiness = plan.readiness
    gate = readiness.gate
    adm = readiness.branch.admission
    cfg = facts.config
    summary = readiness.summary
    can_merge = gate.can_merge
    approved = gate.approved
    issue_number = facts.issue_number
    merged = bool(results.merge_output)

    handoff_failed = bool(cfg.mergequeue_label and results.mergequeue_label_applied is False) or (
        adm.mergequeue_label_reverted and can_merge and not adm.self_revoked_stale_head
    )

    attempts = 0
    alarm = False
    warning: str | None = None
    events: list[EventSpec] = []
    threshold = cfg.failed_attempt_alarm
    counts = (approved and not can_merge and not readiness.pending_only) or handoff_failed
    if not facts.deadline_spent and counts:
        attempts = int(facts.locked.failed_attempts) + 1
        if threshold > 0:
            attempts = min(attempts, threshold + 1)
        alarm = threshold > 0 and attempts == threshold
        if alarm:
            warning = alarm_warning(readiness, results, facts, attempts, handoff_failed)
            events.append(
                EventSpec(
                    "merge_failed_attempt_alarm",
                    _frozen(
                        {
                            "pr_number": facts.pr_number,
                            "issue_number": issue_number,
                            "attempts": attempts,
                            "threshold": threshold,
                            "checks_summary": asdict(summary),
                            "mergeable": facts.mergeable,
                            "merge_state_status": facts.merge_state_status,
                            "message": warning,
                        }
                    ),
                )
            )
    elif not (can_merge and not facts.deadline_spent):
        attempts = int(facts.locked.failed_attempts)

    merge_alert_ok = (
        approved
        and can_merge
        and results.merge_output is None
        and not handoff_failed
        and not plan.merge_hold_unavailable
        and not plan.human_block_unavailable
        and not readiness.human_merge_hold
        and not readiness.human_merge_check_unavailable
    )

    status = "merged" if merged else facts.locked.status
    since: str | None = None
    head_sha: str | None = None
    if status == "mergequeue" and facts.live_head_sha:
        if mergequeue_stamp_needs_now(facts.locked, merged, facts.live_head_sha):
            since, head_sha = facts.now_iso, facts.live_head_sha
        else:
            since, head_sha = facts.locked.mergequeue_since, facts.locked.mergequeue_head_sha

    re_add_wanted = (
        plan.action_hand_off
        or results.mergequeue_label_applied is not None
        or plan.mergequeue_requeue_capped
    )
    delta = requeue_accounting(adm, can_merge, facts, re_add_wanted=re_add_wanted)
    requeues = delta.requeues
    requeues_head = delta.head_sha
    if delta.capped_payload is not None:
        events.append(EventSpec("mergequeue_requeue_capped", _frozen(delta.capped_payload)))

    events.append(
        EventSpec(
            "merge_ready",
            _frozen(
                {
                    "pr_number": facts.pr_number,
                    "can_merge": can_merge,
                    "merged": merged,
                    "merge_hold": plan.merge_hold,
                    "merge_hold_check_unavailable": plan.merge_hold_unavailable,
                    "human_block": plan.human_block,
                    "human_block_check_unavailable": plan.human_block_unavailable,
                    "human_block_source": plan.human_block_source,
                    "human_merge_hold": readiness.human_merge_hold,
                    "human_merge_check_unavailable": readiness.human_merge_check_unavailable,
                    "cancel_superseded_runs_results": results.cancel_results,
                    "mergequeue_label_applied": results.mergequeue_label_applied,
                    **gate.as_payload(),
                }
            ),
        )
    )
    if merged:
        events.append(
            EventSpec(
                "merge_succeeded",
                _frozen(
                    {
                        "pr_number": facts.pr_number,
                        "issue_number": issue_number,
                        "actor": "fleet",
                        "merge_method": cfg.merge_strategy,
                        "merged_at": results.merged_at,
                    }
                ),
            )
        )

    return Accounting(
        handoff_failed=handoff_failed,
        failed_attempts=attempts,
        stale_base_deferrals=0,
        alarm=alarm,
        warning=warning,
        merge_alert_ok=merge_alert_ok,
        merged=merged,
        pr_status="merged" if merged else None,
        mergequeue_since=since,
        mergequeue_head_sha=head_sha,
        mergequeue_requeues=requeues,
        mergequeue_requeues_head_sha=requeues_head,
        events=tuple(events),
    )

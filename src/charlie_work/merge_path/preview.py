from __future__ import annotations

from dataclasses import replace
from typing import Any

from .decide import decide_readiness
from .mergequeue import merge_entry, mergequeue_re_add_pending, requeue_gate
from .gather import (
    config_slice,
    gather_branch,
    gather_checks,
    gather_merge_hold,
    gather_opening,
    gather_revert,
    holds_from_snapshot,
    readiness_facts,
    with_human_block,
)
from .model import BranchStop, PlanKind
from .ports import MergePathPorts, ports_from_workflow
from .render import (
    PreviewFinal,
    render_not_found,
    render_preview_conflict_cap_stop,
    render_preview_final,
    render_preview_head_moved,
    render_preview_skip,
    render_preview_stale_base,
    render_train_not_head,
)


def preview_merge_ready(
    app: Any,
    pr_number: int,
    *,
    merge: bool | None = None,
    merge_train_head: int | None = None,
    ports: MergePathPorts | None = None,
) -> Any:
    ports = ports or ports_from_workflow()
    cfg = config_slice(app.config)
    snapshot = ports.load_state_locked(app.paths.state_file)
    entry = snapshot["prs"].get(str(pr_number), {})

    opening = gather_opening(app, ports, pr_number, cfg, entry, preview=True)
    kind = opening.admission.kind
    if kind is PlanKind.SKIP:
        return render_preview_skip(ports, pr_number, entry.get("issue_number"))
    if kind is PlanKind.NOT_FOUND:
        return render_not_found(ports, pr_number)
    issue_number = opening.issue_number
    decision = opening.decision
    persisted = opening.facts.persisted
    if kind is PlanKind.REQUEST_REWORK:
        return render_preview_head_moved(
            ports,
            pr_number,
            issue_number,
            opening.facts.verdict.reviewed_head_sha,
            opening.facts.live_head_sha,
            decision,
        )

    branch = gather_branch(app, ports, opening, train_head_param=merge_train_head, mode="preview")
    gate = branch.gate
    if gate.stop is BranchStop.CONFLICT_CAP_EXCEEDED:
        return render_preview_conflict_cap_stop(
            ports, pr_number, issue_number, decision, persisted.failed_attempts
        )
    if gate.stop is BranchStop.NOT_TRAIN_HEAD:
        return render_train_not_head(
            ports, cfg, pr_number, issue_number, decision, persisted.failed_attempts
        )
    if gate.stop is BranchStop.STALE_BASE:
        return render_preview_stale_base(
            ports,
            cfg,
            pr_number,
            issue_number,
            decision,
            persisted.failed_attempts,
            persisted.stale_base_deferrals,
        )

    revert = gather_revert(app, ports, opening, gate)
    checks = gather_checks(app, pr_number)
    human_merge = app._human_merge_hold_check(issue_number)
    readiness = decide_readiness(
        readiness_facts(opening, gate, revert, checks, human_merge=human_merge)
    )

    should_merge = cfg.auto_merge_enabled if merge is None else merge
    live_head = opening.facts.live_head_sha
    holds = holds_from_snapshot(
        snapshot,
        cfg,
        pr_number,
        issue_number,
        should_merge=should_merge,
        live_head_sha=live_head,
    )
    escalated_merge_hold, enter = merge_entry(readiness, holds)
    merge_hold, merge_hold_unavailable = (
        gather_merge_hold(app, opening.pr, issue_number) if enter else (False, False)
    )
    if enter:
        holds = replace(
            holds, merge_hold=merge_hold, merge_hold_unavailable=merge_hold_unavailable
        )
    holds = with_human_block(app, opening.pr, pr_number, readiness, holds)
    re_add_pending = mergequeue_re_add_pending(readiness, holds)
    requeue = requeue_gate(readiness, holds, re_add_pending=re_add_pending)
    return render_preview_final(
        ports,
        PreviewFinal(
            pr_number=pr_number,
            issue_number=issue_number,
            decision=decision,
            readiness=readiness,
            cfg=cfg,
            should_merge=should_merge,
            escalated_merge_hold=escalated_merge_hold,
            merge_hold=merge_hold,
            merge_hold_unavailable=merge_hold_unavailable,
            merge_hold_label=app.config.labels.merge_hold,
            human_block=holds.human_block is True,
            human_block_unavailable=holds.human_block_unavailable,
            failed_attempts=persisted.failed_attempts,
            stale_base_deferrals=persisted.stale_base_deferrals,
            mergequeue_requeues=requeue.requeues,
            mergequeue_requeue_capped=requeue.capped,
        ),
    )

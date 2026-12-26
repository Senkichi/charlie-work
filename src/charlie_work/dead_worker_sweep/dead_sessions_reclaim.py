from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import state as state_mod
from ..cross_repo_gate import cross_repo_scope_gate
from ..dispatch_selection import _windowed_redispatch_at
from ..escalation import _escalate_issue, _escalation_edge
from ..github import label_names
from ..host import current as _host_current
from ..local_work_park import park_labelless_dead_local_session
from ..worker import WorkerView
from ..worktree import read_worker_outcome
from .decide_dead_sessions_plan import (
    NoPrGate,
    OpenPrRoute,
    Reclaim,
    no_pr_gate,
    open_pr_candidate_route,
    open_pr_route,
    plan_reclaim_commit,
    reclaim_route,
    scope_adjusted_kind,
    wants_publish_salvage,
)
from .effects_pr import _attempt_salvage
from .effects_rework import (
    _is_pre_review_rework_candidate,
    _reap_restore_rework_requested,
    _rework_pr_for_worker,
    _route_dead_worker_to_pre_review_rework,
)
from .effects_sessions import _emit_session_failed_relabeled

if TYPE_CHECKING:
    from .dead_sessions import SessionPass


def reclaim_or_route_dead_session(
    ctx: SessionPass,
    w: WorkerView,
    *,
    failure_kind: str | None,
    inspection: Any,
    is_completed: bool,
    worktree_path: Path,
) -> None:
    if reclaim_route(has_open_pr=w.issue_number in ctx.open_prs_by_issue) is Reclaim.NO_OPEN_PR:
        _reclaim_no_open_pr(
            ctx, w, failure_kind=failure_kind, inspection=inspection, worktree_path=worktree_path
        )
    else:
        _route_open_pr(ctx, w, failure_kind=failure_kind, is_completed=is_completed)


def _reclaim_no_open_pr(
    ctx: SessionPass,
    w: WorkerView,
    *,
    failure_kind: str | None,
    inspection: Any,
    worktree_path: Path,
) -> None:
    gh, config, write_gate, state_file = ctx.gh, ctx.config, ctx.write_gate, ctx.state_file
    try:
        issue = gh.issue_view(w.issue_number)
    except Exception:
        issue = None
    issue_labels = label_names(issue) if issue is not None else set()
    active_labels = issue_labels & config.labels.active
    gate = no_pr_gate(issue_found=issue is not None, active_labels=active_labels)
    if gate is NoPrGate.SKIP:
        return
    if gate is NoPrGate.PARK:
        park_labelless_dead_local_session(
            gh=gh,
            config=config,
            repo_root=ctx.repo_root,
            issue_labels=issue_labels,
            worker=w,
            write_gate=write_gate,
        )
        return
    needs_ready = config.labels.ready not in issue_labels

    salvage_error: str | None = None
    has_salvageable_commits = inspection.ahead_count > 0
    if wants_publish_salvage(
        ahead_count=inspection.ahead_count, has_repo_root=ctx.repo_root is not None
    ):
        salvaged, salvage_error = _attempt_salvage(
            gh=gh,
            config=config,
            repo_root=ctx.repo_root,
            worktree_path=worktree_path,
            branch=w.branch,
            base_ref=inspection.resolved_base_ref or "",
            issue_number=w.issue_number,
            active_labels=active_labels,
            issue_labels=issue_labels,
            state_file=state_file,
            failure_kind=failure_kind,
            issue_title=issue.get("title") if issue else None,
            issue=issue,
            worker_outcome=read_worker_outcome(worktree_path),
            write_gate=write_gate,
        )
        if salvaged:
            return

    scope_result = cross_repo_scope_gate(
        str(issue.get("title") or ""),
        str(issue.get("body") or ""),
        ctx.dispatching_repo_name,
        ctx.fleet_repos,
    )
    failure_kind = scope_adjusted_kind(failure_kind, scope_passed=scope_result.passed)

    with state_mod.state_lock(state_file):
        state = state_mod.load_state(state_file)
        entry = state["issues"].get(str(w.issue_number), {})
        plan = plan_reclaim_commit(
            _windowed_redispatch_at(
                entry, window_minutes=config.watchdog.redispatch_window_minutes
            ),
            failure_kind,
            now=_host_current().clock.now(),
            max_auto_redispatch=config.watchdog.max_auto_redispatch,
            active_labels=active_labels,
            ready_label_present=not needs_ready,
        )
        redispatch_at = list(plan.redispatch_at)
        if plan.escalate:
            state = _escalate_issue(
                state,
                w.issue_number,
                reason=plan.reason,
                reason_class=plan.reason_class,
                issue_extra={"redispatch_at": redispatch_at},
            )
            write_gate.save_state(state)
            write_gate.transition(
                gh,
                config.labels,
                w.issue_number,
                _escalation_edge("redispatch_escalated", plan.reason_class),
            )
            state = write_gate.append_event(
                state,
                "session_failed_escalated",
                {
                    "issue_number": w.issue_number,
                    "failure_kind": failure_kind,
                    "removed_labels": sorted(active_labels),
                    "redispatch_count": len(redispatch_at),
                },
            )
            write_gate.save_state(state)
            return
        entry["redispatch_at"] = redispatch_at
        state["issues"][str(w.issue_number)] = entry
        write_gate.save_state(state)

    label_result = write_gate.apply_issue_labels(
        gh,
        config.labels,
        w.issue_number,
        add=(config.labels.ready,) if needs_ready else (),
        remove=sorted(active_labels),
        to_state="ready",
        cause="session_failed_relabeled",
    )
    label_write_ok = label_result.ok
    with state_mod.state_lock(state_file):
        state = state_mod.load_state(state_file)
        state = _emit_session_failed_relabeled(
            state,
            issue_number=w.issue_number,
            reason="dead_worker_no_open_pr",
            failure_kind=failure_kind,
            removed_labels=sorted(active_labels),
            added_ready=needs_ready,
            label_write_ok=label_write_ok,
            salvage_failed=has_salvageable_commits,
            salvage_error=salvage_error,
            state_path=state_file,
            write_gate=write_gate,
        )
        write_gate.save_state(state)


def _route_open_pr(
    ctx: SessionPass,
    w: WorkerView,
    *,
    failure_kind: str | None,
    is_completed: bool,
) -> None:
    pr_data = _rework_pr_for_worker(ctx.open_prs_by_issue, w)
    route = open_pr_route(is_completed=is_completed, has_rework_pr=pr_data is not None)
    if route is OpenPrRoute.SKIP:
        return
    gh, config, state_file = ctx.gh, ctx.config, ctx.state_file

    def restore() -> None:
        _reap_restore_rework_requested(
            state_file,
            gh,
            config,
            ctx.open_prs_by_issue,
            w,
            failure_kind=failure_kind,
            repo_root=ctx.repo_root,
            write_gate=ctx.write_gate,
        )

    if route is OpenPrRoute.RESTORE:
        restore()
        return
    assert pr_data is not None
    try:
        pr_view = gh.pr_view(int(pr_data["number"]))
    except Exception:
        pr_view = None
    enriched = pr_view if pr_view else pr_data
    is_candidate, reason = _is_pre_review_rework_candidate(enriched, config, ctx.now_for_health)
    if open_pr_candidate_route(is_candidate=is_candidate) is OpenPrRoute.ROUTE_PRE_REVIEW:
        _route_dead_worker_to_pre_review_rework(
            state_file,
            gh,
            config,
            enriched,
            w.issue_number,
            reason,
            failure_kind=failure_kind,
            write_gate=ctx.write_gate,
        )
    else:
        restore()

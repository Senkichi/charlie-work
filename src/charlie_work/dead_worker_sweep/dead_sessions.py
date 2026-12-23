from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .. import post_mortem, role_quota_ledger, worker, worker_fate, worker_literal_tmp
from .. import state as state_mod
from ..config import OrchestratorConfig
from ..dispatch_selection import _windowed_redispatch_at
from ..escalation import _escalate_issue, _escalation_edge
from ..fleet_registry import managed_repo_names
from ..host import current as _host_current
from ..github import GitHubLike, build_branch_issue_validator, label_names
from ..issue_linking import linked_issue_number
from ..paths import resolved_layout
from ..worktree import (
    WorktreeState,
    inspect_worktree_state,
    read_worker_outcome,
    worktree_path_for_branch,
)
from ..write_gate import WriteGate, require_write_gate
from ..process_utils import find_worker_terminal_status
from .dead_sessions_reclaim import reclaim_or_route_dead_session
from .decide_dead_sessions import (
    BACKGROUND_EXIT_FAILURE_KIND,
    exited_with_background_work,
    wants_unsafe_salvage,
)
from .decide_dead_sessions_plan import (
    EmitBackgroundExit,
    EmitProviderSuspended,
    EscalateLaunchFailure,
    PersistFailure,
    ReapSidecar,
    ReclaimOrRoute,
    RestoreRework,
    Step,
    WarnLiteralTmp,
    plan_dead_classification,
    plan_dead_reap,
    plan_launch_escalation,
    plan_launch_failed,
    wants_salvage_from_unsafe,
)
from .effects_pr import _attempt_salvage, _dispatching_repo_name
from .effects_rework import _reap_restore_rework_requested


@dataclass(frozen=True)
class SessionPass:
    sessions_dir: Path
    state_file: Path
    gh: GitHubLike
    config: OrchestratorConfig
    write_gate: WriteGate
    repo_root: Any
    open_prs_by_issue: dict[int, list[dict[str, Any]]]
    now_for_health: datetime
    fleet_repos: Any
    dispatching_repo_name: str


def _open_prs_by_issue(
    gh: GitHubLike, config: OrchestratorConfig
) -> dict[int, list[dict[str, Any]]]:
    prs = gh.pr_list()
    open_prs_by_issue: dict[int, list[dict[str, Any]]] = {}
    branch_validator = build_branch_issue_validator(gh)
    for pr in prs:
        if str(pr.get("state") or "").upper() != "OPEN":
            continue
        issue_number = linked_issue_number(
            pr,
            is_cross_repository=pr.get("isCrossRepository"),
            branch_prefix=config.dispatch.branch_prefix,
            branch_issue_validator=branch_validator,
        )
        if issue_number is not None:
            open_prs_by_issue.setdefault(issue_number, []).append(pr)
    return open_prs_by_issue


def _escalate_launch_failure(ctx: SessionPass, w: worker.WorkerView, failure_kind: str) -> None:
    gh, config, write_gate, state_file = ctx.gh, ctx.config, ctx.write_gate, ctx.state_file
    try:
        issue = gh.issue_view(w.issue_number)
    except Exception:
        issue = None
    issue_labels = label_names(issue) if issue else set()
    active_labels = issue_labels & config.labels.active

    salvaged_from_unsafe = False
    if wants_unsafe_salvage(
        failure_kind,
        has_repo_root=ctx.repo_root is not None,
        branch=w.branch,
        active_labels=active_labels,
    ):
        worktrees_dir = resolved_layout(config, ctx.repo_root).worktrees
        wt_path = worktree_path_for_branch(ctx.repo_root, w.branch, worktrees_dir)
        unsafe_inspection = inspect_worktree_state(
            wt_path,
            config.dispatch.base_ref,
            config.dispatch.injected_paths,
            config.dispatch.materialize_dirs,
        )
        if wants_salvage_from_unsafe(ahead_count=unsafe_inspection.ahead_count):
            salvaged_from_unsafe, _ = _attempt_salvage(
                gh=gh,
                config=config,
                repo_root=ctx.repo_root,
                worktree_path=wt_path if wt_path.is_dir() else ctx.repo_root,
                branch=w.branch,
                base_ref=unsafe_inspection.resolved_base_ref or config.dispatch.base_ref,
                issue_number=w.issue_number,
                active_labels=active_labels,
                issue_labels=issue_labels,
                state_file=state_file,
                failure_kind=failure_kind,
                issue_title=issue.get("title") if issue else None,
                issue=issue,
                worker_outcome=(read_worker_outcome(wt_path) if wt_path.is_dir() else None),
                write_gate=write_gate,
            )
    if salvaged_from_unsafe:
        return

    with state_mod.state_lock(state_file):
        state = state_mod.load_state(state_file)
        entry = state["issues"].get(str(w.issue_number), {})
        plan = plan_launch_escalation(
            _windowed_redispatch_at(
                entry, window_minutes=config.watchdog.redispatch_window_minutes
            ),
            failure_kind,
            now=_host_current().clock.now(),
            active_labels=active_labels,
        )
        redispatch_at = list(plan.redispatch_at)
        state = _escalate_issue(
            state,
            w.issue_number,
            reason=plan.reason,
            reason_class=plan.reason_class,
            issue_extra={"redispatch_at": redispatch_at},
        )
        state["issues"][str(w.issue_number)].pop("worker_pid", None)
        state["issues"][str(w.issue_number)].pop("worker_process_start_time", None)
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
                "removed_labels": list(plan.removed_labels),
                "redispatch_count": len(redispatch_at),
            },
        )
        write_gate.save_state(state)


def _persist_failure(
    ctx: SessionPass,
    w: worker.WorkerView,
    failure_kind: str,
    throttled_until: Any,
    *,
    launch_failure: bool,
) -> None:
    evidence = worker_fate.FailureEvidence.from_classification(
        failure_kind,
        throttled_until,
        fresh=True,
        role_key=role_quota_ledger.role_key_for_view(ctx.sessions_dir, w),
    )
    with state_mod.state_lock(ctx.state_file):
        state = state_mod.load_state(ctx.state_file)
        if launch_failure:
            state = worker_fate.persist_failure(
                state,
                w.issue_number,
                evidence,
                adapter_kind=w.adapter_kind,
                now=ctx.now_for_health,
                source="dead_sessions_launch_failure",
                write_gate=ctx.write_gate,
            )
        else:
            state = worker_fate.persist_failure(
                state,
                w.issue_number,
                evidence,
                adapter_kind=w.adapter_kind,
                now=ctx.now_for_health,
                source="dead_sessions_reap",
                write_gate=ctx.write_gate,
            )
        ctx.write_gate.save_state(state)


def _run_steps(steps: tuple[Step, ...], handlers: dict[type, Callable[[Any], None]]) -> None:
    for step in steps:
        handlers[type(step)](step)


def _reap_entry(w: worker.WorkerView, failure_kind: str | None) -> dict[str, Any]:
    return {
        "issue_number": w.issue_number,
        "adapter_kind": w.adapter_kind,
        "failure_kind": failure_kind,
        "error": w.error,
        "pid": w.pid,
    }


def _reap_launch_failed(ctx: SessionPass, w: worker.WorkerView, profile: Any) -> dict[str, Any]:
    config, write_gate, state_file = ctx.config, ctx.write_gate, ctx.state_file
    failure_kind: str | None = "launch_failed"
    throttled_until = None
    if profile is not None and profile.record_failure is not None:
        failure_kind, throttled_until = profile.record_failure(
            ctx.sessions_dir,
            w.issue_number,
            fallback_kind=failure_kind,
            config=config,
            now=ctx.now_for_health,
        )
    steps = plan_launch_failed(failure_kind, has_open_pr=w.issue_number in ctx.open_prs_by_issue)
    _run_steps(
        steps,
        {
            PersistFailure: lambda _: _persist_failure(
                ctx,
                w,
                failure_kind,  # type: ignore[arg-type]  # the plan only persists a kind
                throttled_until,
                launch_failure=True,
            ),
            EscalateLaunchFailure: lambda _: _escalate_launch_failure(
                ctx,
                w,
                failure_kind,  # type: ignore[arg-type]  # the plan only escalates a kind
            ),
            ReapSidecar: lambda _: w.reap_sidecar(
                ctx.sessions_dir,
                api_config=config.api_worker,
                state_dir=state_file.parent,
                write_gate=ctx.write_gate,
            ),
            RestoreRework: lambda _: _reap_restore_rework_requested(
                state_file,
                ctx.gh,
                config,
                ctx.open_prs_by_issue,
                w,
                failure_kind=failure_kind,
                repo_root=ctx.repo_root,
                write_gate=write_gate,
            ),
        },
    )
    return _reap_entry(w, failure_kind)


def _emit_provider_suspended(
    ctx: SessionPass, w: worker.WorkerView, failure_kind: str | None
) -> None:
    with state_mod.state_lock(ctx.state_file):
        state = state_mod.load_state(ctx.state_file)
        state = ctx.write_gate.append_event(
            state,
            "api_worker_provider_suspended",
            {
                "issue_number": w.issue_number,
                "pid": w.pid,
                "process_start_time": w.process_start_time,
                "provider": w.provider,
                "failure_kind": failure_kind,
            },
            level="error",
        )
        ctx.write_gate.save_state(state)


def _emit_background_exit(
    ctx: SessionPass,
    w: worker.WorkerView,
    failure_kind: str | None,
    ahead_count: int,
) -> None:
    with state_mod.state_lock(ctx.state_file):
        state = state_mod.load_state(ctx.state_file)
        state = ctx.write_gate.append_event(
            state,
            # event-consumer: audit-only -- operator-visible forensic record of a
            BACKGROUND_EXIT_FAILURE_KIND,
            {
                "issue_number": w.issue_number,
                "pid": w.pid,
                "adapter_kind": w.adapter_kind,
                "failure_kind": failure_kind,
                "ahead_count": ahead_count,
            },
            level="warning",
        )
        ctx.write_gate.save_state(state)


def _reap_dead(
    ctx: SessionPass,
    w: worker.WorkerView,
    profile: Any,
    *,
    persist_inconclusive_probe_counter: bool,
) -> dict[str, Any] | None:
    config, state_file = ctx.config, ctx.state_file
    if not worker.is_worker_confirmed_dead(
        w,
        config,
        ctx.now_for_health,
        ctx.sessions_dir,
        persist_inconclusive_probe_counter=persist_inconclusive_probe_counter,
    ):
        return None

    worktree_path = Path(w.worktree_path)
    inspection = inspect_worktree_state(
        worktree_path,
        config.dispatch.base_ref,
        config.dispatch.injected_paths,
        config.dispatch.materialize_dirs,
    )
    is_completed = inspection.state == WorktreeState.COMPLETED
    classification = plan_dead_classification(
        is_completed=is_completed,
        worktree_unknown=inspection.state == WorktreeState.UNKNOWN,
        background_exit=not is_completed
        and exited_with_background_work(
            find_worker_terminal_status(ctx.sessions_dir, w.issue_number),
            adapter_kind=w.adapter_kind,
            dirty=inspection.dirty,
            ahead_count=inspection.ahead_count,
            pid=w.pid,
        ),
    )

    def record_post_mortem() -> None:
        post_mortem.classify_and_record(
            ctx.sessions_dir, config, w, now=_host_current().clock.now()
        )

    if classification.post_mortem_first:
        record_post_mortem()
    failure_kind: str | None = None
    throttled_until = None
    if profile is not None and profile.record_failure is not None:
        extra = {"session_completed": True} if classification.session_completed else {}
        failure_kind, throttled_until = profile.record_failure(
            ctx.sessions_dir,
            w.issue_number,
            fallback_kind=classification.fallback_kind,
            config=config,
            now=ctx.now_for_health,
            **extra,
        )
    if not classification.post_mortem_first:
        record_post_mortem()

    entry = _reap_entry(w, failure_kind)
    _run_steps(
        plan_dead_reap(failure_kind),
        {
            PersistFailure: lambda _: _persist_failure(
                ctx,
                w,
                failure_kind,  # type: ignore[arg-type]  # the plan only persists a kind
                throttled_until,
                launch_failure=False,
            ),
            ReapSidecar: lambda _: w.reap_sidecar(
                ctx.sessions_dir,
                api_config=config.api_worker,
                state_dir=state_file.parent,
                write_gate=ctx.write_gate,
            ),
            WarnLiteralTmp: lambda _: worker_literal_tmp.emit_literal_tmp_path_warning(
                state_file, w, ctx.write_gate
            ),
            EmitBackgroundExit: lambda _: _emit_background_exit(
                ctx, w, failure_kind, inspection.ahead_count
            ),
            EmitProviderSuspended: lambda _: _emit_provider_suspended(ctx, w, failure_kind),
            ReclaimOrRoute: lambda _: reclaim_or_route_dead_session(
                ctx,
                w,
                failure_kind=failure_kind,
                inspection=inspection,
                is_completed=is_completed,
                worktree_path=worktree_path,
            ),
        },
    )
    return entry


def classify_dead_sessions(
    sessions_dir: Path,
    state_file: Path,
    gh: GitHubLike,
    config: OrchestratorConfig,
    *,
    write_gate: WriteGate,
    persist_inconclusive_probe_counter: bool = True,
    now: datetime | None = None,
    fleet_dir_override: str | None = None,
) -> list[dict[str, Any]]:
    write_gate = require_write_gate(write_gate)
    now_for_health = now if now is not None else _host_current().clock.now()

    repo_root = getattr(gh, "repo_root", None)
    open_prs = _open_prs_by_issue(gh, config)
    ctx = SessionPass(
        sessions_dir=sessions_dir,
        state_file=state_file,
        gh=gh,
        config=config,
        write_gate=write_gate,
        repo_root=repo_root,
        open_prs_by_issue=open_prs,
        now_for_health=now_for_health,
        fleet_repos=managed_repo_names(fleet_dir_override),
        dispatching_repo_name=(
            _dispatching_repo_name(gh, repo_root) if repo_root is not None else ""
        ),
    )

    reaped: list[dict[str, Any]] = []
    for w in worker.iter_workers(sessions_dir):
        profile = worker_fate.profile_for(w.adapter_kind)
        if w.pid is None and w.error is not None:
            reaped.append(_reap_launch_failed(ctx, w, profile))
            continue
        if not w.is_alive():
            entry = _reap_dead(
                ctx,
                w,
                profile,
                persist_inconclusive_probe_counter=persist_inconclusive_probe_counter,
            )
            if entry is not None:
                reaped.append(entry)
    return reaped

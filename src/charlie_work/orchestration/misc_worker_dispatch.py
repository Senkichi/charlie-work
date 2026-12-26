from __future__ import annotations

import charlie_work.workflow as _wf
from charlie_work.command_result import CommandResult
from charlie_work.dispatch_deferral import records_deferral
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from collections.abc import Callable, Mapping
from typing import Any

from charlie_work import local_work_park, worker_fate
from charlie_work.adapters import SessionRequest
from charlie_work.blocked_worker_escalation import resolve_fate_exempting_blocked
from charlie_work.config import WORKER_OUTCOME_FILENAME
from charlie_work.dead_worker_sweep.effects_sessions import _emit_session_failed_relabeled
from charlie_work.fleet_registry import try_acquire_fleet_lock
from charlie_work.worker_launch_gate import acquire_fleet_launch_lock
from charlie_work.github import label_names
from charlie_work.salvage_events import repeats_last_salvage_failure
from charlie_work.state import PASSIVE_OPEN_STATUS, StateLockBusy
from charlie_work.worker import WorkerView, iter_workers
from charlie_work.foreign_worktree import OPERATOR_MARKER_KIND, read_worktree_marker
from charlie_work.worktree import (
    WORKTREE_UNSAFE_KIND_LOCAL_COMMITS,
    WorktreeProbeFailedError,
    _archive_unreachable_tip_if_applicable,
    _has_origin_remote,
    _worktree_refuse_to_reset_reason,
    _worktree_unsafe_kind_from_reason,
    inspect_worktree_state,
    read_worker_outcome,
    salvage_push_stranded_commits,
    worktree_path_for_branch,
)


@dataclass(frozen=True)
class _PhantomWorkerAssessment:
    worker: WorkerView
    worktree_path: Path
    inspection: Any
    worker_outcome: Any
    fate: worker_fate.WorkerFate
    reported_push: bool
    declared_push: bool
    escalatable_blocked: bool

    @property
    def preserving(self) -> bool:
        return (
            isinstance(self.fate, (worker_fate.Stranded, worker_fate.PushedWithoutPr))
            or self.escalatable_blocked
            or self.declared_push
        )


@dataclass(frozen=True)
class _PhantomPrecheck:
    workers: tuple[WorkerView, ...]
    assessments: tuple[_PhantomWorkerAssessment, ...]
    salvage: local_work_park.LocalParkResult | None


def _assess_phantom_worker(
    self,
    w: WorkerView,
    sessions_dir: Path,
    issue_number: int,
    now: datetime,
) -> _PhantomWorkerAssessment:
    worktree_path = Path(w.worktree_path)
    inspection = inspect_worktree_state(
        worktree_path,
        self.config.dispatch.base_ref,
        self.config.dispatch.injected_paths,
        self.config.dispatch.materialize_dirs,
    )
    worker_outcome = read_worker_outcome(worktree_path)
    reported_push = (
        isinstance(worker_outcome, dict)
        and worker_outcome.get("push_succeeded") is True
        and worker_outcome.get("pr_created") is False
    )

    try:
        outcome_mtime = datetime.fromtimestamp(
            (worktree_path / WORKER_OUTCOME_FILENAME).stat().st_mtime, tz=UTC
        )
    except OSError:
        outcome_mtime = None
    fate = resolve_fate_exempting_blocked(
        worker_fate.FateEvidence(
            issue_number=issue_number,
            adapter=w.adapter_kind,
            dispatched_at=worker_fate.parse_iso_timestamp(w.started_at),
            pid_alive=False,
            health=None,
            terminal=None,
            worktree_outcome=(
                worker_fate.OutcomeEvidence(
                    source=worker_fate.EvidenceSource.WORKTREE,
                    written_at=outcome_mtime,
                    outcome=worker_outcome.get("outcome"),
                    push_succeeded=worker_outcome.get("push_succeeded"),
                    pr_created=worker_outcome.get("pr_created"),
                    head_sha=worker_outcome.get("head_sha"),
                    raw=worker_outcome,
                )
                if isinstance(worker_outcome, dict)
                else None
            ),
            branch=worker_fate.BranchEvidence(
                remote_head_sha=None,
                remote_ahead=None,
                unpushed=None,
                local_ahead=inspection.ahead_count,
                open_pr_number=None,
                pr_known=True,
            ),
            failure=None,
        ),
        sessions_dir=sessions_dir,
        issue_number=issue_number,
        now=now,
    )
    fresh_outcome = fate.basis.outcome
    declared_push = (
        fresh_outcome is not None
        and fresh_outcome.push_succeeded is True
        and fresh_outcome.pr_created is False
    )
    escalatable_blocked = isinstance(fate, worker_fate.Blocked)
    return _PhantomWorkerAssessment(
        worker=w,
        worktree_path=worktree_path,
        inspection=inspection,
        worker_outcome=worker_outcome,
        fate=fate,
        reported_push=reported_push,
        declared_push=declared_push,
        escalatable_blocked=escalatable_blocked,
    )


def _precheck_phantom_live_worker(
    self,
    request: SessionRequest,
    full_issue: dict[str, Any],
    sessions_dir: Path,
    prev_entry: Mapping[str, Any],
    on_fate: Callable[[worker_fate.WorkerFate], None] | None = None,
) -> _PhantomPrecheck:
    issue_number = request.issue_number
    now = self.host.clock.now()
    phantom_workers = tuple(
        w for w in iter_workers(sessions_dir) if w.issue_number == issue_number
    )
    assessments = tuple(
        self._assess_phantom_worker(w, sessions_dir, issue_number, now) for w in phantom_workers
    )
    if on_fate is not None:
        for assessment in assessments:
            on_fate(assessment.fate)

    preserving = next((a for a in assessments if a.preserving), None)
    blocked = next((a for a in assessments if a.escalatable_blocked), None)
    salvage: local_work_park.LocalParkResult | None = None
    if blocked is None and (
        not local_work_park.publishes_pull_requests(self.gh) or preserving is None
    ):
        issue_labels = label_names(full_issue)
        worker_branch = next((a.worker.branch for a in assessments if a.worker.branch), None)
        entry_snapshot = dict(prev_entry)
        if worker_branch:
            entry_snapshot["branch_name"] = worker_branch
        worker_outcome = next(
            (a.worker_outcome for a in assessments if isinstance(a.worker_outcome, dict)),
            None,
        )
        salvage = local_work_park.salvage_dead_worker_commits(
            gh=self.gh,
            config=self.config,
            repo_root=self.repo_root,
            worktrees_dir=self._layout.worktrees,
            state={"issues": {str(issue_number): entry_snapshot}},
            issue_number=issue_number,
            issue=full_issue,
            active_labels=issue_labels & self.config.labels.active,
            issue_labels=issue_labels,
            state_file=self.paths.state_file,
            worker_outcome=worker_outcome,
            write_gate=self.write_gate,
        )
    return _PhantomPrecheck(
        workers=phantom_workers,
        assessments=assessments,
        salvage=salvage,
    )


def _route_phantom_live_worker(
    self,
    state: dict[str, Any],
    request: SessionRequest,
    full_issue: dict[str, Any],
    sessions_dir: Path,
    *,
    precheck: _PhantomPrecheck,
) -> tuple[str, str | None, dict[str, Any]]:
    issue_number = request.issue_number
    phantom_workers = precheck.workers
    salvage = precheck.salvage
    issue_labels = label_names(full_issue)
    active_labels = issue_labels & self.config.labels.active

    if salvage is not None and salvage.status == "parked":
        for w in phantom_workers:
            w.reap_sidecar(sessions_dir)
        state = _emit_session_failed_relabeled(
            state,
            issue_number=issue_number,
            reason="phantom_live_worker_commits_salvaged",
            failure_kind="live_worker_redispatch_averted",
            removed_labels=sorted(active_labels),
            added_ready=False,
            label_write_ok=True,
            state_path=self.paths.state_file,
            write_gate=self.write_gate,
        )
        return PASSIVE_OPEN_STATUS, None, state

    for assessment in precheck.assessments:
        if assessment.preserving:
            state = _emit_session_failed_relabeled(
                state,
                issue_number=issue_number,
                reason=(
                    "phantom_live_worker_declared_blocked_preserved"
                    if assessment.escalatable_blocked
                    else "phantom_live_worker_completed_work_preserved"
                ),
                failure_kind="live_worker_redispatch_averted",
                removed_labels=[],
                added_ready=False,
                label_write_ok=True,
                worktree_state=assessment.inspection.state.value,
                reported_push=assessment.reported_push,
                worker_fate=type(assessment.fate).__name__,
                state_path=self.paths.state_file,
                write_gate=self.write_gate,
            )
            return "dispatch_failed", None, state

    if salvage is not None and salvage.status in ("park_failed", "probe_failed"):
        removed_ready = False
        if self.config.labels.ready in issue_labels:
            removed_ready = self.write_gate.apply_issue_labels(
                self.gh,
                self.config.labels,
                issue_number,
                remove=(self.config.labels.ready,),
                cause="phantom_live_worker_salvage_deferred",
            ).ok
        state = _emit_session_failed_relabeled(
            state,
            issue_number=issue_number,
            reason="phantom_live_worker_salvage_deferred",
            failure_kind="live_worker_redispatch_averted",
            removed_labels=[self.config.labels.ready] if removed_ready else [],
            added_ready=False,
            label_write_ok=False,
            salvage_status=salvage.status,
            salvage_error=salvage.error,
            state_path=self.paths.state_file,
            write_gate=self.write_gate,
        )
        prev_entry = (state.get("issues") or {}).get(str(issue_number))
        dispatched_at = (
            prev_entry.get("dispatched_at") if isinstance(prev_entry, dict) else None
        ) or _wf.utc_now()
        return "dispatched", dispatched_at, state

    for w in phantom_workers:
        w.reap_sidecar(sessions_dir)

    if not active_labels:
        state = _emit_session_failed_relabeled(
            state,
            issue_number=issue_number,
            reason="phantom_live_worker_pid_dead",
            failure_kind="live_worker_redispatch_averted",
            removed_labels=[],
            added_ready=False,
            label_write_ok=True,
            state_path=self.paths.state_file,
            write_gate=self.write_gate,
        )
        return "dispatch_failed", None, state

    needs_ready = self.config.labels.ready not in issue_labels
    label_result = self.write_gate.apply_issue_labels(
        self.gh,
        self.config.labels,
        issue_number,
        add=(self.config.labels.ready,) if needs_ready else (),
        remove=sorted(active_labels),
        to_state="ready",
        cause="session_failed_relabeled",
    )
    label_write_ok = label_result.ok
    state = _emit_session_failed_relabeled(
        state,
        issue_number=issue_number,
        reason="phantom_live_worker_pid_dead",
        failure_kind="live_worker_redispatch_averted",
        removed_labels=sorted(active_labels),
        added_ready=needs_ready,
        label_write_ok=label_write_ok,
        state_path=self.paths.state_file,
        write_gate=self.write_gate,
    )
    return "dispatch_failed", None, state


def _worktree_still_unsafe(
    self, issue_number: int, state: dict[str, Any], *, dry_run: bool = False
) -> str | None:
    issue_entry = state.get("issues", {}).get(str(issue_number), {})
    if not isinstance(issue_entry, dict):
        return None
    branch = issue_entry.get("branch_name")
    if not branch or not isinstance(branch, str):
        return None
    wt_path = worktree_path_for_branch(self.repo_root, branch, self._layout.worktrees)
    if not wt_path.is_dir():
        return None

    def _refuse_reason() -> str | None:
        return _worktree_refuse_to_reset_reason(
            self.repo_root,
            branch,
            self.config.dispatch.base_ref,
            wt_path,
            self.config.dispatch.injected_paths,
            self.config.dispatch.materialize_dirs,
        )

    try:
        reason = _refuse_reason()
        if (
            not reason
            or _worktree_unsafe_kind_from_reason(reason) != WORKTREE_UNSAFE_KIND_LOCAL_COMMITS
            or dry_run
            or self.write_gate.dry_run
        ):
            return reason
        mode = self._salvage_stranded_before_clear(issue_number, branch, wt_path)
        if mode is None:
            return reason
        if mode == "parked":
            return None
        return _refuse_reason()
    except (WorktreeProbeFailedError, RuntimeError):
        return "worktree safety probe failed; cannot confirm clean"


def _salvage_stranded_before_clear(
    self, issue_number: int, branch: str, wt_path: Path
) -> str | None:
    mode: str | None = None
    skip_reason: str | None = None
    payload: dict[str, Any] = {"issue_number": issue_number, "branch": branch}
    if _has_origin_remote(self.repo_root):
        result = salvage_push_stranded_commits(
            self.repo_root,
            branch,
            wt_path,
            base_ref=self.config.dispatch.base_ref,
            dry_run=False,
        )
        if result.pushed:
            mode = "pushed"
            payload.update(
                commit_count=result.commit_count,
                old_remote_sha=result.old_remote_sha,
                new_remote_sha=result.new_remote_sha,
            )
        else:
            skip_reason = result.skip_reason or result.error or "push_failed"
    elif not self.config.dispatch.archive_unreachable_local_commits:
        skip_reason = "archive_disabled"
    else:
        marker = read_worktree_marker(wt_path)
        marker_pid = marker.get("pid") if marker is not None else None
        marker_start_time = marker.get("process_start_time") if marker is not None else None
        if marker is not None and marker.get("kind") == OPERATOR_MARKER_KIND:
            skip_reason = "operator_claimed"
        elif isinstance(marker_pid, int) and worker_fate.is_alive(marker_pid, marker_start_time):
            skip_reason = "live_writer_marker"
        elif _archive_unreachable_tip_if_applicable(
            self.repo_root, branch, wt_path, self.paths.state_file, set(), issue_number
        ):
            mode = "parked"
        else:
            skip_reason = "archive_declined"

    payload["mode"] = mode
    if mode is None:
        payload["skip_reason"] = skip_reason
    kind = (
        "worktree_unsafe_stranded_salvaged"
        if mode is not None
        else "worktree_unsafe_stranded_salvage_failed"
    )
    with _wf.state_lock(self.paths.state_file):
        fresh = _wf.load_state(self.paths.state_file)
        if mode is not None or not repeats_last_salvage_failure(fresh, payload):
            fresh = self._record_event(fresh, kind, payload)
            self.write_gate.save_state(fresh)
    return mode


@records_deferral("dispatch_rework")
def dispatch_rework(
    self,
    limit: int | None = None,
    *,
    only_issues: str | None = None,
    stalled_entries: list[dict[str, int]] | None = None,
) -> CommandResult:
    launch_lock = acquire_fleet_launch_lock(self, acquire=try_acquire_fleet_lock)
    try:
        return self._dispatch_rework_impl(
            limit,
            only_issues=only_issues,
            stalled_entries=stalled_entries,
            launch_lock=launch_lock,
        )
    except StateLockBusy:
        return _wf._state_lock_busy_result(
            "rework dispatch deferred: state lock held",
            adapter=self.config.worker.harness,
            selected_count=0,
            deferred_reason="state_lock_busy",
        )
    finally:
        launch_lock.release()

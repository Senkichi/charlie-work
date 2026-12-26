from __future__ import annotations

import logging
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from .config import OrchestratorConfig
from .dead_dispatched_timer import (
    LOCAL_PARK_DEFER_FIELDS,
    LOCAL_PARK_DEFER_MAX_PASSES,
    clear_local_park_deferral,
    dead_dispatched_reap_due,
    defer_or_expire_local_park,
)
from .github import GitHubError, GitHubLike, label_names
from .labels import TransitionOutcome
from .local_lane import branch_diff_result, local_base_branch, probe_branch_ref
from .local_noop_rework_rearm import rearm_no_op_local_rework
from .paths import resolved_layout, runtime_paths
from .rework_prompts import _write_text_atomic
from .state import PASSIVE_OPEN_STATUS, load_state, load_state_locked, state_lock
from .worker_fate import persisted_failure
from .worktree import inspect_worktree_state, read_worker_outcome, worktree_path_for_branch
from .write_gate import WriteGate

if TYPE_CHECKING:
    from .worker import WorkerView

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LocalParkResult:
    status: Literal["parked", "park_failed", "no_commits", "probe_failed"]
    error: str | None = None


def publishes_pull_requests(gh: GitHubLike) -> bool:
    return bool(getattr(gh, "publishes_pull_requests", True))


def park_unpublishable_work(
    gh: GitHubLike,
    config: OrchestratorConfig,
    repo_root: Path,
    branch: str,
    issue_number: int,
    active_labels: set[str],
    failure_kind: str | None,
    write_gate: WriteGate,
) -> tuple[bool, str | None] | None:
    if publishes_pull_requests(gh):
        return None

    rearmed = rearm_no_op_local_rework(
        gh, config, repo_root, branch, issue_number, write_gate, failure_kind
    )
    if rearmed is not None:
        return rearmed

    result = write_gate.transition(gh, config.labels, issue_number, "local_work_ready")
    label_ok = write_gate.dry_run or result.outcome is TransitionOutcome.APPLIED
    if label_ok and not write_gate.dry_run:
        _post_branch_comment(gh, config, repo_root, branch, issue_number)

    state_file = write_gate.state_path
    with state_lock(state_file):
        state = load_state(state_file)
        if label_ok:
            issue_entry = (state.get("issues") or {}).get(str(issue_number))
            if isinstance(issue_entry, dict) and issue_entry.get("status") == "dispatched":
                issue_entry = {**issue_entry, "status": PASSIVE_OPEN_STATUS}
                issue_entry.pop("orphan_flagged_at", None)
                issue_entry.pop("orphan_drift_fingerprint", None)
                issue_entry.pop("orphan_drift_at", None)
                clear_local_park_deferral(issue_entry)
                state["issues"][str(issue_number)] = issue_entry
        state = write_gate.append_event(
            state,
            "local_work_ready",  # event-consumer: audit-only -- the actionable signal is the review_ready label applied inline just above (it holds the issue out of dispatch and is what the operator sees); this event is the audit record of which branch was parked and whether the label write landed
            {
                "issue_number": issue_number,
                "branch": branch,
                "failure_kind": failure_kind,
                "removed_labels": sorted(active_labels),
                "label_write_ok": label_ok,
            },
        )
        write_gate.save_state(state)
    if not label_ok:
        return False, f"review-ready label transition failed: {result.outcome.value}"
    return True, None


def _post_branch_comment(
    gh: GitHubLike,
    config: OrchestratorConfig,
    repo_root: Path,
    branch: str,
    issue_number: int,
) -> None:
    body_dir = runtime_paths(repo_root, config.runtime.state_dir).issues / f"issue-{issue_number}"
    lane_enabled = config.review_dispatch.enabled and config.auto_merge.enabled
    body_text = (
        f"Work for this issue is committed on branch `{branch}`. This repo has no "
        "remote, so nothing was pushed and no PR exists: the local review lane "
        "will pick the branch up on the next pass -- review, full test suite, "
        "and merge into the base branch all run automatically. No action is "
        "needed unless the lane escalates."
        if lane_enabled
        else (
            f"Work for this issue is committed on branch `{branch}`. This repo has no "
            "remote, so nothing was pushed and no PR exists, and the local "
            "review/merge lane is disabled (review_dispatch.enabled and "
            "auto_merge.enabled): review the branch, merge it, and close the "
            "issue."
        )
    )
    try:
        body_dir.mkdir(parents=True, exist_ok=True)
        body_path = body_dir / "review-ready-comment.md"
        _write_text_atomic(body_path, body_text)
        gh.issue_comment(issue_number, body_path)
    except (OSError, GitHubError):
        logger.warning("review-ready comment post failed issue=%d", issue_number, exc_info=True)


def park_salvageable_local_orphan(
    *,
    gh: GitHubLike,
    config: OrchestratorConfig,
    repo_root: Path | None,
    worktrees_dir: Path | None,
    state: dict[str, Any],
    issue_number: int,
    issue: dict[str, Any],
    active_labels: set[str],
    issue_labels: set[str],
    state_file: Path,
    worker_outcome: dict[str, Any] | None,
    write_gate: WriteGate,
) -> LocalParkResult | None:
    if publishes_pull_requests(gh) or repo_root is None:
        return None
    return salvage_dead_worker_commits(
        gh=gh,
        config=config,
        repo_root=repo_root,
        worktrees_dir=worktrees_dir,
        state=state,
        issue_number=issue_number,
        issue=issue,
        active_labels=active_labels,
        issue_labels=issue_labels,
        state_file=state_file,
        worker_outcome=worker_outcome,
        write_gate=write_gate,
    )


def salvage_dead_worker_commits(
    *,
    gh: GitHubLike,
    config: OrchestratorConfig,
    repo_root: Path | None,
    worktrees_dir: Path | None,
    state: dict[str, Any],
    issue_number: int,
    issue: dict[str, Any],
    active_labels: set[str],
    issue_labels: set[str],
    state_file: Path,
    worker_outcome: dict[str, Any] | None,
    write_gate: WriteGate,
) -> LocalParkResult | None:
    import charlie_work.workflow as _wf

    if repo_root is None:
        return None
    entry = (state.get("issues") or {}).get(str(issue_number))
    branch = entry.get("branch_name") if isinstance(entry, dict) else None
    if not branch:
        branch = (
            f"{config.dispatch.branch_prefix}-{issue_number}-"
            f"{_wf.slugify(str(issue.get('title') or 'work'))}"
        )
    worktree_path = (
        worktree_path_for_branch(repo_root, branch, worktrees_dir)
        if worktrees_dir is not None
        else None
    )

    ahead_count = 0
    resolved_base_ref: str | None = None
    if worktree_path is not None and worktree_path.is_dir():
        inspection = inspect_worktree_state(
            worktree_path,
            config.dispatch.base_ref,
            config.dispatch.injected_paths,
            config.dispatch.materialize_dirs,
        )
        ahead_count = inspection.ahead_count
        resolved_base_ref = inspection.resolved_base_ref
    if ahead_count <= 0:
        base_branch = resolved_base_ref or local_base_branch(repo_root) or "HEAD"
        diff, diff_error = branch_diff_result(repo_root, base_branch, branch)
        if diff is None:
            ref_exists, ref_error = probe_branch_ref(repo_root, branch)
            if ref_exists is False:
                return LocalParkResult("no_commits")
            ref_note = "exists" if ref_exists else f"unverifiable ({ref_error})"
            return LocalParkResult("probe_failed", f"{diff_error} (branch ref {ref_note})")
        if diff:
            ahead_count = 1
            resolved_base_ref = base_branch
    if ahead_count <= 0:
        return LocalParkResult("no_commits")

    salvaged, salvage_error = _wf._attempt_salvage(
        gh=gh,
        config=config,
        repo_root=repo_root,
        worktree_path=worktree_path if worktree_path is not None else repo_root,
        branch=branch,
        base_ref=resolved_base_ref or config.dispatch.base_ref,
        issue_number=issue_number,
        active_labels=active_labels,
        issue_labels=issue_labels,
        state_file=state_file,
        failure_kind=(persisted_failure(entry).kind if isinstance(entry, dict) else None),
        issue_title=issue.get("title"),
        issue=issue,
        worker_outcome=worker_outcome,
        write_gate=write_gate,
    )
    if salvaged:
        return LocalParkResult("parked")
    return LocalParkResult("park_failed", salvage_error)


def _defer_probe_failure(
    write_gate: WriteGate, issue_number: int, *, reason: str, now: datetime
) -> bool:
    state_file = write_gate.state_path
    events: list[tuple[str, dict[str, Any]]] = []
    with state_lock(state_file):
        state = load_state(state_file)
        entry = (state.get("issues") or {}).get(str(issue_number))
        if not isinstance(entry, dict):
            return True
        entry = dict(entry)
        deferred = defer_or_expire_local_park(
            entry,
            issue_number=issue_number,
            reason=reason,
            now=now,
            orphan_drift_at=entry.get("orphan_drift_at"),
            sweep_events=events,
        )
        state["issues"][str(issue_number)] = entry
        for _kind, payload in events:
            state = write_gate.append_event(state, "orphaned_worker_drift", payload)
        write_gate.save_state(state)
    return deferred


def _reset_probe_deferral(write_gate: WriteGate, state: dict[str, Any], issue_number: int) -> None:
    snapshot = (state.get("issues") or {}).get(str(issue_number))
    if not isinstance(snapshot, dict) or not any(f in snapshot for f in LOCAL_PARK_DEFER_FIELDS):
        return
    state_file = write_gate.state_path
    with state_lock(state_file):
        fresh = load_state(state_file)
        entry = (fresh.get("issues") or {}).get(str(issue_number))
        if isinstance(entry, dict):
            entry = dict(entry)
            clear_local_park_deferral(entry)
            fresh["issues"][str(issue_number)] = entry
            write_gate.save_state(fresh)


def park_or_reclaim_local_orphan(
    *,
    gh: GitHubLike,
    config: OrchestratorConfig,
    repo_root: Path | None,
    worktrees_dir: Path | None,
    state: dict[str, Any],
    issue_number: int,
    issue: dict[str, Any],
    active_labels: set[str],
    issue_labels: set[str],
    state_file: Path,
    worker_outcome: dict[str, Any] | None,
    write_gate: WriteGate,
    reclaim_results: dict[int, dict[str, Any]],
    park_verdicts: dict[int, LocalParkResult],
    now: datetime,
) -> bool:
    park_result = park_salvageable_local_orphan(
        gh=gh,
        config=config,
        repo_root=repo_root,
        worktrees_dir=worktrees_dir,
        state=state,
        issue_number=issue_number,
        issue=issue,
        active_labels=active_labels,
        issue_labels=issue_labels,
        state_file=state_file,
        worker_outcome=worker_outcome,
        write_gate=write_gate,
    )
    if park_result is not None:
        park_verdicts[issue_number] = park_result
    if park_result is not None and park_result.status == "parked":
        return True
    probe_error: str | None = None
    if park_result is not None and park_result.status == "probe_failed":
        probe_error = park_result.error or park_result.status
        if _defer_probe_failure(write_gate, issue_number, reason=probe_error, now=now):
            return True
    else:
        _reset_probe_deferral(write_gate, state, issue_number)

    needs_ready = config.labels.ready not in issue_labels
    label_result = write_gate.apply_issue_labels(
        gh,
        config.labels,
        issue_number,
        add=(config.labels.ready,) if needs_ready else (),
        remove=sorted(active_labels),
        to_state="ready",
        cause="session_failed_relabeled",
    )
    label_write_ok = label_result.ok
    reclaim_results[issue_number] = {
        "removed_labels": sorted(active_labels),
        "added_ready": needs_ready,
        "label_write_ok": label_write_ok,
    }
    if park_result is not None and park_result.status == "park_failed":
        reclaim_results[issue_number]["salvage_failed"] = True
        reclaim_results[issue_number]["salvage_error"] = park_result.error
    elif probe_error is not None:
        reclaim_results[issue_number]["salvage_failed"] = True
        reclaim_results[issue_number]["salvage_error"] = (
            f"branch probe failed {LOCAL_PARK_DEFER_MAX_PASSES} consecutive passes: {probe_error}"
        )
        park_verdicts.pop(issue_number, None)
        _reset_probe_deferral(write_gate, state, issue_number)
    return False


def park_backstop_due_local_orphans(
    *,
    gh: GitHubLike,
    config: OrchestratorConfig,
    repo_root: Any,
    worktrees_dir: Path | None,
    state: dict[str, Any],
    state_file: Path,
    no_pr_orphans: Iterable[int],
    issues_by_number: Mapping[int, dict[str, Any]],
    worker_outcomes: Mapping[int, dict[str, Any] | None],
    reclaim_results: Mapping[int, dict[str, Any]],
    escalations: Sequence[Collection[int]],
    park_verdicts: Mapping[int, "LocalParkResult"],
    dead_dispatched_reap_minutes: float,
    now: datetime,
    write_gate: WriteGate,
) -> dict[int, str]:
    if not isinstance(repo_root, Path) or publishes_pull_requests(gh):
        return {}
    escalated = {number for group in escalations for number in group}
    deferred: dict[int, str] = {}
    for issue_number in no_pr_orphans:
        prior_verdict = park_verdicts.get(issue_number)
        if prior_verdict is not None:
            if prior_verdict.status in ("park_failed", "probe_failed"):
                deferred[issue_number] = prior_verdict.error or prior_verdict.status
            continue
        if issue_number in reclaim_results or issue_number in escalated:
            continue
        issue = issues_by_number.get(issue_number)
        if issue is None:
            continue
        issue_labels = label_names(issue)
        if issue_labels & config.labels.terminal:
            continue
        entry = (state.get("issues") or {}).get(str(issue_number))
        if not isinstance(entry, dict) or not dead_dispatched_reap_due(
            state=state,
            entry=entry,
            dead_dispatched_reap_minutes=dead_dispatched_reap_minutes,
            now=now,
        ):
            continue
        fresh = load_state_locked(state_file)
        fresh_entry = (fresh.get("issues") or {}).get(str(issue_number))
        if not isinstance(fresh_entry, dict) or not dead_dispatched_reap_due(
            state=fresh,
            entry=fresh_entry,
            dead_dispatched_reap_minutes=dead_dispatched_reap_minutes,
            now=now,
        ):
            continue
        park_result = park_salvageable_local_orphan(
            gh=gh,
            config=config,
            repo_root=repo_root,
            worktrees_dir=worktrees_dir,
            state=fresh,
            issue_number=issue_number,
            issue=issue,
            active_labels=issue_labels & config.labels.active,
            issue_labels=issue_labels,
            state_file=state_file,
            worker_outcome=worker_outcomes.get(issue_number),
            write_gate=write_gate,
        )
        if park_result is not None and park_result.status in (
            "park_failed",
            "probe_failed",
        ):
            deferred[issue_number] = park_result.error or park_result.status
    return deferred


def park_labelless_dead_local_session(
    *,
    gh: GitHubLike,
    config: OrchestratorConfig,
    repo_root: Any,
    issue_labels: set[str],
    worker: WorkerView,
    write_gate: WriteGate,
) -> bool:
    if not isinstance(repo_root, Path) or publishes_pull_requests(gh):
        return False
    if issue_labels & config.labels.terminal:
        return False
    issue_number = worker.issue_number
    state_file = write_gate.state_path
    entry = (load_state_locked(state_file).get("issues") or {}).get(str(issue_number))
    if not isinstance(entry, dict) or entry.get("status") != "dispatched":
        return False
    if worker.branch and not entry.get("branch_name"):
        entry = {**entry, "branch_name": worker.branch}
    worktree_path = Path(worker.worktree_path or "")
    result = park_salvageable_local_orphan(
        gh=gh,
        config=config,
        repo_root=repo_root,
        worktrees_dir=resolved_layout(config, repo_root).worktrees,
        state={"issues": {str(issue_number): entry}},
        issue_number=issue_number,
        issue={},
        active_labels=set(),
        issue_labels=issue_labels,
        state_file=state_file,
        worker_outcome=(
            read_worker_outcome(worktree_path)
            if worktree_path.name and worktree_path.is_dir()
            else None
        ),
        write_gate=write_gate,
    )
    return result is not None and result.status == "parked"

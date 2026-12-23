from __future__ import annotations


from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..config import (
    DETERMINISTIC_ESCALATION_FAILURE_KINDS,
    DETERMINISTIC_JUDGMENT_ESCALATION_FAILURE_KINDS,
    OrchestratorConfig,
)
from ..dispatch_selection import (
    _credit_worker_death,
    _windowed_redispatch_at,
    _windowed_worker_death_at,
)
from ..escalation import _escalate_issue, _escalation_edge
from ..github import (
    GitHubLike,
)
from ..host import current as _host_current
from ..labels import TransitionOutcome
from ..restart_intensity import (
    Cap,
    Moment,
    RestartHistory,
    judge_redispatch,
    judge_stall,
    restart_caps,
)
from ..review_decision import review_decision
from ..rework_attempt_exemption import exempt_provider_throttle_rework_death
from ..rework_prompts import _write_rework_prompt
from ..state import (
    load_state,
    state_lock,
)
from ..throttle_signatures import is_provider_throttle_failure
from ..worker import WorkerView
from ..worktree import (
    SalvagePushResult,
    salvage_push_stranded_commits,
    worktree_ahead_of_sha,
)
from ..write_gate import WriteGate, require_write_gate
from .effects_sessions import _is_startup_death, _worker_death_bounded_runtime_seconds


def _rework_pr_for_worker(
    open_prs_by_issue: dict[int, list[dict[str, Any]]],
    worker: WorkerView,
) -> dict[str, Any] | None:
    prs = open_prs_by_issue.get(worker.issue_number, [])
    if not prs:
        return None
    for pr in prs:
        if pr.get("headRefName") == worker.branch:
            return pr
    return min(prs, key=lambda pr: int(pr["number"]))


def _reap_restore_rework_requested(
    state_file: Path,
    gh: GitHubLike,
    config: OrchestratorConfig,
    open_prs_by_issue: dict[int, list[dict[str, Any]]],
    worker: WorkerView,
    failure_kind: str | None = None,
    *,
    repo_root: Path | None = None,
    write_gate: WriteGate,
) -> None:
    write_gate = require_write_gate(write_gate)
    pr_data = _rework_pr_for_worker(open_prs_by_issue, worker)
    if pr_data is None:
        return

    pr_number = int(pr_data["number"])
    live_head_sha = pr_data.get("headRefOid")
    prs_dir = state_file.parent / "prs"
    rework_prompt_path = prs_dir / f"pr-{pr_number}" / "rework-prompt.md"

    with state_lock(state_file):
        state = load_state(state_file)
        entry = state["issues"].get(str(worker.issue_number), {})
        if not isinstance(entry, dict) or entry.get("status") != "dispatched":
            return

    resolved_decision = review_decision(prs_dir / f"pr-{pr_number}", None, live_head_sha)
    has_request_changes = (
        resolved_decision.decision == "request_changes" and not resolved_decision.stale
    )
    if not has_request_changes:
        return

    salvage_result: SalvagePushResult | None = None
    if repo_root is not None and live_head_sha and worker.branch and worker.worktree_path:
        salvage_result = salvage_push_stranded_commits(
            repo_root,
            worker.branch,
            Path(worker.worktree_path),
            base_ref=config.dispatch.base_ref,
            dry_run=write_gate.dry_run,
        )

    if salvage_result is not None and salvage_result.pushed:
        with state_lock(state_file):
            state = load_state(state_file)
            entry = state["issues"].get(str(worker.issue_number), {})
            if not isinstance(entry, dict) or entry.get("status") != "dispatched":
                return
            entry["status"] = "rework_requested"
            entry["dispatched_at"] = None
            state["issues"][str(worker.issue_number)] = entry
            state = write_gate.append_event(
                state,
                "rework_stranded_commits_salvaged",
                {
                    "issue_number": worker.issue_number,
                    "pr_number": pr_number,
                    "previous_status": "dispatched",
                    "new_status": "rework_requested",
                    "reason": "dead_rework_worker_salvaged",
                    "failure_kind": failure_kind,
                    "commit_count": salvage_result.commit_count,
                    "old_remote_sha": salvage_result.old_remote_sha,
                    "new_remote_sha": salvage_result.new_remote_sha,
                },
            )
            write_gate.save_state(state)
        result = write_gate.transition(gh, config.labels, worker.issue_number, "rework_requested")
        if result.outcome != TransitionOutcome.APPLIED:
            with state_lock(state_file):
                state = load_state(state_file)
                entry = state["issues"].get(str(worker.issue_number), {})
                entry["label_error"] = {
                    "edge": "rework_requested",
                    "outcome": result.outcome.value,
                    "add_failures": result.add_failures,
                    "remove_failures": result.remove_failures,
                }
                state["issues"][str(worker.issue_number)] = entry
                write_gate.save_state(state)
        return

    with state_lock(state_file):
        state = load_state(state_file)
        entry = state["issues"].get(str(worker.issue_number), {})
        if not isinstance(entry, dict) or entry.get("status") != "dispatched":
            return

        has_rework_prompt = rework_prompt_path.exists()

        provider_throttled = is_provider_throttle_failure(failure_kind)

        redispatch_at = _windowed_redispatch_at(
            entry, window_minutes=config.watchdog.redispatch_window_minutes
        )

        terminal_failure = failure_kind in DETERMINISTIC_ESCALATION_FAILURE_KINDS
        deterministic_judgment = failure_kind in DETERMINISTIC_JUDGMENT_ESCALATION_FAILURE_KINDS
        immediate_escalation = terminal_failure or deterministic_judgment

        death_credited = not immediate_escalation and not provider_throttled
        if death_credited:
            worker_death_at_raw = _credit_worker_death(entry, kind=failure_kind)
            worker_death_at = _windowed_worker_death_at(
                {**entry, "worker_death_at": worker_death_at_raw},
                window_minutes=config.watchdog.redispatch_window_minutes,
            )
        else:
            worker_death_at = _windowed_worker_death_at(
                entry, window_minutes=config.watchdog.redispatch_window_minutes
            )

        death_count = len(worker_death_at)
        verdict = judge_stall(
            RestartHistory(
                redispatch_at=tuple(redispatch_at),
                worker_death_at=tuple(worker_death_at),
            ),
            restart_caps(config.watchdog),
            moment=Moment.AFTER_THIS_ATTEMPT,
            death_kind=failure_kind,
        )

        if verdict is not None:
            if verdict.cap is Cap.DETERMINISTIC:
                reason = failure_kind
            elif verdict.cap is Cap.WORKER_DEATH_LOOP:
                reason = "worker_death_loop"
            else:
                reason = "redispatch_cap_exceeded"
            reason_class = "judgment" if deterministic_judgment else "mechanical"
            issue_extra: dict[str, Any] = {
                "redispatch_at": redispatch_at,
                "dispatched_at": None,
            }
            event_payload: dict[str, Any] = {
                "issue_number": worker.issue_number,
                "pr_number": pr_number,
                "failure_kind": failure_kind,
                "previous_status": "dispatched",
                "reason": "dead_rework_session_escalated",
                "redispatch_count": len(redispatch_at),
            }
            if death_credited:
                issue_extra["worker_death_at"] = worker_death_at_raw
            if verdict.cap is Cap.WORKER_DEATH_LOOP:
                event_payload["reason"] = "worker_death_loop"
                event_payload["worker_death_count"] = death_count
                if live_head_sha and worker.worktree_path:
                    stranded, _err = worktree_ahead_of_sha(
                        Path(worker.worktree_path), live_head_sha
                    )
                    if stranded is not None:
                        issue_extra["stranded_commits"] = stranded
                        event_payload["stranded_commits"] = stranded
            state = _escalate_issue(
                state,
                worker.issue_number,
                reason=reason,
                reason_class=reason_class,
                issue_extra=issue_extra,
            )
            state = write_gate.append_event(
                state,
                "session_failed_escalated",
                event_payload,
            )
            write_gate.save_state(state)
        else:
            dispatched_at = entry.get("dispatched_at")
            entry["status"] = "rework_requested"
            entry["dispatched_at"] = None
            entry["redispatch_at"] = redispatch_at
            if death_credited:
                entry["worker_death_at"] = worker_death_at_raw
            state["issues"][str(worker.issue_number)] = entry
            startup_death = _is_startup_death(
                failure_kind, _worker_death_bounded_runtime_seconds(worker)
            )
            state["prs"][str(pr_number)] = {
                **state.get("prs", {}).get(str(pr_number), {}),
                "last_rework_failure_kind": failure_kind,
                "last_rework_was_startup_death": startup_death,
            }
            throttle_exempt = exempt_provider_throttle_rework_death(
                state,
                worker.issue_number,
                entry,
                failure_kind,
                dispatched_at=dispatched_at,
                pr_number=pr_number,
                source="dead_rework_session_restore",
                write_gate=write_gate,
            )
            state = write_gate.append_event(
                state,
                "rework_requeued",
                {
                    "issue_number": worker.issue_number,
                    "pr_number": pr_number,
                    "failure_kind": failure_kind,
                    "previous_status": "dispatched",
                    "reason": "dead_rework_session_recovered",
                    "has_request_changes": has_request_changes,
                    "has_rework_prompt": has_rework_prompt,
                    "startup_death": startup_death,
                    "provider_throttle_exempt": throttle_exempt,
                },
            )
            write_gate.save_state(state)

    edge = (
        _escalation_edge("redispatch_escalated", reason_class)
        if verdict is not None
        else "rework_requested"
    )
    result = write_gate.transition(gh, config.labels, worker.issue_number, edge)
    if result.outcome != TransitionOutcome.APPLIED:
        with state_lock(state_file):
            state = load_state(state_file)
            entry = state["issues"].get(str(worker.issue_number), {})
            entry["label_error"] = {
                "edge": edge,
                "outcome": result.outcome.value,
                "add_failures": result.add_failures,
                "remove_failures": result.remove_failures,
            }
            state["issues"][str(worker.issue_number)] = entry
            write_gate.save_state(state)


def _is_pr_updated_at_older_than(
    pr: dict[str, Any],
    now: datetime,
    minutes: int,
) -> bool:
    updated_at = pr.get("updatedAt")
    if not updated_at:
        return False
    try:
        updated = datetime.fromisoformat(str(updated_at).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return False
    if updated.tzinfo is None:
        updated = updated.replace(tzinfo=UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    return (now - updated).total_seconds() > minutes * 60


def _is_pre_review_rework_candidate(
    pr: dict[str, Any],
    config: OrchestratorConfig,
    now: datetime,
) -> tuple[bool, str]:
    mergeable = str(pr.get("mergeable") or "").upper()
    if mergeable == "CONFLICTING":
        return True, "merge_conflict"

    merge_state = str(pr.get("mergeStateStatus") or "").upper()
    if merge_state == "DIRTY":
        return True, "rework_branch_conflict"

    stale_minutes = config.watchdog.pre_review_rework_stale_minutes
    if stale_minutes <= 0:
        return False, ""

    status_rollup = pr.get("statusCheckRollup")
    if "statusCheckRollup" not in pr or status_rollup:
        return False, ""

    if _is_pr_updated_at_older_than(pr, now, stale_minutes):
        return True, "stale_empty_checks"

    return False, ""


def _route_dead_worker_to_pre_review_rework(
    state_file: Path,
    gh: GitHubLike,
    config: OrchestratorConfig,
    pr: dict[str, Any],
    issue_number: int,
    reason: str,
    *,
    failure_kind: str | None,
    write_gate: WriteGate,
) -> dict[str, Any] | None:
    write_gate = require_write_gate(write_gate)
    pr_number = int(pr["number"])
    if reason == "merge_conflict":
        summary = (
            "The PR branch has a merge conflict with the base branch. "
            "Rebase the branch onto the current base branch, resolve the conflicts, "
            "and push. The code changes are already approved; do not re-litigate the review."
        )
    elif reason == "rework_branch_conflict":
        summary = (
            "The rework branch conflicts with the current base branch; GitHub cannot "
            "build the merge ref, so no pull_request CI will run. Resolve the conflicts "
            "manually and push."
        )
        if failure_kind is None:
            failure_kind = "rework_branch_conflict"
    else:
        summary = (
            "The PR was opened but no CI checks have been created after the stale threshold. "
            "Rebase the branch onto the current base branch and push to trigger a fresh CI run. "
            "The existing changes are pre-approved; do not re-litigate the review."
        )

    with state_lock(state_file):
        state = load_state(state_file)
        state.setdefault("issues", {})
        state.setdefault("prs", {})
        entry = state["issues"].get(str(issue_number), {})
        if not isinstance(entry, dict):
            entry = {}
        current_status = entry.get("status")
        if current_status in ("rework_requested", "escalated"):
            return None

        throttle_exempt = exempt_provider_throttle_rework_death(
            state,
            issue_number,
            entry,
            failure_kind,
            dispatched_at=entry.get("dispatched_at"),
            pr_number=pr_number,
            source="dead_pre_review_rework_route",
            write_gate=write_gate,
        )
        redispatch_at = _windowed_redispatch_at(
            entry, window_minutes=config.watchdog.redispatch_window_minutes
        )
        verdict = judge_redispatch(
            len(redispatch_at),
            restart_caps(config.watchdog),
            moment=Moment.BEFORE_NEXT_ATTEMPT,
            failure_kind=failure_kind,
            throttle_exempt=throttle_exempt,
        )
        if not throttle_exempt:
            redispatch_at = redispatch_at + [
                _host_current().clock.now().isoformat().replace("+00:00", "Z")
            ]

        deterministic_judgment = failure_kind in DETERMINISTIC_JUDGMENT_ESCALATION_FAILURE_KINDS
        if verdict is not None:
            reason_class = "judgment" if deterministic_judgment else "mechanical"
            state = _escalate_issue(
                state,
                issue_number,
                reason=(
                    failure_kind if verdict.cap is Cap.DETERMINISTIC else "redispatch_cap_exceeded"
                ),
                reason_class=reason_class,
                issue_extra={
                    "redispatch_at": redispatch_at,
                    "pre_review_rework_reason": reason,
                },
            )
            write_gate.save_state(state)
            edge = _escalation_edge("redispatch_escalated", reason_class)
            result = write_gate.transition(gh, config.labels, issue_number, edge)
            if result.outcome != TransitionOutcome.APPLIED:
                entry = state["issues"].get(str(issue_number), {})
                if isinstance(entry, dict):
                    entry = {
                        **entry,
                        "label_error": {
                            "edge": edge,
                            "outcome": result.outcome.value,
                            "add_failures": result.add_failures,
                            "remove_failures": result.remove_failures,
                        },
                    }
                    state["issues"][str(issue_number)] = entry
                    write_gate.save_state(state)
            return {
                "issue_number": issue_number,
                "pr_number": pr_number,
                "reason": reason,
                "escalated": True,
                "escalation_reason": state["issues"][str(issue_number)]["escalation_reason"],
            }

        repo_root = getattr(gh, "repo_root", None)
        _write_rework_prompt(state_file, pr, issue_number, summary, config, repo_root=repo_root)
        entry = {
            **entry,
            "number": issue_number,
            "status": "rework_requested",
            "dispatched_at": None,
            "pre_review_rework_reason": reason,
        }
        state["issues"][str(issue_number)] = entry
        state["prs"][str(pr_number)] = {
            **state["prs"].get(str(pr_number), {}),
            "number": pr_number,
            "issue_number": issue_number,
            "status": "rework_requested",
        }
        state = write_gate.append_event(
            state,
            # event-consumer: audit-only -- records a rework routing decision already
            "pre_review_rework_routed",
            {
                "issue_number": issue_number,
                "pr_number": pr_number,
                "reason": reason,
                "failure_kind": failure_kind,
            },
        )
        write_gate.save_state(state)

    result = write_gate.transition(gh, config.labels, issue_number, "rework_requested")
    label_error = None
    if result.outcome != TransitionOutcome.APPLIED:
        label_error = {
            "edge": "rework_requested",
            "outcome": result.outcome.value,
            "add_failures": result.add_failures,
            "remove_failures": result.remove_failures,
        }
        with state_lock(state_file):
            state = load_state(state_file)
            entry = state["issues"].get(str(issue_number), {})
            if isinstance(entry, dict):
                entry = {**entry, "label_error": label_error}
                state["issues"][str(issue_number)] = entry
                write_gate.save_state(state)

    return {
        "issue_number": issue_number,
        "pr_number": pr_number,
        "reason": reason,
        "label_error": label_error,
    }

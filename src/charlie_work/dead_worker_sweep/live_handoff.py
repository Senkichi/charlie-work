from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

from .. import worker_fate
from ..blocked_worker_escalation import is_exempt_blocked
from ..config import WORKER_OUTCOME_FILENAME
from ..worktree import read_worker_outcome, worktree_path_for_branch

ROUTED_OUTCOME_KEY = "live_handoff_routed_outcome_at"


def collect_stale_live_handoff_pids(
    live_pid_entries: dict[int, dict[str, Any]],
    *,
    worker_outcome_finalize_minutes: int,
    repo_root: Path | None,
    worktrees_dir: Path | None,
    now: datetime,
    sessions_dir: Path,
    on_fate: Callable[[worker_fate.WorkerFate], None] | None = None,
) -> dict[int, dict[str, Any]]:
    candidates: dict[int, dict[str, Any]] = {}
    if (
        not live_pid_entries
        or worker_outcome_finalize_minutes <= 0
        or repo_root is None
        or worktrees_dir is None
    ):
        return candidates

    for issue_number, live_entry in live_pid_entries.items():
        branch = live_entry.get("branch_name")
        if not branch:
            continue
        worktree_path = worktree_path_for_branch(repo_root, branch, worktrees_dir)
        try:
            outcome_mtime = datetime.fromtimestamp(
                (worktree_path / WORKER_OUTCOME_FILENAME).stat().st_mtime, tz=UTC
            )
        except OSError:
            continue
        outcome_at = outcome_mtime.isoformat()
        if live_entry.get(ROUTED_OUTCOME_KEY) == outcome_at:
            continue
        outcome_age = now - outcome_mtime
        worker_outcome = read_worker_outcome(worktree_path)

        outcome_evidence = worker_fate.OutcomeEvidence(
            source=worker_fate.EvidenceSource.WORKTREE,
            written_at=outcome_mtime,
            outcome=worker_outcome.get("outcome") if isinstance(worker_outcome, dict) else None,
            push_succeeded=(
                worker_outcome.get("push_succeeded") if isinstance(worker_outcome, dict) else None
            ),
            pr_created=(
                worker_outcome.get("pr_created") if isinstance(worker_outcome, dict) else None
            ),
            head_sha=worker_outcome.get("head_sha") if isinstance(worker_outcome, dict) else None,
            raw=worker_outcome if isinstance(worker_outcome, dict) else {},
        )
        fate = worker_fate.resolve_fate(
            worker_fate.FateEvidence(
                issue_number=issue_number,
                adapter=live_entry.get("adapter") or "unknown",
                dispatched_at=worker_fate.parse_iso_timestamp(live_entry.get("dispatched_at")),
                pid_alive=True,
                health=None,
                terminal=None,
                worktree_outcome=outcome_evidence,
                branch=worker_fate.BranchEvidence(
                    remote_head_sha=None,
                    remote_ahead=None,
                    unpushed=None,
                    open_pr_number=None,
                    pr_known=False,
                ),
                failure=None,
            ),
            now=now,
        )
        if on_fate is not None:
            on_fate(fate)

        fresh_outcome = fate.basis.outcome
        if (
            fresh_outcome is None
            or (
                isinstance(fate, worker_fate.Blocked)
                and not is_exempt_blocked(
                    fate, sessions_dir=sessions_dir, issue_number=issue_number
                )
            )
            or fresh_outcome.push_succeeded is not True
            or fresh_outcome.pr_created is not False
        ):
            continue
        candidates[issue_number] = {
            "branch": branch,
            "worktree_path": worktree_path,
            "worker_outcome": worker_outcome,
            "worker_pid": live_entry.get("worker_pid"),
            "outcome_age_minutes": outcome_age.total_seconds() / 60,
            "outcome_at": outcome_at,
        }
    return candidates

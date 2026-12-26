from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import worker_fate
from .blocked_worker_escalation import resolve_fate_exempting_blocked
from .config import WORKER_OUTCOME_FILENAME
from .state import parse_iso_timestamp


def outcome_evidence(
    raw: dict[str, Any] | None,
    *,
    source: worker_fate.EvidenceSource,
    written_at: datetime | None,
) -> worker_fate.OutcomeEvidence | None:
    if not isinstance(raw, dict):
        return None
    return worker_fate.OutcomeEvidence(
        source=source,
        written_at=written_at,
        outcome=raw.get("outcome"),
        push_succeeded=raw.get("push_succeeded"),
        pr_created=raw.get("pr_created"),
        head_sha=raw.get("head_sha"),
        raw=raw,
    )


def _adapter(entry: object) -> str:
    return str(entry.get("adapter") or "unknown") if isinstance(entry, dict) else "unknown"


def resolve_no_pr_orphan_fate(
    *,
    issue_number: int,
    entry: object,
    terminal: dict[str, Any] | None,
    worktree_path: Path | None,
    worktree_outcome_raw: dict[str, Any] | None,
    now: datetime,
) -> worker_fate.WorkerFate:
    terminal_evidence: worker_fate.TerminalEvidence | None = None
    if isinstance(terminal, dict):
        ended_at = parse_iso_timestamp(terminal.get("ended_at")) or now
        outcome_written_at = parse_iso_timestamp(terminal.get("worker_outcome_written_at"))
        terminal_evidence = worker_fate.TerminalEvidence(
            ended_at=ended_at,
            exit_code=terminal.get("exit_code"),
            outcome=outcome_evidence(
                terminal.get("worker_outcome"),
                source=worker_fate.EvidenceSource.TERMINAL,
                written_at=outcome_written_at or ended_at,
            ),
        )
    worktree_evidence: worker_fate.OutcomeEvidence | None = None
    if worktree_path is not None:
        try:
            worktree_mtime = datetime.fromtimestamp(
                (worktree_path / WORKER_OUTCOME_FILENAME).stat().st_mtime, tz=UTC
            )
        except OSError:
            worktree_mtime = None
        worktree_evidence = outcome_evidence(
            worktree_outcome_raw,
            source=worker_fate.EvidenceSource.WORKTREE,
            written_at=worktree_mtime,
        )
    persisted = worker_fate.persisted_failure(entry if isinstance(entry, dict) else {})
    return worker_fate.resolve_fate(
        worker_fate.FateEvidence(
            issue_number=issue_number,
            adapter=_adapter(entry),
            dispatched_at=parse_iso_timestamp(
                entry.get("dispatched_at") if isinstance(entry, dict) else None
            ),
            pid_alive=False,
            health=None,
            terminal=terminal_evidence,
            worktree_outcome=worktree_evidence,
            branch=worker_fate.BranchEvidence(
                remote_head_sha=None,
                remote_ahead=None,
                unpushed=None,
                open_pr_number=None,
                pr_known=True,
            ),
            failure=persisted.as_evidence(),
        ),
        now=now,
    )


def resolve_pushed_orphan_fate(
    *,
    issue_number: int,
    entry: object,
    precompute: worker_fate.WorkerFate,
    remote_head_sha: str | None,
    ahead_count: int | None,
    now: datetime,
    sessions_dir: Path,
) -> worker_fate.WorkerFate:
    outcome = precompute.basis.outcome
    return resolve_fate_exempting_blocked(
        worker_fate.FateEvidence(
            issue_number=issue_number,
            adapter=_adapter(entry),
            dispatched_at=parse_iso_timestamp(
                entry.get("dispatched_at") if isinstance(entry, dict) else None
            ),
            pid_alive=False,
            health=None,
            terminal=None,
            worktree_outcome=outcome,
            branch=worker_fate.BranchEvidence(
                remote_head_sha=remote_head_sha,
                remote_ahead=ahead_count,
                unpushed=None,
                open_pr_number=None,
                pr_known=True,
            ),
            failure=None,
        ),
        sessions_dir=sessions_dir,
        issue_number=issue_number,
        now=now,
    )

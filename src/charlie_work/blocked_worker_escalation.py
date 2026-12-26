from __future__ import annotations

import dataclasses
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from . import worker_fate
from .claude_code import worker_permission_denied
from .rework_outcome import blocked_worker_outcome
from .worktree import worktree_path_for_branch


def escalatable_blocked_outcome(
    outcome: dict[str, Any] | None, *, sessions_dir: Path, issue_number: int
) -> dict[str, Any] | None:
    if outcome is None:
        return None
    detail = str(outcome.get("detail") or "")
    if worker_permission_denied(sessions_dir, issue_number, detail):
        return None
    return outcome


def is_exempt_blocked(
    fate: worker_fate.WorkerFate, *, sessions_dir: Path, issue_number: int
) -> bool:
    if not isinstance(fate, worker_fate.Blocked) or fate.basis.outcome is None:
        return False
    return (
        escalatable_blocked_outcome(
            dict(fate.basis.outcome.raw), sessions_dir=sessions_dir, issue_number=issue_number
        )
        is None
    )


def resolve_fate_exempting_blocked(
    evidence: worker_fate.FateEvidence,
    *,
    sessions_dir: Path,
    issue_number: int,
    now: datetime,
) -> worker_fate.WorkerFate:
    fate = worker_fate.resolve_fate(evidence, now=now)
    if not is_exempt_blocked(fate, sessions_dir=sessions_dir, issue_number=issue_number):
        return fate
    worktree_outcome = evidence.worktree_outcome
    terminal = evidence.terminal
    return worker_fate.resolve_fate(
        dataclasses.replace(
            evidence,
            worktree_outcome=(
                dataclasses.replace(worktree_outcome, outcome=None)
                if worktree_outcome is not None
                else None
            ),
            terminal=(
                dataclasses.replace(
                    terminal,
                    outcome=(
                        dataclasses.replace(terminal.outcome, outcome=None)
                        if terminal.outcome is not None
                        else None
                    ),
                )
                if terminal is not None
                else None
            ),
        ),
        now=now,
    )


def dead_worker_blocked_outcome(
    *,
    pr_data: dict[str, Any],
    entry: dict[str, Any],
    issue_number: int,
    sessions_dir: Path,
    repo_root: Any,
    worktrees_dir: Path | None,
    on_fate: Callable[[worker_fate.WorkerFate], None] | None,
) -> dict[str, Any] | None:
    import charlie_work.workflow as _wf

    branch = pr_data.get("headRefName") or entry.get("branch_name")
    worktree_path = (
        worktree_path_for_branch(repo_root, branch, worktrees_dir)
        if branch and isinstance(repo_root, Path) and worktrees_dir is not None
        else None
    )
    return escalatable_blocked_outcome(
        blocked_worker_outcome(
            worktree_path,
            issue_number=issue_number,
            dispatched_at=_wf._parse_iso_timestamp(entry.get("dispatched_at")),
            pr_number=pr_data.get("number") if isinstance(pr_data.get("number"), int) else None,
            on_fate=on_fate,
            sessions_dir=sessions_dir,
        ),
        sessions_dir=sessions_dir,
        issue_number=issue_number,
    )

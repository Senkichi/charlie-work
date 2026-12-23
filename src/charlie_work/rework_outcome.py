from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import worker_fate
from .config import WORKER_OUTCOME_FILENAME
from .instrumentation import log_event
from .no_op_rework_body import _body_content_sha256
from .process_utils import find_worker_terminal_status
from .rework_prompts import _write_text_atomic
from .state import load_state, state_lock
from .worktree import (
    read_worker_outcome,
    remote_branch_head_sha,
    worktree_path_for_branch,
)
from .write_gate import WriteGate

if TYPE_CHECKING:
    from .github import GitHubLike

logger = logging.getLogger(__name__)

APPLIED_HEADS_KEY = "rework_outcome_applied_heads"

APPLIED_BODIES_KEY = "rework_outcome_applied_bodies"


def _applied_body_sha256(body: object) -> str:
    return _body_content_sha256(body.strip() if isinstance(body, str) else body)


def _emit_event(
    state_file: Path,
    write_gate: WriteGate,
    emit: Callable[[dict[str, Any]], dict[str, Any]],
) -> None:
    with state_lock(state_file):
        state = load_state(state_file)
        write_gate.save_state(emit(state))


def _load_issue_branch(state_file: Path, issue_number: int) -> str | None:
    with state_lock(state_file):
        state = load_state(state_file)
    entry = state.get("issues", {}).get(str(issue_number), {})
    if not isinstance(entry, dict):
        return None
    branch = entry.get("branch_name")
    return branch if isinstance(branch, str) and branch else None


def _outcome_evidence(
    outcome: dict[str, Any] | None,
    *,
    source: worker_fate.EvidenceSource,
    written_at: datetime | None = None,
) -> worker_fate.OutcomeEvidence | None:
    if not isinstance(outcome, dict):
        return None
    return worker_fate.OutcomeEvidence(
        source=source,
        written_at=written_at,
        outcome=outcome.get("outcome"),
        push_succeeded=outcome.get("push_succeeded"),
        pr_created=outcome.get("pr_created"),
        head_sha=outcome.get("head_sha"),
        raw=outcome,
    )


def _read_rework_outcome(
    sessions_dir: Path,
    repo_root: Path,
    worktrees_dir: Path,
    issue_number: int,
    branch: str | None,
    *,
    dispatched_at: datetime | None = None,
    live_head_sha: str | None = None,
    on_fate: Callable[[worker_fate.WorkerFate], None] | None = None,
) -> dict[str, Any] | None:
    terminal_evidence: worker_fate.TerminalEvidence | None = None
    record = find_worker_terminal_status(sessions_dir, issue_number)
    if isinstance(record, dict):
        ended_at = worker_fate.parse_iso_timestamp(record.get("ended_at"))
        terminal_written_at = (
            worker_fate.parse_iso_timestamp(record.get("worker_outcome_written_at")) or ended_at
        )
        terminal_evidence = worker_fate.TerminalEvidence(
            ended_at=ended_at or datetime.now(UTC),
            exit_code=record.get("exit_code"),
            outcome=_outcome_evidence(
                record.get("worker_outcome"),
                source=worker_fate.EvidenceSource.TERMINAL,
                written_at=terminal_written_at,
            ),
        )

    worktree_outcome_evidence: worker_fate.OutcomeEvidence | None = None
    if branch:
        worktree_path = worktree_path_for_branch(repo_root, branch, worktrees_dir)
        try:
            outcome_mtime: datetime | None = datetime.fromtimestamp(
                (worktree_path / WORKER_OUTCOME_FILENAME).stat().st_mtime, tz=UTC
            )
        except OSError:
            outcome_mtime = None
        worktree_outcome_evidence = _outcome_evidence(
            read_worker_outcome(worktree_path),
            source=worker_fate.EvidenceSource.WORKTREE,
            written_at=outcome_mtime,
        )

    fate = worker_fate.resolve_fate(
        worker_fate.FateEvidence(
            issue_number=issue_number,
            adapter="unknown",
            dispatched_at=dispatched_at,
            pid_alive=False,
            health=None,
            terminal=terminal_evidence,
            worktree_outcome=worktree_outcome_evidence,
            branch=worker_fate.BranchEvidence(
                remote_head_sha=live_head_sha,
                remote_ahead=None,
                unpushed=None,
                open_pr_number=None,
                pr_known=False,
            ),
            failure=None,
        ),
        now=datetime.now(UTC),
    )
    if on_fate is not None:
        on_fate(fate)
    return dict(fate.basis.outcome.raw) if fate.basis.outcome is not None else None


def fresh_completed_worker_outcome(
    worktree_path: Path | None,
    *,
    issue_number: int,
    live_head_sha: str | None,
    dispatched_at: datetime | None,
    pr_number: int | None = None,
    on_fate: Callable[[worker_fate.WorkerFate], None] | None = None,
) -> dict[str, Any] | None:
    if worktree_path is None or not live_head_sha or dispatched_at is None:
        return None
    try:
        outcome_mtime = datetime.fromtimestamp(
            (worktree_path / WORKER_OUTCOME_FILENAME).stat().st_mtime, tz=UTC
        )
    except OSError:
        return None
    outcome = read_worker_outcome(worktree_path)
    outcome_evidence = _outcome_evidence(
        outcome, source=worker_fate.EvidenceSource.WORKTREE, written_at=outcome_mtime
    )
    if outcome_evidence is None:
        return None

    fate = worker_fate.resolve_fate(
        worker_fate.FateEvidence(
            issue_number=issue_number,
            adapter="unknown",
            dispatched_at=dispatched_at,
            pid_alive=False,
            health=None,
            terminal=None,
            worktree_outcome=outcome_evidence,
            branch=worker_fate.BranchEvidence(
                remote_head_sha=live_head_sha,
                remote_ahead=None,
                unpushed=None,
                open_pr_number=pr_number,
                pr_known=pr_number is not None,
            ),
            failure=None,
        ),
        now=datetime.now(UTC),
    )
    if on_fate is not None:
        on_fate(fate)

    resolved = fate.basis.outcome
    if (
        not isinstance(fate, worker_fate.Blocked)
        and resolved is not None
        and resolved.push_succeeded is True
        and resolved.head_sha == live_head_sha
    ):
        return dict(resolved.raw)
    return None


def blocked_worker_outcome(
    worktree_path: Path | None,
    *,
    issue_number: int,
    dispatched_at: datetime | None,
    pr_number: int | None = None,
    on_fate: Callable[[worker_fate.WorkerFate], None] | None = None,
    sessions_dir: Path | None = None,
) -> dict[str, Any] | None:
    if dispatched_at is None:
        return None

    terminal_evidence: worker_fate.TerminalEvidence | None = None
    if sessions_dir is not None:
        record = find_worker_terminal_status(sessions_dir, issue_number)
        if isinstance(record, dict):
            ended_at = worker_fate.parse_iso_timestamp(record.get("ended_at"))
            written_at = (
                worker_fate.parse_iso_timestamp(record.get("worker_outcome_written_at"))
                or ended_at
            )
            terminal_evidence = worker_fate.TerminalEvidence(
                ended_at=ended_at or datetime.now(UTC),
                exit_code=record.get("exit_code"),
                outcome=_outcome_evidence(
                    record.get("worker_outcome"),
                    source=worker_fate.EvidenceSource.TERMINAL,
                    written_at=written_at,
                ),
            )

    worktree_evidence: worker_fate.OutcomeEvidence | None = None
    if worktree_path is not None:
        try:
            outcome_mtime = datetime.fromtimestamp(
                (worktree_path / WORKER_OUTCOME_FILENAME).stat().st_mtime, tz=UTC
            )
        except OSError:
            outcome_mtime = None
        if outcome_mtime is not None:
            worktree_evidence = _outcome_evidence(
                read_worker_outcome(worktree_path),
                source=worker_fate.EvidenceSource.WORKTREE,
                written_at=outcome_mtime,
            )

    if worktree_evidence is None and (
        terminal_evidence is None or terminal_evidence.outcome is None
    ):
        return None

    fate = worker_fate.resolve_fate(
        worker_fate.FateEvidence(
            issue_number=issue_number,
            adapter="unknown",
            dispatched_at=dispatched_at,
            pid_alive=False,
            health=None,
            terminal=terminal_evidence,
            worktree_outcome=worktree_evidence,
            branch=worker_fate.BranchEvidence(
                remote_head_sha=None,
                remote_ahead=None,
                unpushed=None,
                open_pr_number=pr_number,
                pr_known=pr_number is not None,
            ),
            failure=None,
        ),
        now=datetime.now(UTC),
    )
    if on_fate is not None:
        on_fate(fate)
    if isinstance(fate, worker_fate.Blocked) and fate.basis.outcome is not None:
        return dict(fate.basis.outcome.raw)
    return None


def apply_rework_worker_outcome(
    gh: GitHubLike,
    *,
    repo_root: Path,
    worktrees_dir: Path,
    sessions_dir: Path,
    state_file: Path,
    write_gate: WriteGate,
    issue_number: int,
    pr_number: int,
) -> None:
    base_payload = {"issue_number": issue_number, "pr_number": pr_number}

    def _skip(reason: str, **extra: Any) -> None:
        _emit_event(
            state_file,
            write_gate,
            lambda s: write_gate.append_event(
                s,
                "rework_outcome_skipped",
                {**base_payload, "reason": reason, **extra},
            ),
        )

    branch = _load_issue_branch(state_file, issue_number)
    outcome = _read_rework_outcome(sessions_dir, repo_root, worktrees_dir, issue_number, branch)
    if not isinstance(outcome, dict):
        _skip("no_outcome")
        return
    if outcome.get("outcome") == "blocked":
        _skip("blocked_outcome")
        return

    head_sha = outcome.get("head_sha")
    if not isinstance(head_sha, str) or not head_sha:
        _skip("missing_head_sha")
        return

    pr_body = outcome.get("pr_body")
    pr_comment = outcome.get("pr_comment")
    if (pr_body is not None and not isinstance(pr_body, str)) or (
        pr_comment is not None and not isinstance(pr_comment, str)
    ):
        _skip("invalid_outcome")
        return

    if not branch:
        _skip("missing_branch")
        return

    with state_lock(state_file):
        state = load_state(state_file)
        applied_heads = state.get(APPLIED_HEADS_KEY, {})
    if isinstance(applied_heads, dict) and applied_heads.get(str(issue_number)) == head_sha:
        return

    remote_head = remote_branch_head_sha(repo_root, branch)
    if remote_head is None:
        _skip("remote_head_unavailable", reported_head_sha=head_sha)
        return
    if remote_head != head_sha:
        _skip(
            "head_mismatch",
            reported_head_sha=head_sha,
            remote_head_sha=remote_head,
        )
        return

    pr_dir = state_file.parent / "prs" / f"pr-{pr_number}"
    body_updated = False
    comment_posted = False
    try:
        if pr_body and pr_body.strip():
            body_path = pr_dir / "rework-outcome-pr-body.md"
            pr_dir.mkdir(parents=True, exist_ok=True)
            _write_text_atomic(body_path, pr_body)
            gh.pr_edit(pr_number, body_path)
            body_updated = True
        if pr_comment and pr_comment.strip():
            comment_path = pr_dir / "rework-outcome-comment.md"
            pr_dir.mkdir(parents=True, exist_ok=True)
            from .workflow import ORCHESTRATOR_COMMENT_MARKER

            _write_text_atomic(comment_path, f"{ORCHESTRATOR_COMMENT_MARKER}\n{pr_comment}")
            gh.pr_comment(pr_number, comment_path)
            comment_posted = True
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        _emit_event(
            state_file,
            write_gate,
            lambda s: write_gate.append_event(
                s,
                "rework_outcome_apply_failed",
                {**base_payload, "error": error},
                level="warning",
            ),
        )
        return

    with state_lock(state_file):
        state = load_state(state_file)
        applied_heads = state.setdefault(APPLIED_HEADS_KEY, {})
        if isinstance(applied_heads, dict):
            applied_heads[str(issue_number)] = head_sha
        if body_updated and pr_body:
            applied_bodies = state.setdefault(APPLIED_BODIES_KEY, {})
            if isinstance(applied_bodies, dict):
                applied_bodies[str(pr_number)] = _applied_body_sha256(pr_body)
        state = write_gate.append_event(
            state,
            "rework_outcome_applied",
            {
                **base_payload,
                "head_sha": head_sha,
                "body_updated": body_updated,
                "comment_posted": comment_posted,
            },
        )
        write_gate.save_state(state)


def applied_body_outdates_packet(
    state: Mapping[str, Any],
    pr_number: int,
    live_body: object,
    packet_body: str | None,
) -> bool:
    recorded_bodies = state.get(APPLIED_BODIES_KEY)
    if not isinstance(recorded_bodies, Mapping):
        return False
    recorded = recorded_bodies.get(str(pr_number))
    live_sha = _applied_body_sha256(live_body)
    if not isinstance(recorded, str) or not recorded or recorded != live_sha:
        return False
    return packet_body is None or _applied_body_sha256(packet_body) != live_sha


def apply_collected_rework_outcomes(
    gh: GitHubLike,
    *,
    outcome_apply_routes: Iterable[tuple[int, int]],
    repo_root: Any,
    worktrees_dir: Path | None,
    sessions_dir: Path,
    state_file: Path,
    write_gate: WriteGate,
) -> None:
    if not isinstance(repo_root, Path) or worktrees_dir is None:
        return
    for issue_number, pr_number in outcome_apply_routes:
        try:
            apply_rework_worker_outcome(
                gh,
                repo_root=repo_root,
                worktrees_dir=worktrees_dir,
                sessions_dir=sessions_dir,
                state_file=state_file,
                write_gate=write_gate,
                issue_number=issue_number,
                pr_number=pr_number,
            )
        except Exception as exc:
            logger.exception(
                "apply_rework_worker_outcome escaped for issue %s / pr %s",
                issue_number,
                pr_number,
            )
            # write-gate-exempt(issue=1911): deliberate raw breach event; see above
            log_event(
                state_file,
                "rework_outcome_apply_failed",
                {
                    "issue_number": issue_number,
                    "pr_number": pr_number,
                    "error": f"{type(exc).__name__}: {exc}",
                },
                level="warning",
            )


__all__ = [
    "APPLIED_BODIES_KEY",
    "APPLIED_HEADS_KEY",
    "applied_body_outdates_packet",
    "apply_collected_rework_outcomes",
    "apply_rework_worker_outcome",
    "fresh_completed_worker_outcome",
]

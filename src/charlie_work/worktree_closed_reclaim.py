from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from .github import GitHubRunResult
from .worktree_pr_lookup import WorktreeCleanGH

if TYPE_CHECKING:
    from .config import OrchestratorConfig
    from .worktree import RescueCapture

#: Result buckets matching ``clean_worktrees``'s result lists.
LaneBucket = Literal["removed", "planned", "skipped", "failed"]


@dataclass(frozen=True)
class ClosedIssueReclaim:
    """Outcome of ``reclaim_closed_issue_worktree`` for one worktree.

    ``bucket`` names the ``clean_worktrees`` result list the ``entry``
    belongs in; ``entry`` is the observability record (skip reasons stay
    human-readable; ``rescue_ref`` is set only when a capture happened).
    """

    bucket: LaneBucket
    entry: dict[str, Any]


def issue_confirmed_closed(gh: WorktreeCleanGH, issue_number: int) -> bool:
    try:
        result = gh.issue_state(issue_number)
    except Exception:
        return False
    return bool(
        isinstance(result, GitHubRunResult)
        and result.ok
        and isinstance(result.value, dict)
        and result.value.get("state") == "CLOSED"
    )


def reclaim_closed_issue_worktree(
    repo_root: Path,
    worktree_path: Path,
    branch: str,
    issue_number: int,
    issue_state: dict[str, Any],
    pr_number: int | None,
    config: OrchestratorConfig,
    *,
    dry_run: bool,
) -> ClosedIssueReclaim:
    # Deferred: worktree.py imports this module at top level, so its
    # helpers are reached only after it has finished initializing.
    from .worktree import (
        WorktreeProbeFailedError,
        _capture_worktree_work_to_rescue_ref,
        _cleanup_live_writer_reason,
        _worktree_dirty_reason,
        remove_worktree,
    )

    entry: dict[str, Any] = {
        "worktree": str(worktree_path),
        "branch": branch,
        "issue_number": issue_number,
        "pr_number": pr_number,
        "closed_issue": True,
    }
    live_reason = _cleanup_live_writer_reason(issue_state, worktree_path)
    if live_reason:
        return ClosedIssueReclaim(
            "skipped", {**entry, "reason": f"live worker detected: {live_reason}"}
        )
    try:
        dirty_reason = _worktree_dirty_reason(
            worktree_path,
            config.dispatch.injected_paths,
            config.dispatch.materialize_dirs,
        )
    except WorktreeProbeFailedError as exc:
        # Cannot prove the tree clean -- treat it as dirty: a capture attempt
        # preserves whatever is there, and its failure fails closed.
        dirty_reason = f"worktree status probe failed: {exc}"
    if dry_run:
        return ClosedIssueReclaim("planned", {**entry, "uncommitted_work": dirty_reason or ""})
    rescue_ref: str | None = None
    if dirty_reason:
        capture = _capture_worktree_work_to_rescue_ref(
            repo_root,
            worktree_path,
            issue_number,
            config.dispatch.injected_paths,
            config.dispatch.materialize_dirs,
        )
        if capture.error is not None or capture.ref_name is None:
            return ClosedIssueReclaim(
                "skipped",
                {
                    **entry,
                    "reason": f"closed issue; {dirty_reason}; rescue capture failed: "
                    f"{capture.error or 'no ref produced'}",
                },
            )
        rescue_ref = capture.ref_name
        _emit_rescue_event(repo_root, config, capture, issue_number, worktree_path, dirty_reason)
    if not remove_worktree(repo_root, worktree_path, force=True):
        return ClosedIssueReclaim(
            "failed", {**entry, "rescue_ref": rescue_ref, "reason": "remove_worktree failed"}
        )
    return ClosedIssueReclaim("removed", {**entry, "rescue_ref": rescue_ref})


def _emit_rescue_event(
    repo_root: Path,
    config: OrchestratorConfig,
    capture: RescueCapture,
    issue_number: int,
    worktree_path: Path,
    reason: str,
) -> None:
    """Best-effort ``worktree_rescue_captured`` event -- same payload the
    create_worktree redispatch lane emits. The rescue ref is the durable
    artifact; instrumentation failures are dropped silently.
    """
    try:
        from .instrumentation import log_event
        from .paths import runtime_paths

        state_file = runtime_paths(repo_root, config.runtime.state_dir).state_file
        # write-gate-exempt(issue=2487): clean_worktrees has no write_gate receiver (state_maintenance calls it with gh/config only); same best-effort event disposition as create_worktree's emitter.
        log_event(
            state_file,
            "worktree_rescue_captured",
            {
                "issue_number": issue_number,
                "rescue_ref": capture.ref_name,
                "commit_sha": capture.commit_sha,
                "worktree_path": str(worktree_path),
                "reason": reason,
            },
        )
    except Exception:  # noqa: BLE001 -- instrumentation is best-effort
        pass

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from . import git_probes
from .github import GitHubRunResult
from .worktree_pr_lookup import WorktreeCleanGH

if TYPE_CHECKING:
    from .config import OrchestratorConfig


@dataclass(frozen=True)
class PrLaneVerdict:
    decline_reason: str | None
    terminal: bool


def pr_lane_verdict(
    repo_root: Path,
    wt_path: Path,
    branch: str,
    pr_number: int,
    state_merged: bool,
    config: OrchestratorConfig,
    gh: WorktreeCleanGH,
) -> PrLaneVerdict:
    from .worktree import (
        _GIT,
        WorktreeProbeFailedError,
        _has_origin_remote,
        _worktree_dirty_reason,
        _worktree_refuse_to_reset_reason,
    )

    gh_result = gh.pr_merge_state(pr_number)
    gh_ok = isinstance(gh_result, GitHubRunResult) and gh_result.ok
    gh_merged = False
    gh_closed_unmerged = False
    merged_head_sha: str | None = None
    if gh_ok and isinstance(gh_result.value, dict):
        gh_pr_state = gh_result.value.get("state")
        gh_merged = gh_pr_state == "MERGED"
        merged_head_sha = gh_result.value.get("headRefOid")
        gh_closed_unmerged = gh_pr_state == "CLOSED" and gh_result.value.get("mergedAt") is None

    if not gh_merged and not gh_closed_unmerged:
        if not gh_ok:
            gh_error = gh_result.error if isinstance(gh_result, GitHubRunResult) else "unknown"
            decline_reason = f"gh pr view unavailable; cannot confirm merge status: {gh_error}"
        elif state_merged:
            decline_reason = "state.json says merged but gh pr view did not confirm MERGED"
        else:
            decline_reason = "PR not merged"
        return PrLaneVerdict(decline_reason=decline_reason, terminal=False)

    if gh_merged:
        try:
            dirty_reason = _worktree_dirty_reason(
                wt_path,
                config.dispatch.injected_paths,
                config.dispatch.materialize_dirs,
            )
        except WorktreeProbeFailedError as exc:
            return PrLaneVerdict(
                decline_reason=f"worktree status probe failed: {exc}", terminal=True
            )
        if dirty_reason:
            return PrLaneVerdict(decline_reason=dirty_reason, terminal=True)
        if not merged_head_sha:
            return PrLaneVerdict(
                decline_reason="gh pr view did not return headRefOid for the merged PR",
                terminal=True,
            )
        head = git_probes.ref_tip(wt_path, "HEAD", via=_GIT)
        if not head.present:
            return PrLaneVerdict(decline_reason="could not resolve worktree HEAD", terminal=True)
        local_head_sha = head.sha
        if local_head_sha != merged_head_sha:
            if not git_probes.commit_exists(
                repo_root, merged_head_sha, via=_GIT
            ).yes and _has_origin_remote(repo_root):
                git_probes.fetch_origin(
                    repo_root,
                    f"refs/pull/{pr_number}/head",
                    extra_env={"GIT_TERMINAL_PROMPT": "0"},
                    via=_GIT,
                )
            if not git_probes.commit_exists(repo_root, merged_head_sha, via=_GIT).yes:
                return PrLaneVerdict(
                    decline_reason=(
                        f"merged PR head ({merged_head_sha[:8]}) is not present in the "
                        "local object store; cannot verify the worktree adds nothing "
                        "beyond it"
                    ),
                    terminal=True,
                )
            if not git_probes.is_ancestor(
                repo_root, local_head_sha, merged_head_sha, via=_GIT
            ).yes:
                return PrLaneVerdict(
                    decline_reason=(
                        f"worktree HEAD ({local_head_sha[:8]}) is not contained in "
                        f"merged PR head ({merged_head_sha[:8]}); stray post-merge "
                        "commit(s)"
                    ),
                    terminal=True,
                )
        return PrLaneVerdict(decline_reason=None, terminal=True)

    if gh_closed_unmerged:
        try:
            closed_unsafe_reason = _worktree_refuse_to_reset_reason(
                repo_root,
                branch,
                config.dispatch.base_ref,
                wt_path,
                config.dispatch.injected_paths,
                config.dispatch.materialize_dirs,
            )
        except (WorktreeProbeFailedError, RuntimeError) as exc:
            return PrLaneVerdict(
                decline_reason=f"closed-unmerged PR reclaim safety probe failed: {exc}",
                terminal=True,
            )
        if closed_unsafe_reason:
            return PrLaneVerdict(
                decline_reason=f"closed-unmerged PR: {closed_unsafe_reason}",
                terminal=True,
            )
        return PrLaneVerdict(decline_reason=None, terminal=True)

    return PrLaneVerdict(
        decline_reason=(
            "PR eligibility state not recognized (neither merged nor closed-unmerged)"
        ),
        terminal=False,
    )

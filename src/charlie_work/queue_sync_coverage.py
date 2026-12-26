from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from .github import GitHubRunResult

_QUEUE_SYNC_RETRY_ATTEMPTS = 3
_QUEUE_SYNC_RETRY_BACKOFF_SECONDS = (1, 2)

_QUEUE_SYNC_RETRY_SLEEP = time.sleep


@dataclass(frozen=True)
class _QueueSyncCoverageResult:
    covered: bool
    indeterminate: bool = False
    reason: str = ""
    sync_parent: str | None = None
    pre_merge_base: str | None = None


def _fetch_commit_retrying(gh: Any, sha: str, *, leg: str) -> tuple[dict[str, Any] | None, str]:
    last_error = ""
    for attempt in range(_QUEUE_SYNC_RETRY_ATTEMPTS):
        result = gh.commit(sha)
        if isinstance(result, GitHubRunResult) and result.ok and isinstance(result.value, dict):
            return result.value, ""
        last_error = (
            result.error
            if isinstance(result, GitHubRunResult) and result.error
            else f"commit {sha} fetch failed"
        )
        if attempt < _QUEUE_SYNC_RETRY_ATTEMPTS - 1:
            _QUEUE_SYNC_RETRY_SLEEP(_QUEUE_SYNC_RETRY_BACKOFF_SECONDS[attempt])
    return None, f"{leg}: {last_error}"


def _fetch_compare_retrying(
    gh: Any, base: str, head: str, *, leg: str
) -> tuple[dict[str, Any] | None, str]:
    last_error = ""
    for attempt in range(_QUEUE_SYNC_RETRY_ATTEMPTS):
        result = gh.compare(base, head)
        if isinstance(result, dict):
            return result, ""
        last_error = "compare returned no data"
        if attempt < _QUEUE_SYNC_RETRY_ATTEMPTS - 1:
            _QUEUE_SYNC_RETRY_SLEEP(_QUEUE_SYNC_RETRY_BACKOFF_SECONDS[attempt])
    return None, f"{leg}: {last_error}"


def _queue_sync_merge_covered(
    gh: Any,
    queue_bot_login: str | None,
    pr: dict[str, Any],
    reviewed_head_sha: str | None,
    live_head_sha: str | None,
) -> _QueueSyncCoverageResult:
    if not queue_bot_login:
        return _QueueSyncCoverageResult(
            covered=False, reason="auto_merge.queue_bot_login not configured"
        )
    if not reviewed_head_sha or not live_head_sha:
        return _QueueSyncCoverageResult(
            covered=False, reason="missing reviewed_head_sha or live_head_sha"
        )

    head_commit, head_error = _fetch_commit_retrying(gh, live_head_sha, leg="live_head_commit")
    if head_commit is None:
        return _QueueSyncCoverageResult(covered=False, indeterminate=True, reason=head_error)

    parents = [
        str(p.get("sha"))
        for p in (head_commit.get("parents") or [])
        if isinstance(p, dict) and p.get("sha")
    ]
    if len(parents) != 2:
        return _QueueSyncCoverageResult(
            covered=False, reason=f"live head has {len(parents)} parent(s), expected 2"
        )
    matching = [p for p in parents if p == reviewed_head_sha]
    if len(matching) != 1:
        return _QueueSyncCoverageResult(
            covered=False,
            reason=(f"{len(matching)} of 2 parents match reviewed_head_sha, expected exactly 1"),
        )
    other_parent = next(p for p in parents if p != reviewed_head_sha)

    author = head_commit.get("author")
    author_login = author.get("login") if isinstance(author, dict) else None
    committer = head_commit.get("committer")
    committer_login = committer.get("login") if isinstance(committer, dict) else None
    commit_meta = head_commit.get("commit")
    commit_committer = commit_meta.get("committer") if isinstance(commit_meta, dict) else None
    committer_name = commit_committer.get("name") if isinstance(commit_committer, dict) else None
    if (
        author_login != queue_bot_login
        or committer_login != "web-flow"
        or committer_name != "GitHub"
    ):
        return _QueueSyncCoverageResult(
            covered=False,
            reason=(
                f"identity mismatch: author={author_login!r} "
                f"committer={committer_login!r} committer_name={committer_name!r}"
            ),
        )

    merge_commit_sha = pr.get("mergeCommitOid")
    if not merge_commit_sha:
        return _QueueSyncCoverageResult(covered=False, reason="pr missing mergeCommitOid")
    landing_commit, landing_error = _fetch_commit_retrying(
        gh, str(merge_commit_sha), leg="landing_commit"
    )
    if landing_commit is None:
        return _QueueSyncCoverageResult(covered=False, indeterminate=True, reason=landing_error)
    landing_parents = [
        str(p.get("sha"))
        for p in (landing_commit.get("parents") or [])
        if isinstance(p, dict) and p.get("sha")
    ]
    if not landing_parents:
        return _QueueSyncCoverageResult(covered=False, reason="landing commit has no parents")
    pre_merge_base = landing_parents[0]

    comparison, compare_error = _fetch_compare_retrying(
        gh, pre_merge_base, other_parent, leg="compare"
    )
    if comparison is None:
        return _QueueSyncCoverageResult(covered=False, indeterminate=True, reason=compare_error)
    status = comparison.get("status")
    if status not in ("identical", "behind"):
        return _QueueSyncCoverageResult(
            covered=False,
            reason=f"compare status {status!r}, expected identical or behind",
        )

    return _QueueSyncCoverageResult(
        covered=True, sync_parent=other_parent, pre_merge_base=pre_merge_base
    )

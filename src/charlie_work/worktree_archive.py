from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from . import git_probes
from .subprocess_runner import run_captured

_DEFAULT_TIMEOUT_SECONDS = 60


def _resolve_reset_target_tip(
    repo_root: Path, branch: str, worktree_path: Path | None
) -> str | None:
    if worktree_path is not None and worktree_path.is_dir():
        tip = git_probes.ref_tip(worktree_path, "HEAD")
    else:
        tip = git_probes.ref_tip(repo_root, branch)
    if tip.present:
        return tip.sha
    return None


_ARCHIVE_BRANCH_PREFIX = "archive"
_ARCHIVE_NAME_ATTEMPTS = 100


def _archive_unreachable_branch_tip(repo_root: Path, branch: str, tip_sha: str) -> str | None:
    date = datetime.now(UTC).strftime("%Y%m%d")
    base_name = f"{_ARCHIVE_BRANCH_PREFIX}/{branch}-{date}"
    for suffix in range(1, _ARCHIVE_NAME_ATTEMPTS + 1):
        name = base_name if suffix == 1 else f"{base_name}-{suffix}"
        existing = git_probes.ref_tip(repo_root, f"refs/heads/{name}")
        if existing.present:
            if existing.sha == tip_sha:
                return name
            continue
        if existing.inconclusive:
            return None
        create = run_captured(
            ["git", "branch", name, tip_sha],
            cwd=repo_root,
            timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
        )
        return name if create.ok else None
    return None


def _emit_local_commits_archived_event(
    state_file: Path | None,
    emitted: set[str],
    issue_number: int | None,
    archived_branch: str,
    archive_ref: str,
    tip_sha: str,
) -> None:
    if state_file is None or archive_ref in emitted:
        return
    emitted.add(archive_ref)
    try:
        from .instrumentation import log_event

        # write-gate-exempt(issue=1944): no write_gate receiver; best-effort event
        log_event(
            state_file,
            "worktree_local_commits_archived",
            {
                "issue_number": issue_number,
                "branch": archived_branch,
                "archive_ref": archive_ref,
                "tip_sha": tip_sha,
            },
        )
    except Exception:  # noqa: BLE001 — instrumentation is best-effort
        pass


def _archive_unreachable_tip_if_applicable(
    repo_root: Path,
    branch: str,
    check_path: Path | None,
    state_file: Path | None,
    emitted: set[str],
    issue_number: int | None,
) -> bool:
    tip_sha = _resolve_reset_target_tip(repo_root, branch, check_path)
    if tip_sha is None:
        return False
    archive_ref = _archive_unreachable_branch_tip(repo_root, branch, tip_sha)
    if archive_ref is None:
        return False
    _emit_local_commits_archived_event(
        state_file, emitted, issue_number, branch, archive_ref, tip_sha
    )
    return True

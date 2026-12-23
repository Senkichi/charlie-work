from __future__ import annotations

from dataclasses import dataclass
from functools import partial
from pathlib import Path

from . import git_probes
from .git_retry import RetryOutcome, run_git_with_retry
from .github import GitHubLike, GitHubRunResult
from .subprocess_runner import RunResult, command_failure_message, run_captured

_CANCELABLE_STATUSES = frozenset({"queued", "pending", "requested", "waiting"})

_GIT_TIMEOUT_SECONDS = 30
_FETCH_TIMEOUT_SECONDS = 120


def _run_captured_late(*args, **kwargs) -> RunResult:
    return run_captured(*args, **kwargs)


_GIT = git_probes.GitExec(run=_run_captured_late, local_seconds=_GIT_TIMEOUT_SECONDS)


@dataclass(frozen=True)
class ReclaimedRun:
    run_id: int
    head_sha: str
    status_before_cancel: str
    created_at: str


@dataclass(frozen=True)
class MainCiReclaimResult:
    ok: bool
    error: str | None = None
    tip_sha: str | None = None
    candidates_checked: int = 0
    cancelled: tuple[ReclaimedRun, ...] = ()
    skipped_not_ancestor: int = 0
    skipped_started_before_cancel: int = 0
    cancel_errors: tuple[str, ...] = ()
    fetch_attempts: int = 1


def _object_exists(repo_root: Path, sha: str) -> bool:
    return git_probes.commit_exists(repo_root, sha, via=_GIT).yes


def _is_strict_ancestor(repo_root: Path, ancestor_sha: str, descendant_sha: str) -> bool:
    if ancestor_sha == descendant_sha:
        return False
    if not _object_exists(repo_root, ancestor_sha) or not _object_exists(
        repo_root, descendant_sha
    ):
        return False
    return git_probes.is_ancestor(repo_root, ancestor_sha, descendant_sha, via=_GIT).yes


def _ssh_remote_url_to_https(url: str) -> str | None:
    if url.lower().startswith("ssh://"):
        authority, sep, path = url[len("ssh://") :].partition("/")
        if not sep or not path:
            return None
        host = authority.rsplit("@", 1)[-1].split(":", 1)[0]
    else:
        first_colon = url.find(":")
        first_slash = url.find("/")
        if "://" in url or first_colon <= 0 or (0 <= first_slash < first_colon):
            return None
        host = url[:first_colon].rsplit("@", 1)[-1]
        path = url[first_colon + 1 :]
        if ":" in path:
            return None
    if not host or "." not in host or not path:
        return None
    return f"https://{host}/{path}"


def _origin_https_rewrite_args(repo_root: Path) -> list[str]:
    result = run_captured(
        ["git", "remote", "get-url", "origin"],
        cwd=repo_root,
        timeout_seconds=_GIT_TIMEOUT_SECONDS,
    )
    if not result.ok:
        return []
    url = result.stdout.strip()
    https_url = _ssh_remote_url_to_https(url)
    if https_url is None:
        return []
    return ["-c", f"url.{https_url}.insteadOf={url}"]


def reclaim_superseded_main_ci_runs(
    gh: GitHubLike,
    repo_root: Path,
    *,
    default_branch: str = "main",
    workflow_filename: str = "ci.yml",
    max_runs_scanned: int = 30,
) -> MainCiReclaimResult:
    fetch_attempts = 1

    def _capture_fetch_retry(outcome: RetryOutcome) -> None:
        nonlocal fetch_attempts
        fetch_attempts = outcome.attempts

    fetch_command = [
        "git",
        *_origin_https_rewrite_args(repo_root),
        "fetch",
        "origin",
        default_branch,
    ]
    fetch_result = run_git_with_retry(
        fetch_command,
        cwd=repo_root,
        timeout_seconds=_FETCH_TIMEOUT_SECONDS,
        run_command=partial(run_captured, extra_env={"GIT_TERMINAL_PROMPT": "0"}),
        on_retry=_capture_fetch_retry,
    )
    if not fetch_result.ok:
        return MainCiReclaimResult(
            ok=False,
            error=command_failure_message(
                fetch_command,
                fetch_result,
                "fetch failed",
            ),
            fetch_attempts=fetch_attempts,
        )

    tip_result = gh.commit(default_branch)
    if isinstance(tip_result, GitHubRunResult):
        tip_commit = (
            tip_result.value if tip_result.ok and isinstance(tip_result.value, dict) else None
        )
        tip_error = tip_result.error
    elif isinstance(tip_result, dict):
        tip_commit = tip_result
        tip_error = None
    else:
        tip_commit = None
        tip_error = f"unexpected response type {type(tip_result).__name__}"
    tip_sha = tip_commit.get("sha") if isinstance(tip_commit, dict) else None
    if not isinstance(tip_sha, str) or not tip_sha:
        return MainCiReclaimResult(
            ok=False,
            error=f"failed to resolve current tip sha for {default_branch}"
            f": {tip_error or 'no sha in response'}",
            fetch_attempts=fetch_attempts,
        )
    if not _object_exists(repo_root, tip_sha):
        return MainCiReclaimResult(
            ok=False,
            error=f"tip sha {tip_sha} not present in local object store after fetch",
            tip_sha=tip_sha,
            fetch_attempts=fetch_attempts,
        )

    runs_result = gh.workflow_runs_on_branch(
        workflow_filename,
        default_branch,
        event="push",
        limit=max_runs_scanned,
    )
    if not runs_result.ok or not isinstance(runs_result.value, list):
        return MainCiReclaimResult(
            ok=False,
            error=f"failed to list workflow runs: {runs_result.error}",
            tip_sha=tip_sha,
            fetch_attempts=fetch_attempts,
        )
    workflow_runs = runs_result.value

    candidates_checked = 0
    cancelled: list[ReclaimedRun] = []
    skipped_not_ancestor = 0
    skipped_started_before_cancel = 0
    cancel_errors: list[str] = []

    for run in workflow_runs:
        if not isinstance(run, dict):
            continue
        run_id = run.get("databaseId")
        head_sha = run.get("headSha")
        status = run.get("status")
        created_at = run.get("createdAt", "")
        if not isinstance(run_id, int) or not isinstance(head_sha, str):
            continue
        if head_sha == tip_sha:
            continue
        if status not in _CANCELABLE_STATUSES:
            continue

        candidates_checked += 1
        if not _is_strict_ancestor(repo_root, head_sha, tip_sha):
            skipped_not_ancestor += 1
            continue

        fresh = gh.workflow_run(run_id)
        fresh_status = fresh.get("status") if isinstance(fresh, dict) else None
        if fresh_status not in _CANCELABLE_STATUSES:
            skipped_started_before_cancel += 1
            continue

        cancel_result = gh.workflow_run_command(run_id, "cancel")
        if not cancel_result.ok:
            cancel_errors.append(f"run {run_id}: {cancel_result.error or 'cancel failed'}")
            continue

        cancelled.append(
            ReclaimedRun(
                run_id=run_id,
                head_sha=head_sha,
                status_before_cancel=str(fresh_status),
                created_at=str(created_at),
            )
        )

    return MainCiReclaimResult(
        ok=True,
        tip_sha=tip_sha,
        candidates_checked=candidates_checked,
        cancelled=tuple(cancelled),
        skipped_not_ancestor=skipped_not_ancestor,
        skipped_started_before_cancel=skipped_started_before_cancel,
        cancel_errors=tuple(cancel_errors),
        fetch_attempts=fetch_attempts,
    )

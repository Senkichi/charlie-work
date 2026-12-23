from __future__ import annotations

import fnmatch
import json
import logging
import os
import re
import shutil
import stat
import time
import tomllib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path, PurePosixPath
from typing import Any

from . import host as _host
from .attempt_refs import AttemptSnapshot, snapshot_attempt_ref
from .attempt_resume import ResumedAttempt, ResumeRestoreError, seed_from_throttled_attempt
from .config import (
    OrchestratorConfig,
    RuntimeConfig,
    WORKER_OUTCOME_FILENAME,
)
from . import git_probes
from . import git_pull_blockers
from .git_retry import run_remote_read
from .issue_linking import linked_issue_number
from .janitor import _calculate_patch_id
from . import layout
from .orphan_sweep import sweep_orphan_processes
from .paths import runtime_paths
from .post_mortem import real_activity_for_worker
from .process_utils import kill_orphan_pid, kill_process_tree
from .safe_path import contains
from .safe_ref import require_valid_ref_name, require_valid_rev
from .subprocess_runner import RunResult, command_failure_message, run_captured
from . import state as _state
from .worktree_archive import (
    _archive_unreachable_tip_if_applicable,
    _is_confirmed_missing_ref,  # noqa: F401  (deliberate re-export)
)
from .worktree_closed_reclaim import issue_confirmed_closed, reclaim_closed_issue_worktree
from .worktree_pr_lanes import pr_lane_verdict
from .worktree_pr_lookup import WorktreeCleanGH, _pr_number_for_head_branch
from .worktree_stranded_tip import preserve_stranded_branch_tip, salvage_ref_for_branch
from .salvage_retry import retry_failed_salvage_push
from .rescue_capture_exclusions import (  # noqa: F401  (deliberate re-export)
    _build_rescue_capture_exclusions,
    _filter_redundant_add_exclusions,
    _is_glob_pathspec,
)
from .reserved_name_files import remove_reserved_name_strays, untracked_reserved_name_paths
from .base_branch import resolve_base_branch_name  # noqa: F401  (deliberate re-export)
from .non_worker_product import (  # noqa: F401  (deliberate re-export)
    _LAUNCHER_OWNED_PR_BODY_RE,
    _declared_scaffolding_matcher,
    _dirty_reason_for_paths,
    _is_adapter_shim_path,
    _launcher_owned_file_matcher,
    _launcher_owned_matcher,
    _non_worker_product_matcher,
)
from .worktree_unsafe_kinds import (  # noqa: F401  (deliberate re-export)
    WORKTREE_UNSAFE_KIND_LOCAL_COMMITS,
    WORKTREE_UNSAFE_KIND_SHIM_DIRT,
    WORKTREE_UNSAFE_KIND_UNCOMMITTED_WORK,
    WORKTREE_UNSAFE_KINDS,
    _worktree_unsafe_kind_from_reason,
)
from .foreign_worktree import (  # noqa: F401  (deliberate re-export)
    OPERATOR_MARKER_KIND,
    OPERATOR_MARKER_SESSION_ID,
    WorktreeForeignWriterError,
    check_foreign_adoption,
    find_branch_worktree,
    log_foreign_adopted,
    read_worktree_marker,
    remove_worktree_marker,
    write_worktree_marker,
)
from .worktree_paths import (  # noqa: F401  (deliberate re-export)
    _slugify,
    managed_worktree_path_for_branch,
)
from .review_checkouts import (  # noqa: F401  (deliberate re-export)
    create_review_checkout,
    remove_review_checkout,
    review_checkout_kwargs,
)

logger = logging.getLogger(__name__)

_DEFAULT_TIMEOUT_SECONDS = 60
_REMOTE_TIMEOUT_SECONDS = 20


def _run_captured_late(*args, **kwargs) -> RunResult:
    return run_captured(*args, **kwargs)


def _run_remote_captured(
    command: list[str], cwd: Path, *, extra_env: dict[str, str] | None = None
) -> RunResult:
    return run_remote_read(
        command,
        cwd=cwd,
        timeout_seconds=_REMOTE_TIMEOUT_SECONDS,
        run_command=_run_captured_late,
        extra_env=extra_env,
    )


_GIT = git_probes.GitExec(
    run=_run_captured_late,
    local_seconds=_DEFAULT_TIMEOUT_SECONDS,
    remote_read_seconds=_REMOTE_TIMEOUT_SECONDS,
)


class WorktreeUnsafeError(RuntimeError):
    def __init__(self, reason: str, *, kind: str | None = None) -> None:
        if kind is not None and kind not in WORKTREE_UNSAFE_KINDS:
            raise ValueError(
                f"invalid WorktreeUnsafeError kind {kind!r}; expected one of "
                f"{sorted(WORKTREE_UNSAFE_KINDS)}"
            )
        self.reason = reason
        self.kind = kind or _worktree_unsafe_kind_from_reason(reason)
        super().__init__(reason)


class WorktreeProbeFailedError(RuntimeError): ...


RESCUE_REF_PREFIX = "refs/charlie/rescue"


@dataclass(frozen=True)
class RescueCapture:
    ref_name: str | None
    commit_sha: str | None
    error: str | None = None
    excluded_reserved_paths: tuple[str, ...] = ()


class LiveWorkerRedispatchError(RuntimeError):
    def __init__(
        self,
        *,
        issue_number: int | None,
        pid: int | None,
        process_start_time: float | None,
        probe_result: str,
        inconclusive_probe_deferred_count: int = 0,
    ) -> None:
        self.issue_number = issue_number
        self.pid = pid
        self.process_start_time = process_start_time
        self.probe_result = probe_result
        self.inconclusive_probe_deferred_count = inconclusive_probe_deferred_count
        super().__init__(probe_result)


_PRE_MERGE_STDERR_LINES = 6


def _first_lines(text: str | None, *, limit: int) -> str:
    if not text:
        return ""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return ""
    head = lines[:limit]
    joined = " | ".join(head)
    if len(lines) > limit:
        joined += f" | (+{len(lines) - limit} more lines)"
    return joined


class ReworkBranchConflictError(RuntimeError):
    def __init__(
        self,
        *,
        worktree_path: Path,
        branch: str,
        base_ref: str,
        conflicted_paths: tuple[str, ...],
        stderr: str | None = None,
        stage: str = "conflict",
    ) -> None:
        self.worktree_path = worktree_path
        self.branch = branch
        self.base_ref = base_ref
        self.conflicted_paths = conflicted_paths
        self.stderr = stderr
        self.stage = stage
        if stage == "pre_merge":
            detail = _first_lines(stderr, limit=_PRE_MERGE_STDERR_LINES) or "(no stderr captured)"
            blocked = ", ".join(conflicted_paths) if conflicted_paths else "(none identified)"
            super().__init__(
                f"rework branch {branch!r} could not begin a merge with base "
                f"{base_ref!r} (no MERGE_HEAD — this is a pre-merge failure, "
                f"NOT a content conflict); blocking paths outside repairable "
                f"scaffolding: {blocked}; git said: {detail}"
            )
            return
        paths_str = ", ".join(conflicted_paths) if conflicted_paths else "(unknown)"
        super().__init__(
            f"rework branch {branch!r} conflicts with base {base_ref!r}; "
            f"conflicted paths: {paths_str}"
        )


KNOWN_FLAG_KEYS = frozenset({"bare", "detached", "locked", "prunable"})


@dataclass(frozen=True)
class ReworkMergeConflict:
    base_branch: str
    base_sha: str
    conflicted_files: tuple[str, ...]


@dataclass(frozen=True)
class WorktreeInfo:
    path: Path
    branch: str
    venv_junction: Path | None
    reclaimed: str | None = None
    attempt_snapshot: AttemptSnapshot | None = None
    materialized_paths: tuple[str, ...] = ()
    rework_conflict: ReworkMergeConflict | None = None
    rescue_capture: RescueCapture | None = None
    foreign_adopted: bool = False
    resumed_attempt: ResumedAttempt | None = None


class WorktreeState(str, Enum):
    COMPLETED = "completed"
    PARTIAL = "partial"
    NO_COMMITS = "no_commits"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class WorktreeInspection:
    state: WorktreeState
    ahead_count: int = 0
    dirty: bool = False
    resolved_base_ref: str | None = None
    error: str | None = None


def _default_worktrees_dir(repo_root: Path) -> Path:
    return layout.worktrees_dir(layout.default_state_root(repo_root))


def worktree_path_for_branch(
    repo_root: Path, branch: str, worktrees_dir: Path | None = None
) -> Path:
    registered = find_branch_worktree(list_worktrees(repo_root), branch)
    if registered is not None:
        return Path(registered["worktree"])
    target_dir = worktrees_dir or _default_worktrees_dir(repo_root)
    return managed_worktree_path_for_branch(branch, target_dir)


def read_worker_outcome(worktree_path: Path) -> dict[str, Any] | None:
    path = worktree_path / WORKER_OUTCOME_FILENAME
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def _own_live_session_pids(sessions_dir: Path) -> dict[str, int]:
    live: dict[str, int] = {}
    if not sessions_dir.is_dir():
        return live
    for path in sessions_dir.glob("*.json"):
        try:
            with path.open("r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        session_id = payload.get("session_id")
        pid = payload.get("pid")
        if not session_id or not isinstance(pid, int) or pid <= 0:
            continue
        if _host.current().probe.is_alive(pid, payload.get("process_start_time")):
            live[str(session_id)] = pid
    return live


def _operator_marker_is_live(
    marker: dict[str, Any], state_file: Path | None, issue_number: int | None
) -> bool:
    if state_file is None or issue_number is None:
        return False
    try:
        data = _state.read_state_snapshot(state_file)
        if data is None:
            return False
        entry = data.get("issues", {}).get(str(issue_number))
        return _state.is_operator_claimed(entry)
    except (OSError, ValueError, TypeError):
        return False


def _check_worktree_writer_marker(
    worktree_path: Path,
    sessions_dir: Path,
    issue_number: int | None = None,
    state_file: Path | None = None,
    config: OrchestratorConfig | None = None,
) -> None:
    marker = read_worktree_marker(worktree_path)
    if marker is None:
        return

    pid = marker.get("pid")
    session_id = marker.get("session_id")
    kind = marker.get("kind")

    if kind == OPERATOR_MARKER_KIND or (
        isinstance(session_id, str) and session_id.startswith("operator-")
    ):
        if _operator_marker_is_live(marker, state_file, issue_number):
            raise WorktreeForeignWriterError(
                worktree_path=worktree_path, pid=pid, session_id=session_id
            )
        remove_worktree_marker(
            worktree_path, session_id=session_id if isinstance(session_id, str) else None
        )
        return

    if not isinstance(pid, int) or pid <= 0 or not _host.current().probe.is_alive(pid, None):
        remove_worktree_marker(worktree_path)
        return
    own = _host.current().sessions.live_session_pids(sessions_dir)
    if session_id and own.get(session_id) == pid:
        return
    if config is not None and _reap_idle_foreign_writer(
        worktree_path,
        marker,
        config,
        sessions_dir,
        state_file=state_file,
        issue_number=issue_number,
    ):
        return
    raise WorktreeForeignWriterError(worktree_path=worktree_path, pid=pid, session_id=session_id)


def _reap_idle_foreign_writer(
    worktree_path: Path,
    marker: dict[str, Any] | None,
    config: OrchestratorConfig,
    sessions_dir: Path,
    *,
    state_file: Path | None = None,
    issue_number: int | None = None,
    now: datetime | None = None,
) -> bool:
    if marker is None:
        marker = read_worktree_marker(worktree_path)
    if marker is None:
        return False

    if now is None:
        now = datetime.now(UTC)

    session_id = marker.get("session_id")
    kind = marker.get("kind")

    if kind == OPERATOR_MARKER_KIND or (
        isinstance(session_id, str) and session_id.startswith("operator-")
    ):
        return False

    pid = marker.get("pid")
    if not isinstance(pid, int) or pid <= 0:
        return False

    if not _host.current().probe.is_alive(pid, None):
        remove_worktree_marker(worktree_path)
        return True

    if isinstance(session_id, str) and session_id:
        own = _host.current().sessions.live_session_pids(sessions_dir)
        if own.get(session_id) == pid:
            return False

    process_start_time = marker.get("process_start_time")
    if not isinstance(process_start_time, (int, float)):
        return False

    started_at = marker.get("started_at")
    if not isinstance(started_at, str):
        started_at = now.isoformat().replace("+00:00", "Z")

    probe = real_activity_for_worker(
        config.post_mortem,
        str(worktree_path),
        started_at,
        pid,
        now,
        log_path=None,
        watchdog_config=config.watchdog,
        worker_kind=None,
    )

    if probe.is_fresh(config.watchdog.stall_minutes):
        return False

    killed_pids = kill_process_tree(pid, process_start_time)
    if pid not in killed_pids and _host.current().probe.is_alive(pid, process_start_time):
        return False

    orphan_pids: list[int] = []
    orphan_processes = sweep_orphan_processes(str(worktree_path))
    if orphan_processes:
        for orphan in orphan_processes:
            kill_orphan_pid(orphan["pid"])
            killed_pids.append(orphan["pid"])
        orphan_pids = [o["pid"] for o in orphan_processes]

    remove_worktree_marker(worktree_path)

    if state_file is not None:
        try:
            from .instrumentation import log_event

            log_event(
                state_file,
                "foreign_writer_reaped",
                {
                    "issue_number": issue_number,
                    "pid": pid,
                    "session_id": session_id,
                    "worktree_path": str(worktree_path),
                    "killed_pids": killed_pids,
                    "orphan_pids": orphan_pids if orphan_pids else None,
                    "latest_real_activity_at": probe.latest_timestamp.isoformat()
                    if probe.latest_timestamp is not None
                    else None,
                    "latest_real_activity_source": probe.latest_source,
                },
            )
        except Exception:  # noqa: BLE001 — instrumentation is best-effort
            pass

    return True


def _read_origin_head_symref(repo_root: Path) -> str | None:
    result = run_captured(
        ["git", "symbolic-ref", "refs/remotes/origin/HEAD"],
        cwd=repo_root,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    if result.ok and result.stdout.strip():
        ref = result.stdout.strip()
        if ref.startswith("refs/remotes/"):
            return ref[len("refs/remotes/") :]
    return None


def _resolve_default_branch_ref(repo_root: Path) -> str:
    get_url_argv = ["git", "remote", "get-url", "origin"]
    get_url = run_captured(get_url_argv, cwd=repo_root, timeout_seconds=_DEFAULT_TIMEOUT_SECONDS)
    if get_url.returncode == 2:
        return "HEAD"
    if not get_url.ok:
        raise RuntimeError(
            "Cannot tell whether origin is configured: "
            f"{command_failure_message(get_url_argv, get_url, 'probe failed')}. "
            "Refusing to base a fresh worktree on local HEAD (issue 239)."
        )

    resolved = _read_origin_head_symref(repo_root)
    if resolved is not None:
        return resolved

    set_head_result = run_captured(
        ["git", "remote", "set-head", "origin", "--auto"],
        cwd=repo_root,
        timeout_seconds=_REMOTE_TIMEOUT_SECONDS,
    )
    resolved = _read_origin_head_symref(repo_root)
    if resolved is not None:
        return resolved

    detail = set_head_result.error or set_head_result.stderr
    raise RuntimeError(
        "Cannot resolve origin's default branch: refs/remotes/origin/HEAD is "
        "unset and 'git remote set-head origin --auto' did not heal it"
        f"{f' ({detail})' if detail else ''}. "
        "Refusing to base a fresh worktree on local HEAD (issue #239)."
    )


def _main_worktree_head(worktree_path: Path) -> str | None:
    result = run_captured(
        ["git", "worktree", "list", "--porcelain"],
        cwd=worktree_path,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    if not result.ok:
        return None
    for line in result.stdout.splitlines():
        if not line.strip():
            return None
        if line.startswith("HEAD "):
            return line[len("HEAD ") :].strip() or None
    return None


def _has_origin_remote(repo_root: Path) -> bool:
    result = run_captured(
        ["git", "remote", "get-url", "origin"],
        cwd=repo_root,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    return result.ok


def _remote_branch_exists(repo_root: Path, branch: str) -> bool | None:
    result = _run_remote_captured(
        ["git", "ls-remote", "origin", f"refs/heads/{branch}"],
        cwd=repo_root,
    )
    if not result.ok:
        return None
    if result.stdout.strip():
        return True
    return False


def _remote_branch_head_sha(repo_root: Path, branch: str) -> str | None:
    result = _run_remote_captured(
        ["git", "ls-remote", "origin", f"refs/heads/{branch}"],
        cwd=repo_root,
    )
    if not result.ok:
        return None
    stdout = result.stdout.strip()
    if not stdout:
        return None
    return stdout.split()[0]


def remote_branch_head_sha(repo_root: Path, branch: str) -> str | None:
    return _remote_branch_head_sha(repo_root, branch)


def worktree_head_sha(worktree_path: Path) -> str | None:
    if not worktree_path.is_dir():
        return None
    result = run_captured(
        ["git", "rev-parse", "HEAD"],
        cwd=worktree_path,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    if not result.ok:
        return None
    return result.stdout.strip() or None


def _ahead_count_result(ahead: git_probes.CommitCount) -> tuple[int | None, str | None]:
    if not ahead.inconclusive:
        return ahead.count, None
    failure = ahead.failure
    assert failure is not None
    if failure.stage == "rev_list":
        if failure.unparsed_output is not None:
            return None, f"rev-list returned non-integer: {failure.unparsed_output!r}"
        return None, f"rev-list failed: {failure.error_text}"
    return None, f"merge-base failed: {failure.error_text}"


def remote_branch_ahead_count(
    repo_root: Path, branch: str, base_ref: str = ""
) -> tuple[int | None, str | None]:
    head_sha = _remote_branch_head_sha(repo_root, branch)
    if head_sha is None:
        return None, f"remote branch {branch} does not exist or probe failed"

    base_branch = resolve_base_branch_name(repo_root, base_ref)
    base_ref_local = f"origin/{base_branch}"
    base_result = run_captured(
        ["git", "rev-parse", "--verify", base_ref_local],
        cwd=repo_root,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    if not base_result.ok:
        fetch_result = run_captured(
            ["git", "fetch", "origin", base_branch],
            cwd=repo_root,
            timeout_seconds=_REMOTE_TIMEOUT_SECONDS,
        )
        if not fetch_result.ok:
            return None, (
                f"base branch {base_branch!r} not resolvable: "
                f"{base_result.error or base_result.stderr}"
            )
        base_result = run_captured(
            ["git", "rev-parse", "--verify", base_ref_local],
            cwd=repo_root,
            timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
        )
        if not base_result.ok:
            return None, (
                f"base branch {base_branch!r} not resolvable after fetch: "
                f"{base_result.error or base_result.stderr}"
            )
    base_sha = base_result.stdout.strip()

    ahead = git_probes.commits_ahead(repo_root, base_sha, head_sha, via=_GIT)
    return _ahead_count_result(ahead)


def worktree_ahead_of_sha(worktree_path: Path, base_sha: str) -> tuple[int | None, str | None]:
    if not worktree_path.is_dir():
        return None, f"worktree does not exist: {worktree_path}"

    head_result = run_captured(
        ["git", "rev-parse", "HEAD"],
        cwd=worktree_path,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    if not head_result.ok:
        return None, f"rev-parse HEAD failed: {head_result.error or head_result.stderr}"
    head_sha = head_result.stdout.strip()

    if not _object_exists(worktree_path, base_sha):
        return None, f"base sha not in worktree object store: {base_sha}"

    ahead = git_probes.commits_ahead(worktree_path, base_sha, head_sha, via=_GIT)
    return _ahead_count_result(ahead)


@dataclass(frozen=True)
class SalvagePushResult:
    pushed: bool
    skip_reason: str | None = None
    error: str | None = None
    old_remote_sha: str | None = None
    new_remote_sha: str | None = None
    commit_count: int | None = None


def salvage_push_stranded_commits(
    repo_root: Path,
    branch: str,
    worktree_path: Path,
    *,
    base_ref: str = "",
    dry_run: bool = False,
) -> SalvagePushResult:
    try:
        branch = require_valid_ref_name(branch, context="salvage_push branch")
    except ValueError as exc:
        return SalvagePushResult(pushed=False, skip_reason=f"invalid_branch: {exc}")

    if not worktree_path.is_dir():
        return SalvagePushResult(pushed=False, skip_reason="no_worktree")

    marker = read_worktree_marker(worktree_path)
    if marker is not None:
        if marker.get("kind") == OPERATOR_MARKER_KIND:
            return SalvagePushResult(pushed=False, skip_reason="operator_claimed")
        marker_pid = marker.get("pid")
        from . import worker_fate

        start = marker.get("process_start_time")
        if isinstance(marker_pid, int) and worker_fate.is_alive(marker_pid, start):
            return SalvagePushResult(pushed=False, skip_reason="live_writer_marker")

    local_result = run_captured(
        ["git", "rev-parse", "--verify", f"refs/heads/{branch}"],
        cwd=worktree_path,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    if not local_result.ok:
        return SalvagePushResult(pushed=False, skip_reason="branch_ref_missing")
    local_sha = local_result.stdout.strip()

    remote_exists = _remote_branch_exists(worktree_path, branch)
    if remote_exists is None:
        return SalvagePushResult(pushed=False, skip_reason="remote_probe_failed")

    old_remote_sha: str | None = None
    if remote_exists:
        old_remote_sha = _remote_branch_head_sha(worktree_path, branch)
        if old_remote_sha is None:
            return SalvagePushResult(pushed=False, skip_reason="remote_probe_failed")
        if old_remote_sha == local_sha:
            return SalvagePushResult(
                pushed=False, skip_reason="up_to_date", old_remote_sha=old_remote_sha
            )
        if not _object_exists(worktree_path, old_remote_sha):
            return SalvagePushResult(
                pushed=False,
                skip_reason="remote_head_not_local",
                old_remote_sha=old_remote_sha,
            )
        ancestry = git_probes.is_ancestor(worktree_path, old_remote_sha, local_sha, via=_GIT)
        if ancestry.no:
            return SalvagePushResult(
                pushed=False, skip_reason="diverged", old_remote_sha=old_remote_sha
            )
        if ancestry.inconclusive:
            return SalvagePushResult(
                pushed=False, skip_reason="ancestry_failed", old_remote_sha=old_remote_sha
            )
        count = git_probes.count_commits(worktree_path, old_remote_sha, local_sha, via=_GIT)
        if count.inconclusive:
            return SalvagePushResult(
                pushed=False, skip_reason="count_failed", old_remote_sha=old_remote_sha
            )
        if count.zero:
            return SalvagePushResult(
                pushed=False,
                skip_reason="no_stranded_commits",
                old_remote_sha=old_remote_sha,
            )
        commit_count = count.count
    else:
        base_branch = resolve_base_branch_name(repo_root, base_ref)
        base_result = run_captured(
            ["git", "rev-parse", "--verify", f"origin/{base_branch}"],
            cwd=worktree_path,
            timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
        )
        if not base_result.ok:
            return SalvagePushResult(pushed=False, skip_reason="base_unresolvable")
        ahead = git_probes.commits_ahead(
            worktree_path, base_result.stdout.strip(), local_sha, via=_GIT
        )
        if ahead.inconclusive:
            if ahead.failure is not None and ahead.failure.stage == "rev_list":
                return SalvagePushResult(pushed=False, skip_reason="count_failed")
            return SalvagePushResult(pushed=False, skip_reason="base_unresolvable")
        if ahead.zero:
            return SalvagePushResult(pushed=False, skip_reason="no_commits_beyond_base")
        commit_count = ahead.count

    ok, push_error = push_branch(repo_root, branch, worktree_path, dry_run=dry_run)
    if not ok:
        return SalvagePushResult(
            pushed=False,
            error=f"push_failed: {push_error}",
            old_remote_sha=old_remote_sha,
            commit_count=commit_count,
        )
    return SalvagePushResult(
        pushed=True,
        old_remote_sha=old_remote_sha,
        new_remote_sha=local_sha,
        commit_count=commit_count,
    )


def _object_exists(repo_root: Path, sha: str) -> bool:
    return git_probes.commit_exists(repo_root, sha, via=_GIT).yes


def _is_ancestor(repo_root: Path, ancestor: str, descendant: str) -> bool:
    return git_probes.is_ancestor(repo_root, ancestor, descendant, via=_GIT).yes


def _ancestry_or_raise(repo_root: Path, ancestor: str, descendant: str) -> bool:
    answer = git_probes.is_ancestor(repo_root, ancestor, descendant, via=_GIT)
    if answer.inconclusive:
        raise WorktreeProbeFailedError(answer.failure.message)
    return answer.yes


def _resolve_merge_base_ref(repo_root: Path, base_ref: str) -> str:
    if base_ref != "HEAD":
        return base_ref
    sym_result = run_captured(
        ["git", "symbolic-ref", "HEAD"],
        cwd=repo_root,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    if sym_result.ok:
        ref = sym_result.stdout.strip()
        if ref.startswith("refs/heads/"):
            return ref[len("refs/heads/") :]
    rev_result = run_captured(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_root,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    if rev_result.ok and rev_result.stdout.strip():
        return rev_result.stdout.strip()
    return base_ref


def _merge_head_present(worktree_path: Path) -> bool:
    result = run_captured(
        ["git", "rev-parse", "--verify", "-q", "MERGE_HEAD"],
        cwd=worktree_path,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    return result.ok


def _merge_update_rework_branch(
    repo_root: Path,
    worktree_path: Path,
    branch: str,
    base_ref: str,
    injected_paths: tuple[str, ...] = (),
    materialize_dirs: tuple[str, ...] = (),
    allow_scaffolding_repair: bool = True,
) -> ReworkMergeConflict | None:
    merge_base_ref = _resolve_merge_base_ref(repo_root, base_ref)

    if merge_base_ref.startswith("origin/") and _has_origin_remote(repo_root):
        remote_branch = merge_base_ref[len("origin/") :]
        fetch_result = run_captured(
            ["git", "fetch", "origin", remote_branch],
            cwd=repo_root,
            timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
        )
        if not fetch_result.ok:
            raise RuntimeError(
                f"Fetch failed for base ref {merge_base_ref!r}: "
                f"{fetch_result.error or fetch_result.stderr}"
            )

    merge_result = run_captured(
        ["git", "merge", "--no-edit", merge_base_ref],
        cwd=worktree_path,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    if merge_result.ok:
        return None

    if not _merge_head_present(worktree_path):
        untracked_blocking = _untracked_paths_shadowing_ref(worktree_path, merge_base_ref)
        modified_blocking = _modified_paths_overwritten_by_ref(worktree_path, merge_base_ref)
        blocking = untracked_blocking + modified_blocking
        is_repairable = _non_worker_product_matcher(
            injected_paths, materialize_dirs, include_launcher_dirs=False
        )
        unrepairable = tuple(path for path in blocking if not is_repairable(path))
        if not allow_scaffolding_repair:
            unrepairable = blocking
        if (
            blocking
            and not unrepairable
            and _repair_declared_scaffolding_blockers(
                worktree_path,
                untracked_blocking,
                modified_blocking,
                injected_paths,
                materialize_dirs,
            )
        ):
            logger.info(
                "rework pre-merge repair on %s discarded %d scaffolding/"
                "launcher-owned collision(s) before retrying merge of %s: %s",
                branch,
                len(blocking),
                merge_base_ref,
                ", ".join(blocking),
            )
            retry_result = run_captured(
                ["git", "merge", "--no-edit", merge_base_ref],
                cwd=worktree_path,
                timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
            )
            if retry_result.ok:
                return None
            if _merge_head_present(worktree_path):
                merge_result = retry_result
            else:
                raise ReworkBranchConflictError(
                    worktree_path=worktree_path,
                    branch=branch,
                    base_ref=merge_base_ref,
                    conflicted_paths=(),
                    stderr=retry_result.stderr or retry_result.error,
                    stage="pre_merge",
                )
        else:
            raise ReworkBranchConflictError(
                worktree_path=worktree_path,
                branch=branch,
                base_ref=merge_base_ref,
                conflicted_paths=unrepairable,
                stderr=merge_result.stderr or merge_result.error,
                stage="pre_merge",
            )

    diff_result = run_captured(
        ["git", "diff", "--name-only", "--diff-filter=U"],
        cwd=worktree_path,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    conflicted_paths: tuple[str, ...] = ()
    if diff_result.ok:
        conflicted_paths = tuple(p.strip() for p in diff_result.stdout.splitlines() if p.strip())

    abort_result = run_captured(
        ["git", "merge", "--abort"],
        cwd=worktree_path,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    if not abort_result.ok or _merge_head_present(worktree_path):
        raise ReworkBranchConflictError(
            worktree_path=worktree_path,
            branch=branch,
            base_ref=merge_base_ref,
            conflicted_paths=conflicted_paths,
            stderr=merge_result.stderr or abort_result.stderr,
        )

    base_sha_result = run_captured(
        ["git", "rev-parse", merge_base_ref],
        cwd=worktree_path,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    base_sha = base_sha_result.stdout.strip() if base_sha_result.ok else ""
    base_branch = (
        merge_base_ref[len("origin/") :]
        if merge_base_ref.startswith("origin/")
        else merge_base_ref
    )
    return ReworkMergeConflict(
        base_branch=base_branch,
        base_sha=base_sha,
        conflicted_files=conflicted_paths,
    )


REWORK_CONFLICT_NOTICE_BEGIN = "<!-- charlie:rework-conflict-notice:begin -->"
REWORK_CONFLICT_NOTICE_END = "<!-- charlie:rework-conflict-notice:end -->"
_REWORK_CONFLICT_NOTICE_RE = re.compile(
    re.escape(REWORK_CONFLICT_NOTICE_BEGIN) + r".*?" + re.escape(REWORK_CONFLICT_NOTICE_END),
    re.DOTALL,
)


def render_rework_conflict_notice(conflict: ReworkMergeConflict) -> str:
    files = (
        "\n".join(f"- {path}" for path in conflict.conflicted_files)
        if conflict.conflicted_files
        else "- (conflicted paths unavailable)"
    )
    short_sha = conflict.base_sha[:12] if conflict.base_sha else "unknown"
    return (
        "\n\n"
        f"{REWORK_CONFLICT_NOTICE_BEGIN}\n"
        "\n---\n"
        "## ACTION REQUIRED: unresolved merge conflict with base branch\n\n"
        f"This branch has unresolved merge conflicts with "
        f"`{conflict.base_branch}`@`{short_sha}` in the following file(s):\n\n"
        f"{files}\n\n"
        f"FIRST: merge `origin/{conflict.base_branch}` into this branch and "
        "resolve the conflicts faithfully, preserving both this PR's intent "
        "and the base branch's changes. Push only after the conflicts are "
        "fully resolved.\n\n"
        "THEN: address the review feedback below.\n"
        f"{REWORK_CONFLICT_NOTICE_END}\n"
    )


def apply_rework_conflict_notice(prompt_text: str, conflict: ReworkMergeConflict) -> str:
    stripped = _REWORK_CONFLICT_NOTICE_RE.sub("", prompt_text)
    dangling = stripped.find(REWORK_CONFLICT_NOTICE_BEGIN)
    if dangling != -1:
        stripped = stripped[:dangling]
    return stripped.rstrip() + render_rework_conflict_notice(conflict)


def _rework_patch_id(repo_root: Path, base_ref: str, head_ref: str) -> str:
    result = run_captured(
        ["git", "diff", f"{base_ref}...{head_ref}"],
        cwd=repo_root,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    if not result.ok:
        return ""
    return _calculate_patch_id(result.stdout)


def _rework_reset_reason(repo_root: Path, branch: str, base_ref: str) -> str:
    local_patch_id = _rework_patch_id(repo_root, base_ref, branch)
    origin_patch_id = _rework_patch_id(repo_root, base_ref, f"origin/{branch}")
    if local_patch_id and origin_patch_id and local_patch_id == origin_patch_id:
        return "reset-origin:identical-patch-id"
    if local_patch_id or origin_patch_id:
        return "reset-origin:different-patch-id"
    return "reset-origin:indeterminate-patch-id"


def _parse_status_v2_paths(stdout: str) -> list[str]:
    paths: list[str] = []
    fields = stdout.split("\0")
    i = 0
    n = len(fields)
    while i < n:
        record = fields[i]
        if not record:
            i += 1
            continue
        tag = record[0]
        if tag == "1":
            parts = record.split(" ", 8)
            if len(parts) == 9:
                paths.append(parts[8])
            i += 1
        elif tag == "2":
            parts = record.split(" ", 9)
            if len(parts) == 10:
                paths.append(parts[9])
            i += 2
        elif tag == "u":
            parts = record.split(" ", 10)
            if len(parts) == 11:
                paths.append(parts[10])
            i += 1
        elif tag == "?":
            paths.append(record[2:])
            i += 1
        else:
            i += 1
    return paths


def _worktree_git_runner(worktree_path: Path) -> git_pull_blockers.GitRunner:
    def run_git(argv: list[str]) -> RunResult:
        return run_captured(argv, cwd=worktree_path, timeout_seconds=_DEFAULT_TIMEOUT_SECONDS)

    return run_git


def _untracked_paths_shadowing_ref(worktree_path: Path, ref: str) -> tuple[str, ...]:
    return git_pull_blockers.untracked_paths_shadowing_ref(
        _worktree_git_runner(worktree_path), ref
    )


def _modified_paths_overwritten_by_ref(worktree_path: Path, ref: str) -> tuple[str, ...]:
    return git_pull_blockers.modified_paths_overwritten_by_ref(
        _worktree_git_runner(worktree_path), ref
    )


def _clear_declared_scaffolding_collisions(
    worktree_path: Path,
    blocking_paths: tuple[str, ...],
    injected_paths: tuple[str, ...],
    materialize_dirs: tuple[str, ...],
) -> bool:
    if not _eligible_for_scaffolding_repair(
        worktree_path, blocking_paths, injected_paths, materialize_dirs
    ):
        return False
    result = run_captured(
        ["git", "clean", "-f", "-d", "--", *blocking_paths],
        cwd=worktree_path,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    return result.ok


def _eligible_for_scaffolding_repair(
    worktree_path: Path,
    blocking_paths: tuple[str, ...],
    injected_paths: tuple[str, ...],
    materialize_dirs: tuple[str, ...],
) -> bool:
    if not blocking_paths:
        return False
    is_repairable = _non_worker_product_matcher(
        injected_paths, materialize_dirs, include_launcher_dirs=False
    )
    if not all(is_repairable(path) for path in blocking_paths):
        return False
    for path in blocking_paths:
        if PurePosixPath(path).parts[:1] == (".venv",):
            return False
        if not contains(worktree_path, worktree_path / path):
            return False
    return True


def _restore_declared_scaffolding_modifications(
    worktree_path: Path,
    blocking_paths: tuple[str, ...],
    injected_paths: tuple[str, ...],
    materialize_dirs: tuple[str, ...],
) -> bool:
    if not _eligible_for_scaffolding_repair(
        worktree_path, blocking_paths, injected_paths, materialize_dirs
    ):
        return False
    result = run_captured(
        ["git", "checkout", "HEAD", "--", *blocking_paths],
        cwd=worktree_path,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    return result.ok


def _repair_declared_scaffolding_blockers(
    worktree_path: Path,
    untracked_blocking: tuple[str, ...],
    modified_blocking: tuple[str, ...],
    injected_paths: tuple[str, ...],
    materialize_dirs: tuple[str, ...],
) -> bool:
    if not untracked_blocking and not modified_blocking:
        return False
    if untracked_blocking and not _clear_declared_scaffolding_collisions(
        worktree_path, untracked_blocking, injected_paths, materialize_dirs
    ):
        return False
    if modified_blocking and not _restore_declared_scaffolding_modifications(
        worktree_path, modified_blocking, injected_paths, materialize_dirs
    ):
        return False
    return True


def _worker_authored_dirty(
    worktree_path: Path,
    injected_paths: tuple[str, ...] = (),
    materialize_dirs: tuple[str, ...] = (),
) -> bool:
    return bool(_worker_authored_dirty_paths(worktree_path, injected_paths, materialize_dirs))


def _worker_authored_dirty_paths(
    worktree_path: Path,
    injected_paths: tuple[str, ...] = (),
    materialize_dirs: tuple[str, ...] = (),
) -> list[str]:
    status_result = run_captured(
        [
            "git",
            "-c",
            "core.quotePath=off",
            "status",
            "--porcelain=v2",
            "-z",
            "--untracked-files=all",
        ],
        cwd=worktree_path,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    if not status_result.ok:
        detail = status_result.error or status_result.stderr.strip() or "unknown error"
        raise WorktreeProbeFailedError(
            f"worktree status probe failed; treating as dirty: {detail}"
        )

    is_non_worker_product = _non_worker_product_matcher(
        injected_paths, materialize_dirs, include_launcher_dirs=True
    )
    return [
        raw_path
        for raw_path in _parse_status_v2_paths(status_result.stdout)
        if not is_non_worker_product(raw_path)
    ]


def _capture_worktree_work_to_rescue_ref(
    repo_root: Path,
    worktree_path: Path,
    issue_number: int | None,
    injected_paths: tuple[str, ...] = (),
    materialize_dirs: tuple[str, ...] = (),
) -> RescueCapture:
    reserved_name_paths = untracked_reserved_name_paths(worktree_path) if os.name == "nt" else []
    exclusions = _build_rescue_capture_exclusions(
        worktree_path,
        injected_paths,
        materialize_dirs,
        reserved_name_paths=reserved_name_paths,
    )

    add_result = run_captured(
        ["git", "add", "-A", "--", ".", *exclusions],
        cwd=worktree_path,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )

    tree_sha: str | None = None
    if add_result.ok:
        tree_result = run_captured(
            ["git", "write-tree"],
            cwd=worktree_path,
            timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
        )
        if tree_result.ok and tree_result.stdout.strip():
            tree_sha = tree_result.stdout.strip()

    run_captured(
        ["git", "reset", "--mixed", "HEAD"],
        cwd=worktree_path,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )

    if tree_sha is None:
        detail = add_result.error or add_result.stderr or "unknown error"
        return RescueCapture(
            ref_name=None,
            commit_sha=None,
            error=f"capture failed at add/write-tree stage: {detail}",
        )

    head_result = run_captured(
        ["git", "rev-parse", "--verify", "HEAD"],
        cwd=worktree_path,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    if not head_result.ok or not head_result.stdout.strip():
        return RescueCapture(
            ref_name=None,
            commit_sha=None,
            error=f"capture failed: cannot resolve HEAD: "
            f"{head_result.error or head_result.stderr}",
        )
    head_sha = head_result.stdout.strip()

    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    issue_part = f"issue-{issue_number}" if issue_number is not None else "issue-unknown"
    ref_name = f"{RESCUE_REF_PREFIX}/{issue_part}-{timestamp}"

    commit_result = run_captured(
        [
            "git",
            "-c",
            "user.name=charlie-work rescue",
            "-c",
            "user.email=charlie-work-rescue@localhost",
            "commit-tree",
            tree_sha,
            "-p",
            head_sha,
            "-m",
            f"rescue: {issue_part}",
        ],
        cwd=worktree_path,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    if not commit_result.ok or not commit_result.stdout.strip():
        return RescueCapture(
            ref_name=None,
            commit_sha=None,
            error="capture failed at commit-tree: "
            + "; ".join(
                part.strip() for part in (commit_result.error, commit_result.stderr) if part
            ),
        )
    commit_sha = commit_result.stdout.strip()

    update_result = run_captured(
        ["git", "update-ref", ref_name, commit_sha],
        cwd=repo_root,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    if not update_result.ok:
        return RescueCapture(
            ref_name=None,
            commit_sha=commit_sha,
            error=f"capture failed at update-ref: {update_result.error or update_result.stderr}",
        )

    return RescueCapture(
        ref_name=ref_name,
        commit_sha=commit_sha,
        excluded_reserved_paths=tuple(reserved_name_paths),
    )


def _worktree_refuse_to_reset_reason(
    repo_root: Path,
    branch: str,
    base_ref: str,
    worktree_path: Path | None = None,
    injected_paths: tuple[str, ...] = (),
    materialize_dirs: tuple[str, ...] = (),
) -> str | None:
    if worktree_path is not None and worktree_path.is_dir():
        dirty_paths = _worker_authored_dirty_paths(worktree_path, injected_paths, materialize_dirs)
        if dirty_paths:
            return _dirty_reason_for_paths(dirty_paths)
        tip = git_probes.ref_tip(worktree_path, "HEAD", via=_GIT)
    else:
        tip = git_probes.ref_tip(repo_root, branch, via=_GIT)

    if tip.absent:
        return None
    if tip.inconclusive:
        raise WorktreeProbeFailedError(
            f"git rev-parse --verify local-tip probe failed (not a confirmed-"
            f"missing ref): {tip.failure.error_text or 'unknown error'}"
        )

    local_sha = tip.sha

    base = base_ref if base_ref else _resolve_default_branch_ref(repo_root)
    base_sha_result = run_captured(
        ["git", "rev-parse", "--verify", base],
        cwd=repo_root,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    if base_sha_result.ok and base_sha_result.stdout.strip():
        base_sha = base_sha_result.stdout.strip()
        if local_sha == base_sha:
            return None
        if git_probes.is_ancestor(repo_root, local_sha, base_sha, via=_GIT).yes:
            return None

    remote_sha: str | None = None
    if _has_origin_remote(repo_root):
        ls_remote_result = _run_remote_captured(
            ["git", "ls-remote", "origin", f"refs/heads/{branch}"],
            cwd=repo_root,
        )
        if ls_remote_result.timed_out:
            raise WorktreeProbeFailedError(
                f"git ls-remote origin refs/heads/{branch} timed out after "
                f"{_REMOTE_TIMEOUT_SECONDS}s"
            )
        if not ls_remote_result.ok:
            raise WorktreeProbeFailedError(
                f"git ls-remote origin refs/heads/{branch} failed: "
                f"{ls_remote_result.error or ls_remote_result.stderr}"
            )
        if ls_remote_result.stdout.strip():
            remote_sha = ls_remote_result.stdout.strip().split()[0]

    if remote_sha is None:
        ahead = git_probes.commits_ahead(repo_root, base, local_sha, via=_GIT)
        if ahead.inconclusive:
            failure = ahead.failure
            assert failure is not None
            if failure.stage == "rev_list":
                raise WorktreeProbeFailedError(
                    f"git rev-list --count probe failed: {failure.message}"
                )
            return (
                f"worktree has local commits not on remote branch "
                f"(refs/heads/{branch} @ {local_sha[:12]}); push to a "
                f"salvage ref with: git push origin "
                f"{local_sha}:{salvage_ref_for_branch(branch)}"
            )
        if ahead.zero:
            return None
        return (
            f"worktree has {ahead.count} local commit(s) not on remote branch "
            f"(refs/heads/{branch} @ {local_sha[:12]}); push to a "
            f"salvage ref with: git push origin "
            f"{local_sha}:{salvage_ref_for_branch(branch)}"
        )

    if local_sha == remote_sha:
        return None

    answer = git_probes.is_ancestor(repo_root, local_sha, remote_sha, via=_GIT)
    if answer.yes:
        return None
    if answer.inconclusive:
        if _object_exists(repo_root, remote_sha):
            raise WorktreeProbeFailedError(
                f"git merge-base --is-ancestor {local_sha[:12]} {remote_sha[:12]} probe failed: "
                f"{answer.failure.error_text}"
            )
        return (
            f"worktree has local commits not confirmed on origin (refs/heads/{branch} @ "
            f"{local_sha[:12]}; origin/{branch} at {remote_sha[:12]} is not in the local object "
            f"store, so it cannot be confirmed that the local commits are on origin); push to a "
            f"salvage ref with: git push origin {local_sha}:{salvage_ref_for_branch(branch)}"
        )
    return (
        f"worktree has local commits not on remote branch "
        f"(refs/heads/{branch} @ {local_sha[:12]} diverged from origin/{branch} "
        f"@ {remote_sha[:12]}); push to a salvage ref with: "
        f"git push origin {local_sha}:{salvage_ref_for_branch(branch)}"
    )


def _worktree_dirty_reason(
    worktree_path: Path,
    injected_paths: tuple[str, ...] = (),
    materialize_dirs: tuple[str, ...] = (),
) -> str | None:
    if not worktree_path.is_dir():
        return None
    dirty_paths = _worker_authored_dirty_paths(worktree_path, injected_paths, materialize_dirs)
    if dirty_paths:
        return _dirty_reason_for_paths(dirty_paths)
    return None


def _is_pristine_orchestrator_worktree(
    repo_root: Path,
    worktree_path: Path,
    base_ref: str,
) -> bool:
    if not worktree_path.is_dir():
        return False
    status_result = run_captured(
        ["git", "status", "--porcelain"],
        cwd=worktree_path,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    if not status_result.ok or status_result.stdout.strip():
        return False

    head_result = run_captured(
        ["git", "rev-parse", "--verify", "HEAD"],
        cwd=worktree_path,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    if not head_result.ok or not head_result.stdout.strip():
        return False
    head_sha = head_result.stdout.strip()

    if base_ref.startswith("origin/") and _has_origin_remote(repo_root):
        remote_branch = base_ref[len("origin/") :]
        fetch_result = _run_remote_captured(
            ["git", "fetch", "origin", remote_branch],
            cwd=repo_root,
        )
        if not fetch_result.ok:
            return False

    base_sha_result = run_captured(
        ["git", "rev-parse", "--verify", base_ref],
        cwd=repo_root,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    if not base_sha_result.ok or not base_sha_result.stdout.strip():
        return False
    base_sha = base_sha_result.stdout.strip()

    if head_sha == base_sha:
        return True

    if git_probes.is_ancestor(repo_root, head_sha, base_sha, via=_GIT).yes:
        reset_result = run_captured(
            ["git", "reset", "--hard", base_sha],
            cwd=worktree_path,
            timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
        )
        return reset_result.ok

    return False


def _salvage_worktree(repo_root: Path, worktree_path: Path, branch: str) -> str | None:
    from .state import utc_now

    dirty_result = run_captured(
        ["git", "status", "--porcelain"],
        cwd=worktree_path,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    has_dirty = not dirty_result.ok or bool(dirty_result.stdout.strip())

    has_unpushed = False
    remote_exists = None
    if _has_origin_remote(repo_root):
        remote_exists = _remote_branch_exists(repo_root, branch)
    if remote_exists is True:
        unpushed_result = run_captured(
            ["git", "log", f"origin/{branch}..HEAD", "--oneline"],
            cwd=worktree_path,
            timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
        )
        has_unpushed = unpushed_result.ok and bool(unpushed_result.stdout.strip())
    else:
        default_ref = _resolve_default_branch_ref(repo_root)
        if default_ref == "HEAD":
            has_unpushed = True
        else:
            ahead = git_probes.commits_ahead(worktree_path, default_ref, "HEAD", via=_GIT)
            if ahead.inconclusive:
                failure = ahead.failure
                assert failure is not None
                if failure.stage == "rev_list":
                    has_unpushed = False
                else:
                    has_unpushed = True
            else:
                has_unpushed = ahead.positive

    if not has_dirty and not has_unpushed:
        return None

    timestamp = utc_now().replace(":", "-").replace("+00:00", "Z")
    salvage_ref = f"salvage/{branch.replace('/', '-')}-{timestamp}"

    if has_dirty:
        run_captured(
            ["git", "add", "-A"],
            cwd=worktree_path,
            timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
        )
        run_captured(
            ["git", "commit", "-m", f"Salvage before worktree cleanup: {timestamp}"],
            cwd=worktree_path,
            timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
        )

    run_captured(
        ["git", "update-ref", f"refs/{salvage_ref}", "HEAD"],
        cwd=repo_root,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )

    if _has_origin_remote(repo_root):
        push_result = run_captured(
            ["git", "push", "origin", f"refs/{salvage_ref}:refs/{salvage_ref}"],
            cwd=repo_root,
            timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
        )
        if not push_result.ok:
            raise RuntimeError(
                f"Failed to push salvage ref {salvage_ref!r} to origin: "
                f"{push_result.error or push_result.stderr}"
            )

    return salvage_ref


def is_junction(path: Path) -> bool:
    if os.name == "nt":
        try:
            result = os.stat(path, follow_symlinks=False)
        except OSError:
            return False
        return bool(result.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    return os.path.islink(path)


def is_live_foreign_worktree(entry: Path, repo_root: Path) -> bool:
    gitfile = entry / ".git"
    try:
        if not gitfile.is_file():
            return False
        content = gitfile.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return True
    for line in content.splitlines():
        if line.startswith("gitdir:"):
            admin = Path(line.split(":", 1)[1].strip())
            break
    else:
        return True
    if not admin.is_absolute():
        admin = entry / admin
    try:
        admin = admin.resolve()
        if not admin.is_dir():
            return False
        own_git = (repo_root / ".git").resolve()
    except OSError:
        return True
    return not (admin == own_git or admin.is_relative_to(own_git))


def _unlink_reparse_point(path: Path) -> None:
    if os.name == "nt":
        try:
            os.unlink(path)
        except (IsADirectoryError, PermissionError, OSError):
            os.rmdir(path)
    else:
        os.unlink(path)


def _unlink_worktree_reparse_points(worktree_path: Path) -> None:
    if not worktree_path.is_dir():
        return
    for dirpath, dirnames, filenames in os.walk(
        str(worktree_path), topdown=True, onerror=lambda exc: None
    ):
        parent = Path(dirpath)
        for name in dirnames + filenames:
            child = parent / name
            try:
                if child.is_symlink() or is_junction(child):
                    _unlink_reparse_point(child)
            except OSError:
                pass
        remaining: list[str] = []
        for d in dirnames:
            dpath = parent / d
            try:
                if dpath.is_symlink() or is_junction(dpath):
                    continue
            except OSError:
                pass
            remaining.append(d)
        dirnames[:] = remaining


def _robust_rmtree(path: Path) -> bool:
    if not path.exists() and not is_junction(path):
        return True
    _unlink_worktree_reparse_points(path)
    try:
        shutil.rmtree(path, onexc=_clear_readonly_and_retry)
    except OSError:
        return False
    return not path.exists() and not is_junction(path)


def _clear_readonly_and_retry(func: Callable[[str], Any], path: str, exc: BaseException) -> None:
    if not isinstance(exc, PermissionError) or os.path.islink(path) or is_junction(Path(path)):
        raise exc
    try:
        os.chmod(path, stat.S_IWRITE)
    except OSError:
        raise exc from None
    func(path)


_WORKER_TMP_RECLAIM_ATTEMPTS = 3
_WORKER_TMP_RECLAIM_BACKOFF_SECONDS = 0.3


def _reclaim_worker_tmp_dir(
    worktree_path: Path,
    *,
    attempts: int = _WORKER_TMP_RECLAIM_ATTEMPTS,
    backoff_seconds: float = _WORKER_TMP_RECLAIM_BACKOFF_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    tmp_dir = layout.worker_tmp_dir(worktree_path)
    if not tmp_dir.exists() and not is_junction(tmp_dir):
        return True
    for attempt in range(attempts):
        if _robust_rmtree(tmp_dir):
            return True
        if attempt < attempts - 1:
            sleep(backoff_seconds * (attempt + 1))
    return not tmp_dir.exists() and not is_junction(tmp_dir)


def _create_junction_or_symlink(link_path: Path, target_path: Path) -> None:
    if link_path.exists() or is_junction(link_path):
        raise RuntimeError(f"venv link target already exists: {link_path}")
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target_path), str(link_path))
    else:
        try:
            os.symlink(target_path, link_path, target_is_directory=True)
        except FileExistsError as exc:
            raise RuntimeError(f"venv link target already exists: {link_path}") from exc


def _is_git_tracked(repo_root: Path, path: Path) -> bool:
    result = run_captured(
        ["git", "ls-files", "--error-unmatch", str(path.relative_to(repo_root))],
        cwd=repo_root,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    return result.ok


_MATERIALIZED_EXCLUDED_DIR_PARTS: frozenset[str] = frozenset({".git", "__pycache__"})
_MATERIALIZED_EXCLUDED_FILE_SUFFIXES: tuple[str, ...] = (".pyc",)


def _is_materialize_excluded(path: Path) -> bool:
    if any(part in _MATERIALIZED_EXCLUDED_DIR_PARTS for part in path.parts):
        return True
    return path.suffix in _MATERIALIZED_EXCLUDED_FILE_SUFFIXES


def _materialize_directory(repo_root: Path, worktree_path: Path, dir_path: str) -> tuple[str, ...]:
    dir_path_posix = Path(dir_path).as_posix()
    source = repo_root / dir_path_posix
    if not source.exists():
        return ()
    if not contains(repo_root, source):
        return ()

    target_root = worktree_path / dir_path_posix
    if source.is_file():
        source_files = [source]
        source_root = source.parent
    else:
        source_files = [p for p in source.rglob("*") if p.is_file()]
        source_root = source

    written: list[str] = []
    for src_file in source_files:
        if _is_materialize_excluded(src_file):
            continue

        if source.is_file():
            rel = Path(".")
        else:
            rel = src_file.relative_to(source_root)
        target_file = (target_root / rel).resolve()
        if target_file.is_dir():
            continue
        if target_file.exists():
            try:
                if target_file.read_bytes() == src_file.read_bytes():
                    continue
            except OSError:
                pass

        target_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_file, target_file)
        rel_worktree = (Path(dir_path_posix) / rel).as_posix()
        written.append(rel_worktree)

    if source.is_dir():
        target_root.mkdir(parents=True, exist_ok=True)
        for src_dir in source.rglob("*"):
            if not src_dir.is_dir() or _is_materialize_excluded(src_dir):
                continue
            rel = src_dir.relative_to(source_root)
            (target_root / rel).mkdir(parents=True, exist_ok=True)

    ls_result = run_captured(
        ["git", "ls-files", "--", dir_path_posix],
        cwd=worktree_path,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    if ls_result.ok:
        tracked_paths = [line for line in ls_result.stdout.splitlines() if line]
        if tracked_paths:
            assume_result = run_captured(
                ["git", "update-index", "--assume-unchanged", "--", *tracked_paths],
                cwd=worktree_path,
                timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
            )
            if not assume_result.ok:
                raise RuntimeError(
                    f"Failed to mark materialized paths as assume-unchanged: "
                    f"{assume_result.error or assume_result.stderr}"
                )

    return tuple(written)


_PERMANENT_NO_MATCH_ERROR_PREFIXES = (
    "no session found matching working_directory",
    "no pid",
    "per-PID log directory not found",
    "no per-PID log found",
    "no worktree_path provided",
    "worktree path is not a directory",
    "no eligible worktree files found",
)


def _is_permanent_no_match_error(error: str | None) -> bool:
    if not error:
        return False
    return any(error.startswith(prefix) for prefix in _PERMANENT_NO_MATCH_ERROR_PREFIXES)


def _worker_kind_from_recovery(recovery: dict[str, Any], config: OrchestratorConfig) -> str | None:
    history = recovery.get("adapter_history")
    if isinstance(history, list) and history:
        latest = history[-1]
        if isinstance(latest, dict):
            kind = latest.get("kind")
            if isinstance(kind, str) and kind:
                return kind
    default = config.worker.harness if len(config.worker.chain) == 1 else None
    if isinstance(default, str) and default:
        return default
    return None


def _probe_recovery_liveness(
    recovery: dict[str, Any],
    worktree_path: Path,
    config: OrchestratorConfig | None,
    issue_number: int | None,
) -> None:
    resolved_config = config or OrchestratorConfig()

    raw_deferred_count = recovery.get("inconclusive_probe_deferred_count", 0)
    try:
        current_deferred_count = int(raw_deferred_count) if raw_deferred_count is not None else 0
    except (TypeError, ValueError):
        current_deferred_count = 0

    worker_pid = recovery.get("worker_pid")
    worker_process_start_time = recovery.get("worker_process_start_time")
    if worker_pid is None:
        worker_pid = recovery.get("last_known_worker_pid")
        worker_process_start_time = recovery.get("last_known_worker_process_start_time")

    try:
        worker_pid = int(worker_pid) if worker_pid is not None else None
    except (TypeError, ValueError):
        worker_pid = None

    pid_alive = False
    if worker_pid is not None:
        pid_alive = _host.current().probe.is_alive(worker_pid, worker_process_start_time)
        if pid_alive:
            raise LiveWorkerRedispatchError(
                issue_number=issue_number,
                pid=worker_pid,
                process_start_time=worker_process_start_time,
                probe_result="pid_alive",
                inconclusive_probe_deferred_count=0,
            )
    confirmed_dead = worker_pid is not None and not pid_alive

    if resolved_config.worker.harness == "devin-shell":
        started_at = recovery.get("started_at") or recovery.get("dispatched_at") or ""
        pm_config = resolved_config.post_mortem
        now = datetime.now(UTC)
        worker_kind = _worker_kind_from_recovery(recovery, resolved_config)
        try:
            probe = real_activity_for_worker(
                pm_config,
                str(worktree_path),
                started_at,
                worker_pid,
                now,
                worker_kind=worker_kind,
            )
        except Exception:
            return

        errored_sources = [source for source in probe.sources if source.error is not None]
        all_permanent = False
        if errored_sources:
            all_permanent = all(
                _is_permanent_no_match_error(source.error) for source in errored_sources
            )
            max_deferrals = resolved_config.watchdog.max_inconclusive_probe_deferrals
            if all_permanent and current_deferred_count >= max_deferrals:
                return

        stall_minutes = resolved_config.watchdog.stall_minutes or 20
        stall_seconds = stall_minutes * 60
        if probe.latest_timestamp is not None:
            staleness_seconds = (now - probe.latest_timestamp).total_seconds()
            if staleness_seconds <= stall_seconds:
                source_label = (probe.latest_source or "real_activity").replace(".", "_")
                raise LiveWorkerRedispatchError(
                    issue_number=issue_number,
                    pid=worker_pid,
                    process_start_time=worker_process_start_time,
                    probe_result=f"{source_label}_activity",
                    inconclusive_probe_deferred_count=0,
                )

        if errored_sources:
            if all_permanent and confirmed_dead:
                return

            new_deferred_count = current_deferred_count + 1
            raise LiveWorkerRedispatchError(
                issue_number=issue_number,
                pid=worker_pid,
                process_start_time=worker_process_start_time,
                probe_result="probe_error",
                inconclusive_probe_deferred_count=new_deferred_count,
            )


def create_worktree(
    repo_root: Path,
    branch: str,
    *,
    base_ref: str = "HEAD",
    worktrees_dir: Path | None = None,
    venv_source: Path | None = None,
    materialize_dirs: tuple[str, ...] = (),
    rework: bool = False,
    recovery: dict[str, Any] | None = None,
    issue_number: int | None = None,
    config: OrchestratorConfig | None = None,
    sessions_dir: Path | None = None,
) -> WorktreeInfo:
    branch = require_valid_ref_name(branch, context="create_worktree branch")
    if base_ref != "":
        require_valid_rev(base_ref, context="create_worktree base_ref")

    resolved_base_ref = base_ref
    if base_ref == "":
        resolved_base_ref = _resolve_default_branch_ref(repo_root)

    target_dir = worktrees_dir or _default_worktrees_dir(repo_root)
    target_dir.mkdir(parents=True, exist_ok=True)
    worktree_path = target_dir / _slugify(branch)

    injected_paths = config.dispatch.injected_paths if config is not None else ()

    state_file: Path | None = None
    if config is not None:
        state_file = runtime_paths(repo_root, config.runtime.state_dir).state_file
    if sessions_dir is not None:
        _check_worktree_writer_marker(
            worktree_path,
            sessions_dir,
            issue_number=issue_number,
            state_file=state_file,
            config=config,
        )

    reclaimed: str | None = None
    attempt_snapshot: AttemptSnapshot | None = None
    rework_conflict: ReworkMergeConflict | None = None
    rescue_capture: RescueCapture | None = None
    _archive_events_emitted: set[str] = set()
    remote_exists: bool | None = None

    def _snapshot_before_delete(target_branch: str) -> None:
        nonlocal attempt_snapshot
        if issue_number is None:
            return
        attempt_snapshot = snapshot_attempt_ref(
            repo_root, target_branch, issue_number, base_ref=resolved_base_ref
        )

    def _emit_rescue_event(capture: RescueCapture, unsafe_reason: str, wt_path: Path) -> None:
        if state_file is None:
            return
        try:
            from .instrumentation import log_event

            log_event(
                state_file,
                "worktree_rescue_captured",
                {
                    "issue_number": issue_number,
                    "rescue_ref": capture.ref_name,
                    "commit_sha": capture.commit_sha,
                    "worktree_path": str(wt_path),
                    "reason": unsafe_reason,
                    "reserved_name_paths": list(capture.excluded_reserved_paths),
                },
            )
        except Exception:  # noqa: BLE001 — instrumentation is best-effort
            pass

    def _capture_or_raise(
        check_path: Path, unsafe_reason: str, capture_injected: tuple[str, ...]
    ) -> None:
        nonlocal rescue_capture
        if not check_path.is_dir():
            tip = preserve_stranded_branch_tip(repo_root, branch, _run_remote_captured)
            if tip.error is not None or tip.ref_name is None:
                raise WorktreeUnsafeError(f"{unsafe_reason}; rescue capture failed: {tip.error}")
            rescue_capture = RescueCapture(ref_name=tip.ref_name, commit_sha=tip.commit_sha)
            _emit_rescue_event(rescue_capture, unsafe_reason, check_path)
            return
        capture = _capture_worktree_work_to_rescue_ref(
            repo_root,
            check_path,
            issue_number,
            capture_injected,
            materialize_dirs,
        )
        if capture.error is None and capture.ref_name is not None:
            rescue_capture = capture
            _emit_rescue_event(capture, unsafe_reason, check_path)
            _clean_captured_worktree(check_path, capture_injected)
            return
        if capture.error:
            remove_reserved_name_strays(
                check_path, state_file=state_file, issue_number=issue_number
            )
            retry = _capture_worktree_work_to_rescue_ref(
                repo_root,
                check_path,
                issue_number,
                capture_injected,
                materialize_dirs,
            )
            if retry.error is None and retry.ref_name is not None:
                rescue_capture = retry
                _emit_rescue_event(retry, unsafe_reason, check_path)
                _clean_captured_worktree(check_path, capture_injected)
                return
            raise WorktreeUnsafeError(
                f"{unsafe_reason}; rescue capture failed: {retry.error or capture.error}"
            )
        raise WorktreeUnsafeError(unsafe_reason)

    def _clean_captured_worktree(wt_path: Path, clean_injected: tuple[str, ...]) -> None:
        remove_reserved_name_strays(wt_path, state_file=state_file, issue_number=issue_number)
        reset_result = run_captured(
            ["git", "reset", "--hard", "HEAD"],
            cwd=wt_path,
            timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
        )
        if not reset_result.ok:
            raise RuntimeError(
                f"Cannot reset worktree after rescue capture: "
                f"{reset_result.error or reset_result.stderr}"
            )
        exclusions: list[str] = [":(exclude).venv"]
        for p in (*clean_injected, *materialize_dirs):
            normalized = str(p).replace("\\", "/").strip("/")
            if normalized:
                exclusions.append(f":(exclude){normalized}")
        if os.name == "nt":
            exclusions.extend(f":(exclude){p}" for p in untracked_reserved_name_paths(wt_path))
        clean_result = run_captured(
            ["git", "clean", "-fd", "--", ".", *exclusions],
            cwd=wt_path,
            timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
        )
        if not clean_result.ok:
            raise RuntimeError(
                f"Cannot clean worktree after rescue capture: "
                f"{clean_result.error or clean_result.stderr}"
            )

    def _raise_if_unsafe_to_reset(target_path: Path | None = None) -> None:
        check_path = target_path or worktree_path
        remove_reserved_name_strays(check_path, state_file=state_file, issue_number=issue_number)
        reason = _worktree_refuse_to_reset_reason(
            repo_root,
            branch,
            resolved_base_ref,
            check_path,
            injected_paths,
            materialize_dirs,
        )
        if not reason:
            return
        marker = read_worktree_marker(check_path)
        if marker is not None and marker.get("kind") != OPERATOR_MARKER_KIND:
            marker_pid = marker.get("pid")
            marker_session_id = marker.get("session_id")
            live_pid: int | None = None
            if sessions_dir is not None and isinstance(marker_session_id, str):
                live_pid = (
                    _host.current().sessions.live_session_pids(sessions_dir).get(marker_session_id)
                )
            if (
                live_pid is None
                and isinstance(marker_pid, int)
                and marker_pid > 0
                and _host.current().probe.is_alive(marker_pid, None)
            ):
                live_pid = marker_pid
            if live_pid is not None:
                raise LiveWorkerRedispatchError(
                    issue_number=issue_number,
                    pid=live_pid,
                    process_start_time=None,
                    probe_result="live_writer_at_unsafe_evaluation",
                    inconclusive_probe_deferred_count=0,
                )
        if (
            (config is None or config.dispatch.archive_unreachable_local_commits)
            and _worktree_unsafe_kind_from_reason(reason) == WORKTREE_UNSAFE_KIND_LOCAL_COMMITS
            and not _has_origin_remote(repo_root)
            and _archive_unreachable_tip_if_applicable(
                repo_root,
                branch,
                check_path,
                state_file,
                _archive_events_emitted,
                issue_number,
            )
        ):
            return
        _capture_or_raise(check_path, reason, injected_paths)

    def _adopt_foreign_checkout(foreign_path: Path, registered: list[dict]) -> bool:
        return check_foreign_adoption(
            foreign_path,
            managed_path=worktree_path,
            repo_root=repo_root,
            registered=registered,
            recovery=recovery is not None,
            operator_worktree_roots=(
                config.runtime.operator_worktree_roots
                if config is not None
                else RuntimeConfig().operator_worktree_roots
            ),
            marker_guard=(
                (
                    lambda path: _check_worktree_writer_marker(
                        path,
                        sessions_dir,
                        issue_number=issue_number,
                        state_file=state_file,
                        config=config,
                    )
                )
                if sessions_dir is not None
                else None
            ),
        )

    if config is not None and state_file is not None and issue_number is not None:
        salvage_retry = retry_failed_salvage_push(
            state_file,
            issue_number,
            branch,
            limit=config.dispatch.salvage_push_retries,
            push=lambda: salvage_push_stranded_commits(
                repo_root, branch, worktree_path, base_ref=base_ref
            ),
        )
        if salvage_retry.on_origin and recovery is None:
            rework = True
        elif salvage_retry.defer:
            raise WorktreeProbeFailedError(
                f"salvage push retry {salvage_retry.attempt}/{salvage_retry.limit} for "
                f"{branch!r} did not land ({salvage_retry.reason}); the commits stay in the "
                f"worktree and are re-pushed on the next redispatch"
            )

    if recovery is not None:
        recovery_branch = recovery.get("branch_name")
        if recovery_branch != branch:
            raise RuntimeError(
                f"Recovery record branch_name {recovery_branch!r} does not match "
                f"requested branch {branch!r}"
            )

        probe_path = worktree_path
        registered_wt = find_branch_worktree(list_worktrees(repo_root), branch)
        if registered_wt is not None:
            probe_path = Path(registered_wt["worktree"])
        _probe_recovery_liveness(recovery, probe_path, config, issue_number)

        remote_exists = None
        if _has_origin_remote(repo_root):
            remote_exists = _remote_branch_exists(repo_root, branch)
            if remote_exists is None:
                raise RuntimeError(
                    f"Failed to probe remote branch {branch!r} for recovery: "
                    f"transient network or auth error. Aborting dispatch to avoid data loss."
                )
        if remote_exists is False:
            reclaimed = "fetch-fallback"
            existing_worktrees = list_worktrees(repo_root)
            existing_wt = next(
                (wt for wt in existing_worktrees if Path(wt["worktree"]) == worktree_path),
                None,
            )
            if existing_wt:
                wt_path = Path(existing_wt["worktree"])
                wt_branch = existing_wt.get("branch", "")
                normalized_wt_branch = wt_branch.replace("refs/heads/", "")
                if (
                    normalized_wt_branch == branch
                    or normalized_wt_branch == f"refs/heads/{branch}"
                ):
                    _raise_if_unsafe_to_reset(wt_path)
                    if not remove_worktree(repo_root, wt_path, force=True):
                        raise RuntimeError(
                            f"Failed to remove leftover worktree {wt_path} for recovery"
                        )
                    existing_worktrees = list_worktrees(repo_root)
            if find_branch_worktree(existing_worktrees, branch) is not None:
                rework = True
            else:
                branch_result = run_captured(
                    ["git", "branch", "--list", branch],
                    cwd=repo_root,
                    timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
                )
                if branch_result.ok and branch_result.stdout.strip():
                    _raise_if_unsafe_to_reset(worktree_path)
                    _snapshot_before_delete(branch)
                    branch_delete_result = run_captured(
                        ["git", "branch", "-D", branch],
                        cwd=repo_root,
                        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
                    )
                    if not branch_delete_result.ok:
                        raise RuntimeError(
                            f"Failed to delete branch {branch!r} for recovery: "
                            f"{branch_delete_result.error or branch_delete_result.stderr}"
                        )
        else:
            existing_worktrees = list_worktrees(repo_root)
            existing_wt = next(
                (wt for wt in existing_worktrees if Path(wt["worktree"]) == worktree_path),
                None,
            )

            if existing_wt:
                wt_branch = existing_wt.get("branch", "")
                normalized_wt_branch = wt_branch.replace("refs/heads/", "")
                if (
                    normalized_wt_branch != branch
                    and normalized_wt_branch != f"refs/heads/{branch}"
                ):
                    raise RuntimeError(
                        f"Recovery mode found leftover worktree at {worktree_path} on foreign branch {normalized_wt_branch!r}, "
                        f"but recovery record specifies branch {branch!r}. "
                        f"This is not our crashed worker — refusing to clobber foreign work."
                    )

                wt_path = Path(existing_wt["worktree"])
                remove_reserved_name_strays(
                    wt_path, state_file=state_file, issue_number=issue_number
                )
                try:
                    has_dirty = _worker_authored_dirty(wt_path, injected_paths, materialize_dirs)
                except WorktreeProbeFailedError:
                    has_dirty = True

                ahead = git_probes.commits_ahead(repo_root, resolved_base_ref, branch, via=_GIT)
                has_commits = not ahead.zero

                if has_commits or has_dirty:
                    rework = True
                else:
                    _raise_if_unsafe_to_reset(wt_path)
                    if not remove_worktree(repo_root, wt_path, force=True):
                        raise RuntimeError(
                            f"Failed to remove leftover worktree {wt_path} for recovery"
                        )
                    _raise_if_unsafe_to_reset(worktree_path)
                    _snapshot_before_delete(branch)
                    branch_delete_result = run_captured(
                        ["git", "branch", "-D", branch],
                        cwd=repo_root,
                        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
                    )
                    if not branch_delete_result.ok:
                        raise RuntimeError(
                            f"Failed to delete branch {branch!r} for recovery: "
                            f"{branch_delete_result.error or branch_delete_result.stderr}"
                        )
                    reclaimed = "pruned"
            else:
                if find_branch_worktree(existing_worktrees, branch) is not None:
                    rework = True
                else:
                    branch_result = run_captured(
                        ["git", "branch", "--list", branch],
                        cwd=repo_root,
                        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
                    )
                    if branch_result.ok and branch_result.stdout.strip():
                        ahead = git_probes.commits_ahead(
                            repo_root, resolved_base_ref, branch, via=_GIT
                        )
                        has_commits = not ahead.zero

                        if has_commits:
                            rework = True
                        else:
                            _raise_if_unsafe_to_reset(worktree_path)
                            _snapshot_before_delete(branch)
                            branch_delete_result = run_captured(
                                ["git", "branch", "-D", branch],
                                cwd=repo_root,
                                timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
                            )
                            if not branch_delete_result.ok:
                                raise RuntimeError(
                                    f"Failed to delete branch {branch!r} for recovery: "
                                    f"{branch_delete_result.error or branch_delete_result.stderr}"
                                )
                            reclaimed = "pruned"

    if rework:
        existing_worktrees = list_worktrees(repo_root)

        stale_at_path = next(
            (wt for wt in existing_worktrees if Path(wt["worktree"]) == worktree_path),
            None,
        )
        if stale_at_path is not None:
            stale_branch = (stale_at_path.get("branch") or "").replace("refs/heads/", "")
            if stale_branch != branch:
                if not worktree_path.exists():
                    run_captured(
                        ["git", "worktree", "prune"],
                        cwd=repo_root,
                        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
                    )
                else:
                    _raise_if_unsafe_to_reset(worktree_path)
                    if not remove_worktree(repo_root, worktree_path, force=True):
                        raise RuntimeError(
                            f"Failed to reclaim stale worktree {worktree_path} "
                            f"for rework branch {branch!r}"
                        )
                existing_worktrees = list_worktrees(repo_root)

        existing_wt = find_branch_worktree(existing_worktrees, branch)

        if existing_wt:
            existing_wt_path = Path(existing_wt["worktree"])
            foreign_adopted = False
            if existing_wt_path != worktree_path:
                foreign_adopted = _adopt_foreign_checkout(existing_wt_path, existing_worktrees)
            worktree_path = existing_wt_path
            if recovery is None:
                dirty_injected = injected_paths
                venv_link = worktree_path / ".venv"
                if is_junction(venv_link):
                    dirty_injected = injected_paths + (".venv",)
                if not foreign_adopted:
                    remove_reserved_name_strays(
                        worktree_path, state_file=state_file, issue_number=issue_number
                    )
                dirty_reason = _worktree_dirty_reason(
                    worktree_path, dirty_injected, materialize_dirs
                )
                if dirty_reason:
                    if foreign_adopted:
                        raise WorktreeForeignWriterError(
                            worktree_path=worktree_path,
                            pid=None,
                            session_id=None,
                            detail=f"uncommitted changes present ({dirty_reason})",
                        )
                    _capture_or_raise(worktree_path, dirty_reason, dirty_injected)
            if _has_origin_remote(repo_root) and remote_exists is not False:
                fetch_result = _run_remote_captured(
                    ["git", "fetch", "origin", branch],
                    cwd=repo_root,
                )
                if fetch_result.ok:
                    ff_result = run_captured(
                        ["git", "merge", "--ff-only", f"origin/{branch}"],
                        cwd=worktree_path,
                        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
                    )
                    if not ff_result.ok:
                        if foreign_adopted and recovery is None:
                            raise WorktreeForeignWriterError(
                                worktree_path=worktree_path,
                                pid=None,
                                session_id=None,
                                detail=(
                                    f"branch {branch!r} diverged from origin tip; "
                                    "refusing to reset a foreign checkout"
                                ),
                            )
                        dirty_reason = _worktree_dirty_reason(
                            worktree_path, injected_paths, materialize_dirs
                        )
                        if dirty_reason:
                            _capture_or_raise(worktree_path, dirty_reason, injected_paths)
                        _snapshot_before_delete(branch)
                        base_branch = (
                            resolved_base_ref[len("origin/") :]
                            if resolved_base_ref.startswith("origin/")
                            else None
                        )
                        if base_branch and base_branch != branch:
                            _run_remote_captured(
                                ["git", "fetch", "origin", base_branch],
                                cwd=repo_root,
                            )
                        reset_reason = _rework_reset_reason(repo_root, branch, resolved_base_ref)
                        reset_result = run_captured(
                            ["git", "reset", "--hard", f"origin/{branch}"],
                            cwd=worktree_path,
                            timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
                        )
                        if not reset_result.ok:
                            raise RuntimeError(
                                f"Cannot reset rework branch {branch!r} to origin tip: "
                                f"{reset_result.error or reset_result.stderr}"
                            )
                        reclaimed = reset_reason
                if not fetch_result.ok:
                    raise RuntimeError(
                        f"[git fetch origin {branch}] Fetch failed for rework branch {branch!r}: "
                        f"{fetch_result.error or fetch_result.stderr}"
                    )
            if recovery is None:
                rework_conflict = _merge_update_rework_branch(
                    repo_root,
                    worktree_path,
                    branch,
                    resolved_base_ref,
                    injected_paths,
                    materialize_dirs,
                    allow_scaffolding_repair=not foreign_adopted,
                )
            venv_link = worktree_path / ".venv"
            venv_junction: Path | None = None
            if foreign_adopted:
                pass
            elif venv_source is not None:
                if venv_link.exists() or is_junction(venv_link):
                    venv_junction = venv_link
                else:
                    try:
                        _create_junction_or_symlink(venv_link, venv_source)
                        venv_junction = venv_link
                    except (OSError, RuntimeError):
                        remove_worktree(repo_root, worktree_path, force=True, branch=None)
                        raise
            else:
                if is_junction(venv_link):
                    _unlink_reparse_point(venv_link)
            if foreign_adopted and state_file is not None:
                log_foreign_adopted(
                    state_file,
                    issue_number=issue_number,
                    worktree_path=worktree_path,
                    branch=branch,
                    recovery=recovery is not None,
                )
            return WorktreeInfo(
                path=worktree_path,
                branch=branch,
                venv_junction=venv_junction,
                reclaimed=reclaimed,
                attempt_snapshot=attempt_snapshot,
                rework_conflict=rework_conflict,
                rescue_capture=rescue_capture,
                foreign_adopted=foreign_adopted,
            )
        else:
            if _has_origin_remote(repo_root):
                fetch_result = _run_remote_captured(
                    ["git", "fetch", "origin", branch],
                    cwd=repo_root,
                )
                if not fetch_result.ok:
                    raise RuntimeError(
                        f"[git fetch origin {branch}] Fetch failed for rework branch {branch!r}: "
                        f"{fetch_result.error or fetch_result.stderr}"
                    )

                local_tip = git_probes.ref_tip(repo_root, f"refs/heads/{branch}", via=_GIT)
                local_absent = local_tip.absent
                if local_tip.inconclusive:
                    raise WorktreeProbeFailedError(local_tip.failure.message)
                origin_is_ancestor = branch_is_ancestor = False
                if not local_absent:
                    origin_is_ancestor = _ancestry_or_raise(repo_root, f"origin/{branch}", branch)
                if not local_absent and not origin_is_ancestor:
                    branch_is_ancestor = _ancestry_or_raise(repo_root, branch, f"origin/{branch}")
                if not origin_is_ancestor and not branch_is_ancestor:
                    _snapshot_before_delete(branch)
                    base_branch = (
                        resolved_base_ref[len("origin/") :]
                        if resolved_base_ref.startswith("origin/")
                        else None
                    )
                    if base_branch and base_branch != branch:
                        _run_remote_captured(
                            ["git", "fetch", "origin", base_branch],
                            cwd=repo_root,
                        )
                    reclaimed = (
                        "fetch-origin:local-absent"
                        if local_absent
                        else _rework_reset_reason(repo_root, branch, resolved_base_ref)
                    )
                if not origin_is_ancestor:
                    update_result = run_captured(
                        ["git", "branch", "-f", branch, f"origin/{branch}"],
                        cwd=repo_root,
                        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
                    )
                    if not update_result.ok:
                        raise RuntimeError(
                            f"Cannot reset rework branch {branch!r} to origin tip: "
                            f"{update_result.error or update_result.stderr}"
                        )

            result = run_captured(
                ["git", "worktree", "add", str(worktree_path), branch],
                cwd=repo_root,
                timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
            )
            if not result.ok:
                raise RuntimeError(
                    f"git worktree add failed for rework branch {branch!r}: {result.error or result.stderr}"
                )
            if recovery is None:
                rework_conflict = _merge_update_rework_branch(
                    repo_root,
                    worktree_path,
                    branch,
                    resolved_base_ref,
                    injected_paths,
                    materialize_dirs,
                )
    else:
        existing_worktrees = list_worktrees(repo_root)
        existing_wt = next(
            (wt for wt in existing_worktrees if Path(wt["worktree"]) == worktree_path),
            None,
        )
        need_worktree_add = True
        if existing_wt:
            wt_path = Path(existing_wt["worktree"])
            if not wt_path.exists():
                run_captured(
                    ["git", "worktree", "prune"],
                    cwd=repo_root,
                    timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
                )
                reclaimed = "pruned"
            elif _is_pristine_orchestrator_worktree(repo_root, wt_path, resolved_base_ref):
                worktree_path = wt_path
                reclaimed = "reused"
                need_worktree_add = False
            else:
                _raise_if_unsafe_to_reset(wt_path)
                if not remove_worktree(repo_root, wt_path, force=True):
                    raise RuntimeError(
                        f"git worktree remove failed for stale worktree {wt_path} for fresh dispatch"
                    )
                reclaimed = "pruned"

        if need_worktree_add:
            branch_result = run_captured(
                ["git", "branch", "--list", branch],
                cwd=repo_root,
                timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
            )
            if branch_result.ok and branch_result.stdout.strip():
                _raise_if_unsafe_to_reset(worktree_path)
                _snapshot_before_delete(branch)
                branch_delete_result = run_captured(
                    ["git", "branch", "-D", branch],
                    cwd=repo_root,
                    timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
                )
                if not branch_delete_result.ok:
                    raise RuntimeError(
                        f"git branch -D failed for branch {branch!r} for fresh dispatch: "
                        + command_failure_message(
                            ["git", "branch", "-D", branch],
                            branch_delete_result,
                            "unknown git branch -D failure",
                        )
                    )

            if resolved_base_ref.startswith("origin/"):
                remote_branch = resolved_base_ref[len("origin/") :]
                fetch_result = _run_remote_captured(
                    ["git", "fetch", "origin", remote_branch],
                    cwd=repo_root,
                )
                if not fetch_result.ok:
                    raise RuntimeError(
                        f"[git fetch origin {remote_branch}] Failed to fetch base ref "
                        f"{resolved_base_ref!r} before worktree creation: "
                        f"{fetch_result.error or fetch_result.stderr}"
                    )

            result = run_captured(
                ["git", "worktree", "add", "-b", branch, str(worktree_path), resolved_base_ref],
                cwd=repo_root,
                timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
            )
            if not result.ok:
                raise RuntimeError(
                    f"git worktree add failed for branch {branch!r}: {result.error or result.stderr}"
                )

    resumed_attempt: ResumedAttempt | None = None
    if not rework and (config is None or config.dispatch.resume_throttled_attempts):
        try:
            resumed_attempt = seed_from_throttled_attempt(
                repo_root,
                worktree_path,
                issue_number,
                state_file=state_file,
                scaffolding=(*injected_paths, *materialize_dirs),
            )
        except ResumeRestoreError:
            remove_worktree(repo_root, worktree_path, force=True, branch=branch)
            raise

    venv_junction: Path | None = None
    if venv_source is not None:
        venv_link = worktree_path / ".venv"
        try:
            _create_junction_or_symlink(venv_link, venv_source)
            venv_junction = venv_link
        except (OSError, RuntimeError):
            delete_branch = None if rework else branch
            remove_worktree(repo_root, worktree_path, force=True, branch=delete_branch)
            raise

    materialized_paths: list[str] = []
    for dir_path in materialize_dirs:
        try:
            written = _materialize_directory(repo_root, worktree_path, dir_path)
        except (OSError, RuntimeError) as exc:
            delete_branch = None if rework else branch
            remove_worktree(repo_root, worktree_path, force=True, branch=delete_branch)
            raise RuntimeError(
                f"Failed to materialize directory {dir_path} into worktree: {exc}"
            ) from exc
        else:
            materialized_paths.extend(written)

    return WorktreeInfo(
        path=worktree_path,
        branch=branch,
        venv_junction=venv_junction,
        reclaimed=reclaimed,
        attempt_snapshot=attempt_snapshot,
        materialized_paths=tuple(materialized_paths),
        rework_conflict=rework_conflict,
        rescue_capture=rescue_capture,
        resumed_attempt=resumed_attempt,
    )


def remove_worktree(
    repo_root: Path,
    worktree_path: Path,
    *,
    force: bool = False,
    branch: str | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    venv_path = worktree_path / ".venv"
    if venv_path.exists() or is_junction(venv_path):
        try:
            if is_junction(venv_path):
                _unlink_reparse_point(venv_path)
            elif venv_path.is_dir():
                if not force:
                    return False
            else:
                venv_path.unlink()
        except OSError:
            return False

    _unlink_worktree_reparse_points(worktree_path)

    if force:
        swept = remove_reserved_name_strays(worktree_path)
        if swept.removed or swept.failed:
            logger.warning(
                "worktree %s held Windows-reserved-name strays (issue #3226): "
                "removed %s, failed to remove %s",
                worktree_path,
                list(swept.removed),
                list(swept.failed),
            )

    args = ["git", "worktree", "remove", str(worktree_path)]
    if force:
        args.append("--force")
    result = run_captured(args, cwd=repo_root, timeout_seconds=_DEFAULT_TIMEOUT_SECONDS)
    git_result_ok = result.ok
    if not git_result_ok:
        run_captured(
            ["git", "worktree", "prune"], cwd=repo_root, timeout_seconds=_DEFAULT_TIMEOUT_SECONDS
        )
        if force:
            _robust_rmtree(worktree_path)
            if worktree_path.exists():
                if _reclaim_worker_tmp_dir(worktree_path, sleep=sleep):
                    _robust_rmtree(worktree_path)

    if not git_result_ok and not force:
        worktree_removed = False
    else:
        worktree_removed = not worktree_path.exists() and not is_junction(worktree_path)

    if not worktree_removed and force:
        lingering_tmp_dir = layout.worker_tmp_dir(worktree_path)
        if lingering_tmp_dir.exists():
            logger.warning(
                "worktree removal failed for %s after retrying worker-tmp "
                "reclaim -- %s still exists, likely a lingering child-process "
                "file handle (issue #1767)",
                worktree_path,
                lingering_tmp_dir,
            )

    if not git_result_ok and worktree_removed:
        run_captured(
            ["git", "worktree", "prune"], cwd=repo_root, timeout_seconds=_DEFAULT_TIMEOUT_SECONDS
        )

    branch_deleted = True
    if branch is not None:
        branch_result = run_captured(
            ["git", "branch", "-D", branch],
            cwd=repo_root,
            timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
        )
        branch_deleted = branch_result.ok

    return worktree_removed and branch_deleted


def _commit_exists_locally(repo_root: Path, sha: str) -> bool:
    return git_probes.commit_exists(repo_root, sha, via=_GIT).yes


def inspect_worktree_state(
    worktree_path: Path,
    base_ref: str = "",
    injected_paths: tuple[str, ...] = (),
    materialize_dirs: tuple[str, ...] = (),
) -> WorktreeInspection:
    if worktree_path == Path(""):
        return WorktreeInspection(
            WorktreeState.UNKNOWN,
            error="worktree_path is empty (api workers have no dedicated worktree)",
        )

    if not worktree_path.is_dir():
        return WorktreeInspection(
            WorktreeState.UNKNOWN,
            error=f"worktree path does not exist: {worktree_path}",
        )

    try:
        dirty = _worker_authored_dirty(worktree_path, injected_paths, materialize_dirs)
    except WorktreeProbeFailedError as exc:
        return WorktreeInspection(
            WorktreeState.UNKNOWN,
            error=str(exc),
        )

    if base_ref == "":
        try:
            resolved_base_ref = _resolve_default_branch_ref(worktree_path)
        except RuntimeError as exc:
            return WorktreeInspection(
                WorktreeState.UNKNOWN,
                error=f"failed to resolve base ref: {exc}",
            )
    else:
        resolved_base_ref = base_ref

    comparison_ref = resolved_base_ref
    if resolved_base_ref == "HEAD":
        main_head = _main_worktree_head(worktree_path)
        if main_head is None:
            return WorktreeInspection(
                WorktreeState.UNKNOWN,
                error="no origin remote and the main worktree's HEAD could not be read",
            )
        comparison_ref = main_head

    ahead = git_probes.commits_ahead(worktree_path, comparison_ref, "HEAD", via=_GIT)
    if ahead.inconclusive:
        failure = ahead.failure
        assert failure is not None
        if failure.stage != "rev_list":
            return WorktreeInspection(
                WorktreeState.UNKNOWN,
                error=failure.error_text or "merge-base failed",
            )
        if failure.unparsed_output is not None:
            return WorktreeInspection(
                WorktreeState.UNKNOWN,
                error=f"invalid rev-list count: {failure.unparsed_output!r}",
            )
        return WorktreeInspection(
            WorktreeState.UNKNOWN,
            error=failure.error_text or "rev-list failed",
        )

    ahead_count = ahead.count

    if ahead_count > 0 and not dirty:
        return WorktreeInspection(
            WorktreeState.COMPLETED,
            ahead_count=ahead_count,
            dirty=False,
            resolved_base_ref=resolved_base_ref,
        )
    if ahead_count > 0 and dirty:
        return WorktreeInspection(
            WorktreeState.PARTIAL,
            ahead_count=ahead_count,
            dirty=True,
            resolved_base_ref=resolved_base_ref,
        )
    if dirty:
        return WorktreeInspection(
            WorktreeState.PARTIAL,
            ahead_count=0,
            dirty=True,
            resolved_base_ref=resolved_base_ref,
        )
    return WorktreeInspection(
        WorktreeState.NO_COMMITS,
        ahead_count=0,
        dirty=False,
        resolved_base_ref=resolved_base_ref,
    )


def push_branch(
    repo_root: Path,
    branch: str,
    worktree_path: Path | None = None,
    *,
    dry_run: bool = False,
) -> tuple[bool, str | None]:
    try:
        branch = require_valid_ref_name(branch, context="push_branch branch")
    except ValueError as exc:
        return False, str(exc)

    if dry_run:
        return True, None

    cwd = worktree_path if worktree_path else repo_root
    push_result = run_captured(
        ["git", "push", "origin", branch],
        cwd=cwd,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    if not push_result.ok:
        return False, push_result.error or push_result.stderr or "git push failed"

    ls_remote_result = _run_remote_captured(
        ["git", "ls-remote", "origin", f"refs/heads/{branch}"],
        cwd=cwd,
    )
    if not ls_remote_result.ok:
        return False, ls_remote_result.error or ls_remote_result.stderr or "git ls-remote failed"

    remote_line = ls_remote_result.stdout.strip()
    if not remote_line:
        return False, f"remote branch {branch} not found after push"

    remote_sha = remote_line.split()[0]
    local_sha_result = run_captured(
        ["git", "rev-parse", "--verify", branch],
        cwd=cwd,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    if not local_sha_result.ok:
        return False, local_sha_result.error or local_sha_result.stderr or "git rev-parse failed"

    if local_sha_result.stdout.strip() == remote_sha:
        return True, None
    return False, f"remote branch {branch} does not match local tip after push"


def salvage_branch_empty_diff(repo_root: Path, branch: str, base_ref: str) -> bool:
    base_branch = resolve_base_branch_name(repo_root, base_ref)
    fetch = _run_remote_captured(
        ["git", "fetch", "origin", base_branch],
        cwd=repo_root,
    )
    if not fetch.ok:
        return False
    base_ref_resolved = f"origin/{base_branch}"
    branch_ref = _resolve_salvage_branch_ref(repo_root, branch)
    if branch_ref is None:
        return False
    base_tree = run_captured(
        ["git", "rev-parse", "--verify", "--quiet", f"{base_ref_resolved}^{{tree}}"],
        cwd=repo_root,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    branch_tree = run_captured(
        ["git", "rev-parse", "--verify", "--quiet", f"{branch_ref}^{{tree}}"],
        cwd=repo_root,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    if not base_tree.ok or not branch_tree.ok:
        return False
    return base_tree.stdout.strip() == branch_tree.stdout.strip()


def salvage_branch_reachable_from_main(repo_root: Path, branch: str, base_ref: str) -> bool:
    base_branch = resolve_base_branch_name(repo_root, base_ref)
    fetch = _run_remote_captured(
        ["git", "fetch", "origin", base_branch],
        cwd=repo_root,
    )
    if not fetch.ok:
        return False
    base_ref_resolved = f"origin/{base_branch}"
    branch_ref = _resolve_salvage_branch_ref(repo_root, branch)
    if branch_ref is None:
        return False
    result = _run_remote_captured(
        ["git", "merge-base", "--is-ancestor", branch_ref, base_ref_resolved],
        cwd=repo_root,
    )
    if not result.ok:
        return False
    return True


_SALVAGE_LOG_LIMIT = 20


def _resolve_salvage_branch_ref(repo_root: Path, safe_branch: str) -> str | None:
    local = run_captured(
        ["git", "rev-parse", "--verify", "--quiet", f"{safe_branch}^{{commit}}"],
        cwd=repo_root,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    if local.ok:
        return safe_branch

    remote_candidate = f"origin/{safe_branch}"
    remote = run_captured(
        ["git", "rev-parse", "--verify", "--quiet", f"{remote_candidate}^{{commit}}"],
        cwd=repo_root,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    if remote.ok:
        return remote_candidate

    return None


def summarize_branch_work(
    repo_root: Path,
    branch: str,
    base_ref: str,
    *,
    test_path_globs: Sequence[str] = (),
) -> str:
    try:
        safe_branch = require_valid_ref_name(branch, context="summarize_branch_work branch")
        safe_base = require_valid_rev(base_ref, context="summarize_branch_work base_ref")
    except ValueError:
        return ""

    resolved_branch = _resolve_salvage_branch_ref(repo_root, safe_branch)
    if resolved_branch is None:
        return ""

    log_range = f"{safe_base}..{resolved_branch}"
    diff_range = f"{safe_base}...{resolved_branch}"

    log = run_captured(
        ["git", "log", "--no-merges", "--format=%s", log_range],
        cwd=repo_root,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    if not log.ok:
        return ""

    subjects = [line.strip() for line in log.stdout.splitlines() if line.strip()]

    names = run_captured(
        ["git", "diff", "--name-only", diff_range],
        cwd=repo_root,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    changed: list[str] | None = (
        [line.strip() for line in names.stdout.splitlines() if line.strip()] if names.ok else None
    )
    test_files = (
        [name for name in changed if any(fnmatch.fnmatch(name, glob) for glob in test_path_globs)]
        if changed is not None
        else []
    )

    if not subjects:
        return ""

    shown = subjects[:_SALVAGE_LOG_LIMIT]
    lines = "\n".join(f"- {subject}" for subject in shown)
    if len(subjects) > len(shown):
        lines += f"\n- ... and {len(subjects) - len(shown)} more commit(s)"
    sections = [f"## Worker's commit log\n\n{lines}"]

    if changed is None:
        sections.append(
            "## Tests\n\nThe set of changed files could not be determined "
            "(`git diff` failed), so this PR asserts nothing about which files "
            "it touched. `test_adequacy` gates that separately."
        )
    elif test_files:
        listed = "\n".join(f"- `{name}`" for name in test_files)
        sections.append(
            f"## Tests\n\nThe branch changed {len(test_files)} test file(s):\n\n{listed}"
        )
    else:
        sections.append(
            f"## Tests\n\nThe branch changed no test files ({len(changed)} file(s) "
            "changed in total). `test_adequacy` gates that separately."
        )

    return "\n\n".join(sections)


def _list_worktrees_porcelain(repo_root: Path) -> tuple[list[dict], str | None]:
    result = run_captured(
        ["git", "worktree", "list", "--porcelain"],
        cwd=repo_root,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    if not result.ok:
        error = result.error or result.stderr or "git worktree list failed"
        return [], error

    worktrees: list[dict] = []
    current: dict = {}
    entry_malformed = False

    for line in result.stdout.splitlines():
        if not line.strip():
            if current and not entry_malformed and "worktree" in current:
                worktrees.append(current)
            current = {}
            entry_malformed = False
            continue

        if " " in line:
            key, _, value = line.partition(" ")
        else:
            key, value = line, True
            if key not in KNOWN_FLAG_KEYS:
                entry_malformed = True

        if key == "worktree":
            if isinstance(value, str):
                current[key] = Path(value)
            else:
                entry_malformed = True
        elif not entry_malformed:
            current[key] = value

    if current and not entry_malformed and "worktree" in current:
        worktrees.append(current)

    return worktrees, None


def list_worktrees(repo_root: Path) -> list[dict]:
    worktrees, _ = _list_worktrees_porcelain(repo_root)
    return worktrees


def _site_packages_dir(venv_path: Path) -> Path | None:
    candidates = [
        venv_path / "Lib" / "site-packages",
        venv_path / "lib" / "site-packages",
    ]
    lib_dir = venv_path / "lib"
    if lib_dir.is_dir():
        candidates.extend(lib_dir.glob("python*/site-packages"))
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    for found in venv_path.rglob("site-packages"):
        if found.is_dir():
            return found
    return None


def _top_level_package_names(repo_root: Path) -> frozenset[str]:
    src = repo_root / "src"
    if not src.is_dir():
        return frozenset()
    names: set[str] = set()
    for child in src.iterdir():
        if child.is_dir() and (child / "__init__.py").is_file():
            names.add(child.name)
        elif child.is_file() and child.suffix == ".py":
            names.add(child.stem)
    return frozenset(names)


def _package_directories(src_root: Path) -> frozenset[str]:
    if not src_root.is_dir():
        return frozenset()
    return frozenset(
        child.name
        for child in src_root.iterdir()
        if child.is_dir() and (child / "__init__.py").is_file()
    )


def _configured_editable_roots(
    repo_root: Path,
) -> list[tuple[Path, frozenset[str]]]:
    roots: list[tuple[Path, frozenset[str]]] = []
    main_src = (repo_root / "src").resolve()
    if main_src.is_dir():
        names = _package_directories(main_src)
        if names:
            roots.append((main_src, names))
    pyproject = repo_root / "pyproject.toml"
    if not pyproject.is_file():
        return roots
    try:
        with pyproject.open("rb") as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError):
        return roots
    sources = data.get("tool", {}).get("uv", {}).get("sources", {})
    if not isinstance(sources, dict):
        return roots
    for spec in sources.values():
        if not isinstance(spec, dict):
            continue
        if not spec.get("editable"):
            continue
        raw_path = spec.get("path")
        if not isinstance(raw_path, str):
            continue
        dep_src = (repo_root / raw_path / "src").resolve()
        if not dep_src.is_dir():
            continue
        names = _package_directories(dep_src)
        if names:
            roots.append((dep_src, names))
    return roots


def _venv_python(venv_path: Path) -> Path:
    if os.name == "nt":
        return venv_path / "Scripts" / "python.exe"
    return venv_path / "bin" / "python"


def _resolve_pth_line(site_packages: Path, line: str) -> Path:
    stripped = line.strip()
    if not stripped or stripped.startswith("#") or stripped.startswith("import"):
        return Path()
    p = Path(stripped)
    if p.is_absolute():
        return p.resolve()
    return (site_packages / p).resolve()


def _match_pth_to_root(pth: Path, package_to_root: dict[str, Path]) -> Path | None:
    matches = sorted(
        ((name, root) for name, root in package_to_root.items() if name in pth.name),
        key=lambda item: len(item[0]),
        reverse=True,
    )
    if not matches:
        return None
    if len(matches) == 1:
        return matches[0][1]
    if len(matches[0][0]) > len(matches[1][0]):
        return matches[0][1]
    return None


def _verify_shared_venv_by_import(repo_root: Path, venv_path: Path) -> tuple[bool, str]:
    python = _venv_python(venv_path)
    if not python.exists():
        return False, f"venv python not found at {python} (hint: uv sync --all-extras)"
    main_src = (repo_root / "src").resolve()
    script = "import charlie_work, pathlib; print(pathlib.Path(charlie_work.__file__).resolve())"
    result = run_captured([str(python), "-c", script], cwd=repo_root, timeout_seconds=60)
    if not result.ok:
        return False, (
            f"shared venv cannot import charlie_work: {result.error or result.stderr} "
            "(hint: uv sync --all-extras --reinstall-package charlie-work)"
        )
    try:
        imported = Path(result.stdout.strip()).resolve()
    except OSError:
        return False, (
            f"shared venv charlie_work __file__ is not a valid path: {result.stdout!r} "
            "(hint: uv sync --all-extras --reinstall-package charlie-work)"
        )
    if not contains(main_src, imported):
        return False, (
            f"shared venv imports charlie_work from {imported}, not main checkout {main_src} "
            "(hint: uv sync --all-extras --reinstall-package charlie-work)"
        )
    return True, "shared venv imports charlie_work from main checkout src"


def verify_shared_venv(repo_root: Path, venv_path: Path) -> tuple[bool, str]:
    site_packages = _site_packages_dir(venv_path)
    if not site_packages:
        return False, "could not locate site-packages in shared venv"
    roots = _configured_editable_roots(repo_root)
    if not roots:
        return _verify_shared_venv_by_import(repo_root, venv_path)
    package_to_root: dict[str, Path] = {name: root for root, names in roots for name in names}
    for pth in site_packages.glob("*.pth"):
        content = pth.read_text(encoding="utf-8", errors="replace")
        expected_root = _match_pth_to_root(pth, package_to_root)
        for raw_line in content.splitlines():
            target = _resolve_pth_line(site_packages, raw_line)
            if target == Path():
                continue
            if expected_root is not None:
                if contains(expected_root, target):
                    continue
                return False, (
                    f"editable .pth {pth.name} points at {target}, expected "
                    f"its package root {expected_root} (hint: uv sync --all-extras)"
                )
            if any(contains(root, target) for root, _ in roots):
                continue
            return False, (
                f"editable .pth {pth.name} points outside all configured "
                f"checkouts: {target} (hint: uv sync --all-extras)"
            )
    return True, "shared venv editable .pth targets all resolve to configured checkouts"


def _find_linked_pr_number(
    issue_number: int, issue_state: dict[str, Any], state_prs: dict[str, Any]
) -> int | None:
    if issue_state.get("pr_number"):
        return int(issue_state["pr_number"])
    for pr_key, pr_entry in state_prs.items():
        if pr_entry.get("issue_number") == issue_number:
            return int(pr_key)
    return None


def _cleanup_live_writer_reason(issue_state: dict[str, Any], worktree_path: Path) -> str | None:
    worker_pid = issue_state.get("worker_pid")
    process_start_time = issue_state.get("worker_process_start_time")
    if worker_pid is None:
        worker_pid = issue_state.get("last_known_worker_pid")
        process_start_time = issue_state.get("last_known_worker_process_start_time")
    try:
        worker_pid = int(worker_pid) if worker_pid is not None else None
    except (TypeError, ValueError):
        worker_pid = None
    if worker_pid is not None and _host.current().probe.is_alive(worker_pid, process_start_time):
        return f"recorded worker pid {worker_pid} is alive"

    marker = read_worktree_marker(worktree_path)
    if marker is None:
        return None
    marker_pid = marker.get("pid")
    session_id = marker.get("session_id")
    if marker.get("kind") == OPERATOR_MARKER_KIND or (
        isinstance(session_id, str) and session_id.startswith("operator-")
    ):
        if _state.is_operator_claimed(issue_state):
            return "worktree is operator-claimed"
        return None
    if (
        isinstance(marker_pid, int)
        and marker_pid > 0
        and _host.current().probe.is_alive(marker_pid, None)
    ):
        return f"live writer marker (pid={marker_pid}, session_id={session_id})"
    return None


@dataclass(frozen=True)
class WorktreeCleanResult:
    ok: bool
    message: str
    data: dict[str, Any]


def clean_worktrees(
    repo_root: Path,
    worktrees_dir: Path,
    state: dict[str, Any],
    config: OrchestratorConfig,
    gh: WorktreeCleanGH,
    *,
    dry_run: bool = False,
) -> WorktreeCleanResult:
    state_issues = state.get("issues", {})
    state_prs = state.get("prs", {})
    planned: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    orphans: dict[str, list[dict[str, Any]]] = {"planned": [], "removed": [], "failed": []}
    attention_events: list[dict[str, Any]] = []

    registered_worktrees, list_error = _list_worktrees_porcelain(repo_root)
    worktree_list_failed = list_error is not None
    out_of_scope = 0
    for wt in registered_worktrees:
        wt_path = wt.get("worktree")
        if not isinstance(wt_path, Path) or not contains(worktrees_dir, wt_path):
            out_of_scope += 1
            continue
        raw_branch = str(wt.get("branch", ""))
        branch = raw_branch.removeprefix("refs/heads/")
        if not branch.startswith(config.dispatch.branch_prefix):
            out_of_scope += 1
            continue
        issue_number = linked_issue_number(
            {"headRefName": branch},
            is_cross_repository=False,
            branch_prefix=config.dispatch.branch_prefix,
        )
        if issue_number is None:
            skipped.append(
                {
                    "worktree": str(wt_path),
                    "branch": branch,
                    "reason": "could not parse issue number from branch",
                }
            )
            continue
        issue_state = state_issues.get(str(issue_number), {})
        pr_number = _find_linked_pr_number(issue_number, issue_state, state_prs)
        pr_lane_reason: str | None = None
        pr_terminal = False
        if not pr_number:
            pr_number, lookup_detail = _pr_number_for_head_branch(gh, branch)
            if not pr_number:
                pr_lane_reason = f"no linked PR in state.json; {lookup_detail}"
        if pr_number:
            pr_state = state_prs.get(str(pr_number), {})
            state_merged = bool(
                pr_state.get("status") == "merged" or pr_state.get("merged") is True
            )
            verdict = pr_lane_verdict(
                repo_root,
                wt_path,
                branch,
                pr_number,
                state_merged,
                config,
                gh,
            )
            pr_lane_reason = verdict.decline_reason
            pr_terminal = verdict.terminal
        if pr_lane_reason is not None:
            if (pr_number is None or pr_terminal) and issue_confirmed_closed(gh, issue_number):
                lane = reclaim_closed_issue_worktree(
                    repo_root,
                    wt_path,
                    branch,
                    issue_number,
                    issue_state,
                    pr_number,
                    config,
                    dry_run=dry_run,
                )
                if lane.bucket == "removed":
                    removed.append(lane.entry)
                elif lane.bucket == "planned":
                    planned.append(lane.entry)
                elif lane.bucket == "failed":
                    failed.append(lane.entry)
                else:
                    skipped.append(lane.entry)
                continue
            skipped.append(
                {
                    "worktree": str(wt_path),
                    "branch": branch,
                    "issue_number": issue_number,
                    "pr_number": pr_number,
                    "reason": pr_lane_reason,
                }
            )
            continue
        live_reason = _cleanup_live_writer_reason(issue_state, wt_path)
        if live_reason:
            skipped.append(
                {
                    "worktree": str(wt_path),
                    "branch": branch,
                    "issue_number": issue_number,
                    "pr_number": pr_number,
                    "reason": f"live worker detected: {live_reason}",
                }
            )
            continue
        if dry_run:
            planned.append(
                {
                    "worktree": str(wt_path),
                    "branch": branch,
                    "issue_number": issue_number,
                    "pr_number": pr_number,
                }
            )
            continue
        if not remove_worktree(repo_root, wt_path, force=True, branch=branch):
            failed.append(
                {
                    "worktree": str(wt_path),
                    "branch": branch,
                    "issue_number": issue_number,
                    "pr_number": pr_number,
                    "reason": "remove_worktree failed",
                }
            )
            continue
        removed.append(
            {
                "worktree": str(wt_path),
                "branch": branch,
                "issue_number": issue_number,
                "pr_number": pr_number,
            }
        )

    if worktree_list_failed:
        attention_events.append(
            {
                "type": "worktree_list_failed",
                "reason": list_error or "git worktree list failed",
            }
        )
    elif worktrees_dir.is_dir():
        registered_paths = {Path(wt["worktree"]) for wt in registered_worktrees}
        for child in worktrees_dir.iterdir():
            if not child.is_dir() or child in registered_paths or is_junction(child):
                continue
            if is_live_foreign_worktree(child, repo_root):
                continue
            if dry_run:
                orphans["planned"].append({"worktree": str(child)})
                continue
            if _robust_rmtree(child):
                orphans["removed"].append({"worktree": str(child)})
            else:
                reason = "orphan directory removal failed"
                orphans["failed"].append({"worktree": str(child), "reason": reason})
                attention_events.append(
                    {
                        "type": "worktree_orphan_removal_failed",
                        "worktree": str(child),
                        "reason": reason,
                    }
                )

    venv_source = config.devin.venv_source or config.claude_code.venv_source
    venv_ok = True
    venv_message = "no shared venv configured; pth verification skipped"
    if venv_source:
        venv_path = repo_root / venv_source
        if venv_path.is_dir():
            venv_ok, venv_message = verify_shared_venv(repo_root, venv_path)
        else:
            venv_ok = False
            venv_message = f"shared venv not found: {venv_path}"

    for failure in failed:
        attention_events.append(
            {
                "type": "worktree_removal_failed",
                "worktree": failure["worktree"],
                "reason": failure.get("reason", "remove_worktree failed"),
            }
        )

    data = {
        "planned": planned,
        "removed": removed,
        "skipped": skipped,
        "failed": failed,
        "orphans": orphans,
        "venv_ok": venv_ok,
        "venv_message": venv_message,
        "attention_events": attention_events,
        "worktrees_registered": len(registered_worktrees),
        "worktrees_out_of_scope": out_of_scope,
    }
    ok = not failed and not orphans["failed"] and venv_ok and not worktree_list_failed
    if dry_run:
        message = (
            f"worktree-clean (dry-run): {len(planned)} eligible, {len(skipped)} skipped, "
            f"{len(orphans['planned'])} orphan(s)"
        )
    else:
        message = (
            f"worktree-clean: {len(removed)} removed, {len(skipped)} skipped, "
            f"{len(failed)} failed, {len(orphans['removed'])} orphan(s)"
        )
        if orphans["failed"]:
            message = f"{message}, {len(orphans['failed'])} orphan removal(s) failed"
    if worktree_list_failed:
        message = f"{message}; could not list worktrees: {list_error}"
    if not venv_ok:
        message = f"{message}; {venv_message}"
    return WorktreeCleanResult(ok=ok, message=message, data=data)


_CLEAN_LIST_KEYS = ("planned", "removed", "skipped", "failed", "attention_events")
_ORPHAN_KEYS = ("planned", "removed", "failed")


def merge_clean_results(
    swept: Sequence[tuple[Path, WorktreeCleanResult]],
) -> WorktreeCleanResult:
    if not swept:
        raise ValueError("merge_clean_results needs at least one swept root")
    if len(swept) == 1:
        return swept[0][1]
    results = [result for _, result in swept]
    first = results[0].data
    registered = int(first.get("worktrees_registered", 0))
    data: dict[str, Any] = {
        key: [item for r in results for item in r.data.get(key, [])] for key in _CLEAN_LIST_KEYS
    }
    data["orphans"] = {
        key: [item for r in results for item in r.data.get("orphans", {}).get(key, [])]
        for key in _ORPHAN_KEYS
    }
    data["venv_ok"] = first.get("venv_ok")
    data["venv_message"] = first.get("venv_message")
    data["worktrees_registered"] = registered
    data["worktrees_out_of_scope"] = sum(
        int(r.data.get("worktrees_out_of_scope", 0)) for r in results
    ) - registered * (len(results) - 1)
    data["roots"] = [str(root) for root, _ in swept]
    message = "; ".join(f"{root}: {result.message}" for root, result in swept)
    return WorktreeCleanResult(ok=all(r.ok for r in results), message=message, data=data)

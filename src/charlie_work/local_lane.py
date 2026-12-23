from __future__ import annotations

import shlex
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import git_probes
from .prompt_test_command import PYTEST_FLAGS, derive_pytest_runner
from .subprocess_runner import RunResult, command_failure_message, run_captured
from .worktree import (
    list_worktrees,
    managed_worktree_path_for_branch,
    remove_worktree,
)

SUITE_TIMEOUT_SECONDS = 3600

_MERGE_WORKTREE_PREFIX = "local-merge"

GIT_OP_TIMEOUT_SECONDS = 120


def _run_captured_late(command: list[str], **kwargs: Any) -> RunResult:
    return run_captured(command, **kwargs)


_GIT = git_probes.GitExec(run=_run_captured_late, local_seconds=GIT_OP_TIMEOUT_SECONDS)


LOCAL_PENDING_STATUS = "local_pending"


def is_local_pr_record(entry: Any) -> bool:
    return isinstance(entry, dict) and bool(entry.get("local"))


def local_pr_records(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        key: entry for key, entry in (state.get("prs") or {}).items() if is_local_pr_record(entry)
    }


def branch_head_sha(repo_root: Path, branch: str) -> str | None:
    tip = git_probes.ref_tip(repo_root, f"refs/heads/{branch}", via=_GIT)
    return tip.sha if tip.present else None


def probe_branch_ref(repo_root: Path, branch: str) -> tuple[bool | None, str | None]:
    command = ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"]
    result = run_captured(
        command,
        cwd=repo_root,
        timeout_seconds=GIT_OP_TIMEOUT_SECONDS,
    )
    if result.returncode is None or result.returncode not in (0, 1):
        return None, command_failure_message(command, result, "ref probe failed")
    return result.returncode == 0, None


def resolve_ref_sha(repo_root: Path, ref: str) -> str | None:
    if not ref:
        return None
    result = run_captured(
        ["git", "rev-parse", "--verify", f"{ref}^{{commit}}"],
        cwd=repo_root,
        timeout_seconds=GIT_OP_TIMEOUT_SECONDS,
    )
    sha = result.stdout.strip() if result.ok else ""
    return sha or None


def resolve_ref_sha_pair(
    repo_root: Path, first: str, second: str
) -> tuple[str | None, str | None]:
    result = run_captured(
        ["git", "rev-parse", f"{first}^{{commit}}", f"{second}^{{commit}}"],
        cwd=repo_root,
        timeout_seconds=GIT_OP_TIMEOUT_SECONDS,
    )
    lines = result.stdout.splitlines()
    if result.ok and len(lines) == 2 and all(line.strip() for line in lines):
        return lines[0].strip(), lines[1].strip()
    return resolve_ref_sha(repo_root, first), resolve_ref_sha(repo_root, second)


def local_base_branch(repo_root: Path) -> str | None:
    result = run_captured(
        ["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
        cwd=repo_root,
        timeout_seconds=GIT_OP_TIMEOUT_SECONDS,
    )
    name = result.stdout.strip() if result.ok else ""
    return name or None


def branch_diff_result(
    repo_root: Path, base_ref: str, branch: str
) -> tuple[str | None, str | None]:
    command = ["git", "diff", f"{base_ref}...{branch}"]
    result = run_captured(
        command,
        cwd=repo_root,
        timeout_seconds=GIT_OP_TIMEOUT_SECONDS,
    )
    if not result.ok:
        return None, command_failure_message(command, result, "diff failed")
    return result.stdout, None


def branch_diff(repo_root: Path, base_ref: str, branch: str) -> str | None:
    return branch_diff_result(repo_root, base_ref, branch)[0]


def is_ancestor(repo_root: Path, ancestor: str, descendant: str) -> bool:
    return git_probes.is_ancestor(repo_root, ancestor, descendant, via=_GIT).yes


def is_patch_equivalent(repo_root: Path, tip: str, base: str = "HEAD") -> bool:
    result = run_captured(
        ["git", "cherry", base, tip],
        cwd=repo_root,
        timeout_seconds=GIT_OP_TIMEOUT_SECONDS,
    )
    if not result.ok:
        return False
    return not any(line.startswith("+") for line in result.stdout.splitlines())


def worker_branch_heads(repo_root: Path, branch_prefix: str, issue_number: int) -> dict[str, str]:
    result = run_captured(
        [
            "git",
            "for-each-ref",
            "--format=%(objectname) %(refname:short)",
            f"refs/heads/{branch_prefix}-{issue_number}",
            f"refs/heads/{branch_prefix}-{issue_number}-*",
        ],
        cwd=repo_root,
        timeout_seconds=GIT_OP_TIMEOUT_SECONDS,
    )
    if not result.ok:
        return {}
    heads: dict[str, str] = {}
    for line in result.stdout.splitlines():
        sha, _, name = line.partition(" ")
        if sha.strip() and name.strip():
            heads[name.strip()] = sha.strip()
    return heads


def worktree_for_branch(repo_root: Path, branch: str) -> Path | None:
    want = f"refs/heads/{branch}"
    for entry in list_worktrees(repo_root):
        if entry.get("branch") == want:
            return entry["worktree"]
    return None


def ensure_branch_worktree(repo_root: Path, branch: str, worktrees_dir: Path) -> Path | None:
    existing = worktree_for_branch(repo_root, branch)
    if existing is not None:
        return existing
    target = managed_worktree_path_for_branch(branch, worktrees_dir)
    result = run_captured(
        ["git", "worktree", "add", str(target), branch],
        cwd=repo_root,
        timeout_seconds=GIT_OP_TIMEOUT_SECONDS,
    )
    if not result.ok:
        return None
    return worktree_for_branch(repo_root, branch) or target


def suite_command_argv(configured_runner: str, repo_root: Path) -> list[str] | None:
    runner = configured_runner.strip() or derive_pytest_runner(repo_root)
    if not runner:
        return None
    return shlex.split(runner) + shlex.split(PYTEST_FLAGS)


@dataclass(frozen=True)
class LocalSuiteResult:
    ok: bool
    argv: tuple[str, ...]
    returncode: int | None
    tail: str


def run_full_suite(
    worktree_path: Path,
    argv: list[str],
    *,
    timeout_seconds: int = SUITE_TIMEOUT_SECONDS,
) -> LocalSuiteResult:
    result = run_captured(list(argv), cwd=worktree_path, timeout_seconds=timeout_seconds)
    combined = (
        (result.stdout or "")
        + ("\n" if result.stdout and result.stderr else "")
        + (result.stderr or "")
    )
    if result.error:
        combined = f"{combined}\n{result.error}".strip()
    return LocalSuiteResult(
        ok=result.ok,
        argv=tuple(argv),
        returncode=result.returncode,
        tail=combined[-4000:],
    )


def _conflicted_paths(worktree_path: Path) -> tuple[str, ...]:
    result = run_captured(
        ["git", "diff", "--name-only", "--diff-filter=U"],
        cwd=worktree_path,
        timeout_seconds=GIT_OP_TIMEOUT_SECONDS,
    )
    if not result.ok:
        return ()
    return tuple(sorted(line.strip() for line in result.stdout.splitlines() if line.strip()))


def _abort_merge(worktree_path: Path) -> None:
    run_captured(
        ["git", "merge", "--abort"],
        cwd=worktree_path,
        timeout_seconds=GIT_OP_TIMEOUT_SECONDS,
    )


@dataclass(frozen=True)
class LocalMergeOutcome:
    status: str
    fast_forward: bool
    merged_sha: str | None
    detail: str
    conflicted_paths: tuple[str, ...] = field(default_factory=tuple)


def _branch_head_sha_pair(
    repo_root: Path, first: str, second: str
) -> tuple[str | None, str | None]:
    first_ref = f"refs/heads/{first}"
    second_ref = f"refs/heads/{second}"
    resolved_first, resolved_second = resolve_ref_sha_pair(repo_root, first_ref, second_ref)
    if resolved_first is not None and resolved_second is not None:
        return resolved_first, resolved_second
    return branch_head_sha(repo_root, first), branch_head_sha(repo_root, second)


def _ancestor_directions(repo_root: Path, head: str, base_sha: str) -> tuple[bool, bool]:
    result = run_captured(
        ["git", "rev-list", "--left-right", "--count", f"{head}...{base_sha}"],
        cwd=repo_root,
        timeout_seconds=GIT_OP_TIMEOUT_SECONDS,
    )
    parts = result.stdout.split() if result.ok else []
    if len(parts) != 2:
        return False, False
    try:
        head_only, base_only = int(parts[0]), int(parts[1])
    except ValueError:
        return False, False
    return head_only == 0, base_only == 0


def merge_branch_into_base(
    repo_root: Path,
    base_branch: str,
    branch: str,
    *,
    worktrees_dir: Path,
) -> LocalMergeOutcome:
    head, base_sha = _branch_head_sha_pair(repo_root, branch, base_branch)
    if head is None:
        return LocalMergeOutcome(
            status="error",
            fast_forward=False,
            merged_sha=None,
            detail=f"branch {branch!r} does not resolve to a commit",
        )
    if base_sha is None:
        return LocalMergeOutcome(
            status="error",
            fast_forward=False,
            merged_sha=None,
            detail=f"base branch {base_branch!r} does not resolve to a commit",
        )
    head_contained, fast_forward = _ancestor_directions(repo_root, head, base_sha)
    if head_contained:
        return LocalMergeOutcome(
            status="already",
            fast_forward=False,
            merged_sha=base_sha,
            detail=f"base {base_branch!r} already contains {branch!r} head {head[:12]}",
        )
    base_wt = worktree_for_branch(repo_root, base_branch)

    if fast_forward:
        if base_wt is not None:
            result = run_captured(
                ["git", "merge", "--ff-only", head],
                cwd=base_wt,
                timeout_seconds=GIT_OP_TIMEOUT_SECONDS,
            )
            if not result.ok:
                return LocalMergeOutcome(
                    status="deferred",
                    fast_forward=True,
                    merged_sha=None,
                    detail=(
                        f"git merge --ff-only into dirty/racing base checkout "
                        f"failed: {result.stderr or result.error}; retry next pass"
                    ),
                )
        else:
            result = run_captured(
                ["git", "update-ref", f"refs/heads/{base_branch}", head, base_sha],
                cwd=repo_root,
                timeout_seconds=GIT_OP_TIMEOUT_SECONDS,
            )
            if not result.ok:
                return LocalMergeOutcome(
                    status="deferred",
                    fast_forward=True,
                    merged_sha=None,
                    detail=(
                        f"update-ref for {base_branch!r} raced or failed: "
                        f"{result.stderr or result.error}; retry next pass"
                    ),
                )
        return LocalMergeOutcome(
            status="merged",
            fast_forward=True,
            merged_sha=head,
            detail=f"fast-forwarded {base_branch!r} to {head[:12]}",
        )

    if base_wt is not None:
        merge_wt = base_wt
        remove_after = False
    else:
        merge_wt = worktrees_dir / f"{_MERGE_WORKTREE_PREFIX}-{base_branch}-{head[:12]}"
        add = run_captured(
            ["git", "worktree", "add", str(merge_wt), base_branch],
            cwd=repo_root,
            timeout_seconds=GIT_OP_TIMEOUT_SECONDS,
        )
        if not add.ok:
            return LocalMergeOutcome(
                status="error",
                fast_forward=False,
                merged_sha=None,
                detail=(f"git worktree add for merge failed: {add.stderr or add.error}"),
            )
        remove_after = True
    try:
        result = run_captured(
            ["git", "merge", "--no-ff", "--no-edit", branch],
            cwd=merge_wt,
            timeout_seconds=GIT_OP_TIMEOUT_SECONDS,
        )
        if result.ok:
            merged_sha_result = run_captured(
                ["git", "rev-parse", "HEAD"],
                cwd=merge_wt,
                timeout_seconds=GIT_OP_TIMEOUT_SECONDS,
            )
            merged_sha = merged_sha_result.stdout.strip() if merged_sha_result.ok else None
            return LocalMergeOutcome(
                status="merged",
                fast_forward=False,
                merged_sha=merged_sha,
                detail=f"merged {branch!r} into {base_branch!r} (--no-ff)",
            )
        conflicted = _conflicted_paths(merge_wt)
        _abort_merge(merge_wt)
        if not conflicted:
            return LocalMergeOutcome(
                status="deferred",
                fast_forward=False,
                merged_sha=None,
                detail=(
                    f"merge of {branch!r} into {base_branch!r} did not start: "
                    f"{result.stderr or result.error}; retry next pass"
                ),
            )
        return LocalMergeOutcome(
            status="conflict",
            fast_forward=False,
            merged_sha=None,
            detail=(f"merge of {branch!r} into {base_branch!r} conflicted; aborted"),
            conflicted_paths=conflicted,
        )
    finally:
        if remove_after:
            remove_worktree(repo_root, merge_wt)


def local_pr_dict(local_entry: dict[str, Any]) -> dict[str, Any]:
    branch = str(local_entry.get("branch") or local_entry.get("headRefName") or "")
    return {
        "number": int(local_entry.get("number") or local_entry.get("issue_number") or 0),
        "title": local_entry.get("title") or "",
        "url": "",
        "state": "OPEN",
        "headRefName": branch,
        "headRefOid": local_entry.get("headRefOid"),
        "baseRefName": local_entry.get("baseRefName"),
        "isCrossRepository": False,
        "local": True,
    }


def synthesize_open_pr(local_entry: dict[str, Any]) -> dict[str, Any] | None:
    if not is_local_pr_record(local_entry):
        return None
    if local_entry.get("status") in ("merged", "closed"):
        return None
    number = local_entry.get("number") or local_entry.get("issue_number")
    branch = local_entry.get("branch") or local_entry.get("headRefName")
    if number is None or not branch:
        return None
    return {
        "number": int(number),
        "state": "OPEN",
        "headRefName": branch,
        "headRefOid": local_entry.get("headRefOid"),
        "baseRefName": local_entry.get("baseRefName"),
        "isCrossRepository": False,
        "title": local_entry.get("title") or "",
        "body": "",
        "labels": [],
    }


def disabled_lane_switches(
    *, review_dispatch_enabled: bool, auto_merge_enabled: bool
) -> tuple[str, ...]:
    return tuple(
        key
        for key, enabled in (
            ("review_dispatch.enabled", review_dispatch_enabled),
            ("auto_merge.enabled", auto_merge_enabled),
        )
        if not enabled
    )


def _iso_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def stalled_review_ready_issues(
    parked: Sequence[Mapping[str, Any]],
    issues_state: Mapping[str, Any] | None,
    *,
    stall_hours: float,
    now: datetime | None = None,
) -> tuple[list[int], float]:
    resolved_now = now if now is not None else datetime.now(UTC)
    stalled: list[int] = []
    oldest = 0.0
    for issue in parked:
        number = issue.get("number")
        if not isinstance(number, int):
            continue
        entry = (issues_state or {}).get(str(number))
        ts = _iso_dt(entry.get("updated_at")) if isinstance(entry, Mapping) else None
        if ts is None:
            ts = _iso_dt(issue.get("updatedAt"))
        if ts is None:
            continue
        age_hours = (resolved_now - ts).total_seconds() / 3600.0
        if age_hours > stall_hours:
            stalled.append(number)
            oldest = max(oldest, age_hours)
    return sorted(stalled), round(oldest, 1)


def kill_switch_stall_payloads(
    *,
    review_dispatch_enabled: bool,
    auto_merge_enabled: bool,
    parked: Sequence[Mapping[str, Any]],
    issues_state: Mapping[str, Any] | None,
    stall_hours: float,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    disabled = disabled_lane_switches(
        review_dispatch_enabled=review_dispatch_enabled,
        auto_merge_enabled=auto_merge_enabled,
    )
    if not disabled or stall_hours <= 0:
        return []
    stalled, oldest = stalled_review_ready_issues(
        parked, issues_state, stall_hours=stall_hours, now=now
    )
    if not stalled:
        return []
    return [
        {
            "switch": switch,
            "issue_numbers": stalled,
            "oldest_age_hours": oldest,
            "threshold_hours": stall_hours,
        }
        for switch in disabled
    ]

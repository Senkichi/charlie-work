from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .subprocess_runner import run_captured

_DEFAULT_TIMEOUT_SECONDS = 60

ATTEMPT_REF_PREFIX = "refs/charlie/attempts"
_ATTEMPT_NUM_PATTERN = re.compile(r"/attempt-(\d+)$")


@dataclass(frozen=True)
class AttemptSnapshot:
    ref_name: str | None
    old_tip: str | None
    ahead_of_main_count: int | None
    error: str | None = None


def _next_attempt_number(repo_root: Path, issue_number: int) -> int:
    result = run_captured(
        [
            "git",
            "for-each-ref",
            "--format=%(refname)",
            f"{ATTEMPT_REF_PREFIX}/issue-{issue_number}",
        ],
        cwd=repo_root,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    if not result.ok:
        return 1
    max_seen = 0
    for line in result.stdout.splitlines():
        match = _ATTEMPT_NUM_PATTERN.search(line.strip())
        if match:
            max_seen = max(max_seen, int(match.group(1)))
    return max_seen + 1


def list_attempt_refs(repo_root: Path, issue_number: int) -> tuple[str, ...]:
    result = run_captured(
        [
            "git",
            "for-each-ref",
            "--format=%(refname)",
            f"{ATTEMPT_REF_PREFIX}/issue-{issue_number}",
        ],
        cwd=repo_root,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    if not result.ok:
        return ()
    return tuple(sorted(line.strip() for line in result.stdout.splitlines() if line.strip()))


def snapshot_attempt_ref(
    repo_root: Path,
    branch: str,
    issue_number: int,
    *,
    base_ref: str = "",
) -> AttemptSnapshot:
    rev_parse = run_captured(
        ["git", "rev-parse", "--verify", branch],
        cwd=repo_root,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    if not rev_parse.ok or not rev_parse.stdout.strip():
        return AttemptSnapshot(ref_name=None, old_tip=None, ahead_of_main_count=None)

    old_tip = rev_parse.stdout.strip()

    ahead_of_main_count: int | None = None
    if base_ref:
        rev_list = run_captured(
            ["git", "rev-list", "--count", f"{base_ref}..{old_tip}"],
            cwd=repo_root,
            timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
        )
        if rev_list.ok and rev_list.stdout.strip().isdigit():
            ahead_of_main_count = int(rev_list.stdout.strip())

    attempt_num = _next_attempt_number(repo_root, issue_number)
    ref_name = f"{ATTEMPT_REF_PREFIX}/issue-{issue_number}/attempt-{attempt_num}"

    update_ref = run_captured(
        [
            "git",
            "update-ref",
            "--create-reflog",
            ref_name,
            old_tip,
        ],
        cwd=repo_root,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    if not update_ref.ok:
        return AttemptSnapshot(
            ref_name=None,
            old_tip=old_tip,
            ahead_of_main_count=ahead_of_main_count,
            error=update_ref.error or update_ref.stderr,
        )

    return AttemptSnapshot(
        ref_name=ref_name, old_tip=old_tip, ahead_of_main_count=ahead_of_main_count
    )


__all__ = [
    "ATTEMPT_REF_PREFIX",
    "AttemptSnapshot",
    "list_attempt_refs",
    "snapshot_attempt_ref",
]

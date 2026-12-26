"""Typed Git probes with yes, no, and inconclusive answers.

A Git probe is a named question about a repository: whether a commit exists,
where a ref points, whether one revision is another's ancestor, or how many
commits separate two revisions. A probe answers yes, no, or inconclusive. It
never decides what inconclusive means; that policy belongs to each caller.

Probe results are not booleans. Using one as a bare condition raises
``TypeError`` so "git could not tell" cannot collapse into "no" by accident;
callers must read the named property they mean.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import NoReturn

from . import git_retry, safe_ref, subprocess_runner
from .subprocess_runner import RunResult

RunCommand = Callable[..., RunResult]

_FULL_LENGTH_OBJECT_NAME_RE = re.compile(r"\A(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})\Z")


@dataclass(frozen=True)
class GitExec:
    """How a probe executes git: the runner seam and its timeout budget."""

    run: RunCommand | None = None
    local_seconds: int = 60
    remote_read_seconds: int = 20
    push_seconds: int = 60


DEFAULT_EXEC = GitExec()


@dataclass(frozen=True)
class ProbeFailure:
    """Why a probe could not answer, at the stage where the answer was lost."""

    stage: str
    timed_out: bool
    error_text: str
    message: str
    unparsed_output: str | None = None


class Tri(Enum):
    YES = "yes"
    NO = "no"
    INCONCLUSIVE = "inconclusive"


@dataclass(frozen=True)
class Answer:
    """A yes/no/inconclusive probe answer."""

    state: Tri
    failure: ProbeFailure | None = None

    def __post_init__(self) -> None:
        if (self.state is Tri.INCONCLUSIVE) != (self.failure is not None):
            raise ValueError("Answer failure is set exactly when the state is inconclusive")

    @property
    def yes(self) -> bool:
        return self.state is Tri.YES

    @property
    def no(self) -> bool:
        return self.state is Tri.NO

    @property
    def inconclusive(self) -> bool:
        return self.state is Tri.INCONCLUSIVE

    def __bool__(self) -> bool:
        raise TypeError("Answer cannot be a boolean; read .yes, .no, or .inconclusive")


@dataclass(frozen=True)
class RefTip:
    """Where a ref points, or why that could not be determined."""

    state: Tri
    sha: str | None = None
    failure: ProbeFailure | None = None

    def __post_init__(self) -> None:
        if (self.state is Tri.INCONCLUSIVE) != (self.failure is not None):
            raise ValueError("RefTip failure is set exactly when the state is inconclusive")
        if (self.state is Tri.YES) != (self.sha is not None):
            raise ValueError("RefTip sha is set exactly when the state is yes")

    @property
    def present(self) -> bool:
        return self.state is Tri.YES

    @property
    def absent(self) -> bool:
        return self.state is Tri.NO

    @property
    def inconclusive(self) -> bool:
        return self.state is Tri.INCONCLUSIVE

    @property
    def exists(self) -> Answer:
        return Answer(self.state, self.failure)

    def __bool__(self) -> bool:
        raise TypeError("RefTip cannot be a boolean; read .present, .absent, or .inconclusive")


@dataclass(frozen=True)
class CommitCount:
    """A commit count, or why it could not be determined."""

    count: int | None
    failure: ProbeFailure | None = None

    def __post_init__(self) -> None:
        if (self.count is None) != (self.failure is not None):
            raise ValueError("CommitCount failure is set exactly when count is None")
        if self.count is not None and self.count < 0:
            raise ValueError("CommitCount count must be non-negative")

    @property
    def positive(self) -> bool:
        return self.count is not None and self.count > 0

    @property
    def zero(self) -> bool:
        return self.count == 0

    @property
    def inconclusive(self) -> bool:
        return self.count is None

    def __bool__(self) -> bool:
        raise TypeError("CommitCount cannot be a boolean; read .positive, .zero, or .inconclusive")


@dataclass(frozen=True)
class DirtyPaths:
    paths: tuple[str, ...] = ()
    failure: ProbeFailure | None = None

    def __post_init__(self) -> None:
        if self.paths and self.failure is not None:
            raise ValueError("DirtyPaths paths and failure cannot both be set")

    @property
    def inconclusive(self) -> bool:
        return self.failure is not None

    def __bool__(self) -> NoReturn:
        raise TypeError("DirtyPaths cannot be a boolean; read .paths or .inconclusive")


class PushStatus(Enum):
    ADVERTISED = "advertised"
    REJECTED = "rejected"
    PUSH_TIMED_OUT = "push_timed_out"
    READBACK_FAILED = "readback_failed"
    NOT_ADVERTISED = "not_advertised"


@dataclass(frozen=True)
class PushOutcome:
    status: PushStatus
    remote_sha: str | None = None
    failure: ProbeFailure | None = None

    def __post_init__(self) -> None:
        if (self.status is PushStatus.ADVERTISED) != (self.remote_sha is not None):
            raise ValueError("PushOutcome remote_sha is set exactly when the status is advertised")
        failed = self.status in {
            PushStatus.REJECTED,
            PushStatus.PUSH_TIMED_OUT,
            PushStatus.READBACK_FAILED,
        }
        if failed != (self.failure is not None):
            raise ValueError("PushOutcome failure is set exactly for a failed push or read-back")

    def landed(self, sha: str) -> bool:
        return self.status is PushStatus.ADVERTISED and self.remote_sha == sha

    def __bool__(self) -> NoReturn:
        raise TypeError("PushOutcome cannot be a boolean; read .status or call .landed()")


def _validation_failure(exc: ValueError) -> ProbeFailure:
    return ProbeFailure(
        stage="validation",
        timed_out=False,
        error_text=str(exc),
        message=str(exc),
    )


def _run_failure(
    stage: str,
    argv: list[str],
    result: RunResult,
    *,
    error_text: str | None = None,
    unparsed_output: str | None = None,
    fallback: str = "probe failed",
) -> ProbeFailure:
    return ProbeFailure(
        stage=stage,
        timed_out=result.timed_out,
        error_text=error_text or result.error or result.stderr.strip() or fallback,
        message=subprocess_runner.command_failure_message(argv, result, fallback),
        unparsed_output=unparsed_output,
    )


def _run(argv: list[str], cwd: Path, via: GitExec) -> RunResult:
    run = via.run if via.run is not None else subprocess_runner.run_captured
    return run(argv, cwd=cwd, timeout_seconds=via.local_seconds)


def has_origin(cwd: Path, *, via: GitExec = DEFAULT_EXEC) -> Answer:
    argv = ["git", "remote", "get-url", "origin"]
    result = _run(argv, cwd, via)
    if result.returncode == 0 and not result.timed_out:
        return Answer(Tri.YES)
    if result.returncode == 2 and not result.timed_out:
        return Answer(Tri.NO)
    return Answer(Tri.INCONCLUSIVE, failure=_run_failure("get_url", argv, result))


def ref_tip(cwd: Path, ref: str, *, via: GitExec = DEFAULT_EXEC) -> RefTip:
    """Answer where ``ref`` points, without peeling it to a commit."""
    try:
        if isinstance(ref, str) and _FULL_LENGTH_OBJECT_NAME_RE.match(ref):
            raise ValueError(
                f"ref_tip: {ref!r} is a full-length object name; "
                "rev-parse --verify echoes it without proving the object exists"
            )
        safe_ref.require_valid_ref_name(ref, context="ref_tip")
    except ValueError as exc:
        return RefTip(Tri.INCONCLUSIVE, failure=_validation_failure(exc))

    argv = ["git", "rev-parse", "--verify", "-q", ref]
    result = _run(argv, cwd, via)
    sha = result.stdout.strip()
    if result.returncode == 0 and not result.timed_out and sha:
        return RefTip(Tri.YES, sha=sha)
    if result.returncode == 1 and not result.timed_out:
        return RefTip(Tri.NO)
    return RefTip(Tri.INCONCLUSIVE, failure=_run_failure("rev_parse", argv, result))


def commit_exists(cwd: Path, sha: str, *, via: GitExec = DEFAULT_EXEC) -> Answer:
    """Answer whether ``sha`` names a commit object present in the local store."""
    try:
        safe_ref.require_valid_sha(sha, context="commit_exists")
    except ValueError as exc:
        return Answer(Tri.INCONCLUSIVE, failure=_validation_failure(exc))

    argv = ["git", "rev-parse", "--verify", "-q", f"{sha}^{{commit}}"]
    result = _run(argv, cwd, via)
    if result.returncode == 0 and not result.timed_out:
        return Answer(Tri.YES)
    if result.returncode == 1 and not result.timed_out:
        return Answer(Tri.NO)
    return Answer(Tri.INCONCLUSIVE, failure=_run_failure("rev_parse", argv, result))


def is_ancestor(
    cwd: Path,
    ancestor: str,
    descendant: str,
    *,
    via: GitExec = DEFAULT_EXEC,
) -> Answer:
    """Answer whether ``ancestor`` is an ancestor of ``descendant``."""
    try:
        safe_ref.require_valid_rev(ancestor, context="is_ancestor")
        safe_ref.require_valid_rev(descendant, context="is_ancestor")
    except ValueError as exc:
        return Answer(Tri.INCONCLUSIVE, failure=_validation_failure(exc))

    argv = ["git", "merge-base", "--is-ancestor", ancestor, descendant]
    result = _run(argv, cwd, via)
    if result.returncode == 0 and not result.timed_out:
        return Answer(Tri.YES)
    if result.returncode == 1 and not result.timed_out:
        return Answer(Tri.NO)
    return Answer(Tri.INCONCLUSIVE, failure=_run_failure("merge_base", argv, result))


def _count_from_rev_list(argv: list[str], cwd: Path, via: GitExec) -> CommitCount:
    result = _run(argv, cwd, via)
    if result.returncode != 0 or result.timed_out:
        return CommitCount(None, failure=_run_failure("rev_list", argv, result))
    stripped = result.stdout.strip()
    if stripped.isdigit():
        return CommitCount(int(stripped))
    return CommitCount(
        None,
        failure=_run_failure(
            "rev_list",
            argv,
            result,
            error_text=f"non-integer output: {result.stdout!r}",
            unparsed_output=result.stdout,
        ),
    )


def commits_ahead(
    cwd: Path,
    base: str,
    tip: str,
    *,
    via: GitExec = DEFAULT_EXEC,
) -> CommitCount:
    """Count the commits on ``tip`` that are not reachable from ``base``."""
    try:
        safe_ref.require_valid_rev(base, context="commits_ahead")
        safe_ref.require_valid_rev(tip, context="commits_ahead")
    except ValueError as exc:
        return CommitCount(None, failure=_validation_failure(exc))

    merge_base_argv = ["git", "merge-base", base, tip]
    merge_base_result = _run(merge_base_argv, cwd, via)
    merge_base = merge_base_result.stdout.strip()
    if merge_base_result.returncode != 0 or merge_base_result.timed_out or not merge_base:
        return CommitCount(
            None,
            failure=_run_failure("merge_base", merge_base_argv, merge_base_result),
        )

    return _count_from_rev_list(
        ["git", "rev-list", "--count", f"{merge_base}..{tip}"],
        cwd,
        via,
    )


def count_commits(
    cwd: Path,
    start: str,
    end: str,
    *,
    via: GitExec = DEFAULT_EXEC,
) -> CommitCount:
    """Count the commits in the revision range ``start..end``."""
    try:
        safe_ref.require_valid_rev(start, context="count_commits")
        safe_ref.require_valid_rev(end, context="count_commits")
    except ValueError as exc:
        return CommitCount(None, failure=_validation_failure(exc))

    return _count_from_rev_list(
        ["git", "rev-list", "--count", f"{start}..{end}"],
        cwd,
        via,
    )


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


def dirty_paths(
    cwd: Path,
    *,
    ignore: Callable[[str], bool] | None = None,
    via: GitExec = DEFAULT_EXEC,
) -> DirtyPaths:
    argv = [
        "git",
        "-c",
        "core.quotePath=off",
        "status",
        "--porcelain=v2",
        "-z",
        "--untracked-files=all",
    ]
    result = _run(argv, cwd, via)
    if not result.ok:
        return DirtyPaths(failure=_run_failure("status", argv, result))
    return DirtyPaths(
        paths=tuple(
            path
            for path in _parse_status_v2_paths(result.stdout)
            if ignore is None or not ignore(path)
        )
    )


def remote_branch_tip(cwd: Path, branch: str, *, via: GitExec = DEFAULT_EXEC) -> RefTip:
    """Answer where ``refs/heads/{branch}`` points on the origin remote."""
    try:
        safe_ref.require_valid_ref_name(branch, context="remote_branch_tip")
    except ValueError as exc:
        return RefTip(Tri.INCONCLUSIVE, failure=_validation_failure(exc))

    argv = ["git", "ls-remote", "origin", f"refs/heads/{branch}"]
    result = git_retry.run_remote_read(
        argv,
        cwd=cwd,
        timeout_seconds=via.remote_read_seconds,
        run_command=via.run,
    )
    if not result.ok:
        return RefTip(Tri.INCONCLUSIVE, failure=_run_failure("ls_remote", argv, result))
    stdout = result.stdout.strip()
    if stdout:
        return RefTip(Tri.YES, sha=stdout.split()[0])
    return RefTip(Tri.NO)


def push_to_origin(
    cwd: Path,
    refspec: str,
    remote_ref: str,
    *,
    via: GitExec = DEFAULT_EXEC,
) -> PushOutcome:
    if refspec.startswith("+"):
        return PushOutcome(
            PushStatus.REJECTED,
            failure=_validation_failure(
                ValueError("push_to_origin: force-push refspecs are refused")
            ),
        )

    push_argv = ["git", "push", "origin", refspec]
    run = via.run if via.run is not None else subprocess_runner.run_captured
    push_result = run(push_argv, cwd=cwd, timeout_seconds=via.push_seconds)
    if push_result.timed_out:
        return PushOutcome(
            PushStatus.PUSH_TIMED_OUT,
            failure=_run_failure("push", push_argv, push_result, fallback="git push failed"),
        )
    if not push_result.ok:
        return PushOutcome(
            PushStatus.REJECTED,
            failure=_run_failure("push", push_argv, push_result, fallback="git push failed"),
        )

    readback_argv = ["git", "ls-remote", "origin", remote_ref]
    readback = git_retry.run_remote_read(
        readback_argv,
        cwd=cwd,
        timeout_seconds=via.remote_read_seconds,
        run_command=via.run,
    )
    if not readback.ok:
        return PushOutcome(
            PushStatus.READBACK_FAILED,
            failure=_run_failure(
                "ls_remote", readback_argv, readback, fallback="git ls-remote failed"
            ),
        )
    stdout = readback.stdout.strip()
    if not stdout:
        return PushOutcome(PushStatus.NOT_ADVERTISED)
    return PushOutcome(PushStatus.ADVERTISED, remote_sha=stdout.split()[0])


def fetch_origin(
    cwd: Path,
    *refspecs: str,
    extra_env: dict[str, str] | None = None,
    via: GitExec = DEFAULT_EXEC,
) -> RunResult:
    """Fetch ``refspecs`` from origin through the retried remote-read runner."""
    argv = ["git", "fetch", "origin", *refspecs]
    if extra_env is None:
        return git_retry.run_remote_read(
            argv,
            cwd=cwd,
            timeout_seconds=via.remote_read_seconds,
            run_command=via.run,
        )
    return git_retry.run_remote_read(
        argv,
        cwd=cwd,
        timeout_seconds=via.remote_read_seconds,
        run_command=via.run,
        extra_env=extra_env,
    )

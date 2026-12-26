from __future__ import annotations

import threading
from dataclasses import dataclass, field
from pathlib import Path

from .local_issue_files import issue_number_from_name
from .subprocess_runner import RunResult, command_failure_message, run_captured

_FLUSH_TIMEOUT_SECONDS = 120

_PER_REPO_PENDING: dict[tuple[str, str], dict[str, list[str]]] = {}
_PENDING_LOCK = threading.Lock()

_CONFLICT_CODES = ("AA", "DD")


@dataclass(frozen=True)
class TrackerFlushResult:
    committed: tuple[str, ...] = ()
    left_dirty: tuple[str, ...] = ()
    deferred: bool = False
    defer_reason: str = ""
    skipped: bool = False
    skip_reason: str = ""
    reason: str = field(default="")

    @property
    def needs_attention(self) -> bool:
        return self.deferred or bool(self.reason)


def queue_issue_write(repo_root: Path, issues_dir: Path, path: Path, verb: str) -> None:
    try:
        with _PENDING_LOCK:
            entry = _PER_REPO_PENDING.setdefault((repo_root.as_posix(), issues_dir.as_posix()), {})
            verbs = entry.setdefault(path.as_posix(), [])
            if verb not in verbs:
                verbs.append(verb)
    except (OSError, ValueError):
        return


def _issues_pathspec(repo_root: Path, issues_dir: Path) -> str:
    try:
        return issues_dir.relative_to(repo_root).as_posix()
    except ValueError:
        return issues_dir.as_posix()


def _status_payload(repo_root: Path, issues_dir: Path) -> RunResult:
    return _run_git(
        repo_root,
        [
            "git",
            "-c",
            "core.quotePath=off",
            "status",
            "--porcelain",
            "-z",
            "--",
            _issues_pathspec(repo_root, issues_dir),
        ],
    )


def dirty_tracker_files(repo_root: Path, issues_dir: Path) -> tuple[str, ...]:
    try:
        issues_dir.relative_to(repo_root)
    except ValueError:
        return ()
    return _porcelain_issue_paths(_status_payload(repo_root, issues_dir).stdout, repo_root)


def _porcelain_issue_paths(payload: str, repo_root: Path) -> tuple[str, ...]:
    names: list[tuple[str, bool]] = []
    fields = payload.split("\0")
    index = 0
    while index < len(fields):
        entry = fields[index]
        index += 1
        if not entry:
            continue
        code = entry[:2]
        name = entry[3:]
        if code[0] in ("R", "C"):
            index += 1
        if name.endswith("/"):
            names.append((name.rstrip("/"), True))
        elif issue_number_from_name(Path(name).name) is not None:
            names.append((name, False))
    return _expand_untracked_dirs(names, repo_root)


def _expand_untracked_dirs(names: list[tuple[str, bool]], repo_root: Path) -> tuple[str, ...]:
    out: list[str] = []
    for name, is_collapsed_dir in names:
        if not is_collapsed_dir:
            out.append(name)
            continue
        directory = repo_root / name
        if not directory.is_dir():
            continue
        try:
            children = sorted(directory.iterdir())
        except OSError:
            continue
        for child in children:
            if child.is_file() and issue_number_from_name(child.name) is not None:
                out.append(child.relative_to(repo_root).as_posix())
    return tuple(sorted(out))


def _porcelain_conflicted(payload: str) -> bool:
    for entry in payload.split("\0"):
        code = entry[:2]
        if "U" in code or code in _CONFLICT_CODES:
            return True
    return False


def _unsafe_commit_reason(repo_root: Path) -> str | None:
    symbolic = _run_git(repo_root, ["git", "symbolic-ref", "-q", "--short", "HEAD"])
    if not symbolic.ok:
        return "HEAD is detached"
    refs = ("MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD")
    probe_command = [
        "git",
        "rev-parse",
        *(arg for ref in refs for arg in ("--git-path", ref)),
    ]
    probe = _run_git(repo_root, probe_command)
    paths = probe.stdout.splitlines()
    if not probe.ok or len(paths) != len(refs):
        return command_failure_message(probe_command, probe, "interrupted-operation probe failed")
    for ref, raw in zip(refs, paths, strict=True):
        if (repo_root / raw).exists():
            return f"{ref} references an interrupted merge/rebase"
    return None


def _run_git(repo_root: Path, argv: list[str]) -> RunResult:
    return run_captured(argv, cwd=repo_root, timeout_seconds=_FLUSH_TIMEOUT_SECONDS)


def _pop_pending(repo_root: Path, issues_dir: Path) -> dict[str, list[str]]:
    with _PENDING_LOCK:
        entry = _PER_REPO_PENDING.pop((repo_root.as_posix(), issues_dir.as_posix()), None)
    if not entry:
        return {}
    return {name: list(verbs) for name, verbs in entry.items()}


def _queued_verbs(pending: dict[str, list[str]], repo_root: Path, names: tuple[str, ...]) -> str:
    verbs: list[str] = []
    for name in names:
        for verb in pending.get((repo_root / name).as_posix(), ()):
            if verb not in verbs:
                verbs.append(verb)
    return "+".join(verbs) if verbs else "update"


def flush_tracker_writes(
    repo_root: Path,
    issues_dir: Path,
    *,
    commit_writes: bool = True,
) -> TrackerFlushResult:
    pending = _pop_pending(repo_root, issues_dir)
    status = _status_payload(repo_root, issues_dir)
    if _porcelain_conflicted(status.stdout):
        return TrackerFlushResult(
            deferred=True,
            defer_reason="unresolved merge conflicts inside issues_dir",
            left_dirty=_porcelain_issue_paths(status.stdout, repo_root),
        )
    dirty = _porcelain_issue_paths(status.stdout, repo_root)
    if not (repo_root / ".git").exists():
        return TrackerFlushResult(
            skipped=True, left_dirty=dirty, skip_reason="not a git repository"
        )
    if not commit_writes:
        return TrackerFlushResult(
            skipped=True,
            left_dirty=dirty,
            skip_reason="local_issues.commit_writes is false",
        )
    if not dirty:
        return TrackerFlushResult()
    unsafe = _unsafe_commit_reason(repo_root)
    if unsafe is not None:
        return TrackerFlushResult(deferred=True, defer_reason=unsafe, left_dirty=dirty)

    by_number: dict[int, list[str]] = {}
    for name in dirty:
        number = issue_number_from_name(Path(name).name)
        if number is None:
            continue
        by_number.setdefault(number, []).append(name)

    committed: list[str] = []
    failed: list[str] = []
    failed_names: list[str] = []
    for number in sorted(by_number):
        names = tuple(sorted(by_number[number]))
        message = f"chore(issues): {_queued_verbs(pending, repo_root, names)} #{number}"
        add_command = ["git", "add", "--", *names]
        commit_command = ["git", "commit", "--only", "-m", message, "--", *names]
        add = _run_git(repo_root, add_command)
        commit: RunResult | None = None
        if add.ok:
            commit = _run_git(repo_root, commit_command)
        if add.ok and commit is not None and commit.ok:
            committed.append(message)
            continue
        detail_command = add_command if not add.ok else (commit_command or [])
        failed.append(
            f"{message} — "
            f"{command_failure_message(detail_command, add if not add.ok else commit, 'git flush failed')}"
        )
        failed_names.extend(names)

    if failed:
        return TrackerFlushResult(
            committed=tuple(committed),
            left_dirty=tuple(failed_names),
            deferred=not committed,
            defer_reason="; ".join(failed) if not committed else "",
            reason="; ".join(failed),
        )
    return TrackerFlushResult(committed=tuple(committed))

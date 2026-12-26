from __future__ import annotations

import dataclasses
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from . import host_io_worker, layout
from .config import NotifyConfig, OrchestratorConfig
from .host_io_worker import NO_WORKER_IO, WorkerIoStatus
from .subprocess_runner import run_captured

logger = logging.getLogger(__name__)


class RepoNotFoundError(ValueError): ...


@dataclass(frozen=True)
class RuntimePaths:
    root: Path
    issues: Path
    prs: Path
    dispatches: Path
    logs: Path
    state_file: Path
    worktrees: Path

    def ensure(self) -> None:
        for path in (self.root, self.issues, self.prs, self.dispatches, self.logs):
            path.mkdir(parents=True, exist_ok=True)


def _resolve_git_path(start: Path, rev_parse_arg: str) -> Path | None:
    result = run_captured(
        ["git", "rev-parse", rev_parse_arg],
        cwd=start,
        timeout_seconds=30,
    )
    if not result.ok:
        return None
    raw = result.stdout.strip()
    if not raw:
        return None
    path = Path(raw)
    if not path.is_absolute():
        path = (start / path).resolve()
    else:
        path = path.resolve()
    return path


def _main_worktree_root(start: Path) -> Path | None:
    git_dir = _resolve_git_path(start, "--git-dir")
    common_dir = _resolve_git_path(start, "--git-common-dir")
    if git_dir is None or common_dir is None:
        return None
    if git_dir == common_dir:
        return None
    if common_dir.name != ".git":
        return None
    parent = common_dir.parent
    if not parent.exists() or not parent.is_dir():
        return None
    return parent


def find_repo_root(
    cwd: Path | None = None,
    *,
    explicit: bool = False,
    redirect_to_main_worktree: bool = True,
) -> Path:
    start = (cwd or Path.cwd()).resolve()
    if explicit:
        if not start.exists():
            raise RepoNotFoundError(f"--repo path does not exist: {start}")
        if not start.is_dir():
            raise RepoNotFoundError(f"--repo path is not a directory: {start}")
        if (start / ".git").is_dir():
            return start
    if redirect_to_main_worktree:
        main_root = _main_worktree_root(start)
        if main_root is not None:
            return main_root
    result = run_captured(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=start,
        timeout_seconds=30,
    )
    if result.ok:
        return Path(result.stdout.strip()).resolve()
    for candidate in (start, *start.parents):
        if (candidate / ".git").exists():
            return candidate
    if explicit:
        raise RepoNotFoundError(f"--repo path is not inside a git work tree: {start}")
    return start


def runtime_paths(repo_root: Path, state_dir: str, *, check_phantom: bool = True) -> RuntimePaths:
    root = Path(state_dir)
    if not root.is_absolute():
        root = repo_root / root
    root = root.resolve()
    if check_phantom:
        _warn_if_phantom_state_dir(root)
    return RuntimePaths(
        root=root,
        issues=root / layout.ISSUES_DIRNAME,
        prs=root / layout.PRS_DIRNAME,
        dispatches=root / layout.DISPATCHES_DIRNAME,
        logs=root / layout.LOGS_DIRNAME,
        state_file=layout.state_file_path(root),
        worktrees=layout.worktrees_dir(root),
    )


@dataclass(frozen=True)
class ResolvedLayout:
    sessions_dir: Path
    session_manifest: Path
    session_results: Path
    reviews_dir: Path
    worktrees: Path
    review_checkouts: Path
    notify: NotifyConfig
    legacy_worktrees: Path | None = None
    legacy_review_checkouts: Path | None = None
    worker_io: WorkerIoStatus = NO_WORKER_IO

    def sweep_roots(self) -> tuple[Path, ...]:
        active, legacy = self.worktrees, self.legacy_worktrees
        if legacy is None or legacy.is_relative_to(active) or active.is_relative_to(legacy):
            return (active,)
        try:
            if not legacy.is_dir() or not any(legacy.iterdir()):
                return (active,)
        except OSError:
            return (active,)
        return (active, legacy)

    def review_checkout_scan_roots(self) -> tuple[Path, ...]:
        return review_checkout_scan_roots(self.review_checkouts, self.legacy_review_checkouts)

    def host_io_scope_paths(self) -> tuple[Path, ...]:
        io = self.worker_io.io
        return () if io is None else (io.worker_root,)


@dataclass(frozen=True)
class WorktreeRoots:
    active: Path
    legacy: Path | None
    io: WorkerIoStatus


def worktree_roots(config: OrchestratorConfig, repo_root: Path, state_root: Path) -> WorktreeRoots:
    configured = layout.resolve_state_child(
        config.claude_code.worktrees_dir or "",
        repo_root=repo_root,
        default=layout.worktrees_dir(state_root),
    )
    if config.claude_code.worktrees_dir:
        return WorktreeRoots(
            configured, None, WorkerIoStatus(None, "claude_code.worktrees_dir is set")
        )
    status = host_io_worker.resolve_worker_io(
        enabled=config.claude_code.host_io_worktrees,
        manifest=config.runner_allocation.host_io_manifest,
    )
    if status.io is None:
        return WorktreeRoots(configured, None, status)
    return WorktreeRoots(host_io_worker.worktrees_root(status.io, repo_root), configured, status)


def review_checkout_scan_roots(active: Path, legacy: Path | None) -> tuple[Path, ...]:
    if legacy is None or legacy == active:
        return (active,)
    try:
        if not legacy.is_dir() or not any(
            entry.is_dir() and entry.name.startswith("pr-") for entry in legacy.iterdir()
        ):
            return (active,)
    except OSError:
        return (active,)
    return (active, legacy)


def review_checkout_pr_numbers(scan_roots: Iterable[Path]) -> set[int]:
    found: set[int] = set()
    for root in scan_roots:
        if not root.is_dir():
            continue
        for entry in root.iterdir():
            if entry.is_dir() and entry.name.startswith("pr-"):
                try:
                    found.add(int(entry.name.split("-", 1)[1]))
                except ValueError:
                    continue
    return found


def _review_checkout_roots(
    config: OrchestratorConfig,
    reviews_dir: Path,
    io: host_io_worker.WorkerIo | None,
    repo_root: Path,
) -> tuple[Path, Path | None]:
    if config.review_dispatch.reviews_dir or io is None:
        return reviews_dir, None
    return host_io_worker.reviews_root(io, repo_root), reviews_dir


def resolved_layout(config: OrchestratorConfig, repo_root: Path) -> ResolvedLayout:
    root = runtime_paths(repo_root, config.runtime.state_dir).root
    sessions_dir = layout.resolve_state_child(
        config.devin.sessions_dir,
        repo_root=repo_root,
        default=layout.sessions_dir_default(root),
    )
    session_manifest = layout.resolve_state_child(
        config.devin.session_manifest,
        repo_root=repo_root,
        default=layout.session_manifest_default(root),
    )
    session_results = layout.resolve_state_child(
        config.devin.session_results,
        repo_root=repo_root,
        default=layout.session_results_default(root),
    )
    reviews_dir = layout.resolve_state_child(
        config.review_dispatch.reviews_dir,
        repo_root=repo_root,
        default=layout.reviews_dir_default(root),
    )
    roots = worktree_roots(config, repo_root, root)
    review_checkouts, legacy_review_checkouts = _review_checkout_roots(
        config, reviews_dir, roots.io.io, repo_root
    )
    notify_file_path = layout.resolve_state_child(
        config.notify.file_path,
        repo_root=repo_root,
        default=layout.notify_digest_default(root),
    )
    return ResolvedLayout(
        sessions_dir=sessions_dir,
        session_manifest=session_manifest,
        session_results=session_results,
        reviews_dir=reviews_dir,
        worktrees=roots.active,
        review_checkouts=review_checkouts,
        notify=dataclasses.replace(config.notify, file_path=str(notify_file_path)),
        legacy_worktrees=roots.legacy,
        legacy_review_checkouts=legacy_review_checkouts,
        worker_io=roots.io,
    )


def prompt_override_dirs(config: OrchestratorConfig, repo_root: Path | None) -> tuple[Path, ...]:
    prompts_dir = config.runtime.prompts_dir
    if not prompts_dir:
        return ()
    override = Path(prompts_dir)
    if not override.is_absolute() and repo_root is not None:
        override = repo_root / override
    return (override,)


def _warn_if_phantom_state_dir(root: Path) -> None:
    if not root.exists() or layout.state_file_path(root).exists():
        return
    sibling_artifacts = ("events.db", "state.json.lock")
    if not any((root / name).exists() for name in sibling_artifacts):
        return
    logger.warning(
        "Runtime state directory %s exists with sibling artifacts but no "
        "state.json — state will be initialized fresh here. If this is "
        "unexpected, verify the resolved repo root is correct.",
        root,
    )

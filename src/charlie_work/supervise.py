from __future__ import annotations

import dataclasses
import datetime
import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Callable, Sequence

from . import atomic_write, git_pull_blockers, layout, worktree
from . import host as _host
from .command_result import CommandResult
from .config import WORKER_OUTCOME_FILENAME
from .file_lock import ByteRangeFileLock, try_acquire_byte_range_lock
from .git_retry import RetryOutcome, run_git_with_retry
from .instrumentation import log_event
from .paths import RuntimePaths, runtime_paths
from .safe_path import contains
from .state import state_lock
from .subprocess_runner import RunResult, command_failure_message, run_captured
from .worker import iter_workers

from .pending_sync import (  # noqa: F401  (deliberate re-export)
    DEFAULT_SYNC_STARVATION_SECONDS,
    SyncDeferral,
    _clear_marker,
    _parse_marker_timestamp,
    _pending_sync_age_seconds,
    _pending_sync_marker_path,
    _read_marker,
    _write_marker,
    record_sync_deferral,
)

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from .workflow import OrchestratorApp


@dataclass(frozen=True)
class LocalSnapshot:
    live_count: int
    sidecar_mtimes: frozenset[tuple[str, float]]
    verdict_mtimes: frozenset[tuple[str, float]]
    outcome_mtimes: frozenset[tuple[str, float]] = frozenset()


def take_snapshot(
    sessions_dir: Path, prs_dir: Path, worktrees_dir: Path | None = None
) -> LocalSnapshot:
    sidecar_mtimes: set[tuple[str, float]] = set()
    if sessions_dir.exists():
        for path in sessions_dir.glob("*.json"):
            try:
                sidecar_mtimes.add((path.name, path.stat().st_mtime))
            except OSError:
                pass

    verdict_mtimes: set[tuple[str, float]] = set()
    if prs_dir.exists():
        for path in prs_dir.glob("*/review-decision.json"):
            try:
                verdict_mtimes.add((path.parent.name, path.stat().st_mtime))
            except OSError:
                pass

    outcome_mtimes: set[tuple[str, float]] = set()
    if worktrees_dir is not None and worktrees_dir.exists():
        for path in worktrees_dir.glob(f"*/{WORKER_OUTCOME_FILENAME}"):
            try:
                outcome_mtimes.add((path.parent.name, path.stat().st_mtime))
            except OSError:
                pass

    live_count = 0
    if sessions_dir.exists():
        try:
            live_count = sum(
                1 for w in iter_workers(sessions_dir) if w.error is None and w.is_alive()
            )
        except Exception:
            live_count = 0

    return LocalSnapshot(
        live_count=live_count,
        sidecar_mtimes=frozenset(sidecar_mtimes),
        verdict_mtimes=frozenset(verdict_mtimes),
        outcome_mtimes=frozenset(outcome_mtimes),
    )


def has_delta(before: LocalSnapshot, after: LocalSnapshot) -> bool:
    return (
        before.live_count != after.live_count
        or before.sidecar_mtimes != after.sidecar_mtimes
        or before.verdict_mtimes != after.verdict_mtimes
        or before.outcome_mtimes != after.outcome_mtimes
    )


def should_exit(pass_result: CommandResult, live_count: int) -> bool:
    data = pass_result.data
    dispatch_data = data.get("dispatch", {})
    rework_data = data.get("dispatch_rework", {})
    dispatched = dispatch_data.get("selected_count", 0)
    rework = rework_data.get("selected_count", 0)
    merged = sum(1 for entry in data.get("merges", []) if entry.get("merged"))
    open_prs = data.get("open_tracked_prs", 0)
    if dispatch_data.get("deferred_reason") or rework_data.get("deferred_reason"):
        return False
    return live_count == 0 and dispatched == 0 and rework == 0 and merged == 0 and open_prs == 0


_SupervisorLock = ByteRangeFileLock


def try_acquire_supervisor_lock(lock_path: Path) -> _SupervisorLock | None:
    return try_acquire_byte_range_lock(lock_path)


_DEP_LOCK_FILES: frozenset[str] = frozenset({"pyproject.toml", "uv.lock"})

_ORCHESTRATOR_ROOT: Path = Path(__file__).resolve().parents[2]


def orchestrator_root() -> Path:
    return _ORCHESTRATOR_ROOT


def supervisor_runtime_paths(state_dir: str) -> RuntimePaths:
    return runtime_paths(orchestrator_root(), state_dir, check_phantom=False)


def read_head_sha(
    repo_root: Path,
    *,
    run_command: Callable[..., RunResult] = run_captured,
    timeout_seconds: int = 30,
) -> str | None:
    res = run_command(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_root,
        timeout_seconds=timeout_seconds,
    )
    if not res.ok:
        return None
    return res.stdout.strip() or None


@dataclass(frozen=True)
class SelfDeployResult:
    ok: bool
    pulled: bool
    changed: bool
    synced: bool
    head_changed: bool = False
    from_sha: str | None = None
    to_sha: str | None = None
    message: str = ""
    error: str | None = None
    venv_repaired: bool = False
    previewed: bool = False
    deferred: bool = False
    starved: bool = False

    @property
    def alertable(self) -> bool:
        return not self.ok and not self.previewed

    """True when this was a ``dry_run`` preview and nothing was touched.

    Callers print ``message`` on a notable outcome, and the existing conditions for
    "notable" are ``synced`` and ``venv_repaired`` -- both False for a preview. Without
    a flag of its own the preview would run silently, which is worse than useless: the
    operator would see no output and conclude the deploy step did nothing at all.
    """


def _is_venv(path: Path) -> bool:
    if not path.is_dir():
        return False
    return (
        (path / "pyvenv.cfg").is_file()
        or (path / "Lib" / "site-packages").is_dir()
        or (path / "lib").is_dir()
    )


def _find_venv_path(repo_root: Path) -> Path | None:
    repo_venv = (repo_root / ".venv").resolve()
    virtual_env = os.environ.get("VIRTUAL_ENV")
    if virtual_env:
        candidate = Path(virtual_env).resolve()
        if _is_venv(candidate) and contains(repo_root, candidate):
            return candidate
    if _is_venv(repo_venv):
        return repo_venv
    return None


def _repair_venv_pth(repo_root: Path, venv_path: Path) -> tuple[bool, str, list[str]]:
    site_packages = worktree._site_packages_dir(venv_path)
    if not site_packages:
        return False, "could not locate site-packages in shared venv", []
    roots = worktree._configured_editable_roots(repo_root)
    if not roots:
        return False, "could not derive configured editable roots from repo", []
    package_to_root: dict[str, Path] = {}
    for src_root, package_names in roots:
        for name in package_names:
            package_to_root[name] = src_root

    repaired_files: list[str] = []
    unrepairable: list[str] = []
    for pth in site_packages.glob("*.pth"):
        original = pth.read_text(encoding="utf-8")
        lines = original.splitlines()
        expected_root = worktree._match_pth_to_root(pth, package_to_root)
        poisoned = False
        for raw_line in lines:
            target = worktree._resolve_pth_line(site_packages, raw_line)
            if target == Path():
                continue
            if expected_root is not None:
                if contains(expected_root, target):
                    continue
                poisoned = True
                break
            if any(contains(root, target) for root, _ in roots):
                continue
            poisoned = True
            break
        if not poisoned:
            continue

        correct_root = expected_root
        if correct_root is None:
            unrepairable.append(pth.name)
            continue

        new_lines: list[str] = []
        changed = False
        for raw_line in lines:
            target = worktree._resolve_pth_line(site_packages, raw_line)
            if target != Path() and not contains(correct_root, target):
                new_lines.append(str(correct_root))
                changed = True
            else:
                new_lines.append(raw_line)
        if not changed:
            continue

        new_content = "\n".join(new_lines)
        if original.endswith("\n"):
            new_content += "\n"
        try:
            atomic_write.write_text_atomic(pth, new_content)
        except OSError as exc:
            return False, f"failed to rewrite {pth.name}: {exc}", repaired_files
        repaired_files.append(pth.name)

    if unrepairable:
        return (
            False,
            (
                "could not determine correct root for editable .pth: "
                + ", ".join(sorted(unrepairable))
            ),
            repaired_files,
        )
    if not repaired_files:
        return False, "editable .pth did not require rewriting", []
    return True, "rewrote editable .pth targets to configured checkouts", repaired_files


def _check_venv(repo_root: Path) -> SelfDeployResult:
    state_path = _self_deploy_state_path(repo_root)
    venv_path = _find_venv_path(repo_root)
    if venv_path is None:
        return SelfDeployResult(
            ok=True,
            pulled=False,
            changed=False,
            synced=False,
            message="no orchestrator venv found; pth check skipped",
        )

    venv_ok, venv_message = worktree.verify_shared_venv(repo_root, venv_path)
    if venv_ok:
        return SelfDeployResult(
            ok=True,
            pulled=False,
            changed=False,
            synced=False,
            message=venv_message,
        )

    logger.error("ORCHESTRATOR VENV PTH MISMATCH: %s", venv_message)
    log_event(
        state_path,
        "venv_pth_mismatch",
        {"venv_path": str(venv_path), "detail": venv_message},
    )

    repair_ok, repair_message, repaired_files = _repair_venv_pth(repo_root, venv_path)
    if not repair_ok:
        failed_payload: dict[str, Any] = {
            "venv_path": str(venv_path),
            "detail": repair_message,
        }
        if repaired_files:
            failed_payload["repaired_files"] = repaired_files
        log_event(state_path, "venv_pth_repair_failed", failed_payload)
        return SelfDeployResult(
            ok=False,
            pulled=False,
            changed=False,
            synced=False,
            error=f"venv pth repair failed: {repair_message}",
        )

    venv_ok, venv_message = worktree.verify_shared_venv(repo_root, venv_path)
    if not venv_ok:
        reverify_payload: dict[str, Any] = {
            "venv_path": str(venv_path),
            "detail": f"re-verification failed after repair: {venv_message}",
        }
        if repaired_files:
            reverify_payload["repaired_files"] = repaired_files
        log_event(state_path, "venv_pth_repair_failed", reverify_payload)
        return SelfDeployResult(
            ok=False,
            pulled=False,
            changed=False,
            synced=False,
            error=f"venv pth repair did not fix the mismatch: {venv_message}",
        )

    repaired_payload: dict[str, Any] = {
        "venv_path": str(venv_path),
        "detail": repair_message,
    }
    if repaired_files:
        repaired_payload["repaired_files"] = repaired_files
    log_event(state_path, "venv_pth_repaired", repaired_payload)
    return SelfDeployResult(
        ok=True,
        pulled=False,
        changed=False,
        synced=False,
        venv_repaired=True,
        message=f"venv editable target repaired: {venv_message}",
    )


def _log_self_deploy_git_retry(
    repo_root: Path,
    command: Sequence[str],
    outcome: RetryOutcome,
    *,
    site: str,
    cwd: Path,
) -> None:
    log_event(
        _self_deploy_state_path(repo_root),
        "git_network_retry",
        {
            "site": site,
            "cwd": str(cwd),
            "command": " ".join(command),
            "attempts": outcome.attempts,
            "ok": outcome.ok,
        },
    )


_command_failure_message = command_failure_message


def _self_deploy_preview(
    repo_root: Path,
    marker_path: Path,
    *,
    run_command: Callable[..., RunResult],
    timeout: int,
) -> SelfDeployResult:
    head_cmd = ["git", "rev-parse", "HEAD"]
    head_res = run_command(head_cmd, cwd=repo_root, timeout_seconds=timeout)
    if not head_res.ok:
        return SelfDeployResult(
            ok=False,
            pulled=False,
            changed=False,
            synced=False,
            error=_command_failure_message(head_cmd, head_res, "failed to read HEAD"),
            previewed=True,
        )
    head_sha = head_res.stdout.strip()

    target_cmd = ["git", "rev-parse", "origin/main"]
    target_res = run_command(target_cmd, cwd=repo_root, timeout_seconds=timeout)
    if not target_res.ok:
        return SelfDeployResult(
            ok=False,
            pulled=False,
            changed=False,
            synced=False,
            from_sha=head_sha,
            error=_command_failure_message(target_cmd, target_res, "failed to read origin/main"),
            previewed=True,
        )
    target_sha = target_res.stdout.strip()

    notes: list[str] = []
    if head_sha == target_sha:
        notes.append("no fast-forward pending (HEAD is at last-known origin/main)")
    elif _is_ancestor(repo_root, target_sha, "HEAD", run_command=run_command, timeout=timeout):
        notes.append("no fast-forward pending (HEAD already contains origin/main)")
    else:
        notes.append(f"would fast-forward {head_sha[:12]}..{target_sha[:12]}")
        diff_res = run_command(
            ["git", "diff", "--name-only", f"{head_sha}..{target_sha}"],
            cwd=repo_root,
            timeout_seconds=timeout,
        )
        if not diff_res.ok:
            notes.append("could not diff for dependency changes")
        elif {
            line.strip() for line in diff_res.stdout.splitlines() if line.strip()
        } & _DEP_LOCK_FILES:
            notes.append("would run `uv sync` (dependency files change)")

    if marker_path.exists():
        notes.append("a pending-sync marker exists, so a deferred `uv sync` would be retried")

    return SelfDeployResult(
        ok=True,
        pulled=False,
        changed=False,
        synced=False,
        from_sha=head_sha,
        to_sha=target_sha,
        message="dry run, nothing touched: " + "; ".join(notes),
        previewed=True,
    )


DEFAULT_SELF_DEPLOY_FAILURE_ALARM = 3


def _self_deploy_state_path(repo_root: Path) -> Path:
    return layout.state_file_path(layout.default_state_root(repo_root))


def _self_deploy_failure_counter_path(repo_root: Path) -> Path:
    return layout.self_deploy_failure_state_path(layout.default_state_root(repo_root))


def _self_deploy_event_kind(result: SelfDeployResult) -> str:
    if not result.ok:
        return "self_deploy_failed"
    if result.changed or result.venv_repaired:
        return "self_deploy_succeeded"
    return "self_deploy_skipped"


def _log_self_deploy_outcome(repo_root: Path, result: SelfDeployResult) -> None:
    log_event(
        _self_deploy_state_path(repo_root),
        _self_deploy_event_kind(result),
        {
            "ok": result.ok,
            "from_sha": result.from_sha,
            "to_sha": result.to_sha,
            "changed": result.changed,
            "synced": result.synced,
            "deferred": result.deferred,
            "starved": result.starved,
            "venv_repaired": result.venv_repaired,
            "message": result.message,
            "error": result.error,
        },
    )


def _read_failure_streak(path: Path) -> int:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0
    count = data.get("consecutive_failures", 0)
    return count if isinstance(count, int) else 0


def _write_failure_streak(path: Path, count: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write.write_json_atomic(path, {"consecutive_failures": count})


def _record_self_deploy_failure_streak(
    repo_root: Path, result: SelfDeployResult, *, threshold: int
) -> None:
    counter_path = _self_deploy_failure_counter_path(repo_root)
    counter_path.parent.mkdir(parents=True, exist_ok=True)
    with state_lock(counter_path):
        count = _read_failure_streak(counter_path)
        if result.deferred:
            return
        if result.ok:
            if count:
                _write_failure_streak(counter_path, 0)
            return
        count += 1
        _write_failure_streak(counter_path, count)
        if threshold > 0 and count == threshold:
            log_event(
                _self_deploy_state_path(repo_root),
                "self_deploy_alarm",
                {
                    "consecutive_failures": count,
                    "threshold": threshold,
                    "error": result.error,
                },
            )


DEFAULT_ZERO_PASS_ALARM = 3


def _zero_pass_streak_counter_path(repo_root: Path) -> Path:
    return layout.zero_pass_streak_state_path(layout.default_state_root(repo_root))


def _read_zero_pass_streak(path: Path) -> int:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0
    count = data.get("consecutive_zero_pass_cycles", 0)
    return count if isinstance(count, int) else 0


def _write_zero_pass_streak(path: Path, count: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write.write_json_atomic(path, {"consecutive_zero_pass_cycles": count})


def record_zero_pass_streak(
    repo_root: Path,
    *,
    repo_passes: int,
    repos_configured: bool,
    threshold: int = DEFAULT_ZERO_PASS_ALARM,
) -> None:
    if not repos_configured:
        return
    counter_path = _zero_pass_streak_counter_path(repo_root)
    counter_path.parent.mkdir(parents=True, exist_ok=True)
    with state_lock(counter_path):
        count = _read_zero_pass_streak(counter_path)
        if repo_passes > 0:
            if count:
                _write_zero_pass_streak(counter_path, 0)
            return
        count += 1
        _write_zero_pass_streak(counter_path, count)
        if threshold > 0 and count == threshold:
            log_event(
                _self_deploy_state_path(repo_root),
                "supervisor_zero_pass_alarm",
                {
                    "consecutive_zero_pass_cycles": count,
                    "threshold": threshold,
                },
            )


def self_deploy(
    repo_root: Path,
    *,
    state_root: Path | None = None,
    fleet_dir_override: str | None = None,
    run_command: Callable[..., RunResult] = run_captured,
    pull_timeout: int = 60,
    sync_timeout: int = 300,
    dry_run: bool = False,
    failure_alarm_threshold: int = DEFAULT_SELF_DEPLOY_FAILURE_ALARM,
    pull_ci_fleet: bool = False,
    starvation_seconds: int = DEFAULT_SYNC_STARVATION_SECONDS,
) -> SelfDeployResult:
    marker_path = _pending_sync_marker_path(
        state_root if state_root is not None else layout.default_state_root(repo_root)
    )
    if dry_run:
        return _self_deploy_preview(
            repo_root, marker_path, run_command=run_command, timeout=pull_timeout
        )
    result = _self_deploy_attempt(
        repo_root,
        marker_path,
        fleet_dir_override=fleet_dir_override,
        run_command=run_command,
        pull_timeout=pull_timeout,
        sync_timeout=sync_timeout,
        pull_ci_fleet=pull_ci_fleet,
        starvation_seconds=starvation_seconds,
    )
    _log_self_deploy_outcome(repo_root, result)
    _record_self_deploy_failure_streak(repo_root, result, threshold=failure_alarm_threshold)
    return result


_BLOCKER_NAMES_IN_MESSAGE = 10


def _format_blocker_names(paths: tuple[str, ...]) -> str:
    if len(paths) <= _BLOCKER_NAMES_IN_MESSAGE:
        return ", ".join(paths)
    shown = ", ".join(paths[:_BLOCKER_NAMES_IN_MESSAGE])
    return f"{shown}, +{len(paths) - _BLOCKER_NAMES_IN_MESSAGE} more"


@dataclass(frozen=True)
class PullBlockerRepair:
    cleared: tuple[str, ...] = ()
    retained: tuple[str, ...] = ()

    @property
    def acted(self) -> bool:
        return bool(self.cleared)

    def describe(self) -> str:
        parts: list[str] = []
        if self.cleared:
            names = _format_blocker_names(self.cleared)
            parts.append(f"auto-cleared {len(self.cleared)} lossless blocker(s) [{names}]")
        if self.retained:
            names = _format_blocker_names(self.retained)
            parts.append(f"{len(self.retained)} blocker(s) still need a human [{names}]")
        return "; ".join(parts)


def _repairable_blocker_path(repo_root: Path, path: str) -> bool:
    if PurePosixPath(path).parts[:1] == (".venv",):
        return False
    return contains(repo_root, repo_root / path)


def _repair_lossless_pull_blockers(
    repo_root: Path,
    *,
    run_command: Callable[..., RunResult],
    timeout: int,
) -> PullBlockerRepair:
    def run_git(argv: list[str]) -> RunResult:
        return run_command(argv, cwd=repo_root, timeout_seconds=timeout)

    head_res = run_git(["git", "rev-parse", "HEAD"])
    target_res = run_git(["git", "rev-parse", "origin/main"])
    if not head_res.ok or not target_res.ok:
        return PullBlockerRepair()
    head_sha = head_res.stdout.strip()
    ref = target_res.stdout.strip()
    if not head_sha or not ref or head_sha == ref:
        return PullBlockerRepair()
    if not run_git(["git", "merge-base", "--is-ancestor", head_sha, ref]).ok:
        return PullBlockerRepair()

    untracked = git_pull_blockers.untracked_paths_shadowing_ref(run_git, ref)
    modified = git_pull_blockers.modified_paths_overwritten_by_ref(run_git, ref)
    if not untracked and not modified:
        return PullBlockerRepair()

    def is_lossless(path: str) -> bool:
        if not _repairable_blocker_path(repo_root, path):
            return False
        incoming = run_git(["git", "rev-parse", f"{ref}:{path}"])
        if not incoming.ok:
            return False
        local = run_git(["git", "hash-object", "--", path])
        if not local.ok:
            return False
        local_sha = local.stdout.strip()
        return bool(local_sha) and local_sha == incoming.stdout.strip()

    def nothing_staged(path: str) -> bool:
        return run_git(["git", "diff", "--cached", "--quiet", "HEAD", "--", path]).ok

    lossless_modified = tuple(
        path for path in modified if is_lossless(path) and nothing_staged(path)
    )
    lossless_untracked = tuple(path for path in untracked if is_lossless(path))
    retained = set(untracked) | set(modified)
    retained -= set(lossless_modified) | set(lossless_untracked)

    cleared: list[str] = []
    if lossless_modified:
        checkout = run_git(["git", "checkout", "HEAD", "--", *lossless_modified])
        if checkout.ok:
            cleared.extend(lossless_modified)
        else:
            retained |= set(lossless_modified)
    for path in lossless_untracked:
        try:
            (repo_root / path).unlink()
        except OSError:
            retained.add(path)
        else:
            cleared.append(path)

    return PullBlockerRepair(cleared=tuple(sorted(cleared)), retained=tuple(sorted(retained)))


def _pull_ci_fleet_sibling(
    repo_root: Path,
    *,
    run_command: Callable[..., RunResult],
    timeout: int,
) -> None:
    payload: dict[str, object] = {"ok": False}
    try:
        from .ci_fleet_anchor import declared_ci_fleet_sibling_root

        sibling = declared_ci_fleet_sibling_root()
        if sibling is None:
            payload["skipped_reason"] = "no declared ci-fleet path source to pull"
        else:
            branch_res = run_command(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=sibling, timeout_seconds=timeout
            )
            status_res = run_command(
                ["git", "status", "--porcelain"], cwd=sibling, timeout_seconds=timeout
            )
            payload["sibling"] = str(sibling)
            if not branch_res.ok or not status_res.ok:
                payload["skipped_reason"] = (
                    f"could not inspect sibling: {branch_res.error or status_res.error}"
                )
            elif branch_res.stdout.strip() != "main":
                payload["skipped_reason"] = (
                    f"sibling on branch {branch_res.stdout.strip()!r}, not main"
                )
            elif status_res.stdout.strip():
                payload["skipped_reason"] = "sibling tree is dirty"
            else:
                before = run_command(
                    ["git", "rev-parse", "HEAD"], cwd=sibling, timeout_seconds=timeout
                )
                sibling_pull_cmd = ["git", "pull", "--ff-only", "origin", "main"]
                pull_res = run_git_with_retry(
                    sibling_pull_cmd,
                    cwd=sibling,
                    timeout_seconds=timeout,
                    run_command=run_command,
                    on_retry=lambda outcome: _log_self_deploy_git_retry(
                        repo_root,
                        sibling_pull_cmd,
                        outcome,
                        site="ci_fleet_sibling_pull",
                        cwd=sibling,
                    ),
                )
                after = run_command(
                    ["git", "rev-parse", "HEAD"], cwd=sibling, timeout_seconds=timeout
                )
                payload["from_sha"] = before.stdout.strip() if before.ok else None
                payload["to_sha"] = after.stdout.strip() if after.ok else None
                if pull_res.ok:
                    payload["ok"] = True
                    payload["changed"] = (
                        before.ok and after.ok and before.stdout.strip() != after.stdout.strip()
                    )
                else:
                    payload["error"] = _command_failure_message(
                        sibling_pull_cmd,
                        pull_res,
                        "ci-fleet sibling pull failed",
                    )
    except Exception as exc:  # noqa: BLE001 -- must never fail the deploy that succeeded
        payload["error"] = f"{type(exc).__name__}: {exc}"
    if not payload["ok"]:
        logger.warning("ci-fleet sibling pull did not run: %s", payload)
    log_event(_self_deploy_state_path(repo_root), "self_deploy_ci_fleet_pull", payload)


def _is_ancestor(
    repo_root: Path,
    ancestor_sha: str,
    descendant: str,
    *,
    run_command: Callable[..., RunResult],
    timeout: int,
) -> bool:
    return run_command(
        ["git", "merge-base", "--is-ancestor", ancestor_sha, descendant],
        cwd=repo_root,
        timeout_seconds=timeout,
    ).ok


def _merge_ff_only(
    repo_root: Path,
    *,
    run_command: Callable[..., RunResult],
    timeout: int,
) -> str | None:
    merge_cmd = ["git", "merge", "--ff-only", "origin/main"]
    merge_res = run_command(merge_cmd, cwd=repo_root, timeout_seconds=timeout)
    if merge_res.ok:
        return None

    repair = _repair_lossless_pull_blockers(repo_root, run_command=run_command, timeout=timeout)
    if repair.acted:
        merge_res = run_command(merge_cmd, cwd=repo_root, timeout_seconds=timeout)
        log_event(
            _self_deploy_state_path(repo_root),
            "self_deploy_blockers_cleared",
            {
                "cleared": list(repair.cleared),
                "retained": list(repair.retained),
                "merge_ok_after_retry": merge_res.ok,
            },
        )
    if merge_res.ok:
        return None
    detail = repair.describe()
    return _command_failure_message(merge_cmd, merge_res, "merge failed") + (
        f" -- {detail}" if detail else ""
    )


def _self_deploy_attempt(
    repo_root: Path,
    marker_path: Path,
    *,
    fleet_dir_override: str | None,
    run_command: Callable[..., RunResult],
    pull_timeout: int,
    sync_timeout: int,
    pull_ci_fleet: bool = False,
    starvation_seconds: int,
) -> SelfDeployResult:
    try:
        venv_check = _check_venv(repo_root)
        if not venv_check.ok:
            return venv_check
        venv_repaired = venv_check.venv_repaired

        before_cmd = ["git", "rev-parse", "HEAD"]
        before_res = run_command(before_cmd, cwd=repo_root, timeout_seconds=pull_timeout)
        if not before_res.ok:
            return SelfDeployResult(
                ok=False,
                pulled=False,
                changed=False,
                synced=False,
                venv_repaired=venv_repaired,
                error=_command_failure_message(before_cmd, before_res, "failed to read HEAD"),
            )
        before_sha = before_res.stdout.strip()

        fetch_cmd = ["git", "fetch", "origin", "main"]
        fetch_res = run_git_with_retry(
            fetch_cmd,
            cwd=repo_root,
            timeout_seconds=pull_timeout,
            run_command=run_command,
            on_retry=lambda outcome: _log_self_deploy_git_retry(
                repo_root, fetch_cmd, outcome, site="self_deploy_fetch", cwd=repo_root
            ),
        )
        if not fetch_res.ok:
            return SelfDeployResult(
                ok=False,
                pulled=False,
                changed=False,
                synced=False,
                from_sha=before_sha,
                venv_repaired=venv_repaired,
                error=_command_failure_message(fetch_cmd, fetch_res, "fetch failed"),
            )

        target_cmd = ["git", "rev-parse", "origin/main"]
        target_res = run_command(target_cmd, cwd=repo_root, timeout_seconds=pull_timeout)
        if not target_res.ok:
            return SelfDeployResult(
                ok=False,
                pulled=True,
                changed=False,
                synced=False,
                from_sha=before_sha,
                venv_repaired=venv_repaired,
                error=_command_failure_message(
                    target_cmd, target_res, "failed to read origin/main"
                ),
            )
        target_sha = target_res.stdout.strip()

        if pull_ci_fleet:
            _pull_ci_fleet_sibling(repo_root, run_command=run_command, timeout=pull_timeout)

        marker = _read_marker(marker_path) if marker_path.exists() else None
        marker_from = marker.get("from_sha") if marker else None

        pending_ff = before_sha != target_sha
        if pending_ff and _is_ancestor(
            repo_root, target_sha, "HEAD", run_command=run_command, timeout=pull_timeout
        ):
            pending_ff = False
        changed = pending_ff or marker is not None

        if not pending_ff and not marker:
            return SelfDeployResult(
                ok=True,
                pulled=True,
                changed=False,
                synced=False,
                head_changed=False,
                from_sha=before_sha,
                to_sha=target_sha,
                venv_repaired=venv_repaired,
                message="already up to date",
            )

        changed_files: set[str] = set()
        if pending_ff:
            diff_cmd = ["git", "diff", "--name-only", f"{before_sha}..{target_sha}"]
            diff_res = run_command(diff_cmd, cwd=repo_root, timeout_seconds=pull_timeout)
            if not diff_res.ok:
                return SelfDeployResult(
                    ok=False,
                    pulled=True,
                    changed=changed,
                    synced=False,
                    head_changed=False,
                    from_sha=before_sha,
                    to_sha=target_sha,
                    venv_repaired=venv_repaired,
                    error=_command_failure_message(diff_cmd, diff_res, "diff failed"),
                )
            changed_files = {line.strip() for line in diff_res.stdout.splitlines() if line.strip()}

        dep_pending = bool(changed_files & _DEP_LOCK_FILES) or bool(marker)
        from_sha = marker_from or before_sha
        to_sha = target_sha

        if dep_pending:
            live_count, _ = _host.current().sessions.fleet_live_workers(fleet_dir_override)
            if live_count > 0:
                deferral = record_sync_deferral(
                    marker_path,
                    marker,
                    from_sha=from_sha,
                    to_sha=to_sha,
                    live_count=live_count,
                    starvation_seconds=starvation_seconds,
                    state_path=_self_deploy_state_path(repo_root),
                )
                starved = deferral.starved
                runner_word = "runner" if live_count == 1 else "runners"
                if marker is not None:
                    starved_note = (
                        f"; starved {int(deferral.marker_age_seconds or 0)}s >= "
                        f"{starvation_seconds}s bound -- new dispatch suppressed "
                        "until drained"
                        if starved
                        else ""
                    )
                    print(
                        f"WARNING: pending dependency sync still deferred: {live_count} "
                        f"{runner_word} active (marker {from_sha}..{to_sha}){starved_note}",
                        flush=True,
                    )
                return SelfDeployResult(
                    ok=True,
                    pulled=True,
                    changed=changed,
                    synced=False,
                    head_changed=False,
                    from_sha=from_sha,
                    to_sha=to_sha,
                    venv_repaired=venv_repaired,
                    message=f"sync deferred: {live_count} {runner_word} active",
                    deferred=True,
                    starved=starved,
                )

        head_changed = False
        if pending_ff:
            merge_error = _merge_ff_only(repo_root, run_command=run_command, timeout=pull_timeout)
            if merge_error is not None:
                return SelfDeployResult(
                    ok=False,
                    pulled=True,
                    changed=changed,
                    synced=False,
                    head_changed=False,
                    from_sha=from_sha,
                    to_sha=to_sha,
                    venv_repaired=venv_repaired,
                    error=merge_error,
                )
            head_changed = True

        if not dep_pending:
            return SelfDeployResult(
                ok=True,
                pulled=True,
                changed=changed,
                synced=False,
                head_changed=head_changed,
                from_sha=before_sha,
                to_sha=target_sha,
                venv_repaired=venv_repaired,
                message=f"code-only update: {target_sha}",
            )

        _write_marker(marker_path, from_sha, to_sha)
        sync_cmd = ["uv", "sync", "--locked", "--inexact"]
        sync_res = run_command(sync_cmd, cwd=repo_root, timeout_seconds=sync_timeout)
        if not sync_res.ok:
            return SelfDeployResult(
                ok=False,
                pulled=True,
                changed=changed,
                synced=False,
                head_changed=head_changed,
                from_sha=from_sha,
                to_sha=to_sha,
                venv_repaired=venv_repaired,
                error=_command_failure_message(sync_cmd, sync_res, "uv sync failed"),
            )

        _clear_marker(marker_path)
        return SelfDeployResult(
            ok=True,
            pulled=True,
            changed=changed,
            synced=True,
            head_changed=head_changed,
            from_sha=from_sha,
            to_sha=to_sha,
            venv_repaired=venv_repaired,
            message=f"updated and synced: {to_sha}",
        )
    except Exception as exc:
        return SelfDeployResult(
            ok=False,
            pulled=False,
            changed=False,
            synced=False,
            venv_repaired=False,
            error=f"self_deploy crashed: {exc}",
        )


def run_supervised(
    app: OrchestratorApp,
    *,
    limit: int | None = None,
    merge: bool | None = None,
    poll_interval_override: int | None = None,
    max_runtime_override: int | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    max_passes: int | None = None,
) -> CommandResult:
    from .venv_anchor import verify_interpreter_anchored_editables

    anchor = verify_interpreter_anchored_editables()
    if not anchor.ok:
        logger.error("VENV EDITABLE ANCHOR VIOLATION: %s", anchor.detail)
        log_event(
            app.paths.state_file,
            "venv_editable_anchor_violation",
            {"detail": anchor.detail},
        )
        return CommandResult(False, f"refusing to supervise: {anchor.detail}", {})
    logger.info("Venv editable anchor: %s", anchor.detail)

    from .ci_fleet_anchor import ci_fleet_provenance_payload, ci_fleet_provenance_snapshot

    provenance = ci_fleet_provenance_snapshot()
    log_event(
        app.paths.state_file,
        "ci_fleet_provenance",
        ci_fleet_provenance_payload(provenance),
    )

    lock_path = layout.supervisor_lock_path(app.paths.root)
    lock = try_acquire_supervisor_lock(lock_path)
    if lock is None:
        return CommandResult(
            False,
            "supervisor already running (supervisor.lock held)",
            {},
        )

    ensure = getattr(app, "ensure_labels", None)
    if callable(ensure):
        try:
            ensure()
        except Exception as exc:  # noqa: BLE001 — never block supervisor startup
            logger.warning("startup label ensure failed: %s", exc)

    overrides: dict[str, int] = {}
    if poll_interval_override is not None:
        overrides["poll_interval_seconds"] = poll_interval_override
    if max_runtime_override is not None:
        overrides["max_runtime_minutes"] = max_runtime_override
    cfg = dataclasses.replace(app.config.supervisor, **overrides)

    poll_interval = cfg.poll_interval_seconds
    max_runtime_minutes = cfg.max_runtime_minutes
    full_pass_interval = cfg.full_pass_interval_seconds
    active_cooldown = cfg.active_cooldown_seconds

    sessions_dir = app.layout.sessions_dir
    prs_dir = app.paths.prs
    worktrees_dir = app.layout.worktrees

    pass_number = 0
    total_dispatched = 0
    total_merged = 0
    start_time = clock()
    last_full_pass_at = start_time - full_pass_interval

    snapshot = take_snapshot(sessions_dir, prs_dir, worktrees_dir)

    try:
        while True:
            now = clock()

            if max_runtime_minutes is not None and max_runtime_minutes > 0:
                elapsed_minutes = (now - start_time) / 60.0
                if elapsed_minutes >= max_runtime_minutes:
                    break

            if max_passes is not None and pass_number >= max_passes:
                break

            new_snapshot = take_snapshot(sessions_dir, prs_dir, worktrees_dir)
            fallback_due = (now - last_full_pass_at) >= full_pass_interval
            run_pass = has_delta(snapshot, new_snapshot) or fallback_due

            if run_pass:
                pass_number += 1
                last_full_pass_at = now

                pass_result = app.loop(limit, merge=merge)

                snapshot = take_snapshot(sessions_dir, prs_dir, worktrees_dir)
                live_count = snapshot.live_count

                data = pass_result.data
                dispatched = data.get("dispatch", {}).get("selected_count", 0) + data.get(
                    "dispatch_rework", {}
                ).get("selected_count", 0)
                merges = data.get("merges", [])
                merge_attempts = len(merges)
                merged = sum(1 for entry in merges if entry.get("merged"))
                total_dispatched += dispatched
                total_merged += merged

                now_str = datetime.datetime.now().strftime("%H:%M:%S")
                errors_count = len(data.get("errors", []))
                warnings_count = len(data.get("warnings", []))
                open_prs = data.get("open_tracked_prs", 0)
                fresh = data.get("dispatch", {}).get("selected_count", 0)
                rework = data.get("dispatch_rework", {}).get("selected_count", 0)
                reviewed = len(data.get("reviews", []))
                skipped = data.get("skipped_reviews", 0)
                merged_str = (
                    f"{merged}/{merge_attempts}" if merge_attempts > merged else str(merged)
                )
                summary_live_count = live_count
                for source in (data.get("dispatch", {}), data.get("dispatch_rework", {}), data):
                    for key in ("fleet_live_session_count", "live_session_count"):
                        if key in source:
                            summary_live_count = source[key]
                            break
                    else:
                        continue
                    break
                print(
                    f"[{now_str}] pass {pass_number}: dispatched {fresh}+{rework},"
                    f" merged {merged_str}, reviewed {reviewed}(+{skipped} skipped),"
                    f" live ~{summary_live_count}, prs-open {open_prs},"
                    f" errors {errors_count}, warnings {warnings_count}",
                    flush=True,
                )

                if should_exit(pass_result, live_count):
                    break

                active = dispatched > 0 or merged > 0
                sleep(active_cooldown if active else float(poll_interval))
            else:
                snapshot = new_snapshot
                sleep(float(poll_interval))

    except KeyboardInterrupt:
        pass

    except Exception as exc:
        elapsed_s = clock() - start_time
        return CommandResult(
            False,
            f"supervisor aborted on pass {pass_number}: {exc}",
            {
                "passes": pass_number,
                "total_dispatched": total_dispatched,
                "total_merged": total_merged,
                "elapsed_seconds": elapsed_s,
            },
        )

    finally:
        lock.release()

    elapsed_s = clock() - start_time
    elapsed_str = str(datetime.timedelta(seconds=int(elapsed_s)))
    return CommandResult(
        True,
        f"supervised loop complete: {pass_number} pass(es) in {elapsed_str},"
        f" dispatched {total_dispatched}, merged {total_merged}",
        {
            "passes": pass_number,
            "total_dispatched": total_dispatched,
            "total_merged": total_merged,
            "elapsed_seconds": elapsed_s,
        },
    )

from __future__ import annotations

import shutil
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TextIO

import charlie_work

from . import layout
from .config import PreflightConfig
from .instrumentation import log_event
from .subprocess_runner import command_failure_message, run_captured

UTC = timezone.utc

DiskUsageFn = Callable[[str], object]
StatFn = Callable[[Path], object]

_GIT_CONFIG_TIMEOUT_SECONDS = 10


@dataclass(frozen=True)
class PreflightCheck:
    name: str
    ok: bool
    detail: str
    fatal: bool


@dataclass(frozen=True)
class PreflightResult:
    checks: tuple[PreflightCheck, ...]

    @property
    def ok(self) -> bool:
        return not any(check.fatal and not check.ok for check in self.checks)

    @property
    def fatal_failures(self) -> tuple[PreflightCheck, ...]:
        return tuple(check for check in self.checks if check.fatal and not check.ok)

    @property
    def non_fatal_failures(self) -> tuple[PreflightCheck, ...]:
        return tuple(check for check in self.checks if not check.fatal and not check.ok)


@dataclass(frozen=True)
class PreflightPaths:
    repo_root: Path
    state_dir: Path
    expected_venv_dir: Path | None = None
    orchestrator_root: Path | None = None

    @property
    def package_root(self) -> Path:
        return self.orchestrator_root if self.orchestrator_root is not None else self.repo_root

    @property
    def venv_dir(self) -> Path:
        if self.expected_venv_dir is not None:
            return self.expected_venv_dir
        return self.package_root / ".venv"


def _drive_anchor(path: Path) -> str:
    anchor = path.anchor
    return anchor if anchor else str(path)


def _check_disk_floor(
    paths: PreflightPaths,
    cfg: PreflightConfig,
    disk_usage: DiskUsageFn,
) -> PreflightCheck:
    name = "disk_floor"
    floor_bytes = cfg.disk_floor_gb * (1024**3)

    anchors: dict[str, list[str]] = {}
    for label, raw in (("repo_root", paths.repo_root), ("state_dir", paths.state_dir)):
        try:
            resolved = Path(raw).resolve()
        except OSError:
            resolved = Path(raw)
        anchor = _drive_anchor(resolved)
        anchors.setdefault(anchor, []).append(label)

    worst_anchor: str | None = None
    worst_free: int | None = None
    errors: list[str] = []
    for anchor in anchors:
        try:
            usage = disk_usage(anchor)
        except OSError as exc:
            errors.append(f"{anchor}: {exc}")
            continue
        free = int(usage.free)  # type: ignore[attr-defined]
        if worst_free is None or free < worst_free:
            worst_free = free
            worst_anchor = anchor

    if worst_free is None:
        detail = f"disk_usage failed for every anchor: {'; '.join(errors)}"
        return PreflightCheck(name, ok=False, detail=detail, fatal=cfg.disk_floor_fatal)

    ok = worst_free >= floor_bytes
    labels = ", ".join(sorted({lbl for lbls in anchors.values() for lbl in lbls}))
    detail = (
        f"{worst_free / (1024**3):.2f} GB free on {worst_anchor!r} "
        f"(floor {cfg.disk_floor_gb} GB; covers: {labels})"
    )
    if errors:
        detail += f"; probe errors ignored (other anchor had a value): {'; '.join(errors)}"
    return PreflightCheck(name, ok=ok, detail=detail, fatal=cfg.disk_floor_fatal)


def _check_clock_sanity(
    paths: PreflightPaths,
    cfg: PreflightConfig,
    now: datetime,
    stat_fn: StatFn,
) -> PreflightCheck:
    name = "clock_sanity"
    state_file = paths.state_dir / layout.STATE_FILENAME
    try:
        stat_result = stat_fn(state_file)
    except OSError as exc:
        return PreflightCheck(
            name,
            ok=True,
            detail=f"state file not found ({state_file}): {exc}; clock check skipped",
            fatal=cfg.clock_sanity_fatal,
        )

    mtime = datetime.fromtimestamp(stat_result.st_mtime, tz=UTC)  # type: ignore[attr-defined]
    age_seconds = (now - mtime).total_seconds()
    max_age_seconds = cfg.clock_max_skew_hours * 3600

    ok = 0 <= age_seconds <= max_age_seconds
    detail = (
        f"state.json age {age_seconds:.1f}s relative to now={now.isoformat()} "
        f"(bounds: 0s..{max_age_seconds:.0f}s / {cfg.clock_max_skew_hours}h)"
    )
    return PreflightCheck(name, ok=ok, detail=detail, fatal=cfg.clock_sanity_fatal)


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        return path.is_relative_to(root)
    except AttributeError:  # pragma: no cover -- Path.is_relative_to is 3.9+
        try:
            path.relative_to(root)
            return True
        except ValueError:
            return False


def _check_venv_identity(
    paths: PreflightPaths,
    cfg: PreflightConfig,
    *,
    sys_executable: str,
    package_file: str,
) -> PreflightCheck:
    name = "venv_identity"
    expected_venv = paths.venv_dir.resolve()
    expected_repo_root = paths.package_root.resolve()
    raw_exec = Path(sys_executable)
    exec_path = raw_exec.parent.resolve() / raw_exec.name
    pkg_path = Path(package_file).resolve()

    exec_ok = _is_relative_to(exec_path, expected_venv)
    pkg_ok = _is_relative_to(pkg_path, expected_repo_root)
    ok = exec_ok and pkg_ok
    detail = (
        f"sys.executable={exec_path} expected under {expected_venv} (ok={exec_ok}); "
        f"charlie_work.__file__={pkg_path} expected under {expected_repo_root} (ok={pkg_ok})"
    )
    return PreflightCheck(name, ok=ok, detail=detail, fatal=cfg.venv_identity_fatal)


def _check_config_freshness(
    config_sources: Sequence[str],
    known_mtimes: dict[str, float],
    cfg: PreflightConfig,
    stat_fn: StatFn,
) -> PreflightCheck:
    name = "config_freshness"
    if not config_sources:
        return PreflightCheck(
            name,
            ok=True,
            detail="no config file sources recorded; nothing to check",
            fatal=cfg.config_freshness_fatal,
        )

    changed: list[str] = []
    for source in config_sources:
        path = Path(source)
        try:
            current_mtime = stat_fn(path).st_mtime  # type: ignore[attr-defined]
        except OSError:
            continue
        previous_mtime = known_mtimes.get(source)
        if previous_mtime is not None and current_mtime != previous_mtime:
            changed.append(f"{source}: mtime {previous_mtime} -> {current_mtime}")
        known_mtimes[source] = current_mtime

    if changed:
        return PreflightCheck(
            name, ok=False, detail="; ".join(changed), fatal=cfg.config_freshness_fatal
        )
    return PreflightCheck(
        name,
        ok=True,
        detail="config file mtimes unchanged since last check",
        fatal=cfg.config_freshness_fatal,
    )


@dataclass(frozen=True)
class GitIdentityProbe:
    local_email: str | None = None
    local_name: str | None = None
    global_email: str | None = None
    global_name: str | None = None
    error: str | None = None


GitIdentityProbeFn = Callable[[Path], "GitIdentityProbe"]


def _git_config_scope_get(repo_root: Path, scope: str, key: str) -> tuple[str | None, str | None]:
    command = ["git", "config", scope, "--get", key]
    result = run_captured(command, cwd=repo_root, timeout_seconds=_GIT_CONFIG_TIMEOUT_SECONDS)
    if result.returncode == 0:
        value = result.stdout.strip()
        return (value or None), None
    if result.returncode == 1:
        return None, None
    return None, command_failure_message(command, result, "git config read failed")


def _default_git_identity_probe(repo_root: Path) -> GitIdentityProbe:
    values: dict[str, str | None] = {}
    for field_name, scope, key in (
        ("local_email", "--local", "user.email"),
        ("local_name", "--local", "user.name"),
        ("global_email", "--global", "user.email"),
        ("global_name", "--global", "user.name"),
    ):
        value, error = _git_config_scope_get(repo_root, scope, key)
        if error is not None:
            return GitIdentityProbe(error=error)
        values[field_name] = value
    return GitIdentityProbe(**values)  # type: ignore[arg-type]


def _check_git_identity(
    paths: PreflightPaths,
    cfg: PreflightConfig,
    git_identity_probe: GitIdentityProbeFn,
) -> PreflightCheck:
    name = "git_identity"
    probe = git_identity_probe(paths.repo_root)
    if probe.error is not None:
        return PreflightCheck(
            name,
            ok=True,
            detail=f"git identity probe failed; check skipped: {probe.error}",
            fatal=cfg.git_identity_fatal,
        )

    mismatches: list[str] = []
    for key, local, global_value in (
        ("user.email", probe.local_email, probe.global_email),
        ("user.name", probe.local_name, probe.global_name),
    ):
        if local is None:
            continue
        if local != global_value:
            shown_global = global_value if global_value is not None else "<unset>"
            mismatches.append(f"{key}: local {local!r} vs global {shown_global!r}")
    if mismatches:
        return PreflightCheck(
            name,
            ok=False,
            detail=(
                f"{paths.repo_root} has a repo-local git identity override "
                f"({'; '.join(mismatches)}) — worker and salvage commits in "
                "every worktree of this checkout carry the local value, not "
                "the operator's identity. Unset the override (git config "
                "--local --unset <key>) or pin it deliberately via "
                "runtime.preflight.git_identity_fatal: false"
            ),
            fatal=cfg.git_identity_fatal,
        )

    if probe.local_email is not None or probe.local_name is not None:
        detail = "repo-local user.email/user.name match the global identity"
    else:
        detail = "no repo-local user.email/user.name override"
    return PreflightCheck(name, ok=True, detail=detail, fatal=cfg.git_identity_fatal)


def run_preflight(
    paths: PreflightPaths,
    config: PreflightConfig,
    *,
    now: datetime | None = None,
    disk_usage: DiskUsageFn = shutil.disk_usage,
    stat_fn: StatFn = lambda p: Path(p).stat(),
    sys_executable: str | None = None,
    package_file: str | None = None,
    config_sources: Sequence[str] = (),
    known_config_mtimes: dict[str, float] | None = None,
    git_identity_probe: GitIdentityProbeFn = _default_git_identity_probe,
) -> PreflightResult:
    if now is None:
        now = datetime.now(UTC)
    if sys_executable is None:
        sys_executable = sys.executable
    if package_file is None:
        package_file = charlie_work.__file__
    if known_config_mtimes is None:
        known_config_mtimes = {}

    checks = (
        _check_disk_floor(paths, config, disk_usage),
        _check_clock_sanity(paths, config, now, stat_fn),
        _check_venv_identity(
            paths, config, sys_executable=sys_executable, package_file=package_file
        ),
        _check_config_freshness(config_sources, known_config_mtimes, config, stat_fn),
        _check_git_identity(paths, config, git_identity_probe),
    )
    return PreflightResult(checks=checks)


def _default_db_available(state_path: Path) -> bool:
    from . import instrumentation as _instrumentation

    return _instrumentation._get_db(state_path) is not None  # noqa: SLF001


def emit_preflight_refusal(
    state_path: Path,
    check: PreflightCheck,
    *,
    repo: str | None = None,
    log_event_fn: Callable[..., None] = log_event,
    db_available_fn: Callable[[Path], bool] | None = _default_db_available,
    stderr: TextIO = sys.stderr,
) -> None:
    payload = {"check": check.name, "detail": check.detail, "fatal": check.fatal}

    available = True
    if db_available_fn is not None:
        try:
            available = db_available_fn(state_path)
        except Exception:  # noqa: BLE001 -- must never raise
            available = False

    if available:
        try:
            # write-gate-exempt(issue=1374): must not be silenced by dry_run; no write_gate access
            log_event_fn(state_path, "loop_refused_preflight", payload, repo=repo, level="error")
            return
        except Exception as exc:  # noqa: BLE001 -- must never raise
            print(
                f"PREFLIGHT REFUSAL (event write failed: {exc}): {check.name}: {check.detail}",
                file=stderr,
            )
            return

    print(
        f"PREFLIGHT REFUSAL (event log unavailable): {check.name}: {check.detail}",
        file=stderr,
    )

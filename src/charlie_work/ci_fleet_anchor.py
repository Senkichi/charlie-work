from __future__ import annotations

import sysconfig
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .subprocess_runner import RunResult, run_captured

__all__ = [
    "CiFleetProvenanceSnapshot",
    "ci_fleet_provenance_payload",
    "ci_fleet_provenance_snapshot",
    "declared_ci_fleet_root",
    "declared_ci_fleet_sibling_root",
    "repo_root",
]

_SOURCE_NAME = "ci-fleet"


def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent.parent


def _uv_source_table(root: Path) -> dict[str, Any]:
    with (root / "pyproject.toml").open("rb") as handle:
        pyproject = tomllib.load(handle)
    return pyproject.get("tool", {}).get("uv", {}).get("sources", {})


def _sibling_checkout(root: Path, source: Any) -> Path | None:
    if source is None:
        return None
    declared = source.get("path")
    if declared is None:
        return None
    checkout = (root / declared).resolve()
    if not (checkout / "src").is_dir():
        return None
    return checkout


def _venv_site_packages() -> Path:
    return Path(sysconfig.get_path("purelib")).resolve()


def declared_ci_fleet_root() -> Path | None:
    root = repo_root()
    source = _uv_source_table(root).get(_SOURCE_NAME)
    if source is None:
        return _venv_site_packages()
    checkout = _sibling_checkout(root, source)
    return (checkout / "src").resolve() if checkout is not None else None


def declared_ci_fleet_sibling_root() -> Path | None:
    root = repo_root()
    return _sibling_checkout(root, _uv_source_table(root).get(_SOURCE_NAME))


_PROVENANCE_TIMEOUT_SECONDS = 30


@dataclass(frozen=True)
class CiFleetProvenanceSnapshot:
    ci_fleet_file: str | None
    sibling_root: str | None
    sibling_head: str | None
    sibling_branch: str | None
    sibling_dirty: bool | None
    error: str | None = None


def ci_fleet_provenance_payload(snapshot: CiFleetProvenanceSnapshot) -> dict[str, Any]:
    return {
        "ci_fleet_file": snapshot.ci_fleet_file,
        "sibling_root": snapshot.sibling_root,
        "sibling_head": snapshot.sibling_head,
        "sibling_branch": snapshot.sibling_branch,
        "sibling_dirty": snapshot.sibling_dirty,
        "error": snapshot.error,
    }


def ci_fleet_provenance_snapshot(
    *,
    run_command: Callable[..., RunResult] | None = None,
    timeout: int = _PROVENANCE_TIMEOUT_SECONDS,
) -> CiFleetProvenanceSnapshot:
    if run_command is None:
        run_command = run_captured

    ci_fleet_file: str | None = None
    try:
        import ci_fleet  # noqa: PLC0415 -- deferred so a missing dep does not crash import

        ci_fleet_file = getattr(ci_fleet, "__file__", None)
    except Exception as exc:  # noqa: BLE001 -- probe must report, never crash
        return CiFleetProvenanceSnapshot(
            ci_fleet_file=None,
            sibling_root=None,
            sibling_head=None,
            sibling_branch=None,
            sibling_dirty=None,
            error=f"import ci_fleet raised {type(exc).__name__}: {exc}",
        )

    sibling = declared_ci_fleet_sibling_root()
    if sibling is None:
        return CiFleetProvenanceSnapshot(
            ci_fleet_file=ci_fleet_file,
            sibling_root=None,
            sibling_head=None,
            sibling_branch=None,
            sibling_dirty=None,
        )
    try:
        head_res = run_command(["git", "rev-parse", "HEAD"], cwd=sibling, timeout_seconds=timeout)
        branch_res = run_command(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=sibling,
            timeout_seconds=timeout,
        )
        status_res = run_command(
            ["git", "status", "--porcelain", "--untracked-files=no"],
            cwd=sibling,
            timeout_seconds=timeout,
        )
    except Exception as exc:  # noqa: BLE001 -- probe must report, never crash startup
        return CiFleetProvenanceSnapshot(
            ci_fleet_file=ci_fleet_file,
            sibling_root=str(sibling),
            sibling_head=None,
            sibling_branch=None,
            sibling_dirty=None,
            error=f"git probe raised {type(exc).__name__}: {exc}",
        )

    sibling_head = head_res.stdout.strip() if head_res.ok else None
    sibling_branch = branch_res.stdout.strip() if branch_res.ok else None
    sibling_dirty = bool(status_res.stdout.strip()) if status_res.ok else None

    error: str | None = None
    if not head_res.ok or not branch_res.ok or not status_res.ok:
        failed = [
            f"git {cmd[1]}: {res.error or res.stderr or 'exit %s' % res.returncode}"
            for cmd, res in (
                (["git", "rev-parse", "HEAD"], head_res),
                (["git", "rev-parse", "--abbrev-ref", "HEAD"], branch_res),
                (["git", "status", "--porcelain"], status_res),
            )
            if not res.ok
        ]
        error = "; ".join(failed)

    return CiFleetProvenanceSnapshot(
        ci_fleet_file=ci_fleet_file,
        sibling_root=str(sibling),
        sibling_head=sibling_head,
        sibling_branch=sibling_branch,
        sibling_dirty=sibling_dirty,
        error=error,
    )

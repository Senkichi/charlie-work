from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from .non_worker_product import _is_windows_reserved_name_path
from .safe_path import contains
from .subprocess_runner import run_captured

_LS_FILES_TIMEOUT_SECONDS = 60


def untracked_reserved_name_paths(worktree_path: Path) -> list[str]:
    result = run_captured(
        ["git", "ls-files", "--others", "--exclude-standard", "-z"],
        cwd=worktree_path,
        timeout_seconds=_LS_FILES_TIMEOUT_SECONDS,
    )
    if not result.ok:
        return []
    return [
        path for path in result.stdout.split("\0") if path and _is_windows_reserved_name_path(path)
    ]


def extended_length_form(path: Path) -> str:
    absolute = path if path.is_absolute() else Path.cwd() / path
    return "\\\\?\\" + os.path.normpath(str(absolute))


@dataclass(frozen=True)
class ReservedNameSweep:
    removed: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()


def remove_reserved_name_strays(
    worktree_path: Path,
    *,
    state_file: Path | None = None,
    issue_number: int | None = None,
) -> ReservedNameSweep:
    if os.name != "nt" or not worktree_path.is_dir():
        return ReservedNameSweep()
    sweep = _sweep_reserved_name_strays(worktree_path)
    if state_file is not None and (sweep.removed or sweep.failed):
        try:
            from .instrumentation import log_event

            log_event(
                state_file,
                "worktree_reserved_name_strays_removed",
                {
                    "issue_number": issue_number,
                    "worktree_path": str(worktree_path),
                    "removed_paths": list(sweep.removed),
                    "failed_paths": list(sweep.failed),
                },
            )
        except Exception:  # noqa: BLE001 — instrumentation is best-effort
            pass
    return sweep


def _sweep_reserved_name_strays(worktree_path: Path) -> ReservedNameSweep:
    removed: list[str] = []
    failed: list[str] = []
    for rel_path in untracked_reserved_name_paths(worktree_path):
        target = worktree_path / rel_path
        if not contains(worktree_path, target):
            failed.append(rel_path)
            continue
        try:
            if os.name == "nt":
                os.unlink(extended_length_form(target))
            else:
                target.unlink()
        except OSError:
            failed.append(rel_path)
        else:
            removed.append(rel_path)
    return ReservedNameSweep(removed=tuple(removed), failed=tuple(failed))

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from .config import LAUNCHER_OWNED_DIRS
from .subprocess_runner import run_captured

_CHECK_IGNORE_TIMEOUT_SECONDS = 60


def _is_glob_pathspec(target: str) -> bool:
    return any(ch in target for ch in ("*", "?", "["))


def _filter_redundant_add_exclusions(worktree_path: Path, targets: Sequence[str]) -> list[str]:
    kept: list[str] = []
    for target in targets:
        if _is_glob_pathspec(target):
            kept.append(target)
            continue
        candidate = worktree_path / target
        if not candidate.exists():
            continue
        ignore_result = run_captured(
            ["git", "check-ignore", "-q", target],
            cwd=worktree_path,
            timeout_seconds=_CHECK_IGNORE_TIMEOUT_SECONDS,
        )
        if ignore_result.error is None and ignore_result.returncode == 0:
            continue
        kept.append(target)
    return kept


def _build_rescue_capture_exclusions(
    worktree_path: Path,
    injected_paths: tuple[str, ...],
    materialize_dirs: tuple[str, ...],
    *,
    reserved_name_paths: Sequence[str] = (),
) -> list[str]:
    literal_targets: list[str] = [
        ".venv",
        *LAUNCHER_OWNED_DIRS,
        ".worker-pr-body.md",
        "_pr_body.md",
    ]
    for p in (*injected_paths, *materialize_dirs):
        normalized = str(p).replace("\\", "/").strip("/")
        if normalized:
            literal_targets.append(normalized)

    glob_targets = ["PR_BODY*.md", ".pr_body*.md"]

    filtered = _filter_redundant_add_exclusions(worktree_path, [*literal_targets, *glob_targets])
    exclusions = [f":(exclude){t}" for t in filtered]
    exclusions.extend(f":(exclude){t}" for t in reserved_name_paths)
    return exclusions

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .subprocess_runner import run_captured

_STATUS_TIMEOUT_SECONDS = 30


@dataclass(frozen=True)
class DirtyTreeReport:
    ok: bool
    dirty_paths: tuple[str, ...] = ()
    error: str | None = None

    @property
    def clean(self) -> bool:
        return self.ok and not self.dirty_paths


def check_working_tree_clean(*, repo_root: Path) -> DirtyTreeReport:
    result = run_captured(
        ["git", "status", "--porcelain", "--untracked-files=no"],
        cwd=repo_root,
        timeout_seconds=_STATUS_TIMEOUT_SECONDS,
    )
    if not result.ok:
        return DirtyTreeReport(
            ok=False,
            error=(
                "could not check working tree cleanliness: "
                f"{result.error or result.stderr or 'git status failed'}"
            ),
        )

    dirty_paths = tuple(line[3:] for line in result.stdout.splitlines() if line.strip())
    return DirtyTreeReport(ok=True, dirty_paths=dirty_paths)

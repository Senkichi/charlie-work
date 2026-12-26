from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

SMALL_RUN_MAX_ARGS = 3


def _explicit_numprocesses(invocation_args: Sequence[str]) -> bool:
    for arg in invocation_args:
        if arg == "--numprocesses" or arg.startswith("--numprocesses="):
            return True
        if arg.startswith("-n") and not arg.startswith("--"):
            return True
    return False


def _is_file_target(arg: str, invocation_dir: Path) -> bool:
    path = Path(arg.split("::", 1)[0])
    if not path.is_absolute():
        path = invocation_dir / path
    return path.is_file()


def small_run_workers(
    args: Sequence[str],
    invocation_dir: Path,
    invocation_args: Sequence[str],
    *,
    from_command_line: bool,
) -> int | None:
    if not from_command_line or _explicit_numprocesses(invocation_args):
        return None
    if not 1 <= len(args) <= SMALL_RUN_MAX_ARGS:
        return None
    if all(_is_file_target(arg, invocation_dir) for arg in args):
        return 0
    return None

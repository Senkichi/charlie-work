"""Shared fault injection for git probe characterization tests."""

from __future__ import annotations

from collections.abc import Sequence
from types import ModuleType
from typing import Any

import pytest

from charlie_work.subprocess_runner import RunResult

PROBE_ARGV_PREFIXES: dict[str, tuple[str, ...]] = {
    "is_ancestor": ("git", "merge-base", "--is-ancestor"),
    "merge_base": ("git", "merge-base"),
    "rev_list_count": ("git", "rev-list", "--count"),
    "rev_list_left_right_count": ("git", "rev-list", "--left-right", "--count"),
    "rev_parse_verify": ("git", "rev-parse", "--verify"),
    "cat_file_exists": ("git", "cat-file", "-e"),
    "ls_remote_origin": ("git", "ls-remote", "origin"),
    "fetch_origin": ("git", "fetch", "origin"),
    "push_origin": ("git", "push", "origin"),
}


def matches(operation: str, argv: Sequence[str]) -> bool:
    """Whether ``argv`` is the named git operation."""
    prefix = PROBE_ARGV_PREFIXES[operation]
    if len(argv) < len(prefix) or tuple(argv[: len(prefix)]) != prefix:
        return False
    if operation == "merge_base":
        return len(argv) > 2 and not argv[2].startswith("-")
    return True


TIMEOUT = RunResult(
    returncode=None,
    stdout="",
    stderr="",
    timed_out=True,
    error="command timed out after 60s",
)
EXIT_128 = RunResult(
    returncode=128,
    stdout="",
    stderr="fatal: simulated probe failure",
    error="command exited 128",
)
SPAWN_ERROR = RunResult(
    returncode=None,
    stdout="",
    stderr="",
    error="[WinError 2] The system cannot find the file specified",
)


def fault_operation(
    monkeypatch: pytest.MonkeyPatch,
    module: ModuleType,
    operation: str,
    result: RunResult,
) -> list[list[str]]:
    """Return ``result`` for ``operation`` in ``module`` and record every argv seen."""
    PROBE_ARGV_PREFIXES[operation]
    delegate = module.run_captured
    seen: list[list[str]] = []

    def runner(*args: Any, **kwargs: Any) -> RunResult:
        argv = args[0] if args else kwargs.get("command")
        if argv is not None:
            argv_copy = [argv] if isinstance(argv, str) else list(argv)
            seen.append(argv_copy)
            if not isinstance(argv, str) and matches(operation, argv_copy):
                return result
        return delegate(*args, **kwargs)

    monkeypatch.setattr(module, "run_captured", runner)
    return seen

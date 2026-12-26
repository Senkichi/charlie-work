from __future__ import annotations

from collections.abc import Mapping
from typing import Any

VERIFIED_NO_CHANGES_OUTCOME = "verified_no_changes"

REFUSED_ESCALATED = "escalated"
REFUSED_DRY_RUN = "dry_run"
REFUSED_NO_WORKTREE = "worktree_unavailable"
REFUSED_CLOSE_FAILED = "close_failed"


def is_verified_no_changes(raw: Mapping[str, Any] | None) -> bool:
    return isinstance(raw, Mapping) and raw.get("outcome") == VERIFIED_NO_CHANGES_OUTCOME


def verified_detail(raw: Mapping[str, Any] | None) -> str:
    if not isinstance(raw, Mapping):
        return ""
    return str(raw.get("detail") or "").strip()


def resolution_comment(detail: str) -> str:
    evidence = detail or "(the worker supplied no detail)"
    return (
        "Closed by the orchestrator: the worker declared `verified_no_changes` -- the "
        "task is complete and verified, and its worktree holds no commits ahead of the "
        "base and no source changes.\n\n"
        f"Worker evidence:\n\n{evidence}\n"
    )

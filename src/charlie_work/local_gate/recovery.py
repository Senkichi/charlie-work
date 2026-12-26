"""Post-merge crash recovery proof for the Local merge gate (issue #3844).

A crash can land between the gate's successful base advance and its terminal
state write. The branch is already deleted in that window, so the ordinary
missing-branch error cannot distinguish the landed shape from a branch that
never merged. This proof accepts the retained green pairing only when the
exact tested head is already contained in the base.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from charlie_work.local_lane import is_ancestor, resolve_ref_sha


def recovered_landed_head(
    repo_root: Path,
    record: Mapping[str, Any],
    *,
    reviewed_head: Any,
    base_ref: str,
) -> str | None:
    """Return the retained green head only when it proves a landed pairing.

    The passed head is the gate's base-sync integration of the reviewed head:
    identical when no sync was needed, otherwise a merge commit descending
    from it. Requiring that chain keeps recovery pinned to the approved
    review. The tested base must be inside the tested head, and that exact
    tested head must already be inside the current base; any missing link is
    an unproven missing branch, not a recoverable post-merge crash.
    """
    passed_head = record.get("local_suite_passed_head")
    passed_base = record.get("local_suite_passed_base")
    base_sha = resolve_ref_sha(repo_root, base_ref)
    if not (
        isinstance(passed_head, str)
        and isinstance(passed_base, str)
        and isinstance(reviewed_head, str)
        and isinstance(base_sha, str)
    ):
        return None
    if not (reviewed_head == passed_head or is_ancestor(repo_root, reviewed_head, passed_head)):
        return None
    if not is_ancestor(repo_root, passed_base, passed_head):
        return None
    if not is_ancestor(repo_root, passed_head, base_sha):
        return None
    return passed_head

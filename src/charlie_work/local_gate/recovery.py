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

from __future__ import annotations

from pathlib import Path
from typing import Any

from charlie_work.carry_forward_signature import stored_signature_matches
from charlie_work.janitor import _calculate_patch_id, _diff_content_signature
from charlie_work.local_lane import branch_diff


def approval_survives_live_diff(
    live_diff: str | None,
    repo_root: Path,
    base_ref: str,
    decision: dict[str, Any],
) -> bool:
    if live_diff is None:
        return False
    if live_diff == "":
        return decision.get("reviewed_patch_id") == ""
    live_patch = _calculate_patch_id(live_diff)
    if not live_patch:
        return False
    if not stored_signature_matches(decision, _diff_content_signature(live_diff)):
        return False
    if live_patch == decision.get("reviewed_patch_id"):
        return True
    reviewed_head = decision.get("reviewed_head_sha")
    if not reviewed_head:
        return False
    reviewed_diff = branch_diff(repo_root, base_ref, str(reviewed_head))
    return bool(reviewed_diff) and _calculate_patch_id(reviewed_diff) == live_patch


def approval_survives_head_move(
    repo_root: Path,
    base_ref: str,
    branch: str,
    decision: dict[str, Any],
) -> bool:
    return approval_survives_live_diff(
        branch_diff(repo_root, base_ref, branch), repo_root, base_ref, decision
    )

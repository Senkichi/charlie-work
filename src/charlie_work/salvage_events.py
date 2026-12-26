from __future__ import annotations

from typing import Any


def repeats_last_salvage_failure(state: dict[str, Any], payload: dict[str, Any]) -> bool:
    for event in reversed(state.get("events", [])):
        if not isinstance(event, dict):
            continue
        prior = event.get("payload")
        if not isinstance(prior, dict) or prior.get("issue_number") != payload["issue_number"]:
            continue
        if event.get("kind") == "worktree_unsafe_stranded_salvaged":
            return False
        if event.get("kind") == "worktree_unsafe_stranded_salvage_failed":
            return prior.get("branch") == payload["branch"] and prior.get(
                "skip_reason"
            ) == payload.get("skip_reason")
    return False

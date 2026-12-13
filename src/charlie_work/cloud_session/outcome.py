"""Validate the outcome a cloud session pushed, before it is trusted as a worker outcome."""

from __future__ import annotations

import json
from typing import Any

from ..verified_no_changes import VERIFIED_NO_CHANGES_OUTCOME

OUTCOME_FILENAME = "worker-outcome.json"
PROMPT_FILENAME = "worker-prompt.md"


# What a push outcome needs besides ``push_succeeded`` and ``head_sha`` when the
# fleet opens the pull request from it. A rework's pull request already exists.
_NEW_PR_FIELDS = ("pr_title", "pr_body")


def outcome_problem(text: str, *, rework: bool = False) -> str | None:
    """Why ``text`` is not a usable outcome, or None when it is one.

    The shapes accepted are the ones a local worker writes: a blocked outcome
    (``outcome == "blocked"`` with a ``reason_kind``), a ``verified_no_changes``
    outcome (the fleet's sweep judges the claim), and a push outcome
    (``push_succeeded`` true with a 40-character ``head_sha``). A push outcome
    also needs a ``pr_title`` and a ``pr_body`` unless ``rework`` is set: a
    rework worker reports no title, and a body only when it replaces one.

    The reason names fields and never quotes a value, so it is safe in a log.
    """
    try:
        data = json.loads(text)
    except ValueError:
        return "it is not JSON"
    if not isinstance(data, dict):
        return "it is not a JSON object"
    if data.get("outcome") == "blocked":
        if isinstance(data.get("reason_kind"), str):
            return None
        return "a blocked outcome needs a reason_kind"
    if data.get("outcome") == VERIFIED_NO_CHANGES_OUTCOME:
        return None
    if data.get("push_succeeded") is not True:
        return "push_succeeded is not true"
    head = data.get("head_sha")
    if not isinstance(head, str) or len(head) != 40:
        return "head_sha is not a 40-character commit id"
    if rework:
        return None
    missing = [key for key in _NEW_PR_FIELDS if not (isinstance(data.get(key), str) and data[key])]
    return f"a push outcome needs {' and '.join(missing)}" if missing else None


def parse_outcome(text: str, *, rework: bool = False) -> dict[str, Any] | None:
    """Return the outcome mapping, or None when :func:`outcome_problem` finds one."""
    if outcome_problem(text, rework=rework) is not None:
        return None
    return json.loads(text)

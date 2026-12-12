"""Validate the outcome a cloud session pushed, before it is trusted as a worker outcome."""

from __future__ import annotations

import json
from typing import Any

OUTCOME_FILENAME = "worker-outcome.json"
PROMPT_FILENAME = "worker-prompt.md"


def parse_outcome(text: str) -> dict[str, Any] | None:
    """Return the outcome mapping, or None when ``text`` is not a usable outcome.

    Two shapes are accepted, the same two a local worker writes: a blocked
    outcome (``outcome == "blocked"`` with a ``reason_kind``), and a push
    outcome (``push_succeeded`` true with a 40-character ``head_sha``, a
    ``pr_title`` and a ``pr_body``).
    """
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    if data.get("outcome") == "blocked":
        return data if isinstance(data.get("reason_kind"), str) else None
    head = data.get("head_sha")
    if data.get("push_succeeded") is not True or not isinstance(head, str) or len(head) != 40:
        return None
    if not all(isinstance(data.get(key), str) and data[key] for key in ("pr_title", "pr_body")):
        return None
    return data

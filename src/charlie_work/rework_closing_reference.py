"""Closing-reference rendering for rework briefs (issue #3442).

Reviewer prose is defanged before it reaches a rework brief, so it cannot
carry the exact GitHub-recognized closing reference the worker must write.
The reference rendered here is derived only from the orchestrator's
structured linked-issue state, never from reviewer text; that boundary is
what makes the intentionally un-defanged ``Closes #N`` line safe to emit.
Local-lane records have no GitHub pull request body and render no reference.
"""

from __future__ import annotations

from typing import Any, Mapping


def append_required_closing_reference(
    required_changes_section: str,
    issue_number: int | None,
    pr: Mapping[str, Any],
) -> str:
    """Return the findings section with the required closing reference appended."""
    if issue_number is None or pr.get("local"):
        return required_changes_section
    closing_reference_section = (
        "## Required closing reference\n"
        "\n"
        "The pull request description must contain this exact "
        "GitHub-recognized closing reference line:\n"
        "\n"
        "```text\n"
        f"Closes #{issue_number}\n"
        "```\n"
    )
    if not required_changes_section:
        return closing_reference_section
    return f"{required_changes_section.rstrip()}\n\n{closing_reference_section}"

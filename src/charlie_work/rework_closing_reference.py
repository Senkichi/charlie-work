from __future__ import annotations

from typing import Any, Mapping


def append_required_closing_reference(
    required_changes_section: str,
    issue_number: int | None,
    pr: Mapping[str, Any],
) -> str:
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

from __future__ import annotations

from typing import Any


def _merged_issue_fields(issue_entry: dict[str, Any], issue_number: int) -> dict[str, Any]:
    merged = {
        **issue_entry,
        "number": issue_number,
        "status": "closed",
        "merge_alert": "OK",
    }
    merged.pop("labels", None)
    return merged

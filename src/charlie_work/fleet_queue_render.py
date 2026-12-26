"""Human-readable rendering for the fleet queue inspection commands."""

from __future__ import annotations

from typing import Any


def _entries(repo_data: Any) -> list[Any]:
    if not isinstance(repo_data, dict):
        return []
    queue = repo_data.get("queue", [])
    return queue if isinstance(queue, list) else []


def _clean_text(value: Any, fallback: str) -> str:
    if value is None:
        return fallback
    text = " ".join(str(value).split())
    text = "".join(ch for ch in text if ch.isprintable())
    return text or fallback


def _format_age_days(age_days: Any) -> str:
    if isinstance(age_days, (int, float)) and not isinstance(age_days, bool):
        return f"{age_days:g}d"
    return "unknown"


def _operator_item_line(item: Any) -> str:
    if not isinstance(item, dict):
        return "(malformed item)"
    number = item.get("number")
    number_text = f"#{number}" if number is not None else "(unnumbered issue)"
    title = _clean_text(item.get("title"), "(no title)")
    reason = _clean_text(item.get("escalation_reason"), "unknown")
    age = _format_age_days(item.get("age_days"))
    return f"{number_text} | {title} | reason: {reason} | age: {age}"


def _review_item_line(item: Any) -> str:
    if not isinstance(item, dict):
        return "(malformed item)"
    pr = item.get("pr")
    pr_text = f"PR #{pr}" if pr is not None else "(unnumbered PR)"
    parts = [pr_text]
    issue = item.get("issue")
    if issue is not None:
        parts.append(f"issue #{issue}")
    parts.append(f"decision: {_clean_text(item.get('decision'), 'unknown')}")
    mergeable = item.get("mergeable")
    if mergeable is not None:
        parts.append(f"mergeable: {_clean_text(mergeable, 'unknown')}")
    merge_state = item.get("mergeStateStatus")
    if merge_state is not None:
        parts.append(f"merge state: {_clean_text(merge_state, 'unknown')}")
    return " | ".join(parts)


def render_fleet_queue(data: dict[str, Any], *, fleet_command: str) -> list[str]:
    """Render one human-readable fleet queue report without mutating its data."""
    queue_label = "operator queue" if fleet_command == "operator-queue" else "review queue"
    item_line = _operator_item_line if fleet_command == "operator-queue" else _review_item_line

    repos = data.get("repos", {})
    if not isinstance(repos, dict):
        repos = {}
    errors = data.get("errors", [])
    if not isinstance(errors, list):
        errors = []

    entries_by_repo = {repo_key: _entries(repo_data) for repo_key, repo_data in repos.items()}
    total_items = sum(len(entries) for entries in entries_by_repo.values())
    empty_marker = " (empty)" if total_items == 0 else ""
    lines = [
        f"fleet {queue_label}: {total_items} item(s) across {len(repos)} repo(s), "
        f"{len(errors)} error(s){empty_marker}"
    ]

    if errors:
        lines.append("Errors:")
        for error in errors:
            if isinstance(error, dict):
                repo_key = _clean_text(error.get("repo_key"), "(unknown repo)")
                message = _clean_text(error.get("error"), "(unknown error)")
                lines.append(f"  {repo_key}: {message}")
            else:
                lines.append(f"  {_clean_text(error, '(unknown error)')}")

    empty_repo_count = 0
    for repo_key, entries in sorted(entries_by_repo.items()):
        if not entries:
            empty_repo_count += 1
            continue
        lines.append(f"{repo_key}:")
        lines.extend(f"  {item_line(item)}" for item in entries)

    if empty_repo_count:
        lines.append(f"{empty_repo_count} repo(s) with an empty {queue_label}")

    return lines

from __future__ import annotations

from typing import Any

FLEET_GLOBAL_CONFIG_FILENAME = "config.yaml"

LOCAL_ONLY_SKIP_DETAIL = "skipped: local-only repo (local_issues.enabled; no GitHub remote)"


def local_issues_enabled(repo_config: dict[str, Any], fleet_config: dict[str, Any]) -> bool:
    for layer in (repo_config, fleet_config):
        section = layer.get("local_issues")
        if isinstance(section, dict) and "enabled" in section:
            return section["enabled"] is True
    return False


def skip_dispatch_coverage(
    report: Any,
    check: str,
    prev_repo_state: dict[str, Any],
    new_repo_state: dict[str, Any],
) -> None:
    report.ok(check, LOCAL_ONLY_SKIP_DETAIL)
    new_repo_state["dispatchable_issues"] = prev_repo_state.get("dispatchable_issues", [])


def skip_in_progress_staleness(
    report: Any,
    check: str,
    prev_map: dict[str, str],
    new_repo_state: dict[str, Any],
) -> None:
    new_repo_state["in_progress"] = prev_map
    report.ok(check, LOCAL_ONLY_SKIP_DETAIL)


def skip_review_liveness(report: Any, check: str) -> None:
    report.ok(check, LOCAL_ONLY_SKIP_DETAIL)


def skip_merge_flow(
    report: Any,
    check: str,
    prev_repo_state: dict[str, Any],
    new_repo_state: dict[str, Any],
) -> None:
    new_repo_state["mergequeue_count"] = prev_repo_state.get("mergequeue_count")
    new_repo_state["mergequeue_unchanged_streak"] = prev_repo_state.get(
        "mergequeue_unchanged_streak", 0
    )
    new_repo_state["last_merged_at"] = prev_repo_state.get("last_merged_at")
    report.ok(check, LOCAL_ONLY_SKIP_DETAIL)

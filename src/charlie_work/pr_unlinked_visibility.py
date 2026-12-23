from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

from .issue_linking import linked_issue_number

UNLINKED_PR_SKIPPED_EVENT_KIND = "pr_unlinked_skipped"

UNLINKED_PR_RESOLVED_EVENT_KIND = "pr_unlinked_resolved"

UNLINKED_PR_NOTICE_KEY = "unlinked_pr_notice"

NO_LINKED_ISSUE_REASON = "no_linked_issue"


@dataclass(frozen=True)
class UnlinkedPrFingerprint:
    mergeable: str | None
    merge_state_status: str | None
    head_sha: str | None

    def as_dict(self) -> dict[str, str | None]:
        return {
            "mergeable": self.mergeable,
            "merge_state_status": self.merge_state_status,
            "head_sha": self.head_sha,
        }


def unlinked_pr_fingerprint(pr: dict[str, Any]) -> UnlinkedPrFingerprint:
    return UnlinkedPrFingerprint(
        mergeable=pr.get("mergeable"),
        merge_state_status=pr.get("mergeStateStatus"),
        head_sha=pr.get("headRefOid"),
    )


def unlinked_pr_author(pr: dict[str, Any]) -> tuple[str | None, bool]:
    author = pr.get("author")
    if not isinstance(author, dict):
        return None, False
    login = author.get("login")
    is_bot = author.get("type") == "Bot" or author.get("is_bot") is True
    return (str(login) if login else None), bool(is_bot)


def _observed_days_since(first_seen_at: Any, now: datetime) -> float | None:
    if not isinstance(first_seen_at, str):
        return None
    try:
        first_seen_dt = datetime.fromisoformat(first_seen_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    return round((now - first_seen_dt).total_seconds() / 86400.0, 2)


def _is_unsettled(value: str | None) -> bool:
    return value is None or str(value).upper() == "UNKNOWN"


def _settle_fingerprint(
    previous: dict[str, Any] | None, fingerprint: UnlinkedPrFingerprint
) -> dict[str, str | None]:
    current = fingerprint.as_dict()
    if not isinstance(previous, dict):
        return current
    for key in ("mergeable", "merge_state_status"):
        if _is_unsettled(current.get(key)):
            current[key] = previous.get(key)
    return current


def compute_unlinked_pr_transition(
    marker: dict[str, Any] | None,
    fingerprint: UnlinkedPrFingerprint,
    *,
    now: datetime,
    reason: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    marker = marker or {}
    previous_fingerprint = marker.get("last_fingerprint")
    current_fingerprint = _settle_fingerprint(previous_fingerprint, fingerprint)
    if previous_fingerprint == current_fingerprint and marker.get("last_reason") == reason:
        return marker, None
    first_seen_raw = marker.get("first_seen_at")
    first_seen_at = first_seen_raw if isinstance(first_seen_raw, str) else now.isoformat()
    new_marker = {
        "first_seen_at": first_seen_at,
        "last_fingerprint": current_fingerprint,
        "last_emitted_at": now.isoformat(),
    }
    if reason is not None:
        new_marker["last_reason"] = reason
    event_extra = {
        "observed_days": _observed_days_since(first_seen_at, now),
        "previous_state": previous_fingerprint,
    }
    return new_marker, event_extra


def compute_unlinked_pr_resolutions(
    state_prs: dict[str, Any],
    linked_prs: dict[int, int],
    *,
    now: datetime,
) -> list[dict[str, Any]]:
    resolutions: list[dict[str, Any]] = []
    for pr_number in sorted(linked_prs):
        pr_state = state_prs.get(str(pr_number)) or {}
        marker = pr_state.get(UNLINKED_PR_NOTICE_KEY)
        if marker is None:
            continue
        first_seen_at = marker.get("first_seen_at") if isinstance(marker, dict) else None
        resolutions.append(
            {
                "pr_number": pr_number,
                "issue_number": linked_prs[pr_number],
                "first_seen_at": first_seen_at,
                "observed_days": _observed_days_since(first_seen_at, now),
            }
        )
    return resolutions


def summarize_unlinked_prs(
    prs: list[dict[str, Any]],
    state_prs: dict[str, Any],
    *,
    branch_prefix: str,
    now: datetime,
    branch_issue_validator: Callable[[int], bool] | None = None,
) -> list[dict[str, Any]]:
    summary: list[dict[str, Any]] = []
    for pr in prs:
        issue_number = linked_issue_number(
            pr,
            is_cross_repository=pr.get("isCrossRepository"),
            branch_prefix=branch_prefix,
            branch_issue_validator=branch_issue_validator,
        )
        if issue_number is not None:
            continue
        pr_number = int(pr["number"])
        marker = (state_prs.get(str(pr_number)) or {}).get(UNLINKED_PR_NOTICE_KEY) or {}
        first_seen_at = marker.get("first_seen_at")
        author, is_bot = unlinked_pr_author(pr)
        summary.append(
            {
                "pr_number": pr_number,
                "title": pr.get("title"),
                "url": pr.get("url"),
                "author": author,
                "is_bot": is_bot,
                "observed_days": _observed_days_since(first_seen_at, now),
                "mergeable": pr.get("mergeable"),
                "merge_state_status": pr.get("mergeStateStatus"),
                "first_seen_at": first_seen_at,
            }
        )
    summary.sort(key=lambda entry: entry["pr_number"])
    return summary

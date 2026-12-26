from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from charlie_work.test_adequacy_exempt import newly_claimed_exempt_reason

if TYPE_CHECKING:
    from charlie_work.config import TestAdequacyConfig


def _body_content_sha256(body: object) -> str:
    text = body if isinstance(body, str) else ""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _body_rework_escape_warning(
    pr: Mapping[str, Any],
    pr_state: Mapping[str, Any],
    review_decision: Mapping[str, Any] | None,
) -> str | None:
    reviewed_body_sha256 = (review_decision or {}).get("reviewed_body_sha256")
    if not isinstance(reviewed_body_sha256, str) or not reviewed_body_sha256:
        reviewed_body_sha256 = pr_state.get("reviewed_body_sha256")
    if (
        isinstance(reviewed_body_sha256, str)
        and reviewed_body_sha256
        and "body" in pr
        and _body_content_sha256(pr.get("body")) != reviewed_body_sha256
    ):
        return (
            "No-op rework check satisfied: PR body changed since the "
            "request_changes verdict — a body-only rework produces no code "
            "delta but is not a no-op (issue #1939)"
        )
    return None


def _request_changes_body_drifted(
    review_decision: Mapping[str, Any] | None,
    pr: Mapping[str, Any],
) -> bool:
    decision = review_decision or {}
    if decision.get("decision") != "request_changes":
        return False
    reviewed_body_sha256 = decision.get("reviewed_body_sha256")
    return (
        isinstance(reviewed_body_sha256, str)
        and bool(reviewed_body_sha256)
        and "body" in pr
        and _body_content_sha256(pr.get("body")) != reviewed_body_sha256
    )


def no_op_escape_needs_pr_commits(
    test_adequacy: TestAdequacyConfig,
    review_decision: Mapping[str, Any] | None,
    live_head_sha: str | None = None,
) -> bool:
    decision = review_decision or {}
    if not (test_adequacy.enabled and decision.get("decision") == "request_changes"):
        return False
    reviewed_head = decision.get("reviewed_head_sha")
    return not (
        isinstance(reviewed_head, str)
        and reviewed_head
        and live_head_sha
        and str(live_head_sha) == reviewed_head
    )


def _trailer_exempt_escape_warning(
    pr: Mapping[str, Any],
    pr_state: Mapping[str, Any],
    review_decision: Mapping[str, Any] | None,
    pr_commits: Sequence[Mapping[str, Any]] | None,
    test_adequacy: TestAdequacyConfig,
) -> str | None:
    if not test_adequacy.enabled:
        return None
    reviewed_head = (review_decision or {}).get("reviewed_head_sha")
    if not isinstance(reviewed_head, str) or not reviewed_head:
        reviewed_head = pr_state.get("reviewed_head_sha")
    new_exempt_reason = newly_claimed_exempt_reason(
        str(pr.get("body") or ""),
        pr_commits or (),
        str(reviewed_head or ""),
        test_adequacy.exempt_marker,
    )
    if not new_exempt_reason:
        return None
    return (
        "No-op rework check satisfied: PR newly claims a test-adequacy "
        f"exemption ({test_adequacy.exempt_marker} {new_exempt_reason}) "
        "— a trailer-only rework produces no code delta but is not a "
        "no-op (issue #2281)"
    )

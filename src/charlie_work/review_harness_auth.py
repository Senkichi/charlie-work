"""Harness-authentication handling for a dead reviewer session (issue #3440).

The stalled-review sweep classifies the session and delegates the rollback and
ledger write here so ``stalled_review_reap`` stays within its recorded size
band. Unlike a provider outage, a dead harness credential never arms the
reviewer-quota backoff: availability is represented by the fleet-wide
harness-auth block and its existing probe/expiry recovery machinery.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

from .role_quota_ledger import record_classified_death
from .state import without_review_dispatch_claim
from .throttle_signatures import HARNESS_AUTH_FAILED_KIND
from .worker import WorkerView
from .write_gate import WriteGate


class HarnessAuthOutcome(NamedTuple):
    state: dict[str, Any]
    event_payload: dict[str, Any]
    stalled_entry: dict[str, Any]


def session_harness_auth_evidence(profile: Any, log_text: str, *, enabled: bool) -> str | None:
    """The adapter's harness-auth evidence for one session log, when enabled."""
    if not enabled or profile is None or profile.harness_auth_evidence is None:
        return None
    return profile.harness_auth_evidence(log_text)


def harness_auth_evidence_from_files(
    events_path: Path,
    log_path: Path,
    matcher: Callable[[str], str | None] | None,
) -> str | None:
    """The harness-auth evidence recoverable from a session log or events file."""
    if matcher is None:
        return None
    try:
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        log_text = ""
    if not log_text and events_path.exists():
        try:
            log_text = events_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            log_text = ""
    return matcher(log_text) if log_text else None


def apply_harness_auth_failure(
    state: dict[str, Any],
    pr_key: str,
    *,
    worker: WorkerView,
    harness: str,
    evidence: str,
    repo: str,
    write_gate: WriteGate,
) -> HarnessAuthOutcome:
    """Roll back a review claim burned by a harness authentication failure.

    The death is a launch failure by construction, so it is always exempt from
    the per-PR dispatch-attempt budget; no streak cap is needed. Recording it
    through ``record_classified_death`` arms the same harness-wide block used
    for worker deaths, including its existing probe and expiry recovery path.
    """
    pr_state = state["prs"].get(pr_key, {})
    ledger_payload: dict[str, Any] = {}
    linked_issue = pr_state.get("issue_number")
    if isinstance(linked_issue, int):
        ledger_payload["issue_number"] = linked_issue
    record_classified_death(
        ledger_payload,
        HARNESS_AUTH_FAILED_KIND,
        None,
        source="stalled_review_sweep",
        harness=harness,
        evidence=evidence,
        repo=repo,
    )

    rolled_back = without_review_dispatch_claim(pr_state)
    attempt_count = int(pr_state.get("review_dispatch_attempt_count", 0))
    if attempt_count > 0:
        rolled_back["review_dispatch_attempt_count"] = attempt_count - 1
    rolled_back["review_log_unreadable_streak"] = 0
    rolled_back["review_api_error_streak"] = 0
    rolled_back["review_turn_limit_miss_streak"] = 0
    rolled_back["review_turn_limit_summary_posted"] = False
    state["prs"][pr_key] = rolled_back
    event_payload = {
        "pr_number": worker.issue_number,
        "pid": worker.pid,
        "started_at": worker.started_at,
        "reason": HARNESS_AUTH_FAILED_KIND,
        "harness": harness,
        "evidence": evidence,
    }
    state = write_gate.append_event(
        state, "review_dispatch_stalled", event_payload, level="warning"
    )
    return HarnessAuthOutcome(
        state,
        event_payload,
        {
            "pr": worker.issue_number,
            "pid": worker.pid,
            "started_at": worker.started_at,
            "reason": event_payload["reason"],
        },
    )

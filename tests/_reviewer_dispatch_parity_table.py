"""The scenario table and declared-differences list for ``test_reviewer_dispatch_parity.py``.

Kept apart from the tests so each file stays under the file-size cap. The rows
are the issue's table verbatim; later issues in the series refer to them by
name and flip them to matching one at a time.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from _reviewer_dispatch_parity_driver import (
    INSTANT_BACKSTOP,
    INSTANT_FRESH,
    INSTANT_STALE,
    MISSING,
    QUOTA_ERROR,
    Diff,
    Scenario,
    SlotSpec,
)

# A failed-at seed that is stale under the 5-minute wait but deliberately not
# in ``SEED_INSTANTS``: in ``turn_limit_miss_block`` the PR path re-stamps
# ``review_dispatch_failed_at`` through ``pr_extra`` while the Local path
# carries the seed forward, and both values normalise to ``"<now>"`` -- the
# pin there is the converged escalation, not the re-stamp (the write itself
# is the ``Cap Escalation bookkeeping`` row, exercised in ``cap_escalation``).
INSTANT_FAILED_RESTAMPED = "2026-02-03T11:53:00Z"

TURN_LIMIT_REASON = "max_consecutive_turn_limit_misses_exceeded"
ATTEMPT_CAP_REASON = "max_review_dispatch_attempts_exceeded"

_DEAD_PID = 9999


def _slot(**fields: Any) -> SlotSpec:
    drop = fields.pop("drop", ())
    issue_status = fields.pop("issue_status", None)
    issue_fields = fields.pop("issue_fields", ())
    prompt = fields.pop("prompt", True)
    return SlotSpec(
        fields=tuple(fields.items()),
        drop=drop,
        issue_status=issue_status,
        issue_fields=issue_fields,
        prompt=prompt,
    )


def _pending(at: str) -> dict[str, Any]:
    return {
        "review_dispatch_status": "review_dispatch_pending",
        "review_dispatch_pending_at": at,
        "reviewer_pid": None,
        "reviewer_process_start_time": None,
    }


def _dispatched(at: str, pid: int) -> dict[str, Any]:
    return {
        "review_dispatch_status": "review_dispatch_dispatched",
        "review_dispatched_at": at,
        "reviewer_pid": pid,
        "reviewer_process_start_time": 1.0,
    }


def _failed(at: str | None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "review_dispatch_status": "review_dispatch_failed",
        "reviewer_pid": None,
        "reviewer_process_start_time": None,
    }
    if at is not None:
        out["review_dispatch_failed_at"] = at
    return out


SCENARIOS: tuple[Scenario, ...] = (
    # -- converged (MATCHING) -------------------------------------------------
    Scenario(
        "fresh_clean_launch",
        slots=(("a", SlotSpec()),),
        expect=(
            ("launched", ("a",)),
            ("slots.a.claim.review_dispatch_status", "review_dispatch_dispatched"),
            ("slots.a.claim.review_dispatch_attempt_count", 1),
        ),
    ),
    Scenario(
        "missing_prompt",
        slots=(("a", _slot(prompt=False)),),
        expect=(("launched", ()),),
    ),
    Scenario(
        # Issue #3362: the clamp is min(both caps) - in-flight on both paths.
        "process_cap",
        slots=(("a", SlotSpec()), ("b", SlotSpec())),
        config=(("max_local_review_processes", 1),),
        expect=(
            ("launched", ("a",)),
            ("slots.b.claim.review_dispatch_status", MISSING),
        ),
    ),
    Scenario(
        # Issue #3361: at the consecutive-turn-limit cap both paths escalate
        # with the turn-limit reason. The seeds put the record in the converged
        # end state of the claim fields so the escalation write itself -- a
        # declared difference -- does not fire here.
        "turn_limit_miss_block",
        slots=(
            (
                "a",
                _slot(
                    **_failed(INSTANT_FAILED_RESTAMPED),
                    review_dispatch_pending_at=None,
                    review_dispatched_at=None,
                    review_turn_limit_miss_streak=3,
                    review_dispatch_attempt_count=1,
                    escalation_reasons_seen=[TURN_LIMIT_REASON],
                ),
            ),
        ),
        expect=(
            ("launched", ()),
            ("slots.a.claim.status", "escalated"),
            ("slots.a.claim.escalation_reason", TURN_LIMIT_REASON),
            ("slots.a.issue.status", "escalated"),
            ("slots.a.issue.escalation_reason", TURN_LIMIT_REASON),
        ),
    ),
    # -- rows ------------------------------------------------------------------
    Scenario(
        "stale_pending_claim",
        slots=(("a", _slot(**_pending(INSTANT_STALE))),),
        expect_remote=(("launched", ("a",)),),
        expect_local=(("launched", ()),),
    ),
    Scenario(
        "failed_no_failed_at",
        slots=(("a", _slot(**_failed(None))),),
        expect_remote=(("launched", ("a",)),),
        expect_local=(("launched", ()),),
    ),
    Scenario(
        "failed_stale_redispatched",
        slots=(("a", _slot(**_failed(INSTANT_STALE))),),
        expect=(("launched", ("a",)),),
    ),
    Scenario(
        "dead_dispatched_backstop",
        slots=(("a", _slot(**_dispatched(INSTANT_BACKSTOP, _DEAD_PID))),),
        expect_remote=(("launched", ("a",)),),
        expect_local=(("launched", ()),),
    ),
    Scenario(
        "dispatched_live_in_flight",
        slots=(("a", _slot(**_dispatched(INSTANT_FRESH, _DEAD_PID))),),
        alive_pids=(_DEAD_PID,),
        expect=(("launched", ()),),
    ),
    Scenario(
        "in_flight_basis",
        slots=(("a", SlotSpec()),),
        config=(("max_concurrent_reviews", 1), ("max_local_review_processes", 1)),
        live_reviews=1,
        expect_remote=(("launched", ()),),
        expect_local=(("launched", ("a",)),),
    ),
    Scenario(
        "escalated_issue_skip",
        slots=(
            (
                "a",
                _slot(
                    issue_status="escalated",
                    issue_fields=(
                        ("escalation_reason", "max_rework_cycles_exceeded"),
                        ("reason_class", "mechanical"),
                        ("label_error", None),
                    ),
                ),
            ),
        ),
        expect_remote=(("launched", ()),),
        expect_local=(("launched", ("a",)),),
    ),
    Scenario(
        "quota_tail",
        slots=(("a", SlotSpec()),),
        launcher=(QUOTA_ERROR,),
        expect=(
            ("launched", ()),
            ("failed", ()),
        ),
    ),
    Scenario(
        "cap_escalation",
        slots=(
            (
                "a",
                _slot(
                    review_dispatch_attempt_count=3,
                    escalation_reasons_seen=[ATTEMPT_CAP_REASON],
                ),
            ),
        ),
        expect=(
            ("launched", ()),
            ("slots.a.claim.status", "escalated"),
            ("slots.a.claim.escalation_reason", ATTEMPT_CAP_REASON),
        ),
    ),
    Scenario(
        # At the attempts cap with a fresh failed claim: the PR path
        # escalates any candidate without a live Reviewer; the Local scan
        # holds the record inside the failed-claim wait and never escalates.
        "cap_preconditions",
        slots=(
            (
                "a",
                _slot(
                    **_failed(INSTANT_FRESH),
                    review_dispatch_attempt_count=3,
                    escalation_reasons_seen=[ATTEMPT_CAP_REASON],
                ),
            ),
        ),
        expect_remote=(("slots.a.claim.status", "escalated"),),
        expect_local=(
            ("launched", ()),
            ("slots.a.claim.status", "reviewing"),
        ),
    ),
    Scenario(
        # Seeded without issue_number: the PR path stamps it from the candidate
        # at the pending claim and at settle; the Local path never writes it.
        "issue_number_stamp",
        slots=(("a", _slot(drop=("issue_number",))),),
        expect=(("launched", ("a",)),),
    ),
    Scenario(
        "empty_selection",
        slots=(("a", _slot(**_pending(INSTANT_FRESH))),),
        expect=(("launched", ()),),
    ),
)

MATCHING_SCENARIOS: tuple[str, ...] = (
    "fresh_clean_launch",
    "missing_prompt",
    "process_cap",
    "turn_limit_miss_block",
    "failed_stale_redispatched",
    "dispatched_live_in_flight",
)


@dataclass(frozen=True)
class DeclaredDifference:
    """One known difference, as narrow as the row names it.

    ``paths`` are the outcome paths the row may exempt: an exact path, or a
    prefix ending in ``.``. ``when`` further limits it by scenario and values.
    Rows with ``observable=False`` name no paths and are exempt from the
    exercised-path test (the two entry points cannot show the difference).
    """

    name: str
    reason: str
    paths: tuple[str, ...]
    when: Callable[[Diff], bool] = lambda diff: True
    note: str = ""
    observable: bool = True

    def path_hit(self, path: str) -> str | None:
        for named in self.paths:
            if path == named or (named.endswith(".") and path.startswith(named)):
                return named
        return None

    def matches(self, diff: Diff) -> bool:
        return self.path_hit(diff.path) is not None and self.when(diff)


def _remote_missing(diff: Diff) -> bool:
    return diff.remote is MISSING


def _local_missing(diff: Diff) -> bool:
    return diff.local is MISSING


DECLARED_DIFFERENCES: tuple[DeclaredDifference, ...] = (
    DeclaredDifference(
        "Quota consequence",
        (
            "on a quota tail the PR path writes the per-repo reviewer-quota backoff "
            "(reviewer_quota record), the quota ledger and review_quota_exhausted inside "
            "the settle lock; the Local path writes the quota ledger only, at the hit "
            "outside any lock"
        ),
        (
            "reviewer_quota.",
            "events.review_quota_exhausted#0.",
            "events.order",
        ),
        when=lambda diff: diff.scenario == "quota_tail",
        note="permanent: the Operator kept this difference",
    ),
    DeclaredDifference(
        "issue_number stamp",
        (
            "the PR path writes issue_number onto the record at the pending claim and at "
            "settle; the Local path never writes it (scenario: a record seeded without "
            "issue_number)"
        ),
        ("slots.a.claim.issue_number",),
        when=lambda diff: diff.scenario == "issue_number_stamp",
    ),
    DeclaredDifference(
        "review_dispatch cadence",
        (
            "the PR path records review_dispatch on every pass that reaches the claim "
            "step, including with nothing selected; the Local path records it only when "
            "a Reviewer launched"
        ),
        ("events.review_dispatch#0.", "events.order"),
        when=lambda diff: (
            diff.local is MISSING
            or (
                diff.path == "events.order"
                and "review_dispatch" in (diff.remote or ())
                and "review_dispatch" not in (diff.local or ())
            )
        ),
    ),
    DeclaredDifference(
        "Event fields",
        (
            "the PR path review_dispatch also carries review_round_kinds, "
            "review_interdiff_counts and fleet fields, and review_dispatch_claim carries "
            "review_effort_assignments and fleet fields; the Local path review_dispatch "
            "carries pr_numbers and local, and review_dispatch_claim carries local and "
            "review_round_kinds"
        ),
        (
            "events.review_dispatch#0.payload.pr_numbers",
            "events.review_dispatch#0.payload.local",
            "events.review_dispatch#0.payload.review_round_kinds.",
            "events.review_dispatch#0.payload.review_interdiff_counts.",
            "events.review_dispatch_claim#0.payload.local",
            "events.review_dispatch_claim#0.payload.review_effort_assignments",
            "events.review_dispatch_claim#0.payload.review_round_kinds.",
        ),
    ),
    DeclaredDifference(
        "Cap Escalation bookkeeping",
        (
            "the PR path writes a failed claim through pr_extra and its "
            "review_dispatch_escalated carries attempt_count and turn_limit_miss_streak; "
            "the Local path writes status escalated and escalation_reason only, no "
            "failed claim, and its payload carries local"
        ),
        (
            "slots.a.claim.review_dispatch_status",
            "slots.a.claim.review_dispatch_failed_at",
            "slots.a.claim.review_dispatch_pending_at",
            "slots.a.claim.review_dispatched_at",
            "slots.a.claim.reviewer_pid",
            "slots.a.claim.reviewer_process_start_time",
            "events.review_dispatch_escalated#0.",
        ),
        when=lambda diff: (
            diff.scenario
            in (
                "cap_escalation",
                "cap_preconditions",
                "turn_limit_miss_block",
            )
        ),
    ),
    DeclaredDifference(
        "Cap Escalation preconditions",
        (
            "the PR path escalates any candidate not escalated, not merge-conflict "
            "routed, without a live Reviewer; the Local path only reviewing records not "
            "in flight, past the failed-claim wait, with no recorded Verdict and with a "
            "prompt"
        ),
        (
            "slots.a.claim.status",
            "slots.a.claim.escalation_reason",
            "slots.a.issue.status",
            "slots.a.issue.escalation_reason",
            "slots.a.issue.reason_class",
            "slots.a.issue.escalation_reasons_seen",
            "events.review_dispatch_escalated#0.",
            "events.lifecycle_transition#0.",
            "events.order",
        ),
        when=lambda diff: diff.scenario == "cap_preconditions",
        note="permanent: the Operator kept this difference",
    ),
    DeclaredDifference(
        "In-flight basis",
        (
            "the PR path counts capacity from live Reviewers (sessions.live_reviews); "
            "the Local path counts pending and dispatched claim fields"
        ),
        (
            "launched",
            "slots.a.claim.",
            "events.review_dispatch_claim#0.",
            "events.order",
        ),
        when=lambda diff: diff.scenario == "in_flight_basis",
    ),
    DeclaredDifference(
        "Stale pending claim",
        (
            "a pending claim older than 5 minutes is Claimable on the PR path; the "
            "Local path counts it in flight and skips it"
        ),
        (
            "launched",
            "slots.a.claim.",
            "events.review_dispatch_claim#0.",
            "events.order",
        ),
        when=lambda diff: diff.scenario == "stale_pending_claim",
    ),
    DeclaredDifference(
        "Dead dispatched claim backstop",
        (
            "a dispatched claim with a dead Reviewer and review_dispatched_at older "
            "than 15 minutes, or missing, is Claimable on the PR path; the Local path "
            "counts it in flight and skips it"
        ),
        (
            "launched",
            "slots.a.claim.",
            "events.review_dispatch_claim#0.",
            "events.order",
        ),
        when=lambda diff: diff.scenario == "dead_dispatched_backstop",
    ),
    DeclaredDifference(
        "Failed claim with no failed_at",
        ("Claimable on the PR path; held on the Local path"),
        (
            "launched",
            "slots.a.claim.",
            "events.review_dispatch_claim#0.",
            "events.order",
        ),
        when=lambda diff: diff.scenario == "failed_no_failed_at",
    ),
    DeclaredDifference(
        "Escalated issue skip",
        (
            "a candidate whose issue status is escalated is skipped on the PR path; "
            "the Local path does not check and claims the record"
        ),
        (
            "launched",
            "slots.a.claim.",
            "events.review_dispatch_claim#0.",
            "events.order",
        ),
        when=lambda diff: diff.scenario == "escalated_issue_skip",
    ),
    DeclaredDifference(
        "Prompt check order",
        (
            "inside the launch loop the PR path checks review-prompt.md before reading "
            "the head; the Local path reads the record and packet head first. Both "
            "dispatchers skip a record without a prompt before claiming it, so the "
            "order shows only if the prompt vanishes between scan and launch"
        ),
        (),
        observable=False,
    ),
)

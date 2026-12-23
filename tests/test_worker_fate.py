from __future__ import annotations


from datetime import timedelta

import pytest

from charlie_work.worker_fate import (
    Blocked,
    Completed,
    Crashed,
    EvidenceSource,
    FailureEvidence,
    Live,
    PushedWithoutPr,
    StaleReason,
    Stranded,
    Throttled,
    resolve_fate,
)
from charlie_work.worker import WorkerHealth
from _worker_fate_fixtures import (
    AFTER,
    BEFORE,
    DISPATCHED,
    NOW,
    _branch,
    _evidence,
    _outcome,
    _terminal,
)


@pytest.mark.parametrize("alive", [True, False])
def test_row1_blocked_beats_push_flags_regardless_of_liveness(alive: bool) -> None:
    outcome = _outcome(outcome="blocked", push_succeeded=True, head_sha="abc")
    evidence = _evidence(
        pid_alive=alive,
        worktree_outcome=outcome,
        branch=_branch(remote_head_sha="abc", open_pr_number=9),
    )
    fate = resolve_fate(evidence, now=NOW)
    assert isinstance(fate, Blocked)
    assert fate.basis.rule.startswith("R2")


def test_row1_blocked_reason_surfaces_from_raw() -> None:
    outcome = _outcome(outcome="blocked", raw={"reason": "needs human input"})
    fate = resolve_fate(_evidence(worktree_outcome=outcome), now=NOW)
    assert isinstance(fate, Blocked)
    assert fate.reason == "needs human input"


def test_row1_blocked_reason_none_when_absent() -> None:
    fate = resolve_fate(_evidence(worktree_outcome=_outcome(outcome="blocked")), now=NOW)
    assert isinstance(fate, Blocked)
    assert fate.reason is None


def test_row2_confirmed_push_with_open_pr_is_completed() -> None:
    outcome = _outcome(push_succeeded=True, head_sha="abc")
    evidence = _evidence(
        pid_alive=False,
        worktree_outcome=outcome,
        branch=_branch(remote_head_sha="abc", open_pr_number=42, pr_known=True),
    )
    fate = resolve_fate(evidence, now=NOW)
    assert isinstance(fate, Completed)
    assert fate.pr_number == 42
    assert fate.head_sha == "abc"


def test_row3_confirmed_push_no_open_pr_is_pushed_without_pr() -> None:
    outcome = _outcome(push_succeeded=True, head_sha="abc")
    evidence = _evidence(
        worktree_outcome=outcome,
        branch=_branch(remote_head_sha="abc", open_pr_number=None, pr_known=True),
    )
    fate = resolve_fate(evidence, now=NOW)
    assert isinstance(fate, PushedWithoutPr)
    assert fate.head_sha == "abc"


def test_row2_pr_created_claim_is_ignored_still_pushed_without_pr() -> None:
    outcome = _outcome(push_succeeded=True, pr_created=True, head_sha="abc")
    evidence = _evidence(
        worktree_outcome=outcome,
        branch=_branch(remote_head_sha="abc", open_pr_number=None, pr_known=True),
    )
    fate = resolve_fate(evidence, now=NOW)
    assert isinstance(fate, PushedWithoutPr)


def test_row2_push_confirmed_via_remote_ahead_when_head_unknown() -> None:
    outcome = _outcome(push_succeeded=True, head_sha=None)
    evidence = _evidence(
        worktree_outcome=outcome,
        branch=_branch(remote_head_sha=None, remote_ahead=2, open_pr_number=7),
    )
    fate = resolve_fate(evidence, now=NOW)
    assert isinstance(fate, Completed)
    assert fate.pr_number == 7


@pytest.mark.parametrize("alive", [True, False])
def test_pr_existence_unknown_falls_through_to_liveness(alive: bool) -> None:
    outcome = _outcome(push_succeeded=True, head_sha="abc")
    evidence = _evidence(
        pid_alive=alive,
        worktree_outcome=outcome,
        branch=_branch(remote_head_sha="abc", open_pr_number=None, pr_known=False),
    )
    fate = resolve_fate(evidence, now=NOW)
    if alive:
        assert isinstance(fate, Live)
    else:
        assert isinstance(fate, Crashed)


@pytest.mark.parametrize("alive", [True, False])
def test_row4_unconfirmed_push_with_unpushed_commits_is_stranded(alive: bool) -> None:
    outcome = _outcome(push_succeeded=True, head_sha=None)
    evidence = _evidence(
        pid_alive=alive,
        worktree_outcome=outcome,
        branch=_branch(remote_head_sha=None, remote_ahead=0, unpushed=2),
    )
    fate = resolve_fate(evidence, now=NOW)
    assert isinstance(fate, Stranded)
    assert fate.unpushed == 2
    assert fate.basis.rule.startswith("R3+R9")


def test_row4_known_head_mismatch_is_stale_not_unconfirmed_push() -> None:
    outcome = _outcome(push_succeeded=True, head_sha="claimed-sha")
    evidence = _evidence(
        pid_alive=True,
        health=WorkerHealth.HEALTHY,
        worktree_outcome=outcome,
        branch=_branch(remote_head_sha="different-sha", unpushed=2),
    )
    fate = resolve_fate(evidence, now=NOW)
    assert isinstance(fate, Live)
    assert any(s.reason == StaleReason.HEAD_MISMATCH for s in fate.basis.stale)


def test_row4_known_head_mismatch_dead_still_stranded_via_row6() -> None:
    outcome = _outcome(push_succeeded=True, head_sha="claimed-sha")
    evidence = _evidence(
        pid_alive=False,
        worktree_outcome=outcome,
        branch=_branch(remote_head_sha="different-sha", unpushed=2),
    )
    fate = resolve_fate(evidence, now=NOW)
    assert isinstance(fate, Stranded)
    assert fate.basis.outcome is None
    assert any(s.reason == StaleReason.HEAD_MISMATCH for s in fate.basis.stale)


def test_row4_no_remote_repo_is_still_stranded() -> None:
    outcome = _outcome(push_succeeded=True, head_sha="claimed-sha")
    evidence = _evidence(
        worktree_outcome=outcome,
        branch=_branch(remote_head_sha=None, remote_ahead=0, unpushed=1),
    )
    fate = resolve_fate(evidence, now=NOW)
    assert isinstance(fate, Stranded)


def test_row5_live_pid_with_no_decisive_evidence() -> None:
    evidence = _evidence(pid_alive=True, health=WorkerHealth.HEALTHY)
    fate = resolve_fate(evidence, now=NOW)
    assert isinstance(fate, Live)
    assert fate.health is WorkerHealth.HEALTHY
    assert fate.basis.pid_alive is True


def test_row5_live_pid_with_unconfirmed_and_unpushed_evidence_still_live() -> None:
    outcome = _outcome(push_succeeded=False)
    evidence = _evidence(pid_alive=True, worktree_outcome=outcome, health=WorkerHealth.STALLED)
    fate = resolve_fate(evidence, now=NOW)
    assert isinstance(fate, Live)
    assert fate.health is WorkerHealth.STALLED


def test_row6_dead_with_unpushed_commits_is_stranded() -> None:
    evidence = _evidence(pid_alive=False, branch=_branch(unpushed=3))
    fate = resolve_fate(evidence, now=NOW)
    assert isinstance(fate, Stranded)
    assert fate.unpushed == 3


def test_row6_remote_unknown_local_ahead_is_stranded_with_remote_unknown_rule() -> None:
    evidence = _evidence(pid_alive=False, branch=_branch(local_ahead=2))
    fate = resolve_fate(evidence, now=NOW)
    assert isinstance(fate, Stranded)
    assert fate.unpushed == 2
    assert fate.basis.rule == "R3+R9-remote-unknown"


def test_row6_local_ahead_ignored_when_remote_known() -> None:
    evidence = _evidence(pid_alive=False, branch=_branch(local_ahead=2, remote_ahead=0))
    fate = resolve_fate(evidence, now=NOW)
    assert isinstance(fate, Crashed)
    evidence = _evidence(pid_alive=False, branch=_branch(local_ahead=2, remote_head_sha="abc"))
    assert isinstance(resolve_fate(evidence, now=NOW), Crashed)
    evidence = _evidence(pid_alive=False, branch=_branch(local_ahead=5, unpushed=1))
    fate = resolve_fate(evidence, now=NOW)
    assert isinstance(fate, Stranded)
    assert fate.unpushed == 1
    assert fate.basis.rule == "R3+R9"


def test_row6_stranded_carries_throttle_failure_ahead_of_row7() -> None:
    failure = FailureEvidence(
        kind="rate_limited", throttled_until=NOW + timedelta(minutes=10), fresh=True
    )
    evidence = _evidence(pid_alive=False, branch=_branch(unpushed=1), failure=failure)
    fate = resolve_fate(evidence, now=NOW)
    assert isinstance(fate, Stranded)
    assert fate.failure is failure


def test_row7_dead_no_outcome_throttled() -> None:
    failure = FailureEvidence(
        kind="rate_limited", throttled_until=NOW + timedelta(minutes=5), fresh=False
    )
    evidence = _evidence(pid_alive=False, failure=failure)
    fate = resolve_fate(evidence, now=NOW)
    assert isinstance(fate, Throttled)
    assert fate.failure is failure


def test_row7_provider_suspended_is_not_a_throttle_kind() -> None:
    failure = FailureEvidence(kind="provider_suspended", throttled_until=None, fresh=True)
    evidence = _evidence(pid_alive=False, failure=failure)
    fate = resolve_fate(evidence, now=NOW)
    assert isinstance(fate, Crashed)
    assert fate.failure is failure


@pytest.mark.parametrize("kind", ["quota_exhausted", "rate_limited", "provider_auth"])
def test_row7_every_throttle_kind_routes_to_throttled(kind: str) -> None:
    failure = FailureEvidence(kind=kind, throttled_until=NOW, fresh=True)
    fate = resolve_fate(_evidence(pid_alive=False, failure=failure), now=NOW)
    assert isinstance(fate, Throttled)


def test_row8_clean_exit_with_open_pr_is_completed() -> None:
    terminal = _terminal(ended_at=AFTER, exit_code=0)
    evidence = _evidence(
        pid_alive=False,
        terminal=terminal,
        branch=_branch(remote_head_sha="head", open_pr_number=3),
    )
    fate = resolve_fate(evidence, now=NOW)
    assert isinstance(fate, Completed)
    assert fate.pr_number == 3
    assert fate.head_sha == "head"


def test_row8_clean_exit_with_ahead_commits_no_pr_is_pushed_without_pr() -> None:
    terminal = _terminal(ended_at=AFTER, exit_code=0)
    evidence = _evidence(pid_alive=False, terminal=terminal, branch=_branch(remote_ahead=1))
    fate = resolve_fate(evidence, now=NOW)
    assert isinstance(fate, PushedWithoutPr)


def test_row8_stale_exit_code_is_ignored_not_just_the_rule() -> None:
    terminal = _terminal(ended_at=BEFORE, exit_code=0)
    evidence = _evidence(pid_alive=False, terminal=terminal, branch=_branch())
    fate = resolve_fate(evidence, now=NOW)
    assert isinstance(fate, Crashed)
    assert fate.basis.exit_code is None
    assert any(s.reason == StaleReason.OLDER_THAN_DISPATCH for s in fate.basis.stale)


def test_row9_no_terminal_no_outcome_remote_ahead_is_pushed_without_pr() -> None:
    evidence = _evidence(pid_alive=False, terminal=None, branch=_branch(remote_ahead=1))
    fate = resolve_fate(evidence, now=NOW)
    assert isinstance(fate, PushedWithoutPr)


def test_row9_nonzero_exit_with_remote_ahead_still_credited() -> None:
    terminal = _terminal(ended_at=AFTER, exit_code=1)
    evidence = _evidence(
        pid_alive=False, terminal=terminal, branch=_branch(remote_ahead=2, open_pr_number=11)
    )
    fate = resolve_fate(evidence, now=NOW)
    assert isinstance(fate, Completed)
    assert fate.pr_number == 11


def test_row9_non_confirming_outcome_still_defers_to_remote_evidence() -> None:
    outcome = _outcome(outcome="rework_requested", push_succeeded=False)
    evidence = _evidence(
        pid_alive=False,
        terminal=None,
        worktree_outcome=outcome,
        branch=_branch(remote_ahead=1),
    )
    fate = resolve_fate(evidence, now=NOW)
    assert isinstance(fate, PushedWithoutPr)


def test_row9_outcome_missing_push_field_still_defers_to_remote_evidence() -> None:
    outcome = _outcome(outcome="completed")
    evidence = _evidence(
        pid_alive=False,
        terminal=None,
        worktree_outcome=outcome,
        branch=_branch(remote_ahead=1, open_pr_number=7),
    )
    fate = resolve_fate(evidence, now=NOW)
    assert isinstance(fate, Completed)
    assert fate.pr_number == 7


def test_row9_self_reported_push_with_no_evidence_still_defers_not_credited() -> None:
    outcome = _outcome(outcome="completed", push_succeeded=True, head_sha=None)
    evidence = _evidence(
        pid_alive=False,
        terminal=None,
        worktree_outcome=outcome,
        branch=_branch(remote_ahead=None, remote_head_sha=None),
    )
    fate = resolve_fate(evidence, now=NOW)
    assert isinstance(fate, Crashed)


def test_row10_dead_with_nothing_to_credit_is_crashed() -> None:
    fate = resolve_fate(_evidence(pid_alive=False), now=NOW)
    assert isinstance(fate, Crashed)
    assert fate.failure is None


def test_row10_carries_non_throttle_failure() -> None:
    failure = FailureEvidence(kind="launch_failed", throttled_until=None, fresh=True)
    fate = resolve_fate(_evidence(pid_alive=False, failure=failure), now=NOW)
    assert isinstance(fate, Crashed)
    assert fate.failure is failure


def test_freshness_stale_outcome_ignored_next_candidate_used() -> None:
    stale_terminal_outcome = _outcome(
        source=EvidenceSource.TERMINAL, written_at=BEFORE, outcome="blocked"
    )
    terminal = _terminal(ended_at=AFTER, exit_code=None, outcome=stale_terminal_outcome)
    fresh_worktree_outcome = _outcome(
        source=EvidenceSource.WORKTREE, written_at=AFTER, outcome="blocked"
    )
    fate = resolve_fate(
        _evidence(terminal=terminal, worktree_outcome=fresh_worktree_outcome), now=NOW
    )
    assert isinstance(fate, Blocked)
    assert fate.basis.outcome is fresh_worktree_outcome
    assert any(
        s.source == EvidenceSource.TERMINAL and s.reason == StaleReason.OLDER_THAN_DISPATCH
        for s in fate.basis.stale
    )


def test_freshness_stale_outcome_ignored_nothing_left_falls_through() -> None:
    stale_outcome = _outcome(written_at=BEFORE, outcome="blocked")
    evidence = _evidence(
        worktree_outcome=stale_outcome, pid_alive=True, health=WorkerHealth.HEALTHY
    )
    fate = resolve_fate(evidence, now=NOW)
    assert isinstance(fate, Live)


def test_freshness_head_mismatch_marks_stale() -> None:
    outcome = _outcome(written_at=AFTER, outcome="blocked", head_sha="stale-head")
    evidence = _evidence(
        worktree_outcome=outcome,
        pid_alive=True,
        health=WorkerHealth.HEALTHY,
        branch=_branch(remote_head_sha="live-head"),
    )
    fate = resolve_fate(evidence, now=NOW)
    assert isinstance(fate, Live)
    assert any(s.reason == StaleReason.HEAD_MISMATCH for s in fate.basis.stale)


def test_freshness_terminal_wins_over_worktree_when_both_fresh() -> None:
    terminal_outcome = _outcome(
        source=EvidenceSource.TERMINAL, written_at=AFTER, outcome="blocked"
    )
    terminal = _terminal(ended_at=AFTER, outcome=terminal_outcome)
    worktree_outcome = _outcome(source=EvidenceSource.WORKTREE, written_at=AFTER, outcome=None)
    fate = resolve_fate(_evidence(terminal=terminal, worktree_outcome=worktree_outcome), now=NOW)
    assert isinstance(fate, Blocked)
    assert fate.basis.outcome is terminal_outcome


def test_freshness_empty_terminal_claim_is_not_decisive_falls_through_to_worktree() -> None:
    terminal = _terminal(ended_at=AFTER, exit_code=0, outcome=None)
    worktree_outcome = _outcome(written_at=AFTER, outcome="blocked")
    fate = resolve_fate(_evidence(terminal=terminal, worktree_outcome=worktree_outcome), now=NOW)
    assert isinstance(fate, Blocked)
    assert fate.basis.outcome is worktree_outcome
    assert fate.basis.stale == ()


def test_freshness_empty_outcome_evidence_object_is_not_decisive_falls_through() -> None:
    empty_terminal_outcome = _outcome(source=EvidenceSource.TERMINAL, written_at=AFTER)
    terminal = _terminal(ended_at=AFTER, exit_code=0, outcome=empty_terminal_outcome)
    worktree_outcome = _outcome(written_at=AFTER, outcome="blocked")
    fate = resolve_fate(_evidence(terminal=terminal, worktree_outcome=worktree_outcome), now=NOW)
    assert isinstance(fate, Blocked)
    assert fate.basis.outcome is worktree_outcome
    assert fate.basis.stale == ()


def test_freshness_legacy_mode_accepts_and_tags_rule_suffix() -> None:
    outcome = _outcome(written_at=None, outcome="blocked")
    fate = resolve_fate(_evidence(dispatched_at=None, worktree_outcome=outcome), now=NOW)
    assert isinstance(fate, Blocked)
    assert fate.basis.rule.endswith("-nodispatch")


def test_freshness_written_at_unknown_with_dispatch_known_is_stale() -> None:
    outcome = _outcome(written_at=None, outcome="blocked")
    evidence = _evidence(
        dispatched_at=DISPATCHED,
        worktree_outcome=outcome,
        pid_alive=True,
        health=WorkerHealth.HEALTHY,
    )
    fate = resolve_fate(evidence, now=NOW)
    assert isinstance(fate, Live)
    assert any(s.reason == StaleReason.OLDER_THAN_DISPATCH for s in fate.basis.stale)

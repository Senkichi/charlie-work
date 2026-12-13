"""Decision table for the State-cache exclusion scan shared by fresh dispatch."""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Collection, Mapping, Sequence
from typing import Any, NoReturn

import pytest

from charlie_work.dispatch_exclusions import StateCacheExclusions, scan_state_cache_exclusions


def _scan(
    issues: Mapping[str, Any],
    *,
    open_pr_issues: Collection[int] = frozenset(),
    live_worker_issues: Collection[int] = frozenset(),
    worker_alive: Callable[[Mapping[str, Any]], bool] | None = None,
    claim_stale: Callable[[Any], bool] | None = None,
    recent_failed_attempts: Callable[[Mapping[str, Any]], Sequence[str]] | None = None,
    max_auto_redispatch: int = 1,
) -> StateCacheExclusions:
    return scan_state_cache_exclusions(
        issues,
        open_pr_issues=open_pr_issues,
        live_worker_issues=live_worker_issues,
        worker_alive=worker_alive if worker_alive is not None else (lambda entry: False),
        claim_stale=claim_stale if claim_stale is not None else (lambda timestamp: True),
        recent_failed_attempts=(
            recent_failed_attempts if recent_failed_attempts is not None else (lambda entry: ())
        ),
        max_auto_redispatch=max_auto_redispatch,
    )


@pytest.mark.parametrize(
    ("claim_stale_result", "expected"),
    [(False, frozenset({123})), (True, frozenset())],
    ids=["fresh_claim", "stale_claim"],
)
def test_a_fresh_claim_is_live_and_a_stale_one_is_not(
    claim_stale_result: bool, expected: frozenset[int]
) -> None:
    result = _scan(
        {"123": {"status": "dispatch_pending", "dispatch_pending_at": "stamp"}},
        claim_stale=lambda timestamp: claim_stale_result,
    )

    assert result.live_dispatched == expected
    assert result.dispatch_blocked == frozenset()


@pytest.mark.parametrize(
    ("live_session", "worker_alive_result", "open_pr", "expected"),
    [
        (True, False, False, True),
        (False, True, False, True),
        (False, False, True, True),
        (False, False, False, False),
    ],
    ids=["live_session", "live_worker", "open_pr", "none_live"],
)
def test_a_dispatched_issue_is_live_with_a_worker_a_live_session_or_an_open_pr(
    live_session: bool, worker_alive_result: bool, open_pr: bool, expected: bool
) -> None:
    result = _scan(
        {"123": {"status": "dispatched"}},
        open_pr_issues=frozenset({123} if open_pr else ()),
        live_worker_issues=frozenset({123} if live_session else ()),
        worker_alive=lambda entry: worker_alive_result,
    )

    assert (123 in result.live_dispatched) is expected
    assert result.dispatch_blocked == frozenset()


def test_worker_liveness_is_probed_once_per_dispatched_entry_only() -> None:
    probed_entries: list[Mapping[str, Any]] = []

    def worker_alive(entry: Mapping[str, Any]) -> bool:
        probed_entries.append(entry)
        return False

    issues = {
        "1": {"status": "dispatched"},
        "2": {"status": "dispatch_pending", "dispatch_pending_at": "stamp"},
        "3": {"status": "escalated"},
        "4": {"status": "dispatch_failed"},
        "5": {"status": "dispatched"},
        "6": {"status": "unknown"},
    }

    result = _scan(
        issues,
        open_pr_issues={5},
        live_worker_issues={1},
        worker_alive=worker_alive,
    )

    assert probed_entries == [issues["1"], issues["5"]]
    assert result.live_dispatched == frozenset({1, 5})


def test_escalated_is_blocked_without_counting_attempts() -> None:
    def recent_failed_attempts(entry: Mapping[str, Any]) -> Sequence[str]:
        raise AssertionError("escalated entries must not count dispatch-failed attempts")

    result = _scan(
        {"123": {"status": "escalated"}},
        recent_failed_attempts=recent_failed_attempts,
    )

    assert result.live_dispatched == frozenset()
    assert result.dispatch_blocked == frozenset({123})


@pytest.mark.parametrize(
    ("attempt_count", "cap", "expected"),
    [(1, 1, False), (2, 1, True), (1, 0, True)],
    ids=["at_cap", "past_cap", "zero_cap_with_one_attempt"],
)
def test_dispatch_failed_is_blocked_only_past_the_cap(
    attempt_count: int, cap: int, expected: bool
) -> None:
    result = _scan(
        {"123": {"status": "dispatch_failed"}},
        recent_failed_attempts=lambda entry: tuple("x" for _ in range(attempt_count)),
        max_auto_redispatch=cap,
    )

    assert result.live_dispatched == frozenset()
    assert (123 in result.dispatch_blocked) is expected


def test_non_mapping_entries_and_unknown_statuses_are_skipped() -> None:
    def forbidden_callable(value: object) -> NoReturn:
        raise AssertionError("skipped entries must not reach the policy callables")

    result = _scan(
        {
            "not-an-issue-number": None,
            "also-not-an-issue-number": {"status": "queued"},
            "123": "not a mapping",
        },
        worker_alive=forbidden_callable,
        claim_stale=forbidden_callable,
        recent_failed_attempts=forbidden_callable,
    )

    assert result.live_dispatched == frozenset()
    assert result.dispatch_blocked == frozenset()


def test_the_exclusions_value_is_frozen() -> None:
    result = _scan({})

    assert isinstance(result.live_dispatched, frozenset)
    assert isinstance(result.dispatch_blocked, frozenset)
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.live_dispatched = frozenset({123})

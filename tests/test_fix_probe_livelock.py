from __future__ import annotations

from datetime import UTC, datetime, timedelta

from charlie_work.workflow import _is_review_dispatchable


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _state_with_dead_dispatched_claim(now: datetime, minutes_old: float) -> dict:
    return {
        "prs": {
            "540": {
                "number": 540,
                "issue_number": 480,
                "review_dispatch_status": "review_dispatch_dispatched",
                "review_dispatched_at": _iso(now - timedelta(minutes=minutes_old)),
                "reviewer_pid": 999999999,
                "reviewer_process_start_time": 1.0,
            }
        }
    }


def test_dead_reviewer_claim_stays_held_through_sweep_window() -> None:
    now = datetime.now(UTC)
    state = _state_with_dead_dispatched_claim(now, minutes_old=6)

    assert _is_review_dispatchable(state, 540, {}, now=now) is False


def test_dead_reviewer_claim_frees_after_orphan_backstop() -> None:
    now = datetime.now(UTC)
    state = _state_with_dead_dispatched_claim(now, minutes_old=20)

    assert _is_review_dispatchable(state, 540, {}, now=now) is True


def test_live_reviewer_claim_never_dispatchable() -> None:
    now = datetime.now(UTC)
    state = _state_with_dead_dispatched_claim(now, minutes_old=1)

    assert _is_review_dispatchable(state, 540, {}, now=now) is False

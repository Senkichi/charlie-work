"""Tests for pure workflow-run planning decisions."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from charlie_work.workflow_run_plans import SupersededPlan, plan_superseded_cancels


def _run(run_id: int, status: str = "queued", created_at: str | None = None) -> dict[str, Any]:
    row: dict[str, Any] = {"databaseId": run_id, "status": status}
    if created_at is not None:
        row["createdAt"] = created_at
    return row


def _at(days: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()


_OLD = _run(1, created_at=_at(0))
_MIDDLE = _run(2, created_at=_at(1))
_NEW = _run(3, created_at=_at(2))
_EQUAL_AT = _at(3)
_EQUAL_A = _run(4, created_at=_EQUAL_AT)
_EQUAL_B = _run(5, created_at=_EQUAL_AT)
_NO_DATE = _run(6)


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        ([], SupersededPlan(0, None, ())),
        ([_NEW], SupersededPlan(1, _NEW, ())),
        (
            [_OLD, _NEW, _MIDDLE],
            SupersededPlan(3, _NEW, (_MIDDLE, _OLD)),
        ),
        (
            [_run(7, status="in_progress", created_at=_at(4)), _OLD],
            SupersededPlan(1, _OLD, ()),
        ),
        (
            [_EQUAL_A, _EQUAL_B],
            SupersededPlan(2, _EQUAL_A, (_EQUAL_B,)),
        ),
        (
            [_NO_DATE, _OLD],
            SupersededPlan(2, _OLD, (_NO_DATE,)),
        ),
    ],
    ids=[
        "no-rows",
        "one-queued",
        "newest-kept-cancelled-newest-first",
        "non-queued-ignored",
        "equal-created-at-stable",
        "missing-created-at-last",
    ],
)
def test_plan_superseded_cancels(rows: list[dict[str, Any]], expected: SupersededPlan) -> None:
    assert plan_superseded_cancels(rows) == expected

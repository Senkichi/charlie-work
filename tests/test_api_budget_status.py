from __future__ import annotations

from charlie_work.api_budget import (
    BudgetStatus,
    DayBucket,
    Ledger,
    budget_status,
)
from charlie_work.config import ApiBudgetConfig


def test_budget_status_returns_budget_status_value() -> None:
    status = budget_status(Ledger(), ApiBudgetConfig(), "2026-07-22")
    assert isinstance(status, BudgetStatus)
    assert status.spent_today_usd == 0.0
    assert status.lifetime_spent_usd == 0.0


def test_budget_status_daily_exactly_at_cap_is_exhausted() -> None:
    budget = ApiBudgetConfig(
        max_usd_per_session=0.0,
        preflight_reserve_usd=1.0,
        max_usd_per_day=5.0,
        lifetime_usd=15.0,
    )
    ledger = Ledger(
        days={"2026-07-22": DayBucket(usd=5.0)},
        lifetime_usd=0.0,
    )
    status = budget_status(ledger, budget, "2026-07-22")
    assert status.daily_headroom is False
    assert status.spent_today_usd == 5.0


def test_budget_status_daily_exact_fit_launch_has_headroom() -> None:
    budget = ApiBudgetConfig(
        max_usd_per_session=0.0,
        preflight_reserve_usd=1.0,
        max_usd_per_day=5.0,
        lifetime_usd=15.0,
    )
    ledger = Ledger(
        days={"2026-07-22": DayBucket(usd=4.0)},
        lifetime_usd=0.0,
    )
    status = budget_status(ledger, budget, "2026-07-22")
    assert status.daily_headroom is True


def test_budget_status_daily_over_cap_exhausted() -> None:
    budget = ApiBudgetConfig(preflight_reserve_usd=1.0, max_usd_per_day=5.0, lifetime_usd=15.0)
    ledger = Ledger(days={"2026-07-22": DayBucket(usd=5.5)})
    assert budget_status(ledger, budget, "2026-07-22").daily_headroom is False


def test_budget_status_daily_uses_max_usd_per_session_as_reserve_when_set() -> None:
    budget = ApiBudgetConfig(
        max_usd_per_session=2.0,
        preflight_reserve_usd=1.0,
        max_usd_per_day=5.0,
        lifetime_usd=15.0,
    )
    ledger = Ledger(days={"2026-07-22": DayBucket(usd=3.0)})
    assert budget_status(ledger, budget, "2026-07-22").daily_headroom is True
    ledger_over = Ledger(days={"2026-07-22": DayBucket(usd=3.1)})
    assert budget_status(ledger_over, budget, "2026-07-22").daily_headroom is False


def test_budget_status_lifetime_exactly_at_cap_is_exhausted() -> None:
    budget = ApiBudgetConfig(max_usd_per_day=5.0, lifetime_usd=15.0)
    ledger = Ledger(lifetime_usd=15.0)
    status = budget_status(ledger, budget, "2026-07-22")
    assert status.lifetime_headroom is False
    assert status.lifetime_spent_usd == 15.0


def test_budget_status_lifetime_below_cap_has_headroom() -> None:
    budget = ApiBudgetConfig(max_usd_per_day=5.0, lifetime_usd=15.0)
    ledger = Ledger(lifetime_usd=14.99)
    assert budget_status(ledger, budget, "2026-07-22").lifetime_headroom is True


def test_budget_status_lifetime_over_cap_exhausted() -> None:
    budget = ApiBudgetConfig(max_usd_per_day=5.0, lifetime_usd=15.0)
    ledger = Ledger(lifetime_usd=15.01)
    assert budget_status(ledger, budget, "2026-07-22").lifetime_headroom is False


def test_budget_status_uses_today_bucket_only() -> None:
    budget = ApiBudgetConfig(preflight_reserve_usd=1.0, max_usd_per_day=5.0, lifetime_usd=15.0)
    ledger = Ledger(
        days={
            "2026-07-21": DayBucket(usd=5.0),
            "2026-07-22": DayBucket(usd=0.0),
        }
    )
    status = budget_status(ledger, budget, "2026-07-22")
    assert status.spent_today_usd == 0.0
    assert status.daily_headroom is True


def test_budget_status_daily_reserve_zero_at_cap_allows_headroom() -> None:
    budget = ApiBudgetConfig(
        max_usd_per_session=0.0,
        preflight_reserve_usd=0.0,
        max_usd_per_day=5.0,
        lifetime_usd=15.0,
    )
    ledger = Ledger(days={"2026-07-22": DayBucket(usd=5.0)})
    status = budget_status(ledger, budget, "2026-07-22")
    assert status.daily_headroom is True
    over = Ledger(days={"2026-07-22": DayBucket(usd=5.01)})
    assert budget_status(over, budget, "2026-07-22").daily_headroom is False

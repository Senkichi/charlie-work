from __future__ import annotations

from datetime import (
    UTC,
    datetime,
    timedelta,
)
from pathlib import Path
from typing import Any
from charlie_work.state import is_throttled


def future_timestamp(*, days: int = 3650) -> str:
    return (datetime.now(UTC) + timedelta(days=days)).isoformat().replace("+00:00", "Z")


def test_clear_reviewer_quota_drops_alerted_at() -> None:
    from charlie_work.state import (
        clear_reviewer_quota,
        mark_reviewer_quota_alerted,
        set_reviewer_quota_exhausted,
    )

    state: dict[str, Any] = {"version": 1, "issues": {}, "prs": {}, "events": []}
    state = set_reviewer_quota_exhausted(
        state, throttled_until="2026-08-01T00:00:00Z", probe_after="2026-08-01T00:00:00Z"
    )
    state = mark_reviewer_quota_alerted(state)
    assert "alerted_at" in state["reviewer_quota"]

    cleared = clear_reviewer_quota(state)

    assert "alerted_at" not in cleared["reviewer_quota"]
    assert "throttled_until" not in cleared["reviewer_quota"]


def test_defer_reviewer_probe_after_bumps_past_probe_after() -> None:
    from charlie_work.state import defer_reviewer_probe_after, set_reviewer_quota_exhausted

    state: dict[str, Any] = {"version": 1, "issues": {}, "prs": {}, "events": []}
    state = set_reviewer_quota_exhausted(
        state,
        throttled_until="2099-01-01T00:00:00Z",
        probe_after="2020-01-01T00:00:00Z",
    )
    result = defer_reviewer_probe_after(state, "2026-08-01T00:30:00Z")
    assert result["reviewer_quota"]["probe_after"] == "2026-08-01T00:30:00Z"
    assert result["reviewer_quota"]["throttled_until"] == "2099-01-01T00:00:00Z"


def test_defer_reviewer_probe_after_noop_when_quota_not_exhausted() -> None:
    from charlie_work.state import defer_reviewer_probe_after

    state: dict[str, Any] = {"version": 1, "issues": {}, "prs": {}, "events": []}
    result = defer_reviewer_probe_after(state, "2026-08-01T00:30:00Z")
    assert "probe_after" not in result.get("reviewer_quota", {})


def test_defer_reviewer_probe_after_never_moves_earlier() -> None:
    from charlie_work.state import defer_reviewer_probe_after, set_reviewer_quota_exhausted

    state: dict[str, Any] = {"version": 1, "issues": {}, "prs": {}, "events": []}
    state = set_reviewer_quota_exhausted(
        state,
        throttled_until="2099-01-01T00:00:00Z",
        probe_after="2026-08-01T04:00:00Z",
    )
    result = defer_reviewer_probe_after(state, "2026-08-01T00:30:00Z")
    assert result["reviewer_quota"]["probe_after"] == "2026-08-01T04:00:00Z"


def test_defer_reviewer_probe_after_overwrites_malformed_current() -> None:
    from charlie_work.state import defer_reviewer_probe_after, set_reviewer_quota_exhausted

    state: dict[str, Any] = {"version": 1, "issues": {}, "prs": {}, "events": []}
    state = set_reviewer_quota_exhausted(
        state,
        throttled_until="2099-01-01T00:00:00Z",
        probe_after="not-a-timestamp",
    )
    result = defer_reviewer_probe_after(state, "2026-08-01T00:30:00Z")
    assert result["reviewer_quota"]["probe_after"] == "2026-08-01T00:30:00Z"


def test_set_throttled_until_records_reason_and_adapter_kind() -> None:
    from charlie_work.state import empty_state, set_throttled_until

    state = set_throttled_until(
        empty_state(),
        "2026-08-01T00:00:00Z",
        source="test",
        reason="quota_exhausted",
        adapter_kind="claude-code",
    )

    assert state["throttled_until"] == "2026-08-01T00:00:00Z"
    assert state["throttle_reason"] == "quota_exhausted"
    assert state["throttle_adapter_kind"] == "claude-code"


def test_set_throttled_until_defaults_reason_and_adapter_kind_to_none() -> None:
    from charlie_work.state import empty_state, set_throttled_until

    state = set_throttled_until(empty_state(), "2026-08-01T00:00:00Z", source="test")

    assert state["throttle_reason"] is None
    assert state["throttle_adapter_kind"] is None


def test_quota_probe_arm_disarm_and_due_lifecycle() -> None:
    from datetime import UTC, datetime, timedelta

    from charlie_work.state import (
        arm_quota_probe,
        disarm_quota_probe,
        empty_state,
        is_quota_probe_armed,
        is_quota_probe_due,
    )

    state = empty_state()
    assert is_quota_probe_armed(state) is False
    assert is_quota_probe_due(state) is False

    future = (datetime.now(UTC) + timedelta(minutes=15)).isoformat().replace("+00:00", "Z")
    state = arm_quota_probe(state, future)
    assert is_quota_probe_armed(state) is True
    assert is_quota_probe_due(state) is False

    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat().replace("+00:00", "Z")
    state = arm_quota_probe(state, past)
    assert is_quota_probe_due(state) is True

    state = disarm_quota_probe(state)
    assert is_quota_probe_armed(state) is False


def test_is_quota_probe_due_treats_malformed_timestamp_as_due() -> None:
    from charlie_work.state import arm_quota_probe, empty_state, is_quota_probe_due

    state = arm_quota_probe(empty_state(), "not-a-timestamp")

    assert is_quota_probe_due(state) is True


def test_any_quota_exhausted_indicator_gate() -> None:
    from datetime import UTC, datetime, timedelta

    from charlie_work.state import (
        any_quota_exhausted_indicator,
        empty_state,
        set_reviewer_quota_exhausted,
        set_throttled_until,
    )

    assert any_quota_exhausted_indicator(empty_state()) is False

    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    root_throttled = set_throttled_until(
        empty_state(), future, source="test", reason="rate_limited"
    )
    assert any_quota_exhausted_indicator(root_throttled) is True

    reviewer_throttled = set_reviewer_quota_exhausted(
        empty_state(), throttled_until=future, probe_after=future
    )
    assert any_quota_exhausted_indicator(reviewer_throttled) is True


def test_clear_quota_throttles_clears_root_throttle_for_claude_code_or_unset_adapter() -> None:
    from charlie_work.state import clear_quota_throttles, empty_state, set_throttled_until

    for adapter_kind in (None, "claude-code"):
        state = set_throttled_until(
            empty_state(),
            "2026-08-01T00:00:00Z",
            source="test",
            reason="rate_limited",
            adapter_kind=adapter_kind,
        )

        cleared = clear_quota_throttles(state)

        assert cleared["throttled_until"] is None
        assert cleared["throttle_reason"] is None
        assert cleared["throttle_adapter_kind"] is None


def test_clear_quota_throttles_preserves_provider_auth_throttle() -> None:
    from charlie_work.state import clear_quota_throttles, empty_state, set_throttled_until

    state = set_throttled_until(
        empty_state(),
        "2026-08-01T00:00:00Z",
        source="test",
        reason="provider_auth",
        adapter_kind="claude-code",
    )

    cleared = clear_quota_throttles(state)

    assert cleared["throttled_until"] == "2026-08-01T00:00:00Z"
    assert cleared["throttle_reason"] == "provider_auth"


def test_clear_quota_throttles_preserves_non_claude_code_adapter_throttle() -> None:
    from charlie_work.state import clear_quota_throttles, empty_state, set_throttled_until

    for adapter_kind in ("devin", "api"):
        state = set_throttled_until(
            empty_state(),
            "2026-08-01T00:00:00Z",
            source="test",
            reason="rate_limited",
            adapter_kind=adapter_kind,
        )

        cleared = clear_quota_throttles(state)

        assert cleared["throttled_until"] == "2026-08-01T00:00:00Z"
        assert cleared["throttle_adapter_kind"] == adapter_kind


def test_clear_quota_throttles_always_clears_reviewer_quota_and_resets_probe_failures() -> None:
    from charlie_work.state import (
        clear_quota_throttles,
        empty_state,
        set_reviewer_quota_exhausted,
        set_throttled_until,
    )

    future = future_timestamp(days=3650)
    root_throttle = "2026-08-01T00:00:00Z"

    state = set_reviewer_quota_exhausted(empty_state(), throttled_until=future, probe_after=future)
    state = {
        **state,
        "reviewer_quota": {**state["reviewer_quota"], "consecutive_probe_failures": 3},
    }
    state = set_throttled_until(
        state, root_throttle, source="test", reason="rate_limited", adapter_kind="devin"
    )

    cleared = clear_quota_throttles(state)

    assert "throttled_until" not in cleared["reviewer_quota"]
    assert cleared["reviewer_quota"]["consecutive_probe_failures"] == 0
    assert cleared["throttled_until"] == root_throttle


def test_clear_quota_throttles_resets_the_stamped_role_key() -> None:
    from charlie_work.state import clear_quota_throttles, empty_state, set_throttled_until

    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    state = set_throttled_until(
        empty_state(),
        future,
        source="test",
        reason="rate_limited",
        adapter_kind="claude-code",
        harness="devin-shell",
        model="swe-2-high",
    )

    cleared = clear_quota_throttles(state)

    assert cleared["throttled_until"] is None
    assert cleared["throttle_harness"] is None
    assert cleared["throttle_model"] is None


def test_clear_quota_throttles_records_last_probe_cleared_at() -> None:
    from charlie_work.state import (
        clear_quota_throttles,
        clear_reviewer_quota,
        empty_state,
        reviewer_quota_last_probe_cleared_at,
        set_reviewer_quota_exhausted,
        set_throttled_until,
    )

    state = set_reviewer_quota_exhausted(
        empty_state(), throttled_until="2026-08-01T00:00:00Z", probe_after="2026-08-01T00:00:00Z"
    )
    cleared = clear_quota_throttles(state)
    assert reviewer_quota_last_probe_cleared_at(cleared) is not None
    assert "throttled_until" not in cleared["reviewer_quota"]

    root_only = set_throttled_until(
        empty_state(),
        "2026-08-01T00:00:00Z",
        source="test",
        reason="rate_limited",
        adapter_kind="claude-code",
    )
    cleared_root = clear_quota_throttles(root_only)
    assert reviewer_quota_last_probe_cleared_at(cleared_root) is not None
    assert "throttled_until" not in cleared_root["reviewer_quota"]

    re_exhausted = set_reviewer_quota_exhausted(
        cleared_root, throttled_until="2026-09-01T00:00:00Z", probe_after="2026-09-01T00:00:00Z"
    )
    re_cleared = clear_reviewer_quota(re_exhausted)
    assert reviewer_quota_last_probe_cleared_at(
        re_cleared
    ) == reviewer_quota_last_probe_cleared_at(cleared_root)


def test_is_throttled_checks_against_current_time(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    future_time = datetime.now(UTC) + timedelta(hours=1)
    throttled_until = future_time.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    state = {"throttled_until": throttled_until}
    assert is_throttled(state) is True

    past_time = datetime.now(UTC) - timedelta(hours=1)
    throttled_until = past_time.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    state = {"throttled_until": throttled_until}
    assert is_throttled(state) is False

    state = {"throttled_until": None}
    assert is_throttled(state) is False

    state = {"throttled_until": "invalid-timestamp"}
    assert is_throttled(state) is False

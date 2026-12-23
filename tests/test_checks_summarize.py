from __future__ import annotations

from charlie_work.checks import summarize_checks


def test_summarize_checks_skipped_required_check_not_failing() -> None:
    checks = [{"name": "Tests passed", "state": "SKIPPED"}]
    summary = summarize_checks(checks, ("Tests passed",))
    assert "Tests passed" not in summary.failed
    assert "Tests passed" not in summary.infra_failed
    assert summary.ready is True


def test_summarize_checks_neutral_required_check_not_failing() -> None:
    checks = [{"name": "Tests passed", "state": "NEUTRAL"}]
    summary = summarize_checks(checks, ("Tests passed",))
    assert "Tests passed" not in summary.failed
    assert "Tests passed" not in summary.infra_failed
    assert summary.ready is True


def test_summarize_checks_requires_all_configured_checks() -> None:
    checks = [
        {"name": "Tests passed", "state": "SUCCESS"},
        {"name": "Lint & Format", "bucket": "pass"},
        {"name": "Pre-commit", "state": "FAILURE"},
    ]

    summary = summarize_checks(checks, ("Tests passed", "Lint & Format", "Pre-commit"))

    assert summary.ready is False
    assert summary.passed == ("Tests passed", "Lint & Format")
    assert summary.failed == ("Pre-commit",)
    assert summary.infra_failed == ()


def test_summarize_checks_duplicate_runs_failure_then_success() -> None:
    checks = [
        {"name": "test", "state": "FAILURE"},
        {"name": "test", "state": "SUCCESS"},
    ]

    summary = summarize_checks(checks, ("test",))

    assert summary.ready is False
    assert summary.failed == ("test",)
    assert summary.passed == ()
    assert summary.infra_failed == ()


def test_summarize_checks_duplicate_runs_success_then_failure() -> None:
    checks = [
        {"name": "test", "state": "SUCCESS"},
        {"name": "test", "state": "FAILURE"},
    ]

    summary = summarize_checks(checks, ("test",))

    assert summary.ready is False
    assert summary.failed == ("test",)
    assert summary.passed == ()
    assert summary.infra_failed == ()


def test_summarize_checks_duplicate_runs_all_success() -> None:
    checks = [
        {"name": "test", "state": "SUCCESS"},
        {"name": "test", "state": "SUCCESS"},
    ]

    summary = summarize_checks(checks, ("test",))

    assert summary.ready is True
    assert summary.passed == ("test",)
    assert summary.failed == ()
    assert summary.infra_failed == ()


def test_summarize_checks_duplicate_runs_pending_then_success() -> None:
    checks = [
        {"name": "test", "state": "PENDING"},
        {"name": "test", "state": "SUCCESS"},
    ]

    summary = summarize_checks(checks, ("test",))

    assert summary.ready is False
    assert summary.pending == ("test",)
    assert summary.passed == ()
    assert summary.failed == ()
    assert summary.infra_failed == ()


def test_summarize_checks_duplicate_runs_failure_then_pending() -> None:
    checks = [
        {"name": "test", "state": "FAILURE"},
        {"name": "test", "state": "PENDING"},
    ]

    summary = summarize_checks(checks, ("test",))

    assert summary.ready is False
    assert summary.failed == ("test",)
    assert summary.pending == ()
    assert summary.infra_failed == ()


def test_summarize_checks_empty_state_and_bucket_classifies_as_pending() -> None:
    checks = [
        {"name": "test", "state": None, "bucket": None},
    ]

    summary = summarize_checks(checks, ("test",))

    assert summary.ready is False
    assert summary.pending == ("test",)
    assert summary.failed == ()
    assert summary.infra_failed == ()


def test_summarize_checks_empty_string_state_and_bucket_classifies_as_pending() -> None:
    checks = [
        {"name": "test", "state": "", "bucket": ""},
    ]

    summary = summarize_checks(checks, ("test",))

    assert summary.ready is False
    assert summary.pending == ("test",)
    assert summary.failed == ()


def test_summarize_checks_cancelled_classifies_as_infra_failed() -> None:
    checks = [
        {"name": "test", "state": "CANCELLED"},
    ]

    summary = summarize_checks(checks, ("test",))

    assert summary.ready is False
    assert summary.infra_failed == ("test",)
    assert summary.failed == ()
    assert summary.pending == ()


def test_summarize_checks_timed_out_classifies_as_infra_failed() -> None:
    checks = [
        {"name": "test", "state": "TIMED_OUT"},
    ]

    summary = summarize_checks(checks, ("test",))

    assert summary.ready is False
    assert summary.infra_failed == ("test",)
    assert summary.failed == ()


def test_summarize_checks_cancelled_case_insensitive() -> None:
    checks = [
        {"name": "test", "state": "cancelled"},
    ]

    summary = summarize_checks(checks, ("test",))

    assert summary.ready is False
    assert summary.infra_failed == ("test",)
    assert summary.failed == ()


def test_summarize_checks_mixed_cancelled_and_failure() -> None:
    checks = [
        {"name": "test1", "state": "CANCELLED"},
        {"name": "test2", "state": "FAILURE"},
    ]

    summary = summarize_checks(checks, ("test1", "test2"))

    assert summary.ready is False
    assert summary.infra_failed == ("test1",)
    assert summary.failed == ("test2",)
    assert summary.pending == ()


def test_summarize_checks_duplicate_runs_cancelled_then_success() -> None:
    checks = [
        {"name": "test", "state": "CANCELLED"},
        {"name": "test", "state": "SUCCESS"},
    ]

    summary = summarize_checks(checks, ("test",))

    assert summary.ready is False
    assert summary.infra_failed == ("test",)
    assert summary.failed == ()
    assert summary.pending == ()


def test_summarize_checks_failure_takes_priority_over_cancelled() -> None:
    checks = [
        {"name": "test", "state": "CANCELLED"},
        {"name": "test", "state": "FAILURE"},
    ]

    summary = summarize_checks(checks, ("test",))

    assert summary.ready is False
    assert summary.failed == ("test",)
    assert summary.infra_failed == ()
    assert summary.pending == ()


def test_summarize_checks_infra_failure_marker_classifies_as_infra_failed() -> None:
    checks = [
        {"name": "test", "state": "INFRA_FAILURE"},
    ]

    summary = summarize_checks(checks, ("test",))

    assert summary.ready is False
    assert summary.infra_failed == ("test",)
    assert summary.failed == ()
    assert summary.pending == ()


def test_summarize_checks_infra_failure_case_insensitive() -> None:
    checks = [
        {"name": "test", "state": "infra_failure"},
    ]

    summary = summarize_checks(checks, ("test",))

    assert summary.ready is False
    assert summary.infra_failed == ("test",)
    assert summary.failed == ()


def test_summarize_checks_failure_takes_priority_over_infra_failure() -> None:
    checks = [
        {"name": "test", "state": "INFRA_FAILURE"},
        {"name": "test", "state": "FAILURE"},
    ]

    summary = summarize_checks(checks, ("test",))

    assert summary.ready is False
    assert summary.failed == ("test",)
    assert summary.infra_failed == ()


def test_summarize_checks_none_returns_unavailable_required_checks() -> None:
    summary = summarize_checks(None, ("Tests",))

    assert summary.ready is False
    assert summary.unavailable == ("Tests",)
    assert summary.passed == ()
    assert summary.pending == ()
    assert summary.failed == ()


def test_summarize_checks_infra_blocked_marker_routed_to_infra_blocked_bucket() -> None:
    checks = [{"name": "Tests passed", "state": "INFRA_BLOCKED"}]
    summary = summarize_checks(checks, ("Tests passed",))

    assert summary.infra_blocked == ("Tests passed",)
    assert summary.failed == ()
    assert summary.infra_failed == ()
    assert summary.ready is False


def test_summarize_checks_infra_blocked_does_not_affect_ready_when_empty() -> None:
    checks = [{"name": "Tests passed", "state": "SUCCESS"}]
    summary = summarize_checks(checks, ("Tests passed",))

    assert summary.infra_blocked == ()
    assert summary.ready is True


def test_summarize_checks_failed_takes_precedence_over_infra_blocked() -> None:
    checks = [
        {"name": "Tests passed", "state": "INFRA_BLOCKED"},
        {"name": "Tests passed", "state": "FAILURE"},
    ]
    summary = summarize_checks(checks, ("Tests passed",))

    assert summary.failed == ("Tests passed",)
    assert summary.infra_blocked == ()
    assert summary.missing == ()

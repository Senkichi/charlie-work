from __future__ import annotations

from _checks_fixtures import REQUIRED, _link

from charlie_work.checks import (
    InfraRerunResult,
    classify_infra_failures,
    summarize_checks,
)


def test_classify_infra_first_cancel_triggers_rerun() -> None:
    checks = [
        {"name": "Tests passed", "state": "CANCELLED", "link": _link(100, 1)},
        {"name": "Lint & Format", "bucket": "pass"},
    ]
    result = classify_infra_failures(
        checks,
        REQUIRED,
        pr_state=None,
        head_sha="sha-1",
    )
    assert result == InfraRerunResult(
        rerun_run_ids=(100,),
        infra_rerun_attempts={"sha-1": {"Tests passed": {"100": 1}}},
        definitive_failed=(),
    )


def test_classify_infra_second_cancel_still_under_cap_triggers_rerun_again() -> None:
    checks = [
        {"name": "Tests passed", "state": "CANCELLED", "link": _link(100, 1)},
        {"name": "Lint & Format", "bucket": "pass"},
    ]
    pr_state = {"infra_rerun_attempts": {"sha-1": {"Tests passed": {"100": 1}}}}
    result = classify_infra_failures(
        checks,
        REQUIRED,
        pr_state,
        head_sha="sha-1",
    )
    assert result.rerun_run_ids == (100,)
    assert result.definitive_failed == ()
    assert result.infra_rerun_attempts == {"sha-1": {"Tests passed": {"100": 2}}}


def test_classify_infra_cap_exhausted_is_definitive_and_does_not_rerun() -> None:
    checks = [
        {"name": "Tests passed", "state": "CANCELLED", "link": _link(100, 1)},
        {"name": "Lint & Format", "bucket": "pass"},
    ]
    pr_state = {"infra_rerun_attempts": {"sha-1": {"Tests passed": {"100": 2}}}}
    result = classify_infra_failures(
        checks,
        REQUIRED,
        pr_state,
        head_sha="sha-1",
    )
    assert result.rerun_run_ids == ()
    assert result.definitive_failed == ("Tests passed",)
    assert result.infra_rerun_attempts == {"sha-1": {"Tests passed": {"100": 2}}}


def test_classify_infra_custom_attempt_cap() -> None:
    checks = [
        {"name": "Tests passed", "state": "CANCELLED", "link": _link(100, 1)},
        {"name": "Lint & Format", "bucket": "pass"},
    ]
    pr_state = {"infra_rerun_attempts": {"sha-1": {"Tests passed": {"100": 1}}}}
    result = classify_infra_failures(
        checks,
        REQUIRED,
        pr_state,
        head_sha="sha-1",
        attempt_cap=1,
    )
    assert result.rerun_run_ids == ()
    assert result.definitive_failed == ("Tests passed",)


def test_classify_infra_passing_check_clears_attempt_marker() -> None:
    checks = [
        {"name": "Tests passed", "state": "SUCCESS"},
        {"name": "Lint & Format", "bucket": "pass"},
    ]
    pr_state = {"infra_rerun_attempts": {"sha-1": {"Tests passed": {"100": 1}}}}
    result = classify_infra_failures(
        checks,
        REQUIRED,
        pr_state,
        head_sha="sha-1",
    )
    assert result.rerun_run_ids == ()
    assert result.definitive_failed == ()
    assert result.infra_rerun_attempts == {"sha-1": {}}


def test_classify_infra_new_head_resets_attempts() -> None:
    checks = [
        {"name": "Tests passed", "state": "CANCELLED", "link": _link(200, 1)},
        {"name": "Lint & Format", "bucket": "pass"},
    ]
    pr_state = {"infra_rerun_attempts": {"sha-old": {"Tests passed": {"100": 2}}}}
    result = classify_infra_failures(
        checks,
        REQUIRED,
        pr_state,
        head_sha="sha-new",
    )
    assert result.rerun_run_ids == (200,)
    assert result.infra_rerun_attempts == {"sha-new": {"Tests passed": {"200": 1}}}
    assert "sha-old" not in result.infra_rerun_attempts


def test_classify_infra_external_status_failure_is_definitive_without_rerun() -> None:
    checks = [
        {"name": "Tests passed", "state": "CANCELLED", "link": "https://external.ci/run"},
        {"name": "Lint & Format", "bucket": "pass"},
    ]
    result = classify_infra_failures(
        checks,
        REQUIRED,
        pr_state=None,
        head_sha="sha-1",
    )
    assert result.rerun_run_ids == ()
    assert result.definitive_failed == ("Tests passed",)


def test_classify_infra_record_attempts_false_does_not_consume_attempt() -> None:
    checks = [
        {"name": "Tests passed", "state": "CANCELLED", "link": _link(100, 1)},
        {"name": "Lint & Format", "bucket": "pass"},
    ]
    result = classify_infra_failures(
        checks,
        REQUIRED,
        pr_state=None,
        head_sha="sha-1",
        record_attempts=False,
    )
    assert result.rerun_run_ids == ()
    assert result.definitive_failed == ("Tests passed",)
    assert result.infra_rerun_attempts == {"sha-1": {}}


def test_classify_infra_no_required_checks_returns_empty_result() -> None:
    result = classify_infra_failures([], (), pr_state=None, head_sha="sha-1")
    assert result == InfraRerunResult()


def test_classify_infra_timed_out_state_is_treated_as_infra() -> None:
    checks = [
        {"name": "Tests passed", "state": "TIMED_OUT", "link": _link(100, 1)},
        {"name": "Lint & Format", "bucket": "pass"},
    ]
    result = classify_infra_failures(
        checks,
        REQUIRED,
        pr_state=None,
        head_sha="sha-1",
    )
    assert result.rerun_run_ids == (100,)


def test_classify_infra_failures_excludes_run_whose_bucket_overrides_terminal_state() -> None:
    checks = [
        {"name": "Tests passed", "state": "INFRA_FAILURE", "link": _link(100, 1)},
        {"name": "Tests passed", "state": "CANCELLED", "bucket": "pass", "link": _link(200, 1)},
        {"name": "Lint & Format", "bucket": "pass"},
    ]
    summary = summarize_checks(checks, REQUIRED)
    assert summary.infra_failed == ("Tests passed",)

    result = classify_infra_failures(checks, REQUIRED, pr_state=None, head_sha="sha-1")
    assert result.rerun_run_ids == (100,)
    assert result.infra_rerun_attempts == {"sha-1": {"Tests passed": {"100": 1}}}

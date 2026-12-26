from __future__ import annotations

import pytest

from charlie_work.checks import (
    _CheckClassification,
    _classify_check_run,
    _is_failing_run,
    _is_infra_run,
    summarize_checks,
)
from charlie_work.workflow import _non_required_check_findings


def test_is_failing_run_skipped_and_neutral_return_false() -> None:
    assert _is_failing_run({"name": "x", "state": "SKIPPED"}) is False
    assert _is_failing_run({"name": "x", "state": "NEUTRAL"}) is False


def test_non_required_check_findings_skipped_and_neutral_not_listed() -> None:
    checks = [{"name": "Optional Job", "state": "SKIPPED"}]
    failing, cancelled = _non_required_check_findings(checks, ("Tests",))
    assert failing == ()
    assert cancelled == ()

    checks = [{"name": "Optional Job", "state": "NEUTRAL"}]
    failing, cancelled = _non_required_check_findings(checks, ("Tests",))
    assert failing == ()
    assert cancelled == ()


@pytest.mark.parametrize("state", ["SKIPPED", "NEUTRAL"])
def test_all_three_call_sites_agree_skipped_and_neutral_are_not_failures(
    state: str,
) -> None:
    check = {"name": "Check", "state": state}
    summary = summarize_checks([check], ("Check",))
    assert "Check" not in summary.failed
    assert "Check" not in summary.infra_failed
    assert _is_failing_run(check) is False
    failing, cancelled = _non_required_check_findings([check], ("Other",))
    assert failing == ()
    assert cancelled == ()


@pytest.mark.parametrize(
    "state,summary_bucket,is_failing,is_infra,non_required_failing,non_required_cancelled",
    [
        ("SUCCESS", "passed", False, False, (), ()),
        ("PENDING", "pending", False, False, (), ()),
        ("FAILURE", "failed", True, False, ("Check",), ()),
        ("CANCELLED", "infra_failed", False, True, (), ("Check",)),
        ("INFRA_FAILURE", "infra_failed", False, True, ("Check",), ()),
        ("TIMED_OUT", "infra_failed", False, True, ("Check",), ()),
    ],
)
def test_known_check_states_classify_consistently(
    state: str,
    summary_bucket: str,
    is_failing: bool,
    is_infra: bool,
    non_required_failing: tuple[str, ...],
    non_required_cancelled: tuple[str, ...],
) -> None:
    check = {"name": "Check", "state": state}
    summary = summarize_checks([check], ("Check",))
    assert getattr(summary, summary_bucket) == ("Check",)
    assert _is_failing_run(check) is is_failing
    assert _is_infra_run(check) is is_infra
    failing, cancelled = _non_required_check_findings([check], ("Other",))
    assert failing == non_required_failing
    assert cancelled == non_required_cancelled


def test_is_infra_run_and_is_failing_run_mutually_exclusive() -> None:
    for state in ("SUCCESS", "PENDING", "FAILURE", "CANCELLED", "INFRA_FAILURE", "TIMED_OUT"):
        check = {"name": "Check", "state": state}
        assert not (_is_infra_run(check) and _is_failing_run(check))


def test_is_infra_run_defers_to_bucket_over_terminal_state() -> None:
    assert _is_infra_run({"name": "x", "state": "CANCELLED", "bucket": "pass"}) is False
    assert _is_infra_run({"name": "x", "state": "INFRA_FAILURE", "bucket": "pending"}) is False
    assert (
        _classify_check_run({"state": "CANCELLED", "bucket": "pass"}) == _CheckClassification.PASS
    )
    assert (
        _classify_check_run({"state": "INFRA_FAILURE", "bucket": "pending"})
        == _CheckClassification.PENDING
    )


def test_is_infra_run_delegates_to_classify_check_run() -> None:
    import inspect

    from charlie_work import checks as checks_module

    source = inspect.getsource(checks_module._is_infra_run)
    assert "_classify_check_run" in source, (
        "_is_infra_run must delegate to _classify_check_run, not reimplement it"
    )
    for literal in ("INFRA_FAILURE", "TIMED_OUT", '"CANCELLED"', "'CANCELLED'"):
        assert literal not in source, (
            f"_is_infra_run must not re-inline the {literal!r} state literal; "
            "route through _CheckClassification instead"
        )

from __future__ import annotations

from charlie_work.rescue_review import LEGACY_VACUOUS_SUMMARY
from charlie_work.workflow import _summary_is_vacuous


def test_summary_is_vacuous_true_for_blank_string() -> None:
    assert _summary_is_vacuous("") is True


def test_summary_is_vacuous_true_for_whitespace_only() -> None:
    assert _summary_is_vacuous("   \n\t  ") is True


def test_summary_is_vacuous_true_for_legacy_placeholder() -> None:
    assert _summary_is_vacuous(LEGACY_VACUOUS_SUMMARY) is True


def test_summary_is_vacuous_true_for_whitespace_padded_placeholder() -> None:
    assert _summary_is_vacuous(f"  {LEGACY_VACUOUS_SUMMARY}  ") is True


def test_summary_is_vacuous_false_for_substantive_architectural_prose() -> None:
    prose = (
        "The retry wrapper swallows the underlying exception type, so a "
        "caller cannot distinguish a transient network failure from a "
        "permanent 4xx and will retry requests that can never succeed."
    )
    assert _summary_is_vacuous(prose) is False


def test_summary_is_vacuous_false_for_terse_but_real_ci_summary() -> None:
    assert _summary_is_vacuous("CI failed on Lint; push a fix") is False


def test_summary_is_vacuous_false_for_prefix_or_suffix_of_placeholder() -> None:
    assert _summary_is_vacuous(f"{LEGACY_VACUOUS_SUMMARY} but I also checked X") is False

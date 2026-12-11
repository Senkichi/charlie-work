"""Infra-versus-code classification for the local merge gate's suite outcomes (#2127).

Pure logic only: this module imports nothing beyond the standard library.
"""

from __future__ import annotations

import re
from enum import Enum


# Issue #2127: bound on infra relaunches per gate episode (see local_gate_infra_relaunch).
LOCAL_SUITE_GATE_MAX_INFRA_RELAUNCHES = 2


class SuiteOutcome(Enum):
    CODE_FAILURE = "code_failure"
    SUITE_KILLED = "suite_killed"
    SUITE_TIMED_OUT = "suite_timed_out"


# Each pattern is matched per line (after CR/CRLF normalization).
_SUMMARY_MARKERS = (
    # ``=== 2 failed, 10 passed in 3.2s ===`` and the banner-less ``-q`` form.
    re.compile(
        r"\b(?:passed|failed|errors?|skipped|deselected|xfailed|xpassed|warnings?"
        r"|no tests ran)\b.*\bin [\d.]+s\b"
    ),
    re.compile(r"short test summary info"),
    re.compile(r"INTERNALERROR"),
    re.compile(r"\bInterrupted:"),
    re.compile(r"!{3,}.+!{3,}"),
    re.compile(r"ERROR collecting"),
)


def has_pytest_summary(tail: str) -> bool:
    """True when ``tail`` carries any marker of a pytest run that finished."""
    text = tail.replace("\r\n", "\n").replace("\r", "\n")
    return any(marker.search(text) for marker in _SUMMARY_MARKERS) if text else False


def classify_suite_outcome(*, timed_out: bool, tail: str) -> SuiteOutcome:
    """Classify a NON-ok suite outcome (callers never pass a green result)."""
    if timed_out:
        return SuiteOutcome.SUITE_TIMED_OUT
    if has_pytest_summary(tail):
        return SuiteOutcome.CODE_FAILURE
    return SuiteOutcome.SUITE_KILLED

from __future__ import annotations

import re
from enum import Enum


LOCAL_SUITE_GATE_MAX_INFRA_RELAUNCHES = 2


class SuiteOutcome(Enum):
    CODE_FAILURE = "code_failure"
    SUITE_KILLED = "suite_killed"
    SUITE_TIMED_OUT = "suite_timed_out"


_SUMMARY_MARKERS = (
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
    text = tail.replace("\r\n", "\n").replace("\r", "\n")
    return any(marker.search(text) for marker in _SUMMARY_MARKERS) if text else False


def classify_suite_outcome(*, timed_out: bool, tail: str) -> SuiteOutcome:
    if timed_out:
        return SuiteOutcome.SUITE_TIMED_OUT
    if has_pytest_summary(tail):
        return SuiteOutcome.CODE_FAILURE
    return SuiteOutcome.SUITE_KILLED

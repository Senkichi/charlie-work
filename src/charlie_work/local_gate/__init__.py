"""The Local merge gate's pure surface.

Modules in this package import only the standard library and each other at
module top. Nothing in this package imports ``charlie_work.workflow`` or
``charlie_work.orchestration`` at module top -- the partial-import hazard of
issue #1798.
"""

from charlie_work.local_gate.outcome import (
    LOCAL_SUITE_GATE_MAX_INFRA_RELAUNCHES,
    SuiteOutcome,
    has_pytest_summary,
    classify_suite_outcome,
)

__all__ = [
    "LOCAL_SUITE_GATE_MAX_INFRA_RELAUNCHES",
    "SuiteOutcome",
    "has_pytest_summary",
    "classify_suite_outcome",
]

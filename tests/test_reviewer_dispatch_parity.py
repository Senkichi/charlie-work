"""Reviewer-dispatch parity: ``dispatch_reviews`` vs ``_local_dispatch_reviewers``.

The two Reviewer dispatchers were copied from each other and have drifted.
This table runs the same scenarios through both and fails on any difference
that is not declared in ``DECLARED_DIFFERENCES`` (in
``_reviewer_dispatch_parity_table.py``), so a later shared apply phase can
prove it changed nothing and each later Local behaviour change flips exactly
one row. It is also the app-level test issue #2089 asked for: the Local path
has no reviewer-quota gate (the ``Quota consequence`` row).

Modelled on ``test_verdict_parity.py``: expensive drives run in fixture setup,
never in a test's ``call`` phase (the test-ledger pin; see
``test_the_drives_stay_in_fixture_setup``).
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest

from _reviewer_dispatch_parity_driver import Diff, Scenario, _diffs, run_both
from _reviewer_dispatch_parity_table import (
    DECLARED_DIFFERENCES,
    MATCHING_SCENARIOS,
    SCENARIOS,
)
from _src_ast import parsed

_CACHE: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}


def _outcomes(scenario: Scenario) -> tuple[dict[str, Any], dict[str, Any]]:
    if scenario.name not in _CACHE:
        _CACHE[scenario.name] = run_both(scenario)
    return _CACHE[scenario.name]


def _undeclared(diffs: list[Diff]) -> list[Diff]:
    return [d for d in diffs if not any(row.matches(d) for row in DECLARED_DIFFERENCES)]


def _ids(scenarios: tuple[Scenario, ...]) -> list[str]:
    return [scenario.name for scenario in scenarios]


_BY_NAME = {scenario.name: scenario for scenario in SCENARIOS}

# The scenario names each non-parametrized consumer drives, keyed by test name.
_SCENARIO_DRIVE: dict[str, tuple[str, ...]] = {
    "test_every_declared_difference_is_exercised": tuple(_BY_NAME),
}


@pytest.fixture
def parity_outcomes(
    request: pytest.FixtureRequest,
) -> dict[str, tuple[dict[str, Any], dict[str, Any]]]:
    """``run_both`` outcomes keyed by scenario name, computed in fixture setup.

    Each drive builds a scratch git repo and runs both dispatchers; that is
    input acquisition, not the assertion under test. Charged to ``call`` the
    cost would land on whichever test a worker's per-process ``_CACHE`` misses
    the scenario for -- xdist placement, not this repo's code -- which the
    test ledger reads as a per-test regression (issue #3187).
    """
    callspec = getattr(request.node, "callspec", None)
    params = getattr(callspec, "params", {})
    names: list[str] = []
    scenario = params.get("scenario")
    if isinstance(scenario, Scenario):
        names.append(scenario.name)
    scenario_name = params.get("scenario_name")
    if scenario_name in _BY_NAME:
        names.append(scenario_name)
    names += _SCENARIO_DRIVE.get(request.node.name.split("[")[0], ())
    return {name: _outcomes(_BY_NAME[name]) for name in dict.fromkeys(names)}


@pytest.mark.parametrize("scenario", SCENARIOS, ids=_ids(SCENARIOS))
def test_both_dispatchers_agree_except_where_declared(
    scenario: Scenario, parity_outcomes: dict[str, tuple[dict[str, Any], dict[str, Any]]]
) -> None:
    remote, local = parity_outcomes[scenario.name]
    undeclared = _undeclared(_diffs(scenario.name, remote, local))
    assert undeclared == [], (
        "dispatch_reviews and _local_dispatch_reviewers disagree on something "
        "DECLARED_DIFFERENCES does not exempt:\n" + "\n".join(str(d) for d in undeclared)
    )


def test_every_declared_difference_is_exercised(
    parity_outcomes: dict[str, tuple[dict[str, Any], dict[str, Any]]]
) -> None:
    """Every path a row names differs in at least one scenario, so a declared
    difference that stops differing cannot linger in the list."""
    exercised: dict[str, set[str]] = {}
    for scenario in SCENARIOS:
        remote, local = parity_outcomes[scenario.name]
        for diff in _diffs(scenario.name, remote, local):
            for row in DECLARED_DIFFERENCES:
                hit = row.path_hit(diff.path)
                if hit is not None and row.matches(diff):
                    exercised.setdefault(row.name, set()).add(hit)
    missing: list[str] = []
    for row in DECLARED_DIFFERENCES:
        if not row.observable:
            assert row.paths == (), f"{row.name}: observable=False rows name no paths"
            continue
        for named in row.paths:
            if named not in exercised.get(row.name, set()):
                missing.append(f"{row.name}: {named}")
    assert missing == [], (
        "declared paths no scenario exercises -- drop the path or the row:\n"
        + "\n".join(missing)
    )


@pytest.mark.parametrize("scenario_name", MATCHING_SCENARIOS)
def test_converged_rules_show_no_difference(
    scenario_name: str, parity_outcomes: dict[str, tuple[dict[str, Any], dict[str, Any]]]
) -> None:
    """The converged rules (issues #3361, #3362, and the shared claim rules)
    produce no behavioural difference: nothing outside the Event payloads,
    whose shape differences are the declared ``Event fields``/``cadence`` rows,
    may differ."""
    remote, local = parity_outcomes[scenario_name]
    diffs = _diffs(scenario_name, remote, local)
    undeclared = _undeclared(diffs)
    assert undeclared == [], "\n".join(str(d) for d in undeclared)
    behavioural = [d for d in diffs if not d.path.startswith("events.")]
    assert behavioural == [], (
        f"{scenario_name} is in MATCHING_SCENARIOS but the dispatchers differ "
        "outside Event payloads:\n" + "\n".join(str(d) for d in behavioural)
    )


@pytest.mark.parametrize("scenario", SCENARIOS, ids=_ids(SCENARIOS))
def test_scenario_does_what_it_names(
    scenario: Scenario, parity_outcomes: dict[str, tuple[dict[str, Any], dict[str, Any]]]
) -> None:
    remote, local = parity_outcomes[scenario.name]
    for outcome, entries in (
        (remote, (*scenario.expect, *scenario.expect_remote)),
        (local, (*scenario.expect, *scenario.expect_local)),
    ):
        for path, expected in entries:
            actual = outcome.get(path)
            assert actual == expected, (
                f"{scenario.name}: {path} is {actual!r}, expected {expected!r}"
            )


def test_matching_scenarios_cover_the_issues_list() -> None:
    for required in ("turn_limit_miss_block", "process_cap", "missing_prompt"):
        assert required in MATCHING_SCENARIOS
    names = {scenario.name for scenario in SCENARIOS}
    for named in MATCHING_SCENARIOS:
        assert named in names


def test_declared_rows_match_the_issues_table() -> None:
    assert [row.name for row in DECLARED_DIFFERENCES] == [
        "Quota consequence",
        "issue_number stamp",
        "review_dispatch cadence",
        "Event fields",
        "Cap Escalation bookkeeping",
        "Cap Escalation preconditions",
        "In-flight basis",
        "Stale pending claim",
        "Dead dispatched claim backstop",
        "Failed claim with no failed_at",
        "Escalated issue skip",
        "Prompt check order",
    ]
    by_name = {row.name: row for row in DECLARED_DIFFERENCES}
    assert by_name["Cap Escalation preconditions"].note == (
        "permanent: the Operator kept this difference"
    )
    assert by_name["Quota consequence"].note == ("permanent: the Operator kept this difference")
    assert by_name["Prompt check order"].observable is False
    assert by_name["Prompt check order"].paths == ()


_DRIVE_FIXTURE_SIDE = frozenset({"parity_outcomes", "_outcomes"})


def test_the_drives_stay_in_fixture_setup() -> None:
    """Ledger pin (issues #3187, #3188): this module's expensive drives may only
    run during fixture ``setup``, never in a test's ``call`` phase. A new
    consumer must take the ``parity_outcomes`` fixture -- naming itself in
    ``_SCENARIO_DRIVE`` when it is not parametrized by ``scenario`` /
    ``scenario_name`` -- rather than calling a drive in its body.
    """
    tree = parsed(Path(__file__))
    drive_names = frozenset({"run_both", "_outcomes"})

    def drive_calls(node: ast.AST) -> list[int]:
        return [
            sub.lineno
            for sub in ast.walk(node)
            if isinstance(sub, ast.Call)
            and isinstance(sub.func, ast.Name)
            and sub.func.id in drive_names
        ]

    callers: dict[str, list[int]] = {}
    module_level: list[int] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            callers[node.name] = drive_calls(node)
        else:
            module_level += drive_calls(node)
    offenders = {
        name: lines for name, lines in callers.items() if lines and name not in _DRIVE_FIXTURE_SIDE
    }
    assert not offenders and not module_level, (
        "a test-body drive re-opens the call-phase ledger regression -- take the "
        f"parity_outcomes fixture instead: {offenders} module-level lines {module_level}"
    )
    # Positive control: the sanctioned call sites are still where the scan
    # expects them, so a broken scan cannot pass vacuously.
    assert {name for name, lines in callers.items() if lines} == set(_DRIVE_FIXTURE_SIDE)

from __future__ import annotations

import ast
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

import pytest

from _src_ast import parsed, parsed_source, source_files, source_text

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "charlie_work"
EDGE_NAMES = frozenset({"redispatch_escalated", "redispatch_operator_queued"})
EXEMPTION_FN = "exempt_provider_throttle_rework_death"
EDGE_TEXT_MARK = "redispatch"

DEAD_REWORK_SESSION_LANES: frozenset[str] = frozenset(
    {
        "dead_worker_sweep/effects_rework.py::_reap_restore_rework_requested",
        "dead_worker_sweep/effects_rework.py::_route_dead_worker_to_pre_review_rework",
    }
)

NOT_A_DEAD_REWORK_SESSION: Mapping[str, str] = {
    "dead_worker_sweep/dead_sessions.py::_escalate_launch_failure": (
        "escalates a deterministic launch failure only when no PR is open "
        "(decide_dead_sessions.launch_failure_escalates); a rework session always has an "
        "open PR, and a launch that failed never ran a model, so there is no log to classify"
    ),
    "dead_worker_sweep/dead_sessions_reclaim.py::_reclaim_no_open_pr": (
        "the no-open-PR reclaim (reclaim_route -> Reclaim.NO_OPEN_PR); a rework session "
        "always has an open PR and goes to _route_open_pr instead"
    ),
    "reconcile.py::apply_fixes": (
        "applies the session_failed_escalated drift item, which detect_drift raises only "
        "for a worker with no open PR and a DETERMINISTIC_* failure kind; a provider-throttle "
        "kind is in neither set"
    ),
    "orchestration/dispatch_state.py::_dispatch_impl": (
        "fresh implementer dispatch: applies the escalation edge for the launch-result cap "
        "(decided in worker_launch_outcome.record_failed_launch) and the cross-repo "
        "pre-flight gate. No rework session exists yet"
    ),
    "orchestration/state_dispatch_rework.py::_dispatch_rework_impl": (
        "rework DISPATCH, not death handling: applies the escalation edge for the "
        "launch-result and blocked-environment caps (decided in "
        "worker_launch_outcome.record_failed_launch), which run before any session has "
        "started and only read the redispatch history the exemption keeps clean"
    ),
    "orchestration/state_dispatch_rework.py::_apply_redispatch_escalated_edges": (
        "applies the label edge for issues dispatch_rework already escalated on the "
        "no-op / worker-death caps; it consumes the counters the exemption keeps clean"
    ),
}


@dataclass(frozen=True)
class EdgeUnit:
    key: str
    first_edge_line: int
    first_exemption_line: int | None


def _units(tree: ast.Module) -> Iterator[tuple[str, ast.AST]]:
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            yield node.name, node
        elif isinstance(node, ast.ClassDef):
            for sub in node.body:
                if isinstance(sub, ast.FunctionDef | ast.AsyncFunctionDef):
                    yield f"{node.name}.{sub.name}", sub


def _callee(call: ast.Call) -> str | None:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def edge_units(tree: ast.Module, rel: str) -> list[EdgeUnit]:
    found: list[EdgeUnit] = []
    for name, fn in _units(tree):
        edge_lines: list[int] = []
        exemption_lines: list[int] = []
        for call in (n for n in ast.walk(fn) if isinstance(n, ast.Call)):
            if _callee(call) == EXEMPTION_FN:
                exemption_lines.append(call.lineno)
            values = [*call.args, *(kw.value for kw in call.keywords)]
            edge_lines.extend(
                v.lineno for v in values if isinstance(v, ast.Constant) and v.value in EDGE_NAMES
            )
        if edge_lines:
            found.append(
                EdgeUnit(
                    key=f"{rel}::{name}",
                    first_edge_line=min(edge_lines),
                    first_exemption_line=min(exemption_lines) if exemption_lines else None,
                )
            )
    return found


def lane_violation(unit: EdgeUnit) -> str | None:
    if unit.first_exemption_line is None:
        return f"{unit.key} never calls {EXEMPTION_FN}"
    if unit.first_exemption_line >= unit.first_edge_line:
        return (
            f"{unit.key} calls {EXEMPTION_FN} at line {unit.first_exemption_line}, not before "
            f"its first escalation edge at line {unit.first_edge_line}"
        )
    return None


def _edge_scan_relevant(text: str) -> bool:
    return EDGE_TEXT_MARK in text or "\\" in text


@pytest.fixture(scope="module")
def src_edge_units() -> dict[str, EdgeUnit]:
    units: dict[str, EdgeUnit] = {}
    for path in source_files(SRC_ROOT):
        if not _edge_scan_relevant(source_text(path)):
            continue
        rel = path.relative_to(SRC_ROOT).as_posix()
        for unit in edge_units(parsed(path), rel):
            units[unit.key] = unit
    return units


def test_every_escalation_edge_caller_is_classified(
    src_edge_units: dict[str, EdgeUnit],
) -> None:
    unclassified = sorted(
        set(src_edge_units) - DEAD_REWORK_SESSION_LANES - set(NOT_A_DEAD_REWORK_SESSION)
    )
    assert not unclassified, (
        "New caller(s) of the redispatch escalation edge: "
        f"{unclassified}. Decide whether each can end a dead rework session. If it can, "
        f"it must call {EXEMPTION_FN} before choosing the edge and be added to "
        "DEAD_REWORK_SESSION_LANES. If it cannot, add it to NOT_A_DEAD_REWORK_SESSION with "
        "the reason (#3025)."
    )


def test_registry_entries_all_resolve_to_real_callers(
    src_edge_units: dict[str, EdgeUnit],
) -> None:
    found = set(src_edge_units)
    registered = DEAD_REWORK_SESSION_LANES | set(NOT_A_DEAD_REWORK_SESSION)
    assert not (registered - found), (
        f"registry entries with no escalation-edge caller behind them: "
        f"{sorted(registered - found)}"
    )
    assert not (DEAD_REWORK_SESSION_LANES & set(NOT_A_DEAD_REWORK_SESSION)), (
        "a function cannot be both a dead-rework-session lane and a non-rework-death context"
    )
    assert all(EDGE_TEXT_MARK in name for name in EDGE_NAMES), (
        f"EDGE_TEXT_MARK {EDGE_TEXT_MARK!r} is not a substring of every edge "
        "name, so the text gate in _edge_scan_relevant skips files the walk must see"
    )
    assert all(len(reason) > 40 for reason in NOT_A_DEAD_REWORK_SESSION.values()), (
        "every NOT_A_DEAD_REWORK_SESSION entry needs a real reason"
    )


def test_restore_lane_predicate_covers_exactly_the_exempt_kinds() -> None:
    from charlie_work.rework_attempt_exemption import PROVIDER_THROTTLE_EXEMPT_KINDS
    from charlie_work.throttle_signatures import PROVIDER_THROTTLE_FAILURE_KINDS

    assert PROVIDER_THROTTLE_EXEMPT_KINDS == PROVIDER_THROTTLE_FAILURE_KINDS, (
        "the exemption now covers kinds the restore lane's predicate does not "
        f"({sorted(PROVIDER_THROTTLE_EXEMPT_KINDS ^ PROVIDER_THROTTLE_FAILURE_KINDS)}); "
        "teach _reap_restore_rework_requested to decide from the exemption's result "
        "(as _route_dead_worker_to_pre_review_rework does) before extending the set"
    )


def test_dead_rework_session_lanes_apply_the_exemption_before_their_edge(
    src_edge_units: dict[str, EdgeUnit],
) -> None:
    units = src_edge_units
    violations = [
        v for key in sorted(DEAD_REWORK_SESSION_LANES) if (v := lane_violation(units[key]))
    ]
    assert not violations, "; ".join(violations)


PRE_REVIEW_ROUTE_FN = "_route_dead_worker_to_pre_review_rework"


def route_call_sites(tree: ast.Module, rel: str) -> list[tuple[str, str | None]]:
    sites: list[tuple[str, str | None]] = []
    for call in (n for n in ast.walk(tree) if isinstance(n, ast.Call)):
        if _callee(call) != PRE_REVIEW_ROUTE_FN:
            continue
        where = f"{rel}:{call.lineno}"
        passed = {kw.arg: kw.value for kw in call.keywords if kw.arg is not None}
        if "failure_kind" not in passed:
            sites.append((where, f"{where} passes no failure_kind to {PRE_REVIEW_ROUTE_FN}"))
            continue
        value = passed["failure_kind"]
        if isinstance(value, ast.Constant) and value.value is None:
            sites.append((where, f"{where} passes a literal failure_kind=None"))
            continue
        sites.append((where, None))
    return sites


@pytest.fixture(scope="module")
def src_route_sites() -> list[tuple[str, str | None]]:
    sites: list[tuple[str, str | None]] = []
    for path in source_files(SRC_ROOT):
        if PRE_REVIEW_ROUTE_FN not in source_text(path):
            continue
        rel = path.relative_to(SRC_ROOT).as_posix()
        sites.extend(route_call_sites(parsed(path), rel))
    return sites


def test_no_caller_passes_the_pre_review_route_a_literal_none_failure_kind(
    src_route_sites: list[tuple[str, str | None]],
) -> None:
    sites = src_route_sites
    callers = {where.split(":")[0] for where, _ in sites}
    assert {
        "dead_worker_sweep/dead_sessions_reclaim.py",
        "dead_worker_sweep/apply_commits.py",
    } <= callers, f"route_call_sites no longer finds the known callers: {sorted(callers)}"
    violations = [v for _, v in sites if v]
    assert not violations, (
        "; ".join(violations)
        + f". {PRE_REVIEW_ROUTE_FN} decides 'throttle death' from failure_kind, so a caller "
        "must resolve the dead session's kind (stamp, else log classification) and pass it. "
        "A literal None disables the provider-throttle exemption for that caller (#3025)."
    )


def test_pre_review_route_failure_kind_is_a_required_parameter() -> None:
    import inspect

    from charlie_work.dead_worker_sweep import effects_rework

    param = inspect.signature(getattr(effects_rework, PRE_REVIEW_ROUTE_FN)).parameters[
        "failure_kind"
    ]
    assert param.kind is inspect.Parameter.KEYWORD_ONLY
    assert param.default is inspect.Parameter.empty, (
        f"{PRE_REVIEW_ROUTE_FN}(failure_kind=...) has a default again; callers must pass it"
    )


_LANE_OK = """
def lane(state, entry, failure_kind):
    exempt_provider_throttle_rework_death(state, 1, entry, failure_kind)
    edge = _escalation_edge("redispatch_escalated", "mechanical")
"""
_LANE_BYPASS = """
def lane(state, entry, failure_kind):
    edge = _escalation_edge("redispatch_escalated", "mechanical")
"""
_LANE_TOO_LATE = """
def lane(state, entry, failure_kind):
    edge = _escalation_edge("redispatch_escalated", "mechanical")
    exempt_provider_throttle_rework_death(state, 1, entry, failure_kind)
"""
_LANE_LITERAL_EDGE = """
class Lane:
    def end(self, gh, labels):
        write_gate.transition(gh, labels, 1, "redispatch_operator_queued")
"""


def _only(source: str, rel: str = "synthetic.py") -> EdgeUnit:
    (unit,) = edge_units(parsed_source(source), rel)
    return unit


def test_detector_accepts_a_lane_that_exempts_first() -> None:
    assert lane_violation(_only(_LANE_OK)) is None


def test_detector_flags_a_lane_that_bypasses_the_exemption() -> None:
    assert "never calls" in (lane_violation(_only(_LANE_BYPASS)) or "")


def test_detector_flags_a_lane_that_exempts_after_choosing_the_edge() -> None:
    assert "not before" in (lane_violation(_only(_LANE_TOO_LATE)) or "")


def test_detector_sees_a_literal_operator_queue_edge_in_a_method() -> None:
    assert _only(_LANE_LITERAL_EDGE).key == "synthetic.py::Lane.end"


_ROUTE_RESOLVED = """
def caller(gh, config, pr, issue, reason, kind, gate):
    _route_dead_worker_to_pre_review_rework(
        "s", gh, config, pr, issue, reason, failure_kind=kind, write_gate=gate
    )
"""
_ROUTE_LITERAL_NONE = """
def caller(gh, config, pr, issue, reason, gate):
    effects_rework._route_dead_worker_to_pre_review_rework(
        "s", gh, config, pr, issue, reason, failure_kind=None, write_gate=gate
    )
"""
_ROUTE_OMITTED = """
def caller(gh, config, pr, issue, reason, gate):
    _route_dead_worker_to_pre_review_rework("s", gh, config, pr, issue, reason, write_gate=gate)
"""
_ROUTE_SPREAD = """
def caller(gh, config, pr, issue, reason, extra):
    _route_dead_worker_to_pre_review_rework("s", gh, config, pr, issue, reason, **extra)
"""


def _route_violations(source: str, rel: str = "synthetic.py") -> list[str]:
    return [v for _, v in route_call_sites(parsed_source(source), rel) if v]


def test_route_detector_accepts_a_resolved_failure_kind() -> None:
    assert _route_violations(_ROUTE_RESOLVED) == []


def test_route_detector_flags_a_literal_none_through_an_attribute_call() -> None:
    (violation,) = _route_violations(_ROUTE_LITERAL_NONE)
    assert "literal failure_kind=None" in violation


def test_route_detector_flags_an_omitted_or_spread_failure_kind() -> None:
    assert "passes no failure_kind" in _route_violations(_ROUTE_OMITTED)[0]
    assert "passes no failure_kind" in _route_violations(_ROUTE_SPREAD)[0]


def test_reintroducing_the_orphan_sweep_none_trips_the_guard() -> None:
    rel = "dead_worker_sweep/apply_commits.py"
    source = (SRC_ROOT / rel).read_text(encoding="utf-8")
    resolved = "failure_kind=worker_fate.persisted_failure(classified).kind,"
    assert resolved in source
    assert _route_violations(source, rel) == []
    reverted = source.replace(resolved, "failure_kind=None,")
    (violation,) = _route_violations(reverted, rel)
    assert "literal failure_kind=None" in violation


def test_neutering_the_real_lanes_trips_the_guard() -> None:
    rel = "dead_worker_sweep/effects_rework.py"
    source = (SRC_ROOT / rel).read_text(encoding="utf-8")
    assert f"{EXEMPTION_FN}(" in source
    neutered = source.replace(f"{EXEMPTION_FN}(", "_neutered(")
    by_key = {u.key: u for u in edge_units(parsed_source(neutered), rel)}
    flagged = {key for key in DEAD_REWORK_SESSION_LANES if lane_violation(by_key[key])}
    assert flagged == {k for k in DEAD_REWORK_SESSION_LANES if k.startswith(rel)}


def test_edge_prefilter_keeps_every_flaggable_spelling() -> None:
    flaggable = [
        'f("redispatch_escalated")',
        'f("redispatch_operator_queued")',
        "f('redispatch_escalated')",
        'f(kind="redispatch_escalated")',
        'f("redispatch_" "escalated")',
        'f("\\x72edispatch_escalated")',
        'f("\\u0072edispatch_escalated")',
        'f("\\N{LATIN SMALL LETTER R}edispatch_escalated")',
        'f("\\162edispatch_escalated")',
    ]
    for body in flaggable:
        source = f"def lane():\n    {body}\n"
        assert edge_units(parsed_source(source), "synthetic.py"), f"scan is blind to {body}"
        assert _edge_scan_relevant(source), f"prefilter drops {body}"

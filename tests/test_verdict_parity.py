from __future__ import annotations

import ast
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

import _git_templates
from _dashboard_rollup_fixtures import _register
from _src_ast import parsed
from charlie_work import instrumentation
from charlie_work.dashboard import rollup
from charlie_work.dashboard.drill.timeline import pr_drill
from charlie_work.dashboard.metrics_flow import EXACT_KINDS
from charlie_work.local_issue_files import issue_number_from_name
from charlie_work.local_issues import LocalFileGitHub
from charlie_work.local_lane import local_pr_dict

from _verdict_parity_driver import (
    MISSING,
    Diff,
    Scenario,
    _diffs,
    _fresh_repo,
    _repo_template,
    _Repo,
    run_both,
    warm_repo_template,
)
from _verdict_parity_table import DECLARED_DIFFERENCES, SCENARIOS

_CACHE: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}


@pytest.fixture(scope="module", autouse=True)
def _warm_repo_template() -> None:
    warm_repo_template()


def _outcomes(scenario: Scenario) -> tuple[dict[str, Any], dict[str, Any]]:
    if scenario.name not in _CACHE:
        _CACHE[scenario.name] = run_both(scenario)
    return _CACHE[scenario.name]


def _undeclared(diffs: list[Diff]) -> list[Diff]:
    return [d for d in diffs if not any(row.matches(d) for row in DECLARED_DIFFERENCES)]


def _ids(scenarios: tuple[Scenario, ...]) -> list[str]:
    return [scenario.name for scenario in scenarios]


_BY_NAME = {scenario.name: scenario for scenario in SCENARIOS}

_SCENARIO_DRIVE: dict[str, tuple[str, ...]] = {
    "test_every_path_a_declared_difference_names_is_exercised": tuple(_BY_NAME),
    "test_patch_id_follows_the_pinned_head_not_the_packet": (
        "no_packet_pins_live_head",
        "stale_head_operator_pins_live",
        "stale_head_operator_pins_packet",
    ),
    "test_the_rescue_exemption_is_limited_to_its_scenario": (
        "rework_at_cap_new_head_rescue_enabled",
        "approve",
    ),
    "test_local_path_has_no_body_to_hash_so_no_reviewed_body_sha256": ("approve",),
    "test_local_lifecycle_transition_omits_the_record_number_so_no_pr_drill_collision": (
        "approve",
    ),
}


@pytest.fixture
def parity_outcomes(
    request: pytest.FixtureRequest,
) -> dict[str, tuple[dict[str, Any], dict[str, Any]]]:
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


_REQUIRED_SCENARIOS = {
    "approve",
    "rework_under_cap",
    "rework_at_cap_new_head",
    "rework_at_cap_same_head",
    "blocked",
    "human_call_reclassified",
    "stale_head_packet_behind_live",
    "already_escalated_record",
    "already_merged",
    "already_closed",
}

_ISSUE_ROWS = (
    (
        "No Rescue tier on the Local path",
        "stated in a comment in `record_local_review`; at the cap a local record escalates directly",
    ),
    ("No external-findings intake", "there are no PR comments to read"),
    ("No CI auto-reject", "there is no CI"),
    ("Verdict comment posted on the issue", "there is no PR to comment on"),
    (
        "Local-only decision fields (`human_call_reclassified_from`, `human_call_marker`, `local: True`)",
        "local bookkeeping",
    ),
    (
        "`reviewed_body_sha256` not recorded locally",
        (
            "the Local path has no PR body to hash (its packet `pr.json` and `local_pr_dict` "
            "carry no `body`; `LocalFileGitHub.pr_view` returns `{}` and `pr_list` returns "
            '`[]`), and every comparison of the stored hash requires `"body" in pr`, so a '
            "recorded hash could never be compared. `_body_rework_escape_warning` does "
            "execute for a Local path record in the mechanical de-escalation sweep, but with "
            "`pr == {}` it fails closed; `_route_to_rework` only copies the stored value"
        ),
    ),
    (
        "Local lifecycle transitions omit the record number",
        (
            "A Local path record's number is its local issue file's number, not a GitHub PR "
            "number, and the dashboard links milestones to an item by (source, pr) alone. "
            "`lifecycle_transition` rows are the exact Stage time source, so in an events.db "
            "that also holds PR path history a same-numbered PR's drill-down would absorb the "
            "Local issue's stages; the rows are already complete keyed by issue number."
        ),
    ),
)


def test_scenario_table_covers_the_issue_list() -> None:
    names = {scenario.name for scenario in SCENARIOS}
    assert _REQUIRED_SCENARIOS <= names
    assert len(names) == len(SCENARIOS), "scenario names must be unique"


@pytest.mark.parametrize("scenario", SCENARIOS, ids=_ids(SCENARIOS))
def test_scenario_does_what_it_names_on_both_entry_points(
    scenario: Scenario,
    parity_outcomes: dict[str, tuple[dict[str, Any], dict[str, Any]]],
) -> None:
    remote, local = parity_outcomes[scenario.name]
    for side, outcome, pins in (
        ("record_review", remote, scenario.expect + scenario.expect_remote),
        ("record_local_review", local, scenario.expect + scenario.expect_local),
    ):
        for path, expected in pins:
            assert outcome.get(path, MISSING) == expected, (
                f"{side}: [{scenario.name}] {path}: {outcome.get(path, MISSING)!r} != {expected!r}"
            )


@pytest.mark.parametrize("scenario", SCENARIOS, ids=_ids(SCENARIOS))
def test_both_entry_points_agree_except_where_declared(
    scenario: Scenario,
    parity_outcomes: dict[str, tuple[dict[str, Any], dict[str, Any]]],
) -> None:
    remote, local = parity_outcomes[scenario.name]
    undeclared = _undeclared(_diffs(scenario.name, remote, local))
    assert not undeclared, (
        "record_review and record_local_review disagree on something DECLARED_DIFFERENCES "
        "does not cover. Fix the drift, or add a row (reason 'undecided' if not yet "
        "decided):\n" + "\n".join(f"  {diff}" for diff in undeclared)
    )


def test_every_path_a_declared_difference_names_is_exercised(
    parity_outcomes: dict[str, tuple[dict[str, Any], dict[str, Any]]],
) -> None:
    all_diffs = [
        diff
        for scenario in SCENARIOS
        for diff in _diffs(scenario.name, *parity_outcomes[scenario.name])
    ]
    for row in DECLARED_DIFFERENCES:
        hit = {row.path_hit(diff.path) for diff in all_diffs if row.matches(diff)}
        if not row.observable:
            assert not hit and not row.paths, f"{row.name} is declared unobservable here"
            continue
        assert set(row.paths) <= hit, f"{row.name}: never observed: {set(row.paths) - hit}"


def test_declared_differences_start_with_the_issues_eight_rows_verbatim() -> None:
    declared = [(row.name, row.reason) for row in DECLARED_DIFFERENCES]
    assert declared[: len(_ISSUE_ROWS)] == list(_ISSUE_ROWS)
    assert [row.reason for row in DECLARED_DIFFERENCES[len(_ISSUE_ROWS) :]] == ["undecided"] * (
        len(DECLARED_DIFFERENCES) - len(_ISSUE_ROWS)
    )


def test_local_path_has_no_body_to_hash_so_no_reviewed_body_sha256(
    tmp_path, parity_outcomes: dict[str, tuple[dict[str, Any], dict[str, Any]]]
) -> None:
    gh = LocalFileGitHub(repo_root=tmp_path, issues_dir=tmp_path)
    assert gh.pr_view(1) == {}
    assert gh.pr_list() == []
    assert "body" not in local_pr_dict({"number": 1, "branch": "b", "headRefOid": "0" * 40})
    local = parity_outcomes["approve"][1]
    assert local.get("decision_file.reviewed_body_sha256", MISSING) is MISSING
    assert local.get("pr_record.reviewed_body_sha256", MISSING) is MISSING


def test_local_lifecycle_transition_omits_the_record_number_so_no_pr_drill_collision(
    tmp_path, monkeypatch, parity_outcomes: dict[str, tuple[dict[str, Any], dict[str, Any]]]
) -> None:
    local = parity_outcomes["approve"][1]
    assert local["events.lifecycle_transition#0.payload.pr_number"] is None
    assert issue_number_from_name("7_some-issue.md") == 7
    assert "lifecycle_transition" in EXACT_KINDS
    slug = "local/guard"
    root = _register(tmp_path / "fleet", tmp_path / "repo", slug)
    state = root / "state.json"

    def emit(ts: str, payload: dict) -> None:
        monkeypatch.setattr(instrumentation, "_now_iso", lambda: ts)
        instrumentation.log_event(state, "lifecycle_transition", payload)

    emit("2026-10-01T00:00:00Z", {"issue_number": 5, "pr_number": 7, "to_state": "pr_open"})
    emit("2026-10-01T01:00:00Z", {"issue_number": 9, "pr_number": 7, "to_state": "needs_rework"})
    now = datetime(2026, 10, 2, tzinfo=UTC)
    srcs = rollup.rollup_sources(str(tmp_path / "fleet"))
    rollup.run_rollup(srcs, now)
    drill = pr_drill(slug, 7, srcs.db_path, None, now)
    assert {e.issue for e in drill.timeline} == {5, 9}


def test_patch_id_follows_the_pinned_head_not_the_packet(
    parity_outcomes: dict[str, tuple[dict[str, Any], dict[str, Any]]],
) -> None:
    key = "decision_file.reviewed_patch_id"
    live = parity_outcomes["no_packet_pins_live_head"]
    pinned_live = parity_outcomes["stale_head_operator_pins_live"]
    pinned_packet = parity_outcomes["stale_head_operator_pins_packet"]
    for side in (0, 1):
        assert live[side][key] and live[side][key] == pinned_live[side][key]
        assert pinned_packet[side][key] != live[side][key]


@pytest.mark.parametrize(
    ("scenario_name", "path", "changed"),
    [
        ("approve", "issue.status", "rework_requested"),
        ("approve", "pr_record.status", "blocked"),
        ("approve", "labels.added", ("agent:needs-rework",)),
        ("approve", "label_edge", "[]"),
        ("approve", "events.order", ("record_review",)),
        ("approve", "decision_file.reviewed_head_sha", "0" * 40),
        ("approve", "result.message", "review recorded"),
        ("rework_at_cap_new_head", "result.data.request_changes_count", 3),
        ("rework_at_cap_new_head", "decision_file.escalated", False),
        ("rework_at_cap_same_head", "result.data.escalated", True),
        ("rework_at_cap_same_head", "rework_dispatch_note", "empty"),
        ("rework_log_extracted_verdict", "decision_file.provenance_caveat", None),
        ("human_call_reclassified", "decision_file.decision", "request_changes"),
        ("already_merged", "result.data.reason", "pr_escalated"),
    ],
)
def test_a_change_on_one_side_only_is_reported(
    scenario_name: str,
    path: str,
    changed: Any,
    parity_outcomes: dict[str, tuple[dict[str, Any], dict[str, Any]]],
) -> None:
    remote, local = parity_outcomes[scenario_name]
    assert _undeclared(_diffs(scenario_name, remote, local)) == []
    assert local.get(path, MISSING) != changed
    perturbed = {**local, path: changed}
    assert [d.path for d in _undeclared(_diffs(scenario_name, remote, perturbed))] == [path]


@pytest.mark.skipif(
    not _git_templates.reuse_enabled(),
    reason="CI_FLEET_TEST_REUSE=off forces the fresh path; there is no template to pin",
)
def test_fresh_repo_materializes_without_git_spawns() -> None:
    _fresh_repo()
    with mock.patch.object(subprocess, "Popen", wraps=subprocess.Popen) as popen:
        _fresh_repo()
    assert popen.call_count == 0, "the copy phase spawned instead of copying the template"


def test_fresh_repo_hands_each_caller_its_own_tree(repo_template: _Repo) -> None:
    first = _fresh_repo()
    second = _fresh_repo()
    assert first.root != repo_template.root, "_fresh_repo returned the template itself"
    assert second.root != repo_template.root, "_fresh_repo returned the template itself"
    assert first.root != second.root, "two calls share one tree"
    sentinel = first.root / "written-into-first-copy-only"
    sentinel.write_text("x", encoding="utf-8")
    assert not (second.root / sentinel.name).exists(), "a write into one copy reached another"
    assert not (repo_template.root / sentinel.name).exists(), (
        "a write into a copy reached the template"
    )


@pytest.fixture
def repo_template() -> _Repo:
    return _repo_template()


_DRIVE_FIXTURE_SIDE = frozenset(
    {"parity_outcomes", "_outcomes", "_warm_repo_template", "repo_template"}
)


def test_the_drives_stay_in_fixture_setup() -> None:
    tree = parsed(Path(__file__))
    drive_names = frozenset(
        {"run_both", "_outcomes", "_repo_template", "_make_repo", "warm_repo_template"}
    )

    def drive_calls(node: ast.AST) -> list[int]:
        return [
            sub.lineno
            for sub in ast.walk(node)
            if isinstance(sub, ast.Call)
            and isinstance(sub.func, ast.Name)
            and sub.func.id in drive_names
        ]

    callers = {
        node.name: drive_calls(node)
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    module_level = [
        line
        for node in tree.body
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        for line in drive_calls(node)
    ]
    offenders = {
        name: lines for name, lines in callers.items() if lines and name not in _DRIVE_FIXTURE_SIDE
    }
    assert not offenders and not module_level, (
        "a test-body drive re-opens the call-phase ledger regression -- take the "
        "parity_outcomes or repo_template fixture instead: "
        f"{offenders} module-level lines {module_level}"
    )
    assert {name for name, lines in callers.items() if lines} == set(_DRIVE_FIXTURE_SIDE)


@pytest.mark.parametrize("path", ["issue.status", "labels.added", "events.order"])
def test_the_rescue_exemption_is_limited_to_its_scenario(
    path: str, parity_outcomes: dict[str, tuple[dict[str, Any], dict[str, Any]]]
) -> None:
    scenario = "rework_at_cap_new_head_rescue_enabled"
    remote, local = parity_outcomes[scenario]
    assert _undeclared(_diffs(scenario, remote, local)) == []
    perturbed = {**local, path: "different"}
    assert [d.path for d in _undeclared(_diffs(scenario, remote, perturbed))] == [path]
    remote, local = parity_outcomes["approve"]
    assert [d.path for d in _undeclared(_diffs("approve", remote, {**local, path: "x"}))] == [path]


_OUTCOME_DRIVES = frozenset({"run_both", "_outcomes"})
_SETUP_SIDE = frozenset({"parity_outcomes", "_outcomes"})


def test_the_outcome_drive_stays_in_fixture_setup() -> None:
    tree = parsed(Path(__file__))
    funcs = {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }

    def drive_calls(node: ast.AST) -> list[int]:
        return [
            sub.lineno
            for sub in ast.walk(node)
            if isinstance(sub, ast.Call)
            and isinstance(sub.func, ast.Name)
            and sub.func.id in _OUTCOME_DRIVES
        ]

    offenders = {
        name: lines
        for name, fn in funcs.items()
        if (lines := drive_calls(fn)) and name not in _SETUP_SIDE
    }
    module_level = [
        line
        for node in tree.body
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        for line in drive_calls(node)
    ]
    assert not offenders and not module_level, (
        "a test-body outcome drive re-opens the call-phase ledger regression -- "
        "take the parity_outcomes fixture instead: "
        f"{offenders} module-level lines {module_level}"
    )
    assert {name for name, fn in funcs.items() if drive_calls(fn)} == set(_SETUP_SIDE)

    def parametrizes(node: ast.FunctionDef | ast.AsyncFunctionDef, names: set[str]) -> bool:
        for dec in node.decorator_list:
            if not (
                isinstance(dec, ast.Call)
                and isinstance(dec.func, ast.Attribute)
                and dec.func.attr == "parametrize"
                and dec.args
            ):
                continue
            first = dec.args[0]
            params: list[str] = []
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                params = [part.strip() for part in first.value.split(",")]
            elif isinstance(first, (ast.Tuple, ast.List)):
                params = [
                    elt.value
                    for elt in first.elts
                    if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                ]
            if names & set(params):
                return True
        return False

    consumers = {
        name: fn
        for name, fn in funcs.items()
        if name.startswith("test_")
        and (name in _SCENARIO_DRIVE or parametrizes(fn, {"scenario", "scenario_name"}))
    }
    missing = sorted(
        name
        for name, fn in consumers.items()
        if "parity_outcomes"
        not in {arg.arg for arg in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs)}
    )
    assert not missing, (
        "an outcome consumer that does not take parity_outcomes reaches the "
        "outcomes another way -- the only other way is a call-phase drive: " + ", ".join(missing)
    )
    assert set(_SCENARIO_DRIVE) <= set(consumers)
    assert {
        "test_scenario_does_what_it_names_on_both_entry_points",
        "test_both_entry_points_agree_except_where_declared",
        "test_a_change_on_one_side_only_is_reported",
    } <= set(consumers)

    fixture_fn = funcs["parity_outcomes"]
    assert any(
        (isinstance(d, ast.Attribute) and d.attr == "fixture")
        or (
            isinstance(d, ast.Call)
            and isinstance(d.func, ast.Attribute)
            and d.func.attr == "fixture"
        )
        for d in fixture_fn.decorator_list
    ), "parity_outcomes is no longer a pytest.fixture -- the drive moves back to call"

from __future__ import annotations

import ast
import inspect
import json
from collections import Counter
from pathlib import Path
from typing import Any, NamedTuple

import pytest
from _src_ast import parsed, source_files, source_text

from charlie_work.command_result import CommandResult
from charlie_work.config import OrchestratorConfig
from charlie_work.instrumentation import query_events
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state
from charlie_work.workflow import VERDICT_PROVENANCE_VALUES, OrchestratorApp

from _fakes_github import FakeGitHub
from _helpers import _cross_family_app
from _merge_tripwire_fixtures import _merge_check_app
from _review_fixtures import (
    _dispatch_reviews_app,
    _make_dead_review_sidecar,
    _set_review_dispatched_state,
    _write_review_packet,
)
from _verdict_decision_scan import (
    _RECORD_REVIEW_ATTRS,
    _build_parent_map,
    _enclosing_function,
    _may_call_record_review,
    _may_write_review_decision,
    _review_decision_write_sites,
    _write_site_supplies_provenance,
)

_SRC_ROOT = Path(__file__).resolve().parent.parent / "src" / "charlie_work"


def _carry_forward_app(tmp_path: Path) -> tuple[OrchestratorApp, Any]:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.root.mkdir(parents=True, exist_ok=True)
    (paths.root / "state.json").write_text(
        json.dumps({"version": 1, "issues": {}, "prs": {}, "events": []}),
        encoding="utf-8",
    )
    app = OrchestratorApp(tmp_path, paths, config, FakeGitHub())
    return app, paths


def test_carry_forward_patch_id_tier_stamps_provenance_on_decision_and_event(
    tmp_path: Path,
) -> None:
    app, paths = _carry_forward_app(tmp_path)
    pr_number, issue_number = 456, 123
    decision_dir = paths.prs / f"pr-{pr_number}"
    decision_dir.mkdir(parents=True)
    decision = {
        "decision": "approved",
        "reviewed_head_sha": "old-patch-id",
        "reviewed_patch_id": "pid-xyz",
        "verdict_provenance": "fresh_llm_review",
    }
    (decision_dir / "review-decision.json").write_text(json.dumps(decision), encoding="utf-8")

    applied = app._update_approval_head(
        pr_number,
        decision,
        "new-patch-id",
        old_head="old-patch-id",
        issue_number=issue_number,
        tier="patch-id",
    )
    assert applied is True

    on_disk = json.loads((decision_dir / "review-decision.json").read_text(encoding="utf-8"))
    assert on_disk["verdict_provenance"] == "carried_forward"

    state = load_state(app.paths.state_file)
    events = [e for e in state["events"] if e["kind"] == "verdict_carried_forward_clean_rebase"]
    assert len(events) == 1
    assert events[0]["payload"]["verdict_provenance"] == "carried_forward"


def test_carry_forward_line_content_tier_stamps_provenance_on_decision_and_event(
    tmp_path: Path,
) -> None:
    app, paths = _carry_forward_app(tmp_path)
    pr_number, issue_number = 456, 123
    decision_dir = paths.prs / f"pr-{pr_number}"
    decision_dir.mkdir(parents=True)
    decision = {
        "decision": "request_changes",
        "reviewed_head_sha": "old-line-content",
        "verdict_provenance": "ci_gate_auto_reject",
    }
    (decision_dir / "review-decision.json").write_text(json.dumps(decision), encoding="utf-8")

    applied = app._update_approval_head(
        pr_number,
        decision,
        "new-line-content",
        old_head="old-line-content",
        issue_number=issue_number,
        tier="line-content",
    )
    assert applied is True

    on_disk = json.loads((decision_dir / "review-decision.json").read_text(encoding="utf-8"))
    assert on_disk["verdict_provenance"] == "carried_forward"

    state = load_state(app.paths.state_file)
    events = [e for e in state["events"] if e["kind"] == "verdict_carried_forward_line_content"]
    assert len(events) == 1
    assert events[0]["payload"]["verdict_provenance"] == "carried_forward"


def test_carry_forward_verified_sync_tier_stamps_provenance_on_decision_and_event(
    tmp_path: Path,
) -> None:
    app, paths = _carry_forward_app(tmp_path)
    pr_number, issue_number = 456, 123
    decision_dir = paths.prs / f"pr-{pr_number}"
    decision_dir.mkdir(parents=True)
    decision = {
        "decision": "approved",
        "reviewed_head_sha": "old-verified-sync",
        "verdict_provenance": "rescue_review",
    }
    (decision_dir / "review-decision.json").write_text(json.dumps(decision), encoding="utf-8")

    applied = app._update_approval_head(
        pr_number,
        decision,
        "new-verified-sync",
        old_head="old-verified-sync",
        issue_number=issue_number,
        tier="verified-sync",
    )
    assert applied is True

    on_disk = json.loads((decision_dir / "review-decision.json").read_text(encoding="utf-8"))
    assert on_disk["verdict_provenance"] == "carried_forward"

    state = load_state(app.paths.state_file)
    events = [e for e in state["events"] if e["kind"] == "verdict_carried_forward_verified_sync"]
    assert len(events) == 1
    assert events[0]["payload"]["verdict_provenance"] == "carried_forward"


def test_pending_reset_packet_stamps_none_sentinel_not_omission(tmp_path: Path) -> None:
    app = _cross_family_app(tmp_path)
    decision_path = app.paths.prs / "pr-456" / "review-decision.json"
    assert not decision_path.exists()

    app.review(456)

    assert decision_path.exists()
    decision = json.loads(decision_path.read_text(encoding="utf-8"))
    assert decision["decision"] == "pending"
    assert "verdict_provenance" in decision, (
        "the pending-reset template omitted the key entirely -- it must be an "
        "explicit sentinel, not an absence"
    )
    assert decision["verdict_provenance"] is None


def test_pending_reset_voids_stale_terminal_decision_with_none_sentinel(
    tmp_path: Path,
) -> None:
    app = _cross_family_app(tmp_path)
    decision_dir = app.paths.prs / "pr-456"
    decision_dir.mkdir(parents=True)
    (decision_dir / "review-decision.json").write_text(
        json.dumps(
            {
                "decision": "approved",
                "reviewed_head_sha": "sha-superseded",
                "verdict_provenance": "fresh_llm_review",
            }
        ),
        encoding="utf-8",
    )

    app.review(456)

    decision = json.loads((decision_dir / "review-decision.json").read_text(encoding="utf-8"))
    assert decision["decision"] == "pending"
    assert "verdict_provenance" in decision
    assert decision["verdict_provenance"] is None


def test_reap_review_verdicts_payload_carries_both_provenance_fields(
    monkeypatch, tmp_path: Path
) -> None:
    prs = [
        {
            "number": 100,
            "title": "Fix #10",
            "url": "https://example.test/pull/100",
            "headRefName": "agent/issue-10-fix",
            "baseRefName": "main",
            "headRefOid": "sha-100",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #10",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        }
    ]
    app = _dispatch_reviews_app(tmp_path, prs=prs)
    _write_review_packet(tmp_path, 100, "sha-100")
    reviews_dir = app._layout.reviews_dir

    verdict_log = (
        "Final verdict:\n```json\n{\n"
        '  "decision": "approved",\n'
        '  "summary": "lgtm",\n'
        '  "required_changes": []\n'
        "}\n```\n"
    )
    _make_dead_review_sidecar(reviews_dir, 100, verdict_log)
    _set_review_dispatched_state(app, 100, 10, "2026-07-06T12:00:00Z")

    events_path = reviews_dir / "issue-100-review.events.jsonl"
    events = [
        {"type": "assistant", "message": {"content": [{"type": "tool_use"}]}},
        {
            "type": "result",
            "num_turns": 2,
            "total_cost_usd": 0.5,
            "usage": {"input_tokens": 400, "output_tokens": 100},
        },
    ]
    events_path.write_text(
        "\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8"
    )
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: False)

    result = app._reap_review_verdicts(reviews_dir)

    assert result["recorded"] == [
        {"pr": 100, "issue": 10, "decision": "approved", "verdict_source": "log"}
    ]

    state = load_state(app.paths.state_file)
    record_events = [e for e in state["events"] if e["kind"] == "record_review"]
    assert record_events, "expected a record_review event"
    payload = record_events[-1]["payload"]

    assert payload["verdict_provenance"] == "fresh_llm_review"
    assert "session_metrics" in payload
    assert payload["session_metrics"]["verdict_source"] == "log"


def test_merge_authorize_write_never_gains_verdict_provenance_key(tmp_path: Path) -> None:
    app, paths, _ = _merge_check_app(tmp_path)

    result = app.merge_authorize(456, "CI green, stale decision overridden", by="senkichi")
    assert result.ok is True

    decision_path = paths.prs / "pr-456" / "review-decision.json"
    decision = json.loads(decision_path.read_text(encoding="utf-8"))
    assert "authorized_override" in decision
    assert "verdict_provenance" not in decision, (
        "merge_authorize is an operator's merge authorization, not a review "
        "verdict -- it must never gain a verdict_provenance key (issue #1265 "
        "binding comment scopes it out explicitly)"
    )


def test_derived_from_prose_absent_from_verdict_provenance_surface() -> None:
    assert "derived_from_prose" not in VERDICT_PROVENANCE_VALUES
    for path in source_files(_SRC_ROOT):
        text = path.read_text(encoding="utf-8")
        assert "derived_from_prose" not in text, (
            f"{path.name} contains the literal string 'derived_from_prose' -- "
            "issue #1265's binding comment excludes it from the "
            "verdict_provenance surface entirely"
        )


def _nodes_outside_function_definition(tree: ast.AST, function_name: str) -> list[ast.AST]:
    skip: set[int] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == function_name
        ):
            skip.update(id(child) for child in ast.walk(node))
    return [n for n in ast.walk(tree) if id(n) not in skip]


def _record_review_call_sites(tree: ast.AST) -> list[ast.Call]:
    sites: list[ast.Call] = []
    for node in _nodes_outside_function_definition(tree, "record_review"):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in _RECORD_REVIEW_ATTRS
        ):
            sites.append(node)
    return sites


def _call_supplies_provenance(call_node: ast.Call) -> bool:
    for kw in call_node.keywords:
        if kw.arg == "verdict_provenance":
            if isinstance(kw.value, ast.Constant) and kw.value.value is None:
                return False
            return True
    return False


def test_every_record_review_call_site_and_review_decision_writer_supplies_provenance() -> None:
    offenders: list[str] = []
    scanned_call_sites: list[str] = []
    scanned_write_sites: list[str] = []
    exempted_write_sites: list[str] = []

    for path in source_files(_SRC_ROOT):
        text = source_text(path)
        tree: ast.AST | None = None
        if _may_call_record_review(text):
            tree = parsed(path)
            for call in _record_review_call_sites(tree):
                scanned_call_sites.append(f"{path.name}:{call.lineno}")
                if not _call_supplies_provenance(call):
                    offenders.append(f"{path.name}:{call.lineno} record_review() call site")

        if _may_write_review_decision(text):
            write_tree = tree if tree is not None else parsed(path)
            checked_sites, exempt_sites = _review_decision_write_sites(write_tree)
            for func_name, call, _func_node in checked_sites:
                scanned_write_sites.append(f"{path.name}:{call.lineno} ({func_name})")
                if not _write_site_supplies_provenance(call, _func_node):
                    offenders.append(
                        f"{path.name}:{call.lineno} {func_name}() review-decision.json write"
                    )
            for func_name, call, _func_node in exempt_sites:
                exempted_write_sites.append(f"{path.name}:{call.lineno} ({func_name})")

    assert len(scanned_call_sites) >= 7, scanned_call_sites
    assert any("cli.py" in site for site in scanned_call_sites), scanned_call_sites
    assert any("workflow.py" in site for site in scanned_call_sites), scanned_call_sites
    assert any("_update_approval_head" in site for site in scanned_write_sites), (
        scanned_write_sites
    )
    assert any(site.endswith("(review)") for site in scanned_write_sites), scanned_write_sites

    assert len(exempted_write_sites) == 1, exempted_write_sites
    assert all(site.startswith("state_operator_commands.py:") for site in exempted_write_sites), (
        exempted_write_sites
    )
    exempted_func_names = {site.rsplit(" (", 1)[1].rstrip(")") for site in exempted_write_sites}
    assert exempted_func_names == {"merge_authorize"}, exempted_write_sites

    assert len(scanned_write_sites) + len(exempted_write_sites) == 9, {
        "checked": scanned_write_sites,
        "exempted": exempted_write_sites,
    }

    assert offenders == [], (
        "record_review call site(s) or review-decision.json writer(s) bypass "
        f"the verdict_provenance contract (issue #1265): {offenders}"
    )


def test_review_decision_write_sites_collects_wf_attribute_form() -> None:
    source = (
        "import charlie_work.workflow as _wf\n"
        "def f(pr_dir):\n"
        '    payload = {"verdict_provenance": "fresh_llm_review"}\n'
        "    _wf.record_decision(pr_dir, payload, None)\n"
    )
    tree = ast.parse(source)
    checked, exempted = _review_decision_write_sites(tree)
    assert len(checked) == 1, (checked, exempted)
    assert len(exempted) == 0
    func_name, call, _func_node = checked[0]
    assert func_name == "f"
    assert isinstance(call.func, ast.Attribute)
    assert call.func.attr == "record_decision"


def test_review_decision_write_sites_collects_bare_name_form() -> None:
    source = (
        "from charlie_work.review_decision import record_decision\n"
        "def f(pr_dir):\n"
        '    payload = {"verdict_provenance": "fresh_llm_review"}\n'
        "    record_decision(pr_dir, payload, None)\n"
    )
    tree = ast.parse(source)
    checked, exempted = _review_decision_write_sites(tree)
    assert len(checked) == 1, (checked, exempted)
    assert len(exempted) == 0
    func_name, call, _func_node = checked[0]
    assert func_name == "f"
    assert isinstance(call.func, ast.Name)
    assert call.func.id == "record_decision"


_EXPECTED_RECORD_REVIEW_PROVENANCE_BY_SITE: dict[tuple[str, str], Counter[str]] = {
    ("workflow.py", "review"): Counter({"ci_gate_auto_reject": 2, "test_adequacy_auto_reject": 1}),
    ("misc_review_verdicts.py", "_reap_dead_reviewer"): Counter({"fresh_llm_review": 2}),
    ("instrumentation_ops.py", "_reconcile_stranded_verdicts"): Counter(
        {"stranded_reconciliation": 2}
    ),
    ("state_rescue.py", "_process_rescue_review"): Counter({"rescue_review": 1}),
    ("cli.py", "run_command"): Counter({"operator_manual": 1}),
    ("local_lanes.py", "_local_build_packet"): Counter({"test_adequacy_auto_reject": 1}),
    ("reap_dispatch.py", "_route_workflow_no_jobs"): Counter({"ci_gate_auto_reject": 1}),
}


def test_record_review_call_sites_map_to_expected_provenance_literal() -> None:
    actual: dict[tuple[str, str], Counter[str]] = {}

    for path in source_files(_SRC_ROOT):
        if not _may_call_record_review(source_text(path)):
            continue
        tree = parsed(path)
        parents = _build_parent_map(tree)
        for call in _record_review_call_sites(tree):
            func = _enclosing_function(call, parents)
            assert func is not None, (
                f"{path.name}:{call.lineno} record_review() call site is not "
                "inside any function -- AC1's per-function grouping assumes "
                "every call site has an enclosing def"
            )
            for kw in call.keywords:
                if kw.arg != "verdict_provenance":
                    continue
                assert isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str), (
                    f"{path.name}:{call.lineno} passes a non-literal or "
                    "non-string verdict_provenance -- AC1 requires a "
                    "resolvable literal at every call site so this table "
                    "can pin the exact value, not just that some value "
                    "was passed"
                )
                key = (path.name, func.name)
                actual.setdefault(key, Counter())[kw.value.value] += 1

    assert actual == _EXPECTED_RECORD_REVIEW_PROVENANCE_BY_SITE, (
        "record_review() call sites no longer match the issue #1265 mapping "
        "table (w8-impl-notes.md section 2's per-site mapping, corrected "
        "for the stranded_reconciliation site this lane's recon found).\n"
        f"expected: {dict(_EXPECTED_RECORD_REVIEW_PROVENANCE_BY_SITE)}\n"
        f"actual:   {dict(actual)}"
    )

    total_sites = sum(
        sum(counter.values()) for counter in _EXPECTED_RECORD_REVIEW_PROVENANCE_BY_SITE.values()
    )
    assert total_sites == 11, _EXPECTED_RECORD_REVIEW_PROVENANCE_BY_SITE


@pytest.mark.parametrize(
    ("source", "has_site"),
    [
        pytest.param("app.record_review(1)\n", True, id="record_review"),
        pytest.param("app.record_local_review(1)\n", True, id="record_local_review"),
        pytest.param("# — note\napp.record_review(1)\n", True, id="non_ascii_file"),
        pytest.param("app.ｒecord_review(1)\n", True, id="fullwidth_identifier"),
        pytest.param("app.record_decision(1)\n", False, id="other_attribute"),
        pytest.param("def f():\n    return 1\n", False, id="unrelated"),
    ],
)
def test_record_review_text_gate_never_drops_a_site_the_ast_matcher_finds(
    source: str, has_site: bool
) -> None:
    assert bool(_record_review_call_sites(ast.parse(source))) is has_site
    assert _may_call_record_review(source) is has_site


def test_record_review_text_gate_admits_every_attribute_name_the_matcher_accepts() -> None:
    for attr in _RECORD_REVIEW_ATTRS:
        assert _may_call_record_review(f"app.{attr}(1)\n"), attr


def _find_function_def(tree: ast.AST, name: str) -> ast.FunctionDef:
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f"no top-level or nested def named {name!r} found")


def test_record_review_verdict_provenance_has_no_default_in_the_ast() -> None:
    host_module = inspect.getmodule(OrchestratorApp.record_review)
    host_path = Path(host_module.__file__)
    tree = parsed(host_path)
    func = _find_function_def(tree, "record_review")

    positional_names = [a.arg for a in func.args.posonlyargs + func.args.args]
    assert "verdict_provenance" not in positional_names, (
        "verdict_provenance must not be a positional(-or-keyword) parameter "
        "-- a positional parameter with a default in func.args.defaults "
        "would satisfy AC2's letter while defeating its intent (a caller "
        "could still omit it if every parameter after it also has a "
        "default)"
    )

    kwonly_names = [a.arg for a in func.args.kwonlyargs]
    assert "verdict_provenance" in kwonly_names, (
        "verdict_provenance must be a required keyword-only parameter"
    )
    index = kwonly_names.index("verdict_provenance")
    assert func.args.kw_defaults[index] is None, (
        "verdict_provenance has a default expression in record_review()'s "
        "keyword-only signature -- AC2 requires no default anywhere"
    )


def test_record_review_missing_verdict_provenance_raises_typeerror_at_call_boundary(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, FakeGitHub())

    with pytest.raises(TypeError, match="verdict_provenance"):
        app.record_review(456, "approved", summary="lgtm")  # type: ignore[call-arg]

    assert not (paths.prs / "pr-456" / "review-decision.json").exists()


class _DrivenRecordReviewCase(NamedTuple):
    value: str
    result: CommandResult
    decision_path: Path
    state_file: Path


class _DrivenVerdictProvenance(NamedTuple):
    record_review_cases: tuple[_DrivenRecordReviewCase, ...]
    carried_forward_applied: bool
    carried_forward_decision_path: Path
    carried_forward_state_file: Path
    pending_reset_decision_path: Path


@pytest.fixture
def _driven_verdict_provenance(tmp_path: Path) -> _DrivenVerdictProvenance:
    cases: list[_DrivenRecordReviewCase] = []
    for index, value in enumerate(sorted(VERDICT_PROVENANCE_VALUES - {"carried_forward"})):
        case_root = tmp_path / f"case-{index}"
        config = OrchestratorConfig()
        paths = runtime_paths(case_root, config.runtime.state_dir)
        app = OrchestratorApp(case_root, paths, config, FakeGitHub())

        result = app.record_review(456, "approved", summary="lgtm", verdict_provenance=value)
        cases.append(
            _DrivenRecordReviewCase(
                value=value,
                result=result,
                decision_path=paths.prs / "pr-456" / "review-decision.json",
                state_file=paths.state_file,
            )
        )

    cf_app, cf_paths = _carry_forward_app(tmp_path / "case-carried-forward")
    decision_dir = cf_paths.prs / "pr-456"
    decision_dir.mkdir(parents=True)
    decision = {
        "decision": "approved",
        "reviewed_head_sha": "old-sha",
        "verdict_provenance": "fresh_llm_review",
    }
    carried_forward_decision_path = decision_dir / "review-decision.json"
    carried_forward_decision_path.write_text(json.dumps(decision), encoding="utf-8")

    applied = cf_app._update_approval_head(
        456,
        decision,
        "new-sha",
        old_head="old-sha",
        issue_number=123,
        tier="verified-sync",
    )

    none_app = _cross_family_app(tmp_path / "case-none-sentinel")
    none_decision_path = none_app.paths.prs / "pr-456" / "review-decision.json"
    none_app.review(456)

    return _DrivenVerdictProvenance(
        record_review_cases=tuple(cases),
        carried_forward_applied=applied,
        carried_forward_decision_path=carried_forward_decision_path,
        carried_forward_state_file=cf_paths.state_file,
        pending_reset_decision_path=none_decision_path,
    )


def test_verdict_provenance_fixture_drives_every_enum_value_and_null_sentinel(
    _driven_verdict_provenance: _DrivenVerdictProvenance,
) -> None:
    record_review_values = sorted(VERDICT_PROVENANCE_VALUES - {"carried_forward"})
    assert record_review_values == [
        "ci_gate_auto_reject",
        "fresh_llm_review",
        "operator_manual",
        "rescue_review",
        "stranded_reconciliation",
        "test_adequacy_auto_reject",
    ], record_review_values

    driven = _driven_verdict_provenance
    assert [case.value for case in driven.record_review_cases] == record_review_values

    for value, case in zip(record_review_values, driven.record_review_cases):
        assert case.result.ok is True, (value, case.result.message)

        on_disk = json.loads(case.decision_path.read_text(encoding="utf-8"))
        assert on_disk["verdict_provenance"] == value

        rows = query_events(case.state_file, kind="record_review")
        assert len(rows) == 1, (value, rows)
        assert rows[0]["payload"]["verdict_provenance"] == value

    assert driven.carried_forward_applied is True

    on_disk = json.loads(driven.carried_forward_decision_path.read_text(encoding="utf-8"))
    assert on_disk["verdict_provenance"] == "carried_forward"
    rows = query_events(
        driven.carried_forward_state_file, kind="verdict_carried_forward_verified_sync"
    )
    assert len(rows) == 1
    assert rows[0]["payload"]["verdict_provenance"] == "carried_forward"

    none_on_disk = json.loads(driven.pending_reset_decision_path.read_text(encoding="utf-8"))
    assert none_on_disk["decision"] == "pending"
    assert "verdict_provenance" in none_on_disk
    assert none_on_disk["verdict_provenance"] is None

    assert len(record_review_values) + 1 == len(VERDICT_PROVENANCE_VALUES)

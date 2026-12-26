from __future__ import annotations

import ast
import atexit
import importlib
import importlib.util
import inspect
import os
import pkgutil
from pathlib import Path

import pytest
from _src_ast import parsed

from charlie_work.instrumentation import event_counts_by_kind, log_event
from charlie_work.janitor import JanitorVerdict
from charlie_work.state import (
    DELIBERATELY_UNCLASSIFIED_ESCALATION_EVENT_KINDS,
    ESCALATION_REASON_CLASS_BY_EVENT_KIND,
    PASSIVE_OPEN_STATUS,
    load_state,
    save_state,
    state_lock,
)
from charlie_work.worktree import worktree_path_for_branch
from charlie_work.workflow import OrchestratorApp

from _helpers import _second_mergequeue_pr
from _unescalate_fixtures import _app, _dry_run_app, _events


def test_deescalation_sweep_clears_mechanical_and_leaves_judgment_untouched(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path)
    _second_mergequeue_pr(app.gh)
    app.gh.prs[0] = {**app.gh.prs[0], "mergeable": "UNKNOWN"}

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "escalated",
            "escalation_reason": "session_failed_escalated",
        }
        state["issues"]["123"] = {
            "number": 123,
            "status": "escalated",
            "escalation_reason": "session_failed_escalated",
            "reason_class": "mechanical",
        }
        state["prs"]["789"] = {
            "number": 789,
            "issue_number": 124,
            "status": "escalated",
            "escalation_reason": "merged_pr_mention_flagged",
        }
        state["issues"]["124"] = {
            "number": 124,
            "status": "escalated",
            "escalation_reason": "merged_pr_mention_flagged",
            "reason_class": "judgment",
        }
        save_state(app.paths.state_file, state)

    app._maybe_deescalate_mechanical()

    state = load_state(app.paths.state_file)

    issue_123 = state["issues"]["123"]
    assert issue_123["status"] == PASSIVE_OPEN_STATUS
    assert "reason_class" not in issue_123
    assert "escalation_reason" not in issue_123
    assert issue_123["auto_deescalation_count"] == 1
    assert (123, app.config.labels.pr_open) in app.gh.labels_added
    assert (123, app.config.labels.human_needed) in app.gh.labels_removed

    pr_456 = state["prs"]["456"]
    assert "escalation_reason" not in pr_456
    assert "escalation_reasons_seen" not in pr_456

    issue_124 = state["issues"]["124"]
    assert issue_124["status"] == "escalated"
    assert issue_124["reason_class"] == "judgment"
    assert issue_124["escalation_reason"] == "merged_pr_mention_flagged"
    assert "auto_deescalation_count" not in issue_124
    assert all(num != 124 for (num, _label) in app.gh.labels_added)
    assert all(num != 124 for (num, _label) in app.gh.labels_removed)
    pr_789 = state["prs"]["789"]
    assert pr_789["escalation_reason"] == "merged_pr_mention_flagged"

    cleared = _events(state, "deescalation_cleared")
    assert len(cleared) == 1
    assert cleared[0]["payload"]["issue_number"] == 123
    assert cleared[0]["payload"]["pr_number"] == 456
    assert cleared[0]["payload"]["reason_class"] == "mechanical"
    assert cleared[0]["payload"]["cleared_condition"] == "session_failed_escalated"
    assert cleared[0]["payload"]["pr_mergeable"] == "UNKNOWN"
    assert cleared[0]["payload"]["janitor_ok"] is True

    passes = _events(state, "deescalation_pass_completed")
    assert len(passes) == 1
    assert passes[0]["payload"]["candidates"] == 1


def test_deescalation_sweep_leaves_missing_reason_class_untouched(tmp_path: Path) -> None:
    app = _app(tmp_path)

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "escalated",
            "escalation_reason": "session_failed_escalated",
        }
        state["issues"]["123"] = {
            "number": 123,
            "status": "escalated",
            "escalation_reason": "session_failed_escalated",
        }
        save_state(app.paths.state_file, state)

    app._maybe_deescalate_mechanical()

    state = load_state(app.paths.state_file)
    issue_123 = state["issues"]["123"]
    assert issue_123["status"] == "escalated"
    assert "reason_class" not in issue_123
    assert "auto_deescalation_count" not in issue_123

    assert _events(state, "deescalation_cleared") == []
    assert app.gh.labels_added == []
    assert app.gh.labels_removed == []

    passes = _events(state, "deescalation_pass_completed")
    assert len(passes) == 1
    assert passes[0]["payload"]["candidates"] == 0


def test_deescalation_cap_exhausted_stops_clearing_and_notifies_once(tmp_path: Path) -> None:
    app = _app(tmp_path)
    assert app.config.deescalation.max_auto_deescalations == 2

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "escalated",
            "escalation_reason": "session_failed_escalated",
        }
        state["issues"]["123"] = {
            "number": 123,
            "status": "escalated",
            "escalation_reason": "session_failed_escalated",
            "reason_class": "mechanical",
            "auto_deescalation_count": 2,
        }
        save_state(app.paths.state_file, state)

    outcome = app._deescalate_mechanical_issue(123)
    assert outcome == {"cap_exhausted": True, "issue_number": 123}

    state = load_state(app.paths.state_file)
    issue_123 = state["issues"]["123"]
    assert issue_123["status"] == "escalated"
    assert issue_123["reason_class"] == "mechanical"
    assert issue_123["deescalation_cap_notified_at"]
    assert (123, app.config.labels.human_needed) in app.gh.labels_added
    assert (123, app.config.labels.operator_queue) in app.gh.labels_removed

    exhausted = _events(state, "deescalation_cap_exhausted")
    assert len(exhausted) == 1
    assert exhausted[0]["payload"] == {
        "issue_number": 123,
        "auto_deescalation_count": 2,
        "max_auto_deescalations": 2,
    }

    outcome_again = app._deescalate_mechanical_issue(123)
    assert outcome_again == {"skipped": "cap_already_notified", "issue_number": 123}

    state = load_state(app.paths.state_file)
    assert len(_events(state, "deescalation_cap_exhausted")) == 1
    assert state["issues"]["123"]["status"] == "escalated"


def _log_escalation_event(state_path: Path, issue_number: int, kind: str) -> None:
    payload = {"issue_number": issue_number, "reason": "legacy"}
    if kind == "janitor_rework_escalated":
        payload["pr_number"] = 456
        payload["reason"] = "merge_conflict"
        payload["attempts"] = 3
    log_event(state_path, kind, payload, repo="test-repo")


def test_backfill_reason_class_makes_legacy_session_failed_visible_but_stays_terminal(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path)
    _log_escalation_event(app.paths.state_file, 123, "session_failed_escalated")

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "status": "escalated",
            "escalation_reason": "session_failed_escalated",
        }
        save_state(app.paths.state_file, state)

    app._maybe_deescalate_mechanical()

    state = load_state(app.paths.state_file)
    issue = state["issues"]["123"]
    assert issue["status"] == "escalated"
    assert issue["reason_class"] == "mechanical"
    assert issue["escalation_reason"] == "session_failed_escalated"

    backfilled = _events(state, "deescalation_reason_class_backfilled")
    assert len(backfilled) == 1
    assert backfilled[0]["payload"]["issue_number"] == 123
    assert backfilled[0]["payload"]["from_event_kind"] == "session_failed_escalated"
    assert backfilled[0]["payload"]["reason_class"] == "mechanical"

    passes = _events(state, "deescalation_pass_completed")
    assert len(passes) == 1
    assert passes[0]["payload"]["candidates"] == 1
    assert passes[0]["payload"]["cleared"] == []


def test_backfill_reason_class_leaves_janitor_rework_escalated_untouched(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path)
    _log_escalation_event(app.paths.state_file, 662, "janitor_rework_escalated")

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["issues"]["662"] = {
            "number": 662,
            "status": "escalated",
            "escalation_reason": "janitor_rework_escalated",
        }
        save_state(app.paths.state_file, state)

    app._maybe_deescalate_mechanical()

    state = load_state(app.paths.state_file)
    issue = state["issues"]["662"]
    assert issue["status"] == "escalated"
    assert "reason_class" not in issue
    assert _events(state, "deescalation_reason_class_backfilled") == []
    passes = _events(state, "deescalation_pass_completed")
    assert len(passes) == 1
    assert passes[0]["payload"]["candidates"] == 0


def test_backfill_reason_class_leaves_missing_event_untouched(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path)

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["issues"]["602"] = {
            "number": 602,
            "status": "escalated",
            "escalation_reason": "dispatch_failed_cap_exceeded",
        }
        save_state(app.paths.state_file, state)

    app._maybe_deescalate_mechanical()

    state = load_state(app.paths.state_file)
    issue = state["issues"]["602"]
    assert issue["status"] == "escalated"
    assert "reason_class" not in issue
    assert _events(state, "deescalation_reason_class_backfilled") == []
    passes = _events(state, "deescalation_pass_completed")
    assert len(passes) == 1
    assert passes[0]["payload"]["candidates"] == 0


def test_backfill_reason_class_is_idempotent(tmp_path: Path) -> None:
    app = _app(tmp_path)
    _log_escalation_event(app.paths.state_file, 123, "session_failed_escalated")

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "status": "escalated",
            "escalation_reason": "session_failed_escalated",
        }
        save_state(app.paths.state_file, state)

    app._maybe_deescalate_mechanical()

    state = load_state(app.paths.state_file)
    assert len(_events(state, "deescalation_reason_class_backfilled")) == 1

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["deescalation_pass"] = {"next_deescalation_at": "2000-01-01T00:00:00Z"}
        save_state(app.paths.state_file, state)

    app._maybe_deescalate_mechanical()

    state = load_state(app.paths.state_file)
    assert state["issues"]["123"]["reason_class"] == "mechanical"
    assert len(_events(state, "deescalation_reason_class_backfilled")) == 1


def test_backfill_reason_class_preserves_attempt_counters(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path)
    _log_escalation_event(app.paths.state_file, 123, "session_failed_escalated")

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "status": "escalated",
            "escalation_reason": "session_failed_escalated",
            "auto_deescalation_count": 1,
            "redispatch_at": ["2026-07-30T00:00:00Z"],
            "conflict_rework_attempts": 2,
            "request_changes_count": 3,
        }
        save_state(app.paths.state_file, state)

    app._maybe_deescalate_mechanical()

    state = load_state(app.paths.state_file)
    issue = state["issues"]["123"]
    assert issue["reason_class"] == "mechanical"
    assert issue["auto_deescalation_count"] == 1
    assert issue["redispatch_at"] == ["2026-07-30T00:00:00Z"]
    assert issue["conflict_rework_attempts"] == 2
    assert issue["request_changes_count"] == 3


def test_backfill_reason_class_then_clears_green_pr(tmp_path: Path) -> None:
    app = _app(tmp_path)
    _log_escalation_event(app.paths.state_file, 123, "session_failed_escalated")

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "status": "escalated",
            "escalation_reason": "session_failed_escalated",
        }
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "escalated",
            "escalation_reason": "session_failed_escalated",
            "headRefOid": "sha-abc123",
            "headRefName": "agent/issue-123-fix-search",
            "baseRefName": "main",
            "request_changes_count": 0,
            "consecutive_failed_merge_attempts": 0,
            "janitor_ok": True,
            "janitor_failures": [],
            "review_dispatch_status": "review_dispatch_completed",
            "reviewer_pid": None,
            "reviewer_process_start_time": None,
            "reviewed_head_sha": None,
            "reviewed_patch_id": None,
        }
        save_state(app.paths.state_file, state)

    app.gh.prs[0] = {**app.gh.prs[0], "mergeable": "UNKNOWN"}

    app._maybe_deescalate_mechanical()

    state = load_state(app.paths.state_file)
    issue = state["issues"]["123"]
    assert issue["status"] == PASSIVE_OPEN_STATUS
    assert issue["auto_deescalation_count"] == 1

    cleared = _events(state, "deescalation_cleared")
    assert len(cleared) == 1
    assert cleared[0]["payload"]["issue_number"] == 123
    assert cleared[0]["payload"]["cleared_condition"] == "session_failed_escalated"

    backfilled = _events(state, "deescalation_reason_class_backfilled")
    assert len(backfilled) == 1
    assert backfilled[0]["payload"]["issue_number"] == 123


def test_backfill_reason_class_positive_control(tmp_path: Path) -> None:
    app = _app(tmp_path)

    session_failed = [592, 593, 606, 645, 648, 673]
    no_event = [602, 627]
    janitor = [662]

    for issue_number in session_failed:
        _log_escalation_event(app.paths.state_file, issue_number, "session_failed_escalated")
    _log_escalation_event(app.paths.state_file, 662, "janitor_rework_escalated")

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        for issue_number in session_failed + no_event + janitor:
            state["issues"][str(issue_number)] = {
                "number": issue_number,
                "status": "escalated",
                "escalation_reason": "session_failed_escalated",
            }
        save_state(app.paths.state_file, state)

    app._maybe_deescalate_mechanical()

    state = load_state(app.paths.state_file)
    for issue_number in session_failed:
        assert state["issues"][str(issue_number)]["reason_class"] == "mechanical", issue_number
    for issue_number in no_event + janitor:
        assert "reason_class" not in state["issues"][str(issue_number)], issue_number

    backfilled = _events(state, "deescalation_reason_class_backfilled")
    assert len(backfilled) == 6
    assert {e["payload"]["issue_number"] for e in backfilled} == set(session_failed)

    passes = _events(state, "deescalation_pass_completed")
    assert len(passes) == 1
    assert passes[0]["payload"]["candidates"] == 6
    assert passes[0]["payload"]["cleared"] == []


def test_backfill_reason_class_mechanical_shadowed_by_later_unclassified_event(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path)
    _log_escalation_event(app.paths.state_file, 123, "session_failed_escalated")
    _log_escalation_event(app.paths.state_file, 123, "janitor_rework_escalated")

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "status": "escalated",
            "escalation_reason": "janitor_rework_escalated",
        }
        save_state(app.paths.state_file, state)

    app._maybe_deescalate_mechanical()

    state = load_state(app.paths.state_file)
    issue = state["issues"]["123"]
    assert issue["status"] == "escalated"
    assert "reason_class" not in issue
    assert _events(state, "deescalation_reason_class_backfilled") == []
    passes = _events(state, "deescalation_pass_completed")
    assert len(passes) == 1
    assert passes[0]["payload"]["candidates"] == 0


def test_backfill_reason_class_unclassified_shadowed_by_later_mechanical_event(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path)
    _log_escalation_event(app.paths.state_file, 123, "janitor_rework_escalated")
    _log_escalation_event(app.paths.state_file, 123, "session_failed_escalated")

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "status": "escalated",
            "escalation_reason": "session_failed_escalated",
        }
        save_state(app.paths.state_file, state)

    app._maybe_deescalate_mechanical()

    state = load_state(app.paths.state_file)
    issue = state["issues"]["123"]
    assert issue["status"] == "escalated"
    assert issue["reason_class"] == "mechanical"

    backfilled = _events(state, "deescalation_reason_class_backfilled")
    assert len(backfilled) == 1
    assert backfilled[0]["payload"]["issue_number"] == 123
    assert backfilled[0]["payload"]["from_event_kind"] == "session_failed_escalated"
    assert backfilled[0]["payload"]["reason_class"] == "mechanical"


def _is_event_call(func: ast.expr) -> bool:
    if isinstance(func, ast.Name):
        return func.id in ("append_event", "_record_event")
    if isinstance(func, ast.Attribute):
        return func.attr in ("_record_event", "append_event", "record_event")
    return False


def _call_arg(call: ast.Call, pos: int, kw: str) -> ast.expr | None:
    if pos < len(call.args):
        return call.args[pos]
    for k in call.keywords:
        if k.arg == kw:
            return k.value
    return None


def _dict_literal_keys(node: ast.expr) -> set[str]:
    if not isinstance(node, ast.Dict):
        return set()
    return {k.value for k in node.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)}


def _escalation_scan_sources() -> list[str]:
    import charlie_work.orchestration as _orchestration

    sources: list[str] = []
    spec = importlib.util.find_spec("charlie_work.workflow")
    assert spec is not None and spec.origin is not None
    sources.append(Path(spec.origin).read_text(encoding="utf-8"))
    for info in sorted(pkgutil.iter_modules(_orchestration.__path__), key=lambda i: i.name):
        if info.ispkg:
            continue
        module = importlib.import_module(f"charlie_work.orchestration.{info.name}")
        origin = getattr(module, "__file__", None)
        assert origin is not None, f"{module.__name__} has no __file__ to scan"
        sources.append(Path(origin).read_text(encoding="utf-8"))
    verdict_rules = importlib.import_module("charlie_work.verdict_rules")
    sources.append(Path(str(verdict_rules.__file__)).read_text(encoding="utf-8"))
    return sources


def _escalation_event_kinds_from_workflow() -> set[str]:
    trees = [ast.parse(source) for source in _escalation_scan_sources()]

    parents: dict[ast.AST, ast.AST] = {}

    class _ParentVisitor(ast.NodeVisitor):
        def visit(self, node: ast.AST) -> None:
            for child in ast.iter_child_nodes(node):
                parents[child] = node
                self.visit(child)

    for tree in trees:
        _ParentVisitor().visit(tree)

    def _enclosing_function(node: ast.AST) -> ast.AST | None:
        while node is not None and not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            node = parents.get(node)
        return node

    def _called_names(func: ast.AST) -> set[str]:
        names: set[str] = set()
        for node in ast.walk(func):
            if not isinstance(node, ast.Call):
                continue
            if isinstance(node.func, ast.Name):
                names.add(node.func.id)
            elif isinstance(node.func, ast.Attribute):
                names.add(node.func.attr)
        return names

    calls_by_func: dict[ast.AST, set[str]] = {}
    calls_by_name: dict[str, set[str]] = {}
    for tree in trees:
        for func in ast.walk(tree):
            if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            called = _called_names(func)
            calls_by_func[func] = called
            calls_by_name.setdefault(func.name, set()).update(called)

    escalators = {"escalation_reason_class", "_escalate_issue"}
    while True:
        grown = {
            name for name, called in calls_by_name.items() if called & escalators
        } - escalators
        if not grown:
            break
        escalators |= grown

    def _performs_escalation(func: ast.AST) -> bool:
        return bool(calls_by_func.get(func, _called_names(func)) & escalators)

    func_dicts: dict[ast.AST, dict[str, set[str]]] = {}
    for tree in trees:
        for func in ast.walk(tree):
            if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            func_dicts[func] = {}
            for assign in ast.walk(func):
                if isinstance(assign, ast.Assign):
                    for target in assign.targets:
                        if isinstance(target, ast.Name) and isinstance(assign.value, ast.Dict):
                            func_dicts[func][target.id] = _dict_literal_keys(assign.value)
                elif isinstance(assign, ast.AnnAssign) and isinstance(assign.target, ast.Name):
                    if isinstance(assign.value, ast.Dict):
                        func_dicts[func][assign.target.id] = _dict_literal_keys(assign.value)

    kinds: set[str] = set()
    for tree in trees:
        for call in ast.walk(tree):
            if not isinstance(call, ast.Call) or not _is_event_call(call.func):
                continue
            kind_node = _call_arg(call, 1, "kind")
            if not isinstance(kind_node, ast.Constant) or not isinstance(kind_node.value, str):
                continue
            kind = kind_node.value
            if kind.endswith("_escalated"):
                kinds.add(kind)
                continue

            func = _enclosing_function(call)
            if func is None or not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if not _performs_escalation(func):
                continue

            payload_node = _call_arg(call, 2, "payload")
            if payload_node is None:
                continue
            payload_keys = _dict_literal_keys(payload_node)
            if not payload_keys and isinstance(payload_node, ast.Name):
                payload_keys = func_dicts.get(func, {}).get(payload_node.id, set())
            if "escalated" in payload_keys:
                kinds.add(kind)

    return kinds


def test_escalation_event_kind_mapping_is_complete() -> None:
    discovered = _escalation_event_kinds_from_workflow()
    expected = set(ESCALATION_REASON_CLASS_BY_EVENT_KIND) | set(
        DELIBERATELY_UNCLASSIFIED_ESCALATION_EVENT_KINDS
    )
    assert discovered == expected, (
        f"escalation event kinds not covered by mapping: {discovered - expected}\n"
        f"mapping/unclassified kinds not discovered in source: {expected - discovered}"
    )


def _janitor_blocked_verdict() -> JanitorVerdict:
    return JanitorVerdict(
        ok=False,
        failures=("PR diff unchanged since request_changes verdict (patch-id abcdef123456...)",),
        warnings=(),
        is_no_op_rework=True,
    )


def _escalated_pr_456(app: OrchestratorApp, *, reason: str) -> None:
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "escalated",
            "escalation_reason": reason,
        }
        state["issues"]["123"] = {
            "number": 123,
            "status": "escalated",
            "escalation_reason": reason,
            "reason_class": "mechanical",
        }
        save_state(app.paths.state_file, state)


def test_pass_event_records_why_each_candidate_was_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app(tmp_path)
    monkeypatch.setattr(
        "charlie_work.workflow.run_janitor", lambda *a, **k: _janitor_blocked_verdict()
    )
    _escalated_pr_456(app, reason="dispatch_failed_cap_exceeded")
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["issues"]["901"] = {
            "number": 901,
            "status": "escalated",
            "escalation_reason": "dispatch_failed_cap_exceeded",
            "reason_class": "mechanical",
        }
        state["prs"]["902"] = {"number": 902, "issue_number": 902, "status": "merged"}
        state["issues"]["902"] = {
            "number": 902,
            "status": "escalated",
            "escalation_reason": "max_rework_cycles_exceeded",
            "reason_class": "mechanical",
        }
        save_state(app.paths.state_file, state)

    app._maybe_deescalate_mechanical()

    state = load_state(app.paths.state_file)
    passes = _events(state, "deescalation_pass_completed")
    assert passes[-1]["payload"]["candidates"] == 3
    assert passes[-1]["payload"]["cleared"] == []
    assert passes[-1]["payload"]["skipped"] == {"janitor_blocked": 1, "no_open_pr": 2}


def _deescalate_issue_func() -> ast.FunctionDef:
    member = OrchestratorApp._deescalate_mechanical_issue
    module = inspect.getmodule(member)
    assert module is not None and getattr(module, "__file__", None) is not None
    tree = parsed(Path(module.__file__))
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "_deescalate_mechanical_issue"
        ):
            return node
    raise AssertionError(f"_deescalate_mechanical_issue not found in {module.__name__}")


def test_deescalate_mechanical_issue_never_returns_none() -> None:
    func = _deescalate_issue_func()
    assert func.returns is not None
    assert ast.unparse(func.returns) == "dict[str, Any]", (
        "return annotation must stay non-Optional so a None-returning branch is a type error"
    )
    offenders = [
        node.lineno
        for node in ast.walk(func)
        if isinstance(node, ast.Return)
        and (
            node.value is None
            or (isinstance(node.value, ast.Constant) and node.value.value is None)
        )
    ]
    assert offenders == [], (
        f"workflow.py lines {offenders} return None from _deescalate_mechanical_issue; "
        "return _deescalation_skip('<reason>', issue_number) instead so the skip is counted"
    )


def test_skip_reason_vocabulary_is_derived_from_the_branches() -> None:
    func = _deescalate_issue_func()
    reasons = [
        node.args[0].value
        for node in ast.walk(func)
        if isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id == "_deescalation_skip")
            or (isinstance(node.func, ast.Attribute) and node.func.attr == "_deescalation_skip")
        )
        and node.args
        and isinstance(node.args[0], ast.Constant)
    ]
    assert len(reasons) >= 9, f"expected the known skip branches, found {reasons}"
    assert len(reasons) == len(set(reasons)), f"duplicate skip reasons: {reasons}"
    assert {"janitor_blocked", "pr_not_open", "pr_conflicting", "no_open_pr"} <= set(reasons)
    assert "empty_diff_head_unchanged" in reasons


def test_worktree_unsafe_local_commits_not_auto_deescalated(tmp_path: Path) -> None:
    app = _app(tmp_path)
    _second_mergequeue_pr(app.gh)

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "escalated",
        }
        state["issues"]["123"] = {
            "number": 123,
            "status": "escalated",
            "escalation_reason": "worktree_unsafe_local_commits",
            "reason_class": "judgment",
        }
        save_state(app.paths.state_file, state)

    app._maybe_deescalate_mechanical()

    state = load_state(app.paths.state_file)
    issue_123 = state["issues"]["123"]
    assert issue_123["status"] == "escalated"
    assert issue_123["reason_class"] == "judgment"
    assert issue_123["escalation_reason"] == "worktree_unsafe_local_commits"
    assert "auto_deescalation_count" not in issue_123
    assert all(num != 123 for (num, _label) in app.gh.labels_added)
    assert all(num != 123 for (num, _label) in app.gh.labels_removed)

    cleared = _events(state, "deescalation_cleared")
    assert all(e["payload"].get("issue_number") != 123 for e in cleared)

    passes = _events(state, "deescalation_pass_completed")
    assert len(passes) == 1
    assert passes[0]["payload"]["candidates"] == 0


_MAX_PATH_WORKTREE_LIMIT = 230
_staging_worktrees: list[Path] = []


def _add_worktree_for_deescalation(repo: Path, wt_path: Path, branch: str) -> None:
    import subprocess

    target = wt_path
    if os.name == "nt" and len(str(wt_path)) > _MAX_PATH_WORKTREE_LIMIT:
        import tempfile

        local = os.environ.get("LOCALAPPDATA")
        staging_root = Path(local) / "Temp" if local else Path(tempfile.gettempdir())
        staging_root.mkdir(parents=True, exist_ok=True)
        target = Path(tempfile.mkdtemp(prefix="cw-wt-", dir=staging_root))
        _staging_worktrees.append(target)
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", str(target), "-b", branch],
        check=True,
        capture_output=True,
    )
    if target is not wt_path:
        import _winapi

        _winapi.CreateJunction(str(target), str(wt_path))


def _cleanup_staging_worktrees() -> None:
    import shutil

    for path in _staging_worktrees:
        shutil.rmtree(path, ignore_errors=True)


atexit.register(_cleanup_staging_worktrees)


def _init_repo_for_deescalation(tmp_path: Path, branch: str) -> Path:
    import subprocess

    subprocess.run(["git", "init", "-b", "main", str(tmp_path)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "config", "user.email", "test@example.test"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(tmp_path), "config", "user.name", "Test User"],
        check=True,
        capture_output=True,
    )
    (tmp_path / "README.md").write_text("initial\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(tmp_path), "add", "README.md"], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "-C", str(tmp_path), "commit", "-m", "initial"], check=True, capture_output=True
    )

    app = _app(tmp_path)
    wt_path = worktree_path_for_branch(app.repo_root, branch, app._layout.worktrees)
    wt_path.parent.mkdir(parents=True, exist_ok=True)
    _add_worktree_for_deescalation(tmp_path, wt_path, branch)
    (wt_path / "worker_wip.txt").write_text("uncommitted work\n", encoding="utf-8")
    return wt_path


def test_deescalation_skips_worktree_unsafe_when_worktree_still_dirty(
    tmp_path: Path,
) -> None:
    branch = "agent/issue-849-deescalation-skip"
    wt_path = _init_repo_for_deescalation(tmp_path, branch)

    app = _app(tmp_path)

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "escalated",
            "escalation_reason": "worktree_unsafe_shim_dirt",
        }
        state["issues"]["123"] = {
            "number": 123,
            "status": "escalated",
            "escalation_reason": "worktree_unsafe_shim_dirt",
            "reason_class": "mechanical",
            "branch_name": branch,
        }
        save_state(app.paths.state_file, state)

    app._maybe_deescalate_mechanical()

    state = load_state(app.paths.state_file)
    issue_123 = state["issues"]["123"]
    assert issue_123["status"] == "escalated"
    assert issue_123["escalation_reason"] == "worktree_unsafe_shim_dirt"
    assert "auto_deescalation_count" not in issue_123
    assert (wt_path / "worker_wip.txt").read_text(encoding="utf-8") == "uncommitted work\n"


def test_deescalation_clears_worktree_unsafe_when_worktree_cleaned(
    tmp_path: Path,
) -> None:
    branch = "agent/issue-849-deescalation-clear"
    _init_repo_for_deescalation(tmp_path, branch)

    app = _app(tmp_path)
    wt_path = worktree_path_for_branch(app.repo_root, branch, app._layout.worktrees)

    import subprocess

    subprocess.run(
        ["git", "-C", str(tmp_path), "worktree", "remove", "--force", str(wt_path.resolve())],
        check=True,
        capture_output=True,
    )

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "escalated",
            "escalation_reason": "worktree_unsafe_shim_dirt",
        }
        state["issues"]["123"] = {
            "number": 123,
            "status": "escalated",
            "escalation_reason": "worktree_unsafe_shim_dirt",
            "reason_class": "mechanical",
            "branch_name": branch,
        }
        save_state(app.paths.state_file, state)

    app._maybe_deescalate_mechanical()

    state = load_state(app.paths.state_file)
    issue_123 = state["issues"]["123"]
    assert issue_123["status"] == PASSIVE_OPEN_STATUS
    assert "escalation_reason" not in issue_123
    assert issue_123["auto_deescalation_count"] == 1
    assert "escalation_reason" not in state["prs"]["456"]
    assert "escalation_reasons_seen" not in state["prs"]["456"]


def test_sweep_mirror_clears_pr_escalation_reason(tmp_path: Path) -> None:
    app = _app(tmp_path)
    reason = "no_op_rework_attempts_cap_exceeded"
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "escalated",
            "escalation_reason": reason,
            "no_op_rework_attempts": 4,
            "request_changes_count": 3,
        }
        state["issues"]["123"] = {
            "number": 123,
            "status": "escalated",
            "escalation_reason": reason,
            "reason_class": "mechanical",
            "terminal_since": "2026-08-14T12:00:00Z",
        }
        save_state(app.paths.state_file, state)

    app._maybe_deescalate_mechanical()

    state = load_state(app.paths.state_file)
    issue_123 = state["issues"]["123"]
    assert issue_123["status"] == PASSIVE_OPEN_STATUS
    assert "escalation_reason" not in issue_123
    pr_456 = state["prs"]["456"]
    assert "escalation_reason" not in pr_456
    assert "escalation_reasons_seen" not in pr_456


def test_sweep_resets_over_cap_rework_counter_on_first_clear(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "escalated",
            "escalation_reason": "no_op_rework_attempts_cap_exceeded",
            "no_op_rework_attempts": 4,
            "no_op_rework_attempts_last_head": "sha-stale-baseline",
            "no_op_rework_attempts_stall_since": "2026-08-14T11:00:00Z",
            "no_op_rework_attempts_stall_head": "sha-stale-baseline",
            "request_changes_count": 3,
        }
        state["issues"]["123"] = {
            "number": 123,
            "status": "escalated",
            "escalation_reason": "no_op_rework_attempts_cap_exceeded",
            "reason_class": "mechanical",
            "terminal_since": "2026-08-14T12:00:00Z",
        }
        save_state(app.paths.state_file, state)

    app._maybe_deescalate_mechanical()

    state = load_state(app.paths.state_file)
    pr_456 = state["prs"]["456"]
    assert pr_456["no_op_rework_attempts"] == 0
    assert "no_op_rework_attempts_last_head" not in pr_456
    assert "no_op_rework_attempts_stall_since" not in pr_456
    assert "no_op_rework_attempts_stall_head" not in pr_456
    assert pr_456["request_changes_count"] == 3
    issue_123 = state["issues"]["123"]
    assert issue_123["rework_budget_reset_for_terminal_since"] == "2026-08-14T12:00:00Z"
    cleared = _events(state, "deescalation_cleared")
    assert cleared[0]["payload"]["rework_budget_reset"] is True


def test_sweep_does_not_re_reset_rework_counter_in_same_episode(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path)
    terminal_since = "2026-08-14T12:00:00Z"
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "escalated",
            "escalation_reason": "no_op_rework_attempts_cap_exceeded",
            "no_op_rework_attempts": 2,
        }
        state["issues"]["123"] = {
            "number": 123,
            "status": "escalated",
            "escalation_reason": "no_op_rework_attempts_cap_exceeded",
            "reason_class": "mechanical",
            "terminal_since": terminal_since,
            "rework_budget_reset_for_terminal_since": terminal_since,
        }
        save_state(app.paths.state_file, state)

    app._maybe_deescalate_mechanical()

    state = load_state(app.paths.state_file)
    pr_456 = state["prs"]["456"]
    assert pr_456["no_op_rework_attempts"] == 2
    assert "escalation_reason" not in state["issues"]["123"]
    assert "escalation_reason" not in pr_456
    cleared = _events(state, "deescalation_cleared")
    assert cleared[0]["payload"]["rework_budget_reset"] is False
    assert cleared[0]["payload"]["rework_budget_reset_needed"] is False


def test_sweep_resets_rework_counter_again_after_re_escalation(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "escalated",
            "escalation_reason": "no_op_rework_attempts_cap_exceeded",
            "no_op_rework_attempts": 5,
        }
        state["issues"]["123"] = {
            "number": 123,
            "status": "escalated",
            "escalation_reason": "no_op_rework_attempts_cap_exceeded",
            "reason_class": "mechanical",
            "terminal_since": "2026-08-14T15:00:00Z",
            "rework_budget_reset_for_terminal_since": "2026-08-14T12:00:00Z",
        }
        save_state(app.paths.state_file, state)

    app._maybe_deescalate_mechanical()

    state = load_state(app.paths.state_file)
    pr_456 = state["prs"]["456"]
    assert pr_456["no_op_rework_attempts"] == 0
    issue_123 = state["issues"]["123"]
    assert issue_123["rework_budget_reset_for_terminal_since"] == "2026-08-14T15:00:00Z"
    cleared = _events(state, "deescalation_cleared")
    assert cleared[0]["payload"]["rework_budget_reset"] is True


def test_sweep_resets_conflict_rework_attempts_lane(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "escalated",
            "escalation_reason": "conflict_rework_attempts_cap_exceeded",
            "conflict_rework_attempts": 3,
            "conflict_rework_attempts_last_head": "sha-conflict-baseline",
            "conflict_rework_attempts_escalated_head": "sha-conflict-baseline",
            "conflict_rework_attempts_stall_since": "2026-08-14T11:00:00Z",
            "conflict_rework_attempts_stall_head": "sha-conflict-baseline",
            "no_op_rework_attempts": 2,
            "request_changes_count": 4,
        }
        state["issues"]["123"] = {
            "number": 123,
            "status": "escalated",
            "escalation_reason": "conflict_rework_attempts_cap_exceeded",
            "reason_class": "mechanical",
            "terminal_since": "2026-08-14T12:00:00Z",
        }
        save_state(app.paths.state_file, state)

    app._maybe_deescalate_mechanical()

    state = load_state(app.paths.state_file)
    pr_456 = state["prs"]["456"]
    assert pr_456["conflict_rework_attempts"] == 0
    assert "conflict_rework_attempts_last_head" not in pr_456
    assert "conflict_rework_attempts_escalated_head" not in pr_456
    assert "conflict_rework_attempts_stall_since" not in pr_456
    assert "conflict_rework_attempts_stall_head" not in pr_456
    assert pr_456["no_op_rework_attempts"] == 2
    assert pr_456["request_changes_count"] == 4
    assert "escalation_reason" not in pr_456
    assert "escalation_reason" not in state["issues"]["123"]


def test_sweep_resets_request_changes_count_for_review_lane(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "escalated",
            "escalation_reason": "max_rework_cycles_exceeded",
            "request_changes_count": 5,
            "no_op_rework_attempts": 2,
            "conflict_rework_attempts": 1,
        }
        state["issues"]["123"] = {
            "number": 123,
            "status": "escalated",
            "escalation_reason": "max_rework_cycles_exceeded",
            "reason_class": "mechanical",
            "terminal_since": "2026-08-14T12:00:00Z",
        }
        save_state(app.paths.state_file, state)

    app._maybe_deescalate_mechanical()

    state = load_state(app.paths.state_file)
    pr_456 = state["prs"]["456"]
    assert pr_456["request_changes_count"] == 0
    assert pr_456["no_op_rework_attempts"] == 2
    assert pr_456["conflict_rework_attempts"] == 1
    assert "escalation_reason" not in pr_456
    assert "escalation_reason" not in state["issues"]["123"]


def test_sweep_resets_no_op_rework_attempts_stall_lane(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "escalated",
            "escalation_reason": "no_op_rework_attempts_stall_exceeded",
            "no_op_rework_attempts": 2,
            "no_op_rework_attempts_stall_since": "2026-08-14T10:00:00Z",
            "no_op_rework_attempts_stall_head": "sha-stalled",
        }
        state["issues"]["123"] = {
            "number": 123,
            "status": "escalated",
            "escalation_reason": "no_op_rework_attempts_stall_exceeded",
            "reason_class": "mechanical",
            "terminal_since": "2026-08-14T12:00:00Z",
        }
        save_state(app.paths.state_file, state)

    app._maybe_deescalate_mechanical()

    state = load_state(app.paths.state_file)
    pr_456 = state["prs"]["456"]
    assert pr_456["no_op_rework_attempts"] == 0
    assert "no_op_rework_attempts_stall_since" not in pr_456
    assert "no_op_rework_attempts_stall_head" not in pr_456
    assert "escalation_reason" not in pr_456


def test_sweep_does_not_reset_rework_counter_for_non_rework_reason(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "escalated",
            "escalation_reason": "session_failed_escalated",
            "request_changes_count": 3,
            "no_op_rework_attempts": 2,
            "conflict_rework_attempts": 1,
        }
        state["issues"]["123"] = {
            "number": 123,
            "status": "escalated",
            "escalation_reason": "session_failed_escalated",
            "reason_class": "mechanical",
            "terminal_since": "2026-08-14T12:00:00Z",
        }
        save_state(app.paths.state_file, state)

    app._maybe_deescalate_mechanical()

    state = load_state(app.paths.state_file)
    pr_456 = state["prs"]["456"]
    assert pr_456["request_changes_count"] == 3
    assert pr_456["no_op_rework_attempts"] == 2
    assert pr_456["conflict_rework_attempts"] == 1
    assert "escalation_reason" not in pr_456
    assert "escalation_reason" not in state["issues"]["123"]
    cleared = _events(state, "deescalation_cleared")
    assert cleared[0]["payload"]["rework_budget_reset"] is False
    assert cleared[0]["payload"]["rework_budget_reset_needed"] is True


def _seed_escalated_mechanical(tmp_path: Path, app: OrchestratorApp) -> None:
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "escalated",
            "escalation_reason": "session_failed_escalated",
        }
        state["issues"]["123"] = {
            "number": 123,
            "status": "escalated",
            "escalation_reason": "session_failed_escalated",
            "reason_class": "mechanical",
        }
        save_state(app.paths.state_file, state)


def test_deescalation_sweep_dry_run_leaves_state_and_labels_unchanged(
    tmp_path: Path,
) -> None:
    app = _dry_run_app(tmp_path)
    _seed_escalated_mechanical(tmp_path, app)

    before_bytes = app.paths.state_file.read_bytes()
    events_before = sum(event_counts_by_kind(app.paths.state_file).values())

    app._maybe_deescalate_mechanical()

    assert app.paths.state_file.read_bytes() == before_bytes, (
        "issue #1327: a dry_run=True de-escalation sweep must not clear "
        "status in state.json -- the paired label transition is already "
        "suppressed at the GitHub sink, so a state write here diverges the "
        "two systems of record"
    )
    state = load_state(app.paths.state_file)
    issue_123 = state["issues"]["123"]
    assert issue_123["status"] == "escalated", (
        "the mechanical escalation must not be cleared under dry-run"
    )
    assert issue_123["reason_class"] == "mechanical"
    assert issue_123["escalation_reason"] == "session_failed_escalated"
    assert "auto_deescalation_count" not in issue_123
    assert state["prs"]["456"]["escalation_reason"] == "session_failed_escalated"
    assert "deescalation_pass" not in state

    events_after = sum(event_counts_by_kind(app.paths.state_file).values())
    assert events_after == events_before, (
        f"issue #1327: dry_run=True sweep emitted events (events.db row "
        f"count moved from {events_before} to {events_after}) -- the "
        f"deescalation_cleared / deescalation_pass_completed / "
        f"deescalation_cap_exhausted emitters must all be gated"
    )
    assert _events(state, "deescalation_cleared") == []
    assert _events(state, "deescalation_pass_completed") == []

    assert app.gh.labels_added == []
    assert app.gh.labels_removed == []


def test_deescalate_mechanical_issue_dry_run_does_not_clear_status(
    tmp_path: Path,
) -> None:
    app = _dry_run_app(tmp_path)
    _seed_escalated_mechanical(tmp_path, app)

    before_bytes = app.paths.state_file.read_bytes()
    events_before = sum(event_counts_by_kind(app.paths.state_file).values())

    outcome = app._deescalate_mechanical_issue(123)

    assert not outcome.get("cleared"), (
        f"_deescalate_mechanical_issue must not report a clear under "
        f"dry_run=True (outcome={outcome}) -- the state write backing that "
        f"report is suppressed by WriteGate"
    )

    assert app.paths.state_file.read_bytes() == before_bytes, (
        "issue #1327: _deescalate_mechanical_issue must not write state.json "
        "under dry_run=True -- the headline status-clearing save_state is "
        "the divergence this issue exists to fix"
    )
    state = load_state(app.paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert "auto_deescalation_count" not in state["issues"]["123"]

    events_after = sum(event_counts_by_kind(app.paths.state_file).values())
    assert events_after == events_before, (
        "issue #1327: _deescalate_mechanical_issue must emit zero events under dry_run=True"
    )
    assert app.gh.labels_added == []
    assert app.gh.labels_removed == []

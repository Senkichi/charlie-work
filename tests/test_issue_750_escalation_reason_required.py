from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from _src_ast import parsed, parsed_source, source_text

from charlie_work.config import OrchestratorConfig, ReviewConfig
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state
from charlie_work.workflow import OrchestratorApp, _escalate_issue

from _fakes_github import FakeGitHub


REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src"
SRC_WORKFLOW = REPO_ROOT / "src" / "charlie_work" / "workflow.py"
SRC_STATE = REPO_ROOT / "src" / "charlie_work" / "state.py"

FORBIDDEN_STATUS = "escalated"
HELPER_NAME = "_escalate_issue"


_SHARED_SINGLETONS = (ast.expr_context, ast.operator, ast.boolop, ast.unaryop, ast.cmpop)


def _parents(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    return {
        child: parent
        for parent in ast.walk(tree)
        for child in ast.iter_child_nodes(parent)
        if not isinstance(child, _SHARED_SINGLETONS)
    }


def _enclosing_function(
    node: ast.AST, parents: dict[ast.AST, ast.AST]
) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    current = parents.get(node)
    while current is not None:
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return current
        current = parents.get(current)
    return None


def _in_helper(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> bool:
    current: ast.AST | None = node
    while current is not None:
        if (
            isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef))
            and current.name == HELPER_NAME
        ):
            return True
        current = parents.get(current)
    return False


def _function_calls_helper(fn: ast.AST | None) -> bool:
    if fn is None:
        return False
    for call in ast.walk(fn):
        if not isinstance(call, ast.Call):
            continue
        func = call.func
        if isinstance(func, ast.Name) and func.id == HELPER_NAME:
            return True
        if isinstance(func, ast.Attribute) and func.attr == HELPER_NAME:
            return True
    return False


def _is_direct_constant(value: ast.AST) -> bool:
    return isinstance(value, ast.Constant) and value.value == FORBIDDEN_STATUS


def _mentions_forbidden(value: ast.AST) -> bool:
    return any(
        isinstance(sub, ast.Constant) and sub.value == FORBIDDEN_STATUS for sub in ast.walk(value)
    )


def _name_bound_to_forbidden(value: ast.AST, fn: ast.AST | None) -> bool:
    if not isinstance(value, ast.Name) or fn is None:
        return False
    for node in ast.walk(fn):
        if isinstance(node, ast.Assign) and _mentions_forbidden(node.value):
            if any(isinstance(t, ast.Name) and t.id == value.id for t in node.targets):
                return True
    return False


def _status_writes(tree: ast.AST) -> list[tuple[ast.AST, ast.AST]]:
    writes: list[tuple[ast.AST, ast.AST]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if isinstance(key, ast.Constant) and key.value == "status":
                    writes.append((node, value))
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.slice, ast.Constant)
                    and target.slice.value == "status"
                ):
                    writes.append((node, node.value))
        elif isinstance(node, ast.Call):
            func = node.func
            is_dict_ctor = isinstance(func, ast.Name) and func.id == "dict"
            is_update = isinstance(func, ast.Attribute) and func.attr == "update"
            if is_dict_ctor or is_update:
                for kw in node.keywords:
                    if kw.arg == "status":
                        writes.append((node, kw.value))
    return writes


def find_escalation_violations(source: str, filename: str = "<src>") -> list[str]:
    tree = parsed_source(source, filename)
    writes = _status_writes(tree)
    if not writes:
        return []
    parents = _parents(tree)
    violations: list[str] = []

    for node, value in writes:
        line = getattr(node, "lineno", "?")

        if _is_direct_constant(value):
            if not _in_helper(node, parents):
                violations.append(f"tier-A direct constant at line {line}")
            continue

        fn = _enclosing_function(node, parents)
        indirect = _mentions_forbidden(value) or _name_bound_to_forbidden(value, fn)
        if indirect and not (_in_helper(node, parents) or _function_calls_helper(fn)):
            violations.append(f"tier-B indirect value at line {line}")

    return violations


def test_record_review_event_payload_includes_issue_number(tmp_path: Path) -> None:
    config = OrchestratorConfig(review=ReviewConfig(max_rework_cycles=2))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    fake_gh.pr_head_shas[456] = "sha-1"
    app.record_review(
        456, "request_changes", summary="fix A", verdict_provenance="fresh_llm_review"
    )
    fake_gh.pr_head_shas[456] = "sha-2"
    app.record_review(
        456, "request_changes", summary="fix B", verdict_provenance="fresh_llm_review"
    )
    fake_gh.pr_head_shas[456] = "sha-3"
    app.record_review(
        456, "request_changes", summary="fix C", verdict_provenance="fresh_llm_review"
    )

    state = load_state(paths.state_file)
    record_review_events = [e for e in state.get("events", []) if e.get("kind") == "record_review"]
    assert len(record_review_events) == 3
    for event in record_review_events:
        assert "issue_number" in event["payload"], event
        assert event["payload"]["issue_number"] == 123


def test_escalated_status_literal_is_only_in_helper() -> None:
    scanned_paths = sorted(SRC_ROOT.rglob("*.py"))
    assert scanned_paths, "no src/**/*.py files found -- the sweep itself is broken"

    scanned_names = {p.relative_to(REPO_ROOT).as_posix() for p in scanned_paths}
    assert "src/charlie_work/workflow.py" in scanned_names
    assert "src/charlie_work/escalation.py" in scanned_names, (
        "the sweep no longer reaches escalation.py -- the file that defines "
        "_escalate_issue post cw#1283 Phase A is unscanned and this guard is hollow"
    )

    all_violations: list[str] = []
    indirect_seen: list[ast.AST] = []
    helper: ast.FunctionDef | ast.AsyncFunctionDef | None = None
    helper_path: Path | None = None

    for path in scanned_paths:
        source = source_text(path)
        display = path.relative_to(REPO_ROOT).as_posix()

        violations = find_escalation_violations(source, str(path))
        all_violations.extend(f"{display}: {v}" for v in violations)

        tree = parsed(path)
        writes = _status_writes(tree)
        if writes:
            parents = _parents(tree)
            indirect_seen.extend(
                node
                for node, value in writes
                if not _is_direct_constant(value)
                and (
                    _mentions_forbidden(value)
                    or _name_bound_to_forbidden(value, _enclosing_function(node, parents))
                )
            )

        if helper is None and HELPER_NAME in source:
            helper = next(
                (
                    node
                    for node in ast.walk(tree)
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and node.name == "_escalate_issue"
                ),
                None,
            )
            if helper is not None:
                helper_path = path

    assert not all_violations, (
        "Found status='escalated' write(s) outside _escalate_issue: " + ", ".join(all_violations)
    )

    assert indirect_seen, (
        "No indirect status='escalated' writes found at all. Either the src tree "
        "changed shape or the tier-B detector stopped matching; an empty result "
        "here is not evidence the invariant holds."
    )

    assert helper is not None, "_escalate_issue helper is gone; this guard would pass vacuously"
    assert helper_path is not None

    kwonly = dict(zip(helper.args.kwonlyargs, helper.args.kw_defaults, strict=True))
    status_default = next(
        (default for arg, default in kwonly.items() if arg.arg == "status"),
        None,
    )
    assert isinstance(status_default, ast.Constant) and status_default.value == "escalated", (
        f"_escalate_issue ({helper_path.relative_to(REPO_ROOT).as_posix()}) no longer "
        "defaults status to 'escalated'; the guard above would no longer be checking "
        "the escalation path"
    )
    assert any(arg.arg == "reason" for arg in helper.args.kwonlyargs), (
        f"_escalate_issue ({helper_path.relative_to(REPO_ROOT).as_posix()}) no longer "
        "takes a keyword-only 'reason'; status='escalated' without a reason is "
        "representable again"
    )


GUARD_MUST_FLAG = {
    "ifexp": 'def leaky(entry, esc, decision):\n    return {"status": "escalated" if esc else decision}\n',
    "local_binding": (
        "def leaky(entry, flag):\n"
        '    status = "escalated" if False else "escalated"\n'
        '    entry["status"] = status\n'
    ),
    "name_bound_elsewhere": (
        "def leaky(entry, flag):\n"
        "    if flag:\n"
        '        status = "escalated"\n'
        "    else:\n"
        '        status = "dispatch_failed"\n'
        '    entry["status"] = status\n'
    ),
    "fstring": 'def leaky(entry):\n    entry["status"] = f"escalated"\n',
    "dict_ctor": 'def leaky():\n    return dict(status="escalated")\n',
    "update_kwarg": 'def leaky(entry):\n    entry.update(status="escalated")\n',
    "update_dict_literal": 'def leaky(entry):\n    entry.update({"status": "escalated"})\n',
    "plain_subscript": 'def leaky(entry):\n    entry["status"] = "escalated"\n',
}

GUARD_MUST_ALLOW = {
    "other_status": 'def fine(entry):\n    entry["status"] = "dispatch_failed"\n',
    "inside_helper": (
        "def _escalate_issue(state, n, *, reason):\n"
        '    return {"status": "escalated", "escalation_reason": reason}\n'
    ),
    "caller_exempt": (
        "def caller(state, n, esc, decision):\n"
        '    state = _escalate_issue(state, n, reason="x")\n'
        '    return {"status": "escalated" if esc else decision}\n'
    ),
}


@pytest.mark.parametrize("name", sorted(GUARD_MUST_FLAG))
def test_guard_flags_every_indirect_value_form(name: str) -> None:
    assert find_escalation_violations(GUARD_MUST_FLAG[name], name), (
        f"guard did not flag the {name!r} form; it has regressed to matching "
        "value shapes and will miss rephrased writes"
    )


@pytest.mark.parametrize("name", sorted(GUARD_MUST_ALLOW))
def test_guard_allows_legitimate_shapes(name: str) -> None:
    assert not find_escalation_violations(GUARD_MUST_ALLOW[name], name)


def test_escalate_issue_helper_requires_reason() -> None:
    state: dict[str, Any] = {"issues": {"1": {"number": 1}}, "prs": {}}
    with pytest.raises(TypeError):
        _escalate_issue(state, 1)  # type: ignore[call-arg]


def test_escalate_issue_helper_sets_issue_and_pr_reason() -> None:
    state: dict[str, Any] = {
        "issues": {"1": {"number": 1, "status": "rework_requested"}},
        "prs": {"10": {"number": 10, "issue_number": 1, "status": "reviewing"}},
    }

    state = _escalate_issue(
        state,
        1,
        reason="test_reason",
        reason_class="mechanical",
        pr_number=10,
        pr_extra={"decision": "request_changes"},
    )

    issue = state["issues"]["1"]
    assert issue["status"] == "escalated"
    assert issue["escalation_reason"] == "test_reason"
    assert issue["reason_class"] == "mechanical"
    assert issue["merge_alert"] == "OK"

    pr = state["prs"]["10"]
    assert pr["status"] == "escalated"
    assert pr["escalation_reason"] == "test_reason"
    assert pr["number"] == 10
    assert pr["issue_number"] == 1
    assert pr["decision"] == "request_changes"
    assert "reason_class" not in pr


def test_escalate_issue_helper_stamps_terminal_since() -> None:
    state: dict[str, Any] = {"issues": {"1": {"number": 1}}, "prs": {}}

    before = datetime.now(UTC)
    state = _escalate_issue(state, 1, reason="test_reason", reason_class="mechanical")
    after = datetime.now(UTC)

    stamped = state["issues"]["1"]["terminal_since"]
    parsed = datetime.fromisoformat(stamped.replace("Z", "+00:00"))
    assert before - timedelta(seconds=1) <= parsed <= after + timedelta(seconds=1)


def test_escalate_issue_helper_refreshes_terminal_since_on_reescalation() -> None:
    state: dict[str, Any] = {
        "issues": {"1": {"number": 1, "terminal_since": "2020-01-01T00:00:00Z"}},
        "prs": {},
    }

    state = _escalate_issue(state, 1, reason="test_reason", reason_class="judgment")

    assert state["issues"]["1"]["terminal_since"] != "2020-01-01T00:00:00Z"


def test_set_escalation_is_not_defined() -> None:
    tree = parsed(SRC_STATE)
    functions = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    assert "set_escalation" not in functions, (
        "set_escalation is still defined in state.py; delete it so the "
        "escalation write cannot bypass _escalate_issue"
    )

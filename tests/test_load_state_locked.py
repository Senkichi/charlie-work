from __future__ import annotations

import ast
import io
import threading
import tokenize
from pathlib import Path

import pytest
from _fakes_github_ops import op_ok

from charlie_work import state as state_module
from charlie_work.config import OrchestratorConfig
from charlie_work.paths import runtime_paths
from charlie_work.state import (
    append_event,
    load_state,
    load_state_locked,
    save_state,
    state_lock,
)
from charlie_work.workflow import OrchestratorApp
from _src_ast import parsed, source_files, source_text

_LOCK_FREE_STATE_READER = "read_state_snapshot"

_SANCTIONED_UNLOCKED_LOAD_STATE: frozenset[tuple[str, str]] = frozenset()

_LOCK_CONTEXT_NAMES = frozenset({"state_lock", "advisory_file_lock"})

_TOKEN_GATE_SKIP = frozenset({tokenize.NL, tokenize.COMMENT, tokenize.NEWLINE})


def _fstring_hides_load_state(literal: str) -> bool:
    prefix_end = 0
    while prefix_end < len(literal) and literal[prefix_end].isalpha():
        prefix_end += 1
    return "f" in literal[:prefix_end].lower() and "load_state" in literal


def _has_load_state_call_tokens(text: str) -> bool:
    try:
        tokens = tokenize.generate_tokens(io.StringIO(text).readline)
        saw_name = False
        for token in tokens:
            if token.type in _TOKEN_GATE_SKIP:
                continue
            if token.type == tokenize.ERRORTOKEN:
                return True
            if saw_name and token.type == tokenize.OP and token.string in "()":
                if token.string == "(":
                    return True
                continue
            if token.type == tokenize.STRING and _fstring_hides_load_state(token.string):
                return True
            saw_name = token.type == tokenize.NAME and token.string == "load_state"
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return True
    return False


class _LoadStateLockVisitor(ast.NodeVisitor):
    def __init__(self) -> None:
        self._lock_depth = 0
        self._func_stack: list[str] = []
        self.errors: list[str] = []
        self.flagged: list[tuple[int, str]] = []

    def _enter_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self._func_stack.append(node.name)
        self.generic_visit(node)
        self._func_stack.pop()

    visit_FunctionDef = _enter_function
    visit_AsyncFunctionDef = _enter_function

    def _current_function(self) -> str:
        return self._func_stack[-1] if self._func_stack else "<module>"

    @staticmethod
    def _is_lock_context(expr: ast.expr) -> bool:
        if not isinstance(expr, ast.Call):
            return False
        func = expr.func
        if isinstance(func, ast.Name):
            return func.id in _LOCK_CONTEXT_NAMES
        return isinstance(func, ast.Attribute) and func.attr in _LOCK_CONTEXT_NAMES

    @staticmethod
    def _is_load_state_call(func: ast.expr) -> bool:
        if isinstance(func, ast.Name):
            return func.id == "load_state"
        return isinstance(func, ast.Attribute) and func.attr == "load_state"

    def visit_With(self, node: ast.With) -> None:
        entered = sum(1 for item in node.items if self._is_lock_context(item.context_expr))
        self._lock_depth += entered
        self.generic_visit(node)
        self._lock_depth -= entered

    def visit_Call(self, node: ast.Call) -> None:
        if self._is_load_state_call(node.func) and self._lock_depth <= 0:
            self.errors.append(f"line {node.lineno}: {ast.unparse(node)}")
            self.flagged.append((node.lineno, self._current_function()))
        self.generic_visit(node)


class FakeGitHub:
    def __init__(self) -> None:
        self.issues = [
            {
                "number": 123,
                "title": "Fix search",
                "url": "https://example.test/issues/123",
                "body": "Search is broken",
                "labels": [{"name": "automated-ready"}],
                "state": "OPEN",
            }
        ]
        self.prs = [
            {
                "number": 456,
                "title": "Fix #123: search",
                "url": "https://example.test/pull/456",
                "headRefName": "agent/issue-123-fix-search",
                "headRefOid": "sha-abc123",
                "mergeStateStatus": "CLEAN",
                "body": "Closes #123\n\nTests: regression coverage added.",
                "labels": [],
                "isCrossRepository": False,
                "state": "OPEN",
            }
        ]

    def issue_list(self, labels=None, state=None):
        if isinstance(labels, str):
            return [
                issue
                for issue in self.issues
                if labels in {label["name"] for label in issue.get("labels", [])}
            ]
        elif labels:
            return [
                issue
                for issue in self.issues
                if any(
                    label in {label_obj["name"] for label_obj in issue.get("labels", [])}
                    for label in labels
                )
            ]
        return self.issues

    def pr_list(self):
        return [pr for pr in self.prs if pr.get("state", "OPEN").upper() == "OPEN"]

    def merged_pr_list(self):
        return [pr for pr in self.prs if pr.get("state", "OPEN").upper() == "MERGED"]

    def check_graphql_rate_limit(self, threshold: int) -> tuple[bool, int, int | None]:
        return (True, 10000, 0)

    def issue_blocked_by(self, issue_number: int):
        return op_ok([])


def test_load_state_locked_uses_state_lock(tmp_path: Path, monkeypatch) -> None:
    state_path = tmp_path / "state.json"
    lock_calls: list[Path] = []
    orig_state_lock = state_module.state_lock

    def tracking_state_lock(path: Path):
        lock_calls.append(path)
        return orig_state_lock(path)

    monkeypatch.setattr(state_module, "state_lock", tracking_state_lock)

    result = load_state_locked(state_path)

    assert result["version"] == 1
    assert lock_calls == [state_path]


def test_load_state_locked_matches_load_state(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    save_state(state_path, {"issues": {"1": {"number": 1}}})

    with state_lock(state_path):
        expected = load_state(state_path)

    actual = load_state_locked(state_path)

    assert actual == expected


def test_status_concurrent_writer_no_quarantine(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, FakeGitHub())
    state_file = paths.state_file

    iterations = 200
    errors: list[Exception] = []

    def writer() -> None:
        for i in range(iterations):
            try:
                with state_lock(state_file):
                    state = load_state(state_file)
                    state = append_event(state, "stress", {"i": i})
                    save_state(state_file, state)
            except Exception as exc:  # pragma: no cover - failures fail the test
                errors.append(exc)
                break

    def reader() -> None:
        for _ in range(iterations):
            try:
                app.status()
            except Exception as exc:  # pragma: no cover - failures fail the test
                errors.append(exc)
                break

    writer_thread = threading.Thread(target=writer)
    reader_thread = threading.Thread(target=reader)
    writer_thread.start()
    reader_thread.start()
    writer_thread.join(timeout=30)
    reader_thread.join(timeout=30)

    assert not errors, f"exceptions during concurrent stress: {errors}"

    quarantine_files = list(state_file.parent.glob(f"{state_file.name}.corrupt-*"))
    assert not quarantine_files, f"healthy state file was quarantined: {quarantine_files}"

    final_state = load_state(state_file)
    assert final_state["version"] == 1
    assert len(final_state.get("events", [])) == iterations


@pytest.fixture(scope="module")
def unlocked_load_state_calls() -> list[str]:
    src_root = Path(__file__).resolve().parents[1] / "src" / "charlie_work"

    errors: list[str] = []
    scanned = 0
    for source_file in source_files(src_root):
        if source_file.name == "test_load_state_locked.py":
            continue
        rel = source_file.relative_to(src_root).as_posix()
        sanctioned = {func for (path, func) in _SANCTIONED_UNLOCKED_LOAD_STATE if path == rel}
        text = source_text(source_file)
        flagged_funcs: set[str] = set()
        if "load_state" in text and _has_load_state_call_tokens(text):
            scanned += 1
            tree = parsed(source_file)
            visitor = _LoadStateLockVisitor()
            visitor.visit(tree)
            flagged_funcs = {func for _lineno, func in visitor.flagged}
            for error, (lineno, func) in zip(visitor.errors, visitor.flagged):
                if func in sanctioned:
                    continue
                errors.append(f"{rel}:{error} in {func}()")
        stale = sanctioned - flagged_funcs
        assert not stale, (
            f"_SANCTIONED_UNLOCKED_LOAD_STATE lists {sorted(stale)} for {rel} "
            "but no unlocked load_state call was found there anymore -- "
            "remove the stale entry."
        )

    assert scanned, (
        "the scan found no load_state call sites under src/charlie_work -- "
        "the guard is blind, not green"
    )
    return errors


def test_no_unlocked_load_state_in_production_code(
    unlocked_load_state_calls: list[str],
) -> None:
    assert not unlocked_load_state_calls, (
        f"load_state calls outside a state lock: {unlocked_load_state_calls}. "
        f"Unlocked reads go through {_LOCK_FREE_STATE_READER}() -- the "
        "sanctioned non-mutating reader -- or need an explicit entry in "
        "_SANCTIONED_UNLOCKED_LOAD_STATE."
    )


def test_load_state_token_gate_fails_closed() -> None:
    assert _has_load_state_call_tokens("load_state(path)\n")
    assert _has_load_state_call_tokens("_state.load_state(path)\n")
    assert _has_load_state_call_tokens("(load_state)(path)\n")
    assert _has_load_state_call_tokens("x = f(load_state\n(path))\n")
    assert _has_load_state_call_tokens("await load_state(path)\n")
    assert _has_load_state_call_tokens("x = 'unclosed\n")

    assert _has_load_state_call_tokens('x = f"{load_state(p)}"\n')
    assert _has_load_state_call_tokens('x = f"{_state.load_state(p)}"\n')
    assert _has_load_state_call_tokens("x = F'{load_state(p)}'\n")

    assert not _has_load_state_call_tokens("from .state import load_state\n")
    assert not _has_load_state_call_tokens("load_state_locked(path)\n")
    assert not _has_load_state_call_tokens("reload_state(path)\n")
    assert not _has_load_state_call_tokens("load_state\n")
    assert not _has_load_state_call_tokens("# load_state(path)\n")
    assert not _has_load_state_call_tokens('"""load_state(path)"""\n')
    assert not _has_load_state_call_tokens('x = "load_state(p)"\n')
    assert not _has_load_state_call_tokens("x = b'load_state(p)'\n")


def test_load_state_lint_fails_closed_on_attribute_spelling() -> None:
    source = """
import something as _state


def unlocked_bare(path):
    return load_state(path)


def unlocked_attr(path):
    return _state.load_state(path)


def locked_bare(path):
    with state_lock(path):
        return load_state(path)


def locked_attr(path):
    with _wf.state_lock(path):
        return _wf.load_state(path)


def locked_generic(path):
    with ports.advisory_file_lock(path):
        return ports.load_state(path)


def sanctioned_reader(path):
    return _state.read_state_snapshot(path)
"""
    visitor = _LoadStateLockVisitor()
    visitor.visit(ast.parse(source))

    flagged = {func for _lineno, func in visitor.flagged}
    assert flagged == {"unlocked_bare", "unlocked_attr"}, (
        f"expected exactly the two unlocked spellings flagged, got: {visitor.errors}"
    )

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path

import pytest
from _src_ast import parsed_source, source_text

REPO_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = REPO_ROOT / "tests"

FORBIDDEN_LOGGER = "charlie_work.workflow"
_LEVEL_METHODS = frozenset({"at_level", "set_level"})


@dataclass(frozen=True)
class WorkflowLoggerScopeViolation:
    file: Path
    line: int
    statement: str

    def __str__(self) -> str:
        rel = self.file.relative_to(REPO_ROOT).as_posix()
        return f"{rel}:{self.line}: {self.statement}"


def _is_forbidden(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and node.value == FORBIDDEN_LOGGER


def _call_name(func: ast.expr) -> str:
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


def find_workflow_logger_scope_violations(
    source: str, file_path: Path
) -> list[WorkflowLoggerScopeViolation]:
    tree = parsed_source(source, str(file_path))
    violations: list[WorkflowLoggerScopeViolation] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        for kw in node.keywords:
            if kw.arg == "logger" and _is_forbidden(kw.value):
                violations.append(
                    WorkflowLoggerScopeViolation(
                        file_path, node.lineno, f'logger="{FORBIDDEN_LOGGER}"'
                    )
                )
        if (
            _call_name(node.func) in _LEVEL_METHODS
            and len(node.args) >= 2
            and _is_forbidden(node.args[1])
        ):
            violations.append(
                WorkflowLoggerScopeViolation(
                    file_path,
                    node.lineno,
                    f"{_call_name(node.func)}(_, {FORBIDDEN_LOGGER!r})",
                )
            )
    return violations


def _all_test_dir_files() -> list[Path]:
    files = sorted(TESTS_DIR.rglob("*.py"))
    assert files, f"no .py files found under {TESTS_DIR} -- the guard protects nothing"
    return files


def test_files_scanned_non_empty_and_real() -> None:
    files = _all_test_dir_files()
    missing = [f for f in files if not f.is_file()]
    assert not missing, f"scanned entries do not exist: {missing}"
    assert len(files) >= 100, (
        f"expected tests/ to contain well over 100 .py files, found {len(files)} -- "
        "the glob may be scoped wrong"
    )


def _all_workflow_logger_scope_violations() -> list[WorkflowLoggerScopeViolation]:
    all_violations: list[WorkflowLoggerScopeViolation] = []
    for file_path in _all_test_dir_files():
        source = source_text(file_path)
        if FORBIDDEN_LOGGER not in source:
            continue
        all_violations.extend(find_workflow_logger_scope_violations(source, file_path))
    return all_violations


def test_no_caplog_scope_pins_workflow_logger_anywhere_under_tests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_parsed_source = parsed_source
    parse_calls: list[Path] = []

    def counting_parsed_source(source: str, filename: str = "<unknown>") -> ast.Module:
        parse_calls.append(Path(filename))
        return real_parsed_source(source, filename)

    monkeypatch.setattr("test_caplog_workflow_logger_scope.parsed_source", counting_parsed_source)
    all_violations = _all_workflow_logger_scope_violations()

    assert parse_calls, "the prefilter excluded every file -- the scan is vacuous"
    assert all(FORBIDDEN_LOGGER in path.read_text(encoding="utf-8") for path in parse_calls)
    if all_violations:
        details = "\n".join(f"  - {v}" for v in all_violations)
        raise AssertionError(
            f"found {len(all_violations)} caplog scope(s) pinned to "
            f'"{FORBIDDEN_LOGGER}" under tests/ -- Phase B delegate moves '
            'change the emitting logger to "charlie_work.orchestration.<module>", '
            'leaving the scope inert; scope to logger="charlie_work" instead '
            f"(issue #1670):\n{details}"
        )


def test_guard_catches_keyword_scope() -> None:
    source = (
        'with caplog.at_level(logging.WARNING, logger="charlie_work.workflow"):\n'
        "    app.dispatch(limit=1)\n"
    )
    violations = find_workflow_logger_scope_violations(source, Path("tests/probe.py"))
    assert len(violations) == 1
    assert violations[0].line == 1


def test_guard_catches_scope_inside_helper() -> None:
    source = (
        "def _dispatch(app, caplog):\n"
        "    with caplog.at_level(logging.WARNING, logger='charlie_work.workflow'):\n"
        "        return app.dispatch(limit=1)\n"
    )
    violations = find_workflow_logger_scope_violations(source, Path("tests/probe.py"))
    assert len(violations) == 1
    assert violations[0].line == 2


def test_guard_catches_positional_and_set_level() -> None:
    source = (
        "caplog.at_level(logging.WARNING, 'charlie_work.workflow')\n"
        "caplog.set_level(logging.WARNING, 'charlie_work.workflow')\n"
    )
    violations = find_workflow_logger_scope_violations(source, Path("tests/probe.py"))
    assert len(violations) == 2


def test_guard_allows_package_logger_and_marker_logger() -> None:
    source = (
        "with caplog.at_level(logging.WARNING, logger='charlie_work'):\n"
        "    app.dispatch(limit=1)\n"
        "with caplog.at_level(logging.WARNING):\n"
        "    app.dispatch(limit=1)\n"
        "logging.getLogger('charlie_work.workflow').info(marker)\n"
    )
    violations = find_workflow_logger_scope_violations(source, Path("tests/probe.py"))
    assert violations == []

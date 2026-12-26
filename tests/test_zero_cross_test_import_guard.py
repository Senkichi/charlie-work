from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path
from _src_ast import parsed_source

REPO_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = REPO_ROOT / "tests"


@dataclass(frozen=True)
class CrossTestImportViolation:
    file: Path
    line: int
    statement: str

    def __str__(self) -> str:
        rel = self.file.relative_to(REPO_ROOT).as_posix()
        return f"{rel}:{self.line}: {self.statement}"


def _is_test_module_name(name: str | None) -> bool:
    if not name:
        return False
    head = name.split(".", 1)[0]
    return head.startswith("test_")


def find_cross_test_import_violations(
    source: str, file_path: Path
) -> list[CrossTestImportViolation]:
    tree = parsed_source(source, str(file_path))
    violations: list[CrossTestImportViolation] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if _is_test_module_name(node.module):
                names = ", ".join(alias.name for alias in node.names)
                statement = f"from {node.module} import {names}"
                violations.append(CrossTestImportViolation(file_path, node.lineno, statement))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if _is_test_module_name(alias.name):
                    statement = f"import {alias.name}"
                    violations.append(CrossTestImportViolation(file_path, node.lineno, statement))
    return violations


def _all_test_dir_files() -> list[Path]:
    files = sorted(TESTS_DIR.glob("*.py"))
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


def test_no_cross_test_module_imports_anywhere_under_tests() -> None:
    all_violations: list[CrossTestImportViolation] = []
    for file_path in _all_test_dir_files():
        source = file_path.read_text(encoding="utf-8")
        all_violations.extend(find_cross_test_import_violations(source, file_path))

    if all_violations:
        details = "\n".join(f"  - {v}" for v in all_violations)
        raise AssertionError(
            f"found {len(all_violations)} cross-test-module import(s) under tests/ "
            f"(every test_*.py file must be self-contained; shared fixtures belong "
            f"in a tests/_*.py module instead):\n{details}"
        )


def test_guard_catches_module_level_cross_import() -> None:
    source = "from test_charlie_work import FakeGitHub\n"
    violations = find_cross_test_import_violations(source, Path("tests/probe.py"))
    assert len(violations) == 1
    assert violations[0].line == 1
    assert "test_charlie_work" in violations[0].statement


def test_guard_catches_function_local_cross_import() -> None:
    source = (
        "def test_something():\n"
        "    from test_reconcile import FakeGitHub\n"
        "    assert FakeGitHub is not None\n"
    )
    violations = find_cross_test_import_violations(source, Path("tests/probe.py"))
    assert len(violations) == 1
    assert violations[0].line == 2
    assert "test_reconcile" in violations[0].statement


def test_guard_catches_bare_import_statement() -> None:
    source = "import test_cli\n"
    violations = find_cross_test_import_violations(source, Path("tests/probe.py"))
    assert len(violations) == 1
    assert violations[0].statement == "import test_cli"


def test_guard_allows_hoisted_fixture_module_imports() -> None:
    source = (
        "from _fakes_github import FakeGitHub\n"
        "from _sessions_db_fixtures import make_sessions_db\n"
        "import _script_loader\n"
    )
    violations = find_cross_test_import_violations(source, Path("tests/probe.py"))
    assert violations == []

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
from _src_ast import parsed, parsed_source, source_text

_REPO_ROOT = Path(__file__).parents[1]
_MODULE_PATH = _REPO_ROOT / "src" / "charlie_work" / "stalled_review_reap.py"
_WORKFLOW_PATH = _REPO_ROOT / "src" / "charlie_work" / "workflow.py"
_CI_FINDINGS_PATH = _REPO_ROOT / "src" / "charlie_work" / "ci_findings.py"

_MOVED_NAMES = (
    "_remove_review_checkout_with_warning",
    "_set_reviewer_quota_exhausted_with_backoff",
    "_merge_on_write_save",
    "_ThrottleClassification",
    "_detect_and_handle_stalled_reviews",
    "_reap_review_sidecar",
    "_reap_completed_review_checkouts",
    "_reap_orphaned_review_checkouts",
    "_classify_review_dispatch_stalled_level",
    "_append_sweep_events",
)

_CAP_BAND_MIN = 1308
_CAP_BAND_MAX = 1573


def _module_level_defined_names(path: Path) -> list[str]:
    tree = parsed(path)
    names: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if not node.name.startswith("__"):
                names.append(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and not target.id.startswith("__"):
                    names.append(target.id)
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and not node.target.id.startswith("__"):
                names.append(node.target.id)
    return names


def _facade_reexported_names(workflow_path: Path) -> set[str]:
    tree = parsed(workflow_path)
    names: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.ImportFrom)
            and node.level == 1
            and node.module == "stalled_review_reap"
        ):
            names.update(alias.asname or alias.name for alias in node.names)
    return names


_FORBIDDEN_WORKFLOW_IMPORT_PATTERNS = (
    re.compile(r"^\s*from\s+\.\s+import\s+workflow\b", re.MULTILINE),
    re.compile(r"^\s*from\s+\.workflow\s+import\b", re.MULTILINE),
    re.compile(r"^\s*import\s+charlie_work\.workflow\b", re.MULTILINE),
    re.compile(r"^\s*from\s+charlie_work\.workflow\s+import\b", re.MULTILINE),
)


def _grep_forbidden_workflow_imports(source: str) -> list[str]:
    hits: list[str] = []
    for pattern in _FORBIDDEN_WORKFLOW_IMPORT_PATTERNS:
        hits.extend(m.group(0).strip() for m in pattern.finditer(source))
    return hits


def _module_imports_in(
    source: str,
    *,
    relative_module: str,
    absolute_module: str,
    filename: str = "<string>",
) -> list[str]:
    tree = parsed_source(source, filename)
    offenders: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level == 1 and node.module == relative_module:
                offenders.append(f"line {node.lineno}: from .{relative_module} import ...")
            elif node.level == 1 and node.module is None:
                for alias in node.names:
                    if alias.name == relative_module:
                        offenders.append(f"line {node.lineno}: from . import {relative_module}")
            elif node.module == absolute_module:
                offenders.append(f"line {node.lineno}: from {absolute_module} import ...")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == absolute_module:
                    offenders.append(f"line {node.lineno}: import {absolute_module}")
    return offenders


def _workflow_imports_in(source: str, *, filename: str = "<string>") -> list[str]:
    return _module_imports_in(
        source,
        relative_module="workflow",
        absolute_module="charlie_work.workflow",
        filename=filename,
    )


def test_stalled_review_reap_has_no_workflow_import_grep_form() -> None:
    source = _MODULE_PATH.read_text(encoding="utf-8")
    hits = _grep_forbidden_workflow_imports(source)
    assert hits == [], (
        f"stalled_review_reap.py contains a forbidden import of workflow.py: {hits} -- "
        "workflow.py's facade already imports FROM stalled_review_reap.py, so the "
        "reverse import would create the exact cycle this pattern exists to avoid"
    )


def test_stalled_review_reap_has_no_workflow_import_ast_form() -> None:
    offenders = _workflow_imports_in(
        _MODULE_PATH.read_text(encoding="utf-8"), filename=str(_MODULE_PATH)
    )
    assert offenders == [], f"stalled_review_reap.py imports from workflow.py: {offenders}"


def test_workflow_import_detectors_flag_a_real_violation() -> None:
    relative_violation = "from .workflow import OrchestratorApp\n"
    relative_package_violation = "from . import workflow\n"
    absolute_violation = "import charlie_work.workflow\n"
    absolute_from_violation = "from charlie_work.workflow import OrchestratorApp\n"
    innocent = (
        '"""A docstring that merely mentions workflow.py and charlie_work.workflow.foo."""\n'
    )

    for violation in (
        relative_violation,
        relative_package_violation,
        absolute_violation,
        absolute_from_violation,
    ):
        assert _grep_forbidden_workflow_imports(violation) != [], violation
        assert _workflow_imports_in(violation) != [], violation

    assert _grep_forbidden_workflow_imports(innocent) == [], "prose mention must not be flagged"
    assert _workflow_imports_in(innocent) == [], "prose mention must not be flagged"


def test_stalled_review_reap_module_actually_imports_cleanly() -> None:
    import importlib

    module = importlib.import_module("charlie_work.stalled_review_reap")
    assert module.__name__ == "charlie_work.stalled_review_reap"

    assert callable(module._remove_review_checkout_with_warning)
    assert isinstance(module._ThrottleClassification, type)
    assert callable(module._append_sweep_events)


def test_all_ten_names_are_reexported_by_identity() -> None:
    import charlie_work.stalled_review_reap as stalled_review_reap
    import charlie_work.workflow as workflow

    names = _module_level_defined_names(_MODULE_PATH)
    assert names, "AST derivation found zero module-level names -- derivation is broken"
    assert len(names) == 10, f"expected 10 moved units, found {len(names)}: {sorted(names)}"
    assert set(names) == set(_MOVED_NAMES), (
        f"AST-derived names {sorted(names)} do not match the expected moved set "
        f"{sorted(_MOVED_NAMES)}"
    )

    missing_from_facade = [n for n in names if not hasattr(workflow, n)]
    assert missing_from_facade == [], (
        f"workflow.py's facade does not re-export: {sorted(missing_from_facade)}"
    )

    missing_from_module = [n for n in names if not hasattr(stalled_review_reap, n)]
    assert missing_from_module == [], (
        f"stalled_review_reap.py itself is missing a name it should define: "
        f"{sorted(missing_from_module)}"
    )

    not_identical = [
        n for n in names if getattr(workflow, n) is not getattr(stalled_review_reap, n)
    ]
    assert not_identical == [], (
        "workflow.py re-exports these names as objects DIFFERENT from "
        f"stalled_review_reap.py's own -- the facade must import, never redeclare: "
        f"{sorted(not_identical)}"
    )


def test_identity_check_would_fail_on_a_redefined_name() -> None:
    from enum import Enum

    def helper_a() -> int:
        return 1

    def helper_b() -> int:
        return 1

    assert helper_a is not helper_b

    class ClassificationA(Enum):
        STALLED = "stalled"

    class ClassificationB(Enum):
        STALLED = "stalled"

    assert ClassificationA is not ClassificationB
    assert ClassificationA.STALLED is not ClassificationB.STALLED
    assert not isinstance(ClassificationA.STALLED, ClassificationB)


def test_facade_reexported_names_match_the_ten_member_set() -> None:
    facade_names = _facade_reexported_names(_WORKFLOW_PATH)
    assert facade_names == set(_MOVED_NAMES), (
        f"workflow.py's `.stalled_review_reap` facade block re-exports "
        f"{sorted(facade_names)}, expected exactly {sorted(_MOVED_NAMES)}"
    )


def _member_content_line_count(path: Path) -> int:
    tree = parsed(path)
    first_member_lineno = min(
        node.lineno
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    )
    total_lines = len(path.read_text(encoding="utf-8").splitlines())
    return total_lines - first_member_lineno + 1


def test_member_content_defines_exactly_the_ten_moved_symbols() -> None:
    names = _module_level_defined_names(_MODULE_PATH)
    assert names, "AST derivation found zero module-level names -- derivation is broken"
    assert set(names) == set(_MOVED_NAMES), (
        f"stalled_review_reap.py's top-level definitions are {sorted(names)}, expected "
        f"exactly the 10 moved names {sorted(_MOVED_NAMES)} -- a mismatch here means a "
        "top-level unit was added, dropped, or renamed (growing an EXISTING member's body, "
        "e.g. adding a write_gate parameter, is expected and does not change this set)"
    )


def test_module_total_line_count_is_within_the_recorded_cap_band() -> None:
    total = len(_MODULE_PATH.read_text(encoding="utf-8").splitlines())
    assert _CAP_BAND_MIN <= total <= _CAP_BAND_MAX, (
        f"stalled_review_reap.py is {total} lines total, expected within the recorded "
        f"cap-exemption band [{_CAP_BAND_MIN}, {_CAP_BAND_MAX}] -- if this module's header "
        "or member content genuinely needs to grow or shrink beyond the band, the band "
        "itself (not this assertion) should be re-derived and re-recorded, not silently "
        "widened here"
    )


def test_ci_findings_header_ratio_still_matches_the_bands_own_justification() -> None:
    ci_findings_source = source_text(_CI_FINDINGS_PATH)
    ci_findings_lines = ci_findings_source.splitlines()
    tree = parsed(_CI_FINDINGS_PATH)
    first_member_lineno = min(
        node.lineno
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    )
    header_length = first_member_lineno - 1
    assert header_length == 56, (
        f"ci_findings.py's header length is now {header_length} lines, expected 56 -- "
        "the cap-exemption band this file asserts was derived from that figure; if "
        "ci_findings.py has genuinely changed shape, the band needs re-deriving, not "
        "this guard silently loosened"
    )
    assert len(ci_findings_lines) == 754, (
        f"ci_findings.py is now {len(ci_findings_lines)} lines total, expected 754 -- "
        "same drift-guard rationale as the header-length assertion above"
    )


@pytest.mark.parametrize(
    "source, expected_lines",
    [
        pytest.param("x = 1\ndef f():\n    pass\n", 2, id="one-line-header"),
        pytest.param('"""doc"""\n\ndef f():\n    pass\n', 2, id="docstring-header"),
    ],
)
def test_member_content_line_count_helper_is_correct(
    tmp_path: Path, source: str, expected_lines: int
) -> None:
    probe = tmp_path / "probe.py"
    probe.write_text(source, encoding="utf-8")
    assert _member_content_line_count(probe) == expected_lines

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from _src_ast import parsed, parsed_source, source_text
from _workflow_consumer_scan import consumer_referenced_names

_REPO_ROOT = Path(__file__).parents[1]
_CI_FINDINGS_PATH = _REPO_ROOT / "src" / "charlie_work" / "ci_findings.py"
_WORKFLOW_PATH = _REPO_ROOT / "src" / "charlie_work" / "workflow.py"
_ORCHESTRATION_DIR = _REPO_ROOT / "src" / "charlie_work" / "orchestration"

_MOVED_NAMES = (
    "_ci_status_section",
    "_non_required_check_findings",
    "_backlog_is_non_empty",
    "_latest_non_empty_dispatch",
    "_parse_iso_ts",
    "check_dispatch_staleness",
    "_annotation_to_required_change",
    "_required_changes_from_checks",
    "_collect_gate_exemption_section",
)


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
        if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module == "ci_findings":
            names.update(alias.asname or alias.name for alias in node.names)
    return names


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


def test_ci_findings_has_no_workflow_import() -> None:
    offenders = _workflow_imports_in(
        source_text(_CI_FINDINGS_PATH), filename=str(_CI_FINDINGS_PATH)
    )
    assert offenders == [], (
        "ci_findings.py imports from charlie_work.workflow -- this creates an "
        f"import cycle with workflow.py's facade block: {offenders}"
    )


def test_workflow_import_detector_flags_a_real_violation() -> None:
    relative_violation = "from .workflow import OrchestratorApp\n"
    relative_package_violation = "from . import workflow\n"
    absolute_violation = "import charlie_work.workflow\n"
    absolute_from_violation = "from charlie_work.workflow import OrchestratorApp\n"
    innocent = (
        '"""A docstring that merely mentions workflow.py and charlie_work.workflow.foo."""\n'
    )

    assert _workflow_imports_in(relative_violation) != []
    assert _workflow_imports_in(relative_package_violation) != []
    assert _workflow_imports_in(absolute_violation) != []
    assert _workflow_imports_in(absolute_from_violation) != []
    assert _workflow_imports_in(innocent) == [], "prose mention must not be flagged"


def test_ci_findings_module_actually_imports_cleanly() -> None:
    import importlib

    module = importlib.import_module("charlie_work.ci_findings")
    assert module.__name__ == "charlie_work.ci_findings"

    assert callable(module._ci_status_section)
    assert callable(module.check_dispatch_staleness)
    assert callable(module._required_changes_from_checks)


def test_all_ci_findings_names_are_reexported_by_identity() -> None:
    import charlie_work.ci_findings as ci_findings
    import charlie_work.workflow as workflow

    names = _module_level_defined_names(_CI_FINDINGS_PATH)
    assert names, "AST derivation found zero module-level names -- derivation is broken"
    assert len(names) == 9, f"expected 9 moved units, found {len(names)}: {sorted(names)}"
    assert set(names) == set(_MOVED_NAMES), (
        f"AST-derived names {sorted(names)} do not match the expected moved set "
        f"{sorted(_MOVED_NAMES)}"
    )

    missing_from_facade = [n for n in names if not hasattr(workflow, n)]
    assert missing_from_facade == [], (
        f"workflow.py's facade does not re-export: {sorted(missing_from_facade)}"
    )

    not_identical = [n for n in names if getattr(workflow, n) is not getattr(ci_findings, n)]
    assert not_identical == [], (
        "workflow.py re-exports these names as objects DIFFERENT from "
        f"ci_findings.py's own -- the facade must import, never redeclare: "
        f"{sorted(not_identical)}"
    )


def test_identity_check_would_fail_on_a_redefined_name() -> None:
    from dataclasses import dataclass

    def helper_a() -> int:
        return 1

    def helper_b() -> int:
        return 1

    assert helper_a is not helper_b

    @dataclass(frozen=True)
    class ResultA:
        value: int = 1

    @dataclass(frozen=True)
    class ResultB:
        value: int = 1

    assert ResultA is not ResultB
    assert ResultA(value=1) != ResultB(value=1)
    assert not isinstance(ResultA(value=1), ResultB)


def _display_path(path: Path) -> str:
    try:
        display = path.relative_to(_REPO_ROOT)
    except ValueError:
        display = path
    return display.as_posix()


def _consumer_referenced_names(candidates: set[str], search_roots: list[Path]) -> dict[str, str]:
    return consumer_referenced_names(candidates, search_roots, display=_display_path)


def test_facade_reexports_every_name_consumers_reach_through_workflow() -> None:
    candidates = set(_module_level_defined_names(_CI_FINDINGS_PATH))
    referenced = _consumer_referenced_names(
        candidates,
        [_REPO_ROOT / "tests", _REPO_ROOT / "scripts", _REPO_ROOT / "src"],
    )

    assert referenced, (
        "no consumer under tests/scripts/src references any ci-findings name "
        "through charlie_work.workflow -- the scan itself is broken"
    )

    facade_names = _facade_reexported_names(_WORKFLOW_PATH)
    missing = {n: f for n, f in sorted(referenced.items()) if n not in facade_names}

    assert missing == {}, (
        "workflow.py's facade re-export block is missing names real consumers still "
        f"reach through charlie_work.workflow: {missing}"
    )


def test_consumer_reference_scan_finds_the_known_anchors() -> None:
    candidates = set(_module_level_defined_names(_CI_FINDINGS_PATH))
    referenced = _consumer_referenced_names(candidates, [_REPO_ROOT / "tests"])
    referenced_all = _consumer_referenced_names(
        candidates, [_REPO_ROOT / "tests", _REPO_ROOT / "scripts", _REPO_ROOT / "src"]
    )

    assert "_non_required_check_findings" in referenced
    assert referenced["_non_required_check_findings"] == "tests/test_checks_classification.py"

    assert "check_dispatch_staleness" in referenced
    assert referenced["check_dispatch_staleness"] == "tests/test_dispatch_staleness.py"

    no_anchor = {
        "_ci_status_section",
        "_backlog_is_non_empty",
        "_latest_non_empty_dispatch",
        "_parse_iso_ts",
        "_annotation_to_required_change",
        "_required_changes_from_checks",
    }
    for name in no_anchor:
        assert name not in referenced, f"{name} unexpectedly has a tests/-only anchor"
        assert name not in referenced_all, (
            f"{name} unexpectedly has an anchor even with scripts/src"
        )

    assert (
        set(referenced.keys())
        == set(referenced_all.keys())
        == {
            "_non_required_check_findings",
            "check_dispatch_staleness",
        }
    )


@pytest.mark.parametrize(
    "source",
    [
        pytest.param(
            'monkeypatch.setattr("charlie_work.workflow._non_required_check_findings", x)\n',
            id="setattr-string",
        ),
        pytest.param(
            "from charlie_work.workflow import _non_required_check_findings\n",
            id="absolute-import",
        ),
        pytest.param("from .workflow import _non_required_check_findings\n", id="relative-import"),
        pytest.param(
            "workflow._non_required_check_findings(checks, required)\n",
            id="attribute-access",
        ),
        pytest.param(
            "wf._non_required_check_findings(checks, required)\n",
            id="wf-alias-attribute-access",
        ),
    ],
)
def test_reference_scan_recognizes_every_documented_form(tmp_path: Path, source: str) -> None:
    probe = tmp_path / "probe.py"
    probe.write_text(source, encoding="utf-8")

    referenced = _consumer_referenced_names({"_non_required_check_findings"}, [tmp_path])

    assert "_non_required_check_findings" in referenced


def test_reference_scan_ignores_a_backtick_docstring_mention(tmp_path: Path) -> None:
    probe = tmp_path / "probe.py"
    probe.write_text(
        "def f():\n"
        '    """Companion to ``charlie_work.workflow._non_required_check_findings``."""\n'
        "    return None\n",
        encoding="utf-8",
    )

    referenced = _consumer_referenced_names({"_non_required_check_findings"}, [tmp_path])

    assert referenced == {}


_WRITE_EVENT_CALL_NAMES = {
    "_write_json",
    "_write_text_atomic",
    "append_event",
    "log_event",
    "_record_event",
}
_RAW_WRITE_ATTRS = {"write_text", "write_bytes"}


def _write_event_call_sites(source: str, *, filename: str = "<string>") -> list[dict[str, object]]:
    tree = parsed_source(source, filename)
    hits: list[dict[str, object]] = []

    class _Visitor(ast.NodeVisitor):
        def visit_Call(self, node: ast.Call) -> None:  # noqa: N802
            func = node.func
            name = None
            if isinstance(func, ast.Name):
                name = func.id
            elif isinstance(func, ast.Attribute):
                name = func.attr
            if name in _WRITE_EVENT_CALL_NAMES or name in _RAW_WRITE_ATTRS:
                hits.append({"lineno": node.lineno, "name": name})
            self.generic_visit(node)

    _Visitor().visit(tree)
    return hits


def test_ci_findings_write_event_surface_is_exactly_empty() -> None:
    source = _CI_FINDINGS_PATH.read_text(encoding="utf-8")
    hits = _write_event_call_sites(source, filename=str(_CI_FINDINGS_PATH))

    assert hits == [], (
        f"ci_findings.py has {len(hits)} write/event-emission call site(s), expected zero: "
        f"{hits} -- this family should only read events.db (query_events) and format packet "
        "text, never write files or emit events"
    )


def test_write_event_call_scanner_has_a_positive_control() -> None:
    expected_broad_coverage = {"_write_json", "_write_text_atomic", "append_event", "log_event"}
    found_names: set[str] = set()
    for path in [*sorted(_ORCHESTRATION_DIR.glob("*.py")), _WORKFLOW_PATH]:
        source = source_text(path)
        if not any(n in source for n in _WRITE_EVENT_CALL_NAMES | _RAW_WRITE_ATTRS):
            continue
        found_names.update(h["name"] for h in _write_event_call_sites(source, filename=str(path)))
        if expected_broad_coverage <= found_names:
            break
    assert found_names, "the scanner found zero call sites in the corpus -- the scanner is broken"
    missing = expected_broad_coverage - found_names
    assert missing == set(), (
        f"scanner found zero call sites for {sorted(missing)} across the orchestrator corpus, "
        "which is known to contain calls to all of them -- the scanner's Call-node matching "
        "is broken"
    )


def test_write_event_call_scanner_ignores_docstring_mentions() -> None:
    probe_source = (
        "def f(path):\n"
        '    """Reads events.db via query_events; see append_event and\n'
        "    _write_text_atomic in workflow.py for the write-side counterpart\n"
        '    this function has no analog of.\n"""\n'
        "    return None\n"
    )
    hits = _write_event_call_sites(probe_source)
    assert hits == [], (
        f"scanner counted prose-only mentions as call sites: {hits} -- it must walk ast.Call "
        "nodes only, never search raw source text"
    )

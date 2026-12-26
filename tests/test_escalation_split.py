from __future__ import annotations

import ast
from pathlib import Path

import pytest
from _src_ast import parsed, parsed_source
from _workflow_consumer_scan import consumer_referenced_names

_REPO_ROOT = Path(__file__).parents[1]
_ESCALATION_PATH = _REPO_ROOT / "src" / "charlie_work" / "escalation.py"
_WORKFLOW_PATH = _REPO_ROOT / "src" / "charlie_work" / "workflow.py"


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
        if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module == "escalation":
            names.update(alias.asname or alias.name for alias in node.names)
    return names


def _workflow_imports_in(source: str, *, filename: str = "<string>") -> list[str]:
    tree = parsed_source(source, filename)
    offenders: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level == 1 and node.module == "workflow":
                offenders.append(f"line {node.lineno}: from .workflow import ...")
            elif node.level == 1 and node.module is None:
                for alias in node.names:
                    if alias.name == "workflow":
                        offenders.append(f"line {node.lineno}: from . import workflow")
            elif node.module == "charlie_work.workflow":
                offenders.append(f"line {node.lineno}: from charlie_work.workflow import ...")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "charlie_work.workflow":
                    offenders.append(f"line {node.lineno}: import charlie_work.workflow")
    return offenders


def test_escalation_has_no_workflow_import() -> None:
    offenders = _workflow_imports_in(
        _ESCALATION_PATH.read_text(encoding="utf-8"),
        filename=str(_ESCALATION_PATH),
    )
    assert offenders == [], (
        "escalation.py imports from charlie_work.workflow -- this creates an "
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


def test_escalation_module_actually_imports_cleanly() -> None:
    import importlib

    module = importlib.import_module("charlie_work.escalation")
    assert module.__name__ == "charlie_work.escalation"


def test_all_escalation_names_are_reexported_by_identity() -> None:
    import charlie_work.escalation as escalation
    import charlie_work.workflow as workflow

    names = _module_level_defined_names(_ESCALATION_PATH)
    assert names, "AST derivation found zero module-level names -- derivation is broken"

    missing_from_facade = [n for n in names if not hasattr(workflow, n)]
    assert missing_from_facade == [], (
        f"workflow.py's facade does not re-export: {sorted(missing_from_facade)}"
    )

    not_identical = [n for n in names if getattr(workflow, n) is not getattr(escalation, n)]
    assert not_identical == [], (
        "workflow.py re-exports these names as objects DIFFERENT from "
        f"escalation.py's own -- the facade must import, never redeclare: "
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
    candidates = set(_module_level_defined_names(_ESCALATION_PATH))
    referenced = _consumer_referenced_names(
        candidates,
        [_REPO_ROOT / "tests", _REPO_ROOT / "scripts", _REPO_ROOT / "src"],
    )

    assert referenced, (
        "no consumer under tests/scripts/src references any escalation name "
        "through charlie_work.workflow -- the scan itself is broken"
    )

    facade_names = _facade_reexported_names(_WORKFLOW_PATH)
    missing = {n: f for n, f in sorted(referenced.items()) if n not in facade_names}

    assert missing == {}, (
        "workflow.py's facade re-export block is missing names real consumers still "
        f"reach through charlie_work.workflow: {missing}"
    )


def test_consumer_reference_scan_finds_the_known_anchors() -> None:
    candidates = set(_module_level_defined_names(_ESCALATION_PATH))
    referenced = _consumer_referenced_names(candidates, [_REPO_ROOT / "tests"])

    assert "_escalate_issue" in referenced

    assert "_collect_escalated_label_subjects" in referenced
    assert referenced["_collect_escalated_label_subjects"] == "tests/test_fix_escalation_paths.py"


@pytest.mark.parametrize(
    "source",
    [
        pytest.param(
            'monkeypatch.setattr("charlie_work.workflow._escalate_issue", x)\n',
            id="setattr-string",
        ),
        pytest.param("from charlie_work.workflow import _escalate_issue\n", id="absolute-import"),
        pytest.param("from .workflow import _escalate_issue\n", id="relative-import"),
        pytest.param("workflow._escalate_issue(state, 1)\n", id="attribute-access"),
        pytest.param("wf._escalate_issue(state, 1)\n", id="wf-alias-attribute-access"),
    ],
)
def test_reference_scan_recognizes_every_documented_form(tmp_path: Path, source: str) -> None:
    probe = tmp_path / "probe.py"
    probe.write_text(source, encoding="utf-8")

    referenced = _consumer_referenced_names({"_escalate_issue"}, [tmp_path])

    assert "_escalate_issue" in referenced


def test_reference_scan_ignores_a_backtick_docstring_mention(tmp_path: Path) -> None:
    probe = tmp_path / "probe.py"
    probe.write_text(
        "def f():\n"
        '    """Companion to ``charlie_work.workflow._escalate_issue``."""\n'
        "    return None\n",
        encoding="utf-8",
    )

    referenced = _consumer_referenced_names({"_escalate_issue"}, [tmp_path])

    assert referenced == {}

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from _src_ast import parsed, parsed_source
from _workflow_consumer_scan import consumer_referenced_names

_REPO_ROOT = Path(__file__).parents[1]
_DISPATCH_SELECTION_PATH = _REPO_ROOT / "src" / "charlie_work" / "dispatch_selection.py"
_NO_OP_CHECKPOINT_PATH = _REPO_ROOT / "src" / "charlie_work" / "no_op_checkpoint.py"
_RESTART_INTENSITY_PATH = _REPO_ROOT / "src" / "charlie_work" / "restart_intensity.py"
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


def _dispatch_selection_surface() -> list[str]:
    tree = parsed(_DISPATCH_SELECTION_PATH)
    imported_names: list[str] = []
    for node in tree.body:
        if (
            isinstance(node, ast.ImportFrom)
            and node.level == 1
            and node.module == "restart_intensity"
        ):
            imported_names.extend(alias.asname or alias.name for alias in node.names)
    return _module_level_defined_names(_DISPATCH_SELECTION_PATH) + imported_names


def _facade_reexported_names(workflow_path: Path) -> set[str]:
    tree = parsed(workflow_path)
    names: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.ImportFrom)
            and node.level == 1
            and node.module == "dispatch_selection"
        ):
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


def test_dispatch_selection_has_no_workflow_import() -> None:
    offenders = _workflow_imports_in(
        _DISPATCH_SELECTION_PATH.read_text(encoding="utf-8"),
        filename=str(_DISPATCH_SELECTION_PATH),
    )
    assert offenders == [], (
        "dispatch_selection.py imports from charlie_work.workflow -- this creates an "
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


def test_dispatch_selection_module_actually_imports_cleanly() -> None:
    import importlib

    module = importlib.import_module("charlie_work.dispatch_selection")
    assert module.__name__ == "charlie_work.dispatch_selection"


def test_all_dispatch_selection_names_are_reexported_by_identity() -> None:
    import charlie_work.dispatch_selection as dispatch_selection
    import charlie_work.workflow as workflow

    names = _dispatch_selection_surface()
    assert names, "AST derivation found zero module-level names -- derivation is broken"

    missing_from_facade = [n for n in names if not hasattr(workflow, n)]
    assert missing_from_facade == [], (
        f"workflow.py's facade does not re-export: {sorted(missing_from_facade)}"
    )

    not_identical = [
        n for n in names if getattr(workflow, n) is not getattr(dispatch_selection, n)
    ]
    assert not_identical == [], (
        "workflow.py re-exports these names as objects DIFFERENT from "
        f"dispatch_selection.py's own -- the facade must import, never redeclare: "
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
    return consumer_referenced_names(
        candidates,
        search_roots,
        display=_display_path,
        receivers=("workflow", "workflow_module", "cw_workflow"),
    )


def test_facade_reexports_every_name_consumers_reach_through_workflow() -> None:
    candidates = set(_dispatch_selection_surface())
    referenced = _consumer_referenced_names(
        candidates,
        [_REPO_ROOT / "tests", _REPO_ROOT / "scripts", _REPO_ROOT / "src"],
    )

    assert referenced, (
        "no consumer under tests/scripts/src references any dispatch_selection name "
        "through charlie_work.workflow -- the scan itself is broken"
    )

    facade_names = _facade_reexported_names(_WORKFLOW_PATH)
    missing = {n: f for n, f in sorted(referenced.items()) if n not in facade_names}

    assert missing == {}, (
        "workflow.py's facade re-export block is missing names real consumers still "
        f"reach through charlie_work.workflow: {missing}"
    )


def test_consumer_reference_scan_finds_the_known_anchors() -> None:
    candidates = set(_dispatch_selection_surface())
    referenced = _consumer_referenced_names(candidates, [_REPO_ROOT / "tests"])

    assert "_windowed_redispatch_at" in referenced
    assert referenced["_windowed_redispatch_at"] == "tests/test_charlie_work_redispatch_windows.py"

    assert "_is_review_dispatchable" in referenced
    assert referenced["_is_review_dispatchable"] == "tests/test_fix_probe_livelock.py"

    assert "_reviewer_pid_alive" in referenced


@pytest.mark.parametrize(
    "source",
    [
        pytest.param(
            'monkeypatch.setattr("charlie_work.workflow._reviewer_pid_alive", x)\n',
            id="setattr-string",
        ),
        pytest.param(
            "from charlie_work.workflow import _reviewer_pid_alive\n", id="absolute-import"
        ),
        pytest.param("from .workflow import _reviewer_pid_alive\n", id="relative-import"),
        pytest.param("workflow._reviewer_pid_alive(entry)\n", id="attribute-access"),
    ],
)
def test_reference_scan_recognizes_every_documented_form(tmp_path: Path, source: str) -> None:
    probe = tmp_path / "probe.py"
    probe.write_text(source, encoding="utf-8")

    referenced = _consumer_referenced_names({"_reviewer_pid_alive"}, [tmp_path])

    assert "_reviewer_pid_alive" in referenced


def test_reference_scan_ignores_a_backtick_docstring_mention(tmp_path: Path) -> None:
    probe = tmp_path / "probe.py"
    probe.write_text(
        "def f():\n"
        '    """Companion to ``charlie_work.workflow._reviewer_pid_alive``."""\n'
        "    return None\n",
        encoding="utf-8",
    )

    referenced = _consumer_referenced_names({"_reviewer_pid_alive"}, [tmp_path])

    assert referenced == {}


_MOVED_WINDOW_READER_NAMES = (
    "_windowed_redispatch_at",
    "_windowed_worker_death_at",
    "_windowed_blocked_environment_at",
    "_windowed_foreign_writer_reaps",
)
_MOVED_NO_OP_HELPER_NAMES = (
    "_no_op_checkpoint",
    "_no_op_window_start",
    "_normalized_timestamps",
    "_paired_death_count",
)


def test_moved_window_readers_are_defined_once_in_restart_intensity() -> None:
    moved_names = _MOVED_WINDOW_READER_NAMES + _MOVED_NO_OP_HELPER_NAMES
    restart_function_names = [
        node.name
        for node in parsed(_RESTART_INTENSITY_PATH).body
        if isinstance(node, ast.FunctionDef)
    ]

    assert {name: restart_function_names.count(name) for name in moved_names} == {
        name: 1 for name in moved_names
    }

    for path in (_DISPATCH_SELECTION_PATH, _NO_OP_CHECKPOINT_PATH):
        defined_names = [
            node.name
            for node in parsed(path).body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        ]
        assert [name for name in moved_names if name in defined_names] == []


def test_moved_window_readers_resolve_by_identity_through_every_old_path() -> None:
    import charlie_work.dispatch_selection as dispatch_selection
    import charlie_work.no_op_checkpoint as no_op_checkpoint
    import charlie_work.restart_intensity as restart_intensity
    import charlie_work.workflow as workflow

    for name in _MOVED_WINDOW_READER_NAMES:
        assert (
            getattr(restart_intensity, name)
            is getattr(dispatch_selection, name)
            is getattr(workflow, name)
        )
    for name in _MOVED_NO_OP_HELPER_NAMES:
        assert getattr(restart_intensity, name) is getattr(no_op_checkpoint, name)
    assert workflow._paired_death_count is restart_intensity._paired_death_count


def test_restart_intensity_imports_no_reader_module() -> None:
    forbidden = {"workflow", "dispatch_selection", "no_op_checkpoint"}
    absolute_modules = {f"charlie_work.{name}" for name in forbidden}
    offenders: list[str] = []
    for node in ast.walk(parsed(_RESTART_INTENSITY_PATH)):
        if isinstance(node, ast.ImportFrom):
            if node.level and node.module in forbidden:
                offenders.append(f"line {node.lineno}: relative import of {node.module}")
            if node.level and node.module is None:
                offenders.extend(
                    f"line {node.lineno}: relative package import of {alias.name}"
                    for alias in node.names
                    if alias.name in forbidden
                )
            if not node.level and node.module in absolute_modules:
                offenders.append(f"line {node.lineno}: absolute import of {node.module}")
            if not node.level and node.module == "charlie_work":
                offenders.extend(
                    f"line {node.lineno}: charlie_work import of {alias.name}"
                    for alias in node.names
                    if alias.name in forbidden
                )
        elif isinstance(node, ast.Import):
            offenders.extend(
                f"line {node.lineno}: import {alias.name}"
                for alias in node.names
                if alias.name in absolute_modules
            )

    assert offenders == []

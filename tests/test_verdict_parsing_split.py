from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
from _src_ast import parsed, parsed_source
from _workflow_consumer_scan import consumer_referenced_names

_REPO_ROOT = Path(__file__).parents[1]
_VERDICT_PARSING_PATH = _REPO_ROOT / "src" / "charlie_work" / "verdict_parsing.py"
_VERDICT_LOG_EXTRACTION_PATH = _REPO_ROOT / "src" / "charlie_work" / "verdict_log_extraction.py"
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


def _facade_reexported_names_from(workflow_path: Path, module: str) -> set[str]:
    tree = parsed(workflow_path)
    return {
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module == module
        for alias in node.names
    }


def _facade_reexported_names(workflow_path: Path) -> set[str]:
    return _facade_reexported_names_from(
        workflow_path, "verdict_parsing"
    ) | _facade_reexported_names_from(workflow_path, "verdict_log_extraction")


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


def _cross_family_imports_in(source: str, *, filename: str = "<string>") -> list[str]:
    return _module_imports_in(
        source,
        relative_module="cross_family",
        absolute_module="charlie_work.cross_family",
        filename=filename,
    )


_SPLIT_MODULE_PATHS = pytest.mark.parametrize(
    "module_path",
    [
        pytest.param(_VERDICT_PARSING_PATH, id="verdict_parsing.py"),
        pytest.param(_VERDICT_LOG_EXTRACTION_PATH, id="verdict_log_extraction.py"),
    ],
)


@_SPLIT_MODULE_PATHS
def test_split_modules_have_no_workflow_import(module_path: Path) -> None:
    offenders = _workflow_imports_in(
        module_path.read_text(encoding="utf-8"),
        filename=str(module_path),
    )
    assert offenders == [], (
        f"{module_path.name} imports from charlie_work.workflow -- this creates an "
        f"import cycle with workflow.py's facade block: {offenders}"
    )


@_SPLIT_MODULE_PATHS
def test_split_modules_have_no_cross_family_import(module_path: Path) -> None:
    offenders = _cross_family_imports_in(
        module_path.read_text(encoding="utf-8"),
        filename=str(module_path),
    )
    assert offenders == [], (
        f"{module_path.name} imports from charlie_work.cross_family -- these two "
        f"families must keep independent copies of the fence regex: {offenders}"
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


def test_cross_family_import_detector_flags_a_real_violation() -> None:
    relative_violation = "from .cross_family import _VERDICT_FENCE_RE\n"
    relative_package_violation = "from . import cross_family\n"
    absolute_violation = "import charlie_work.cross_family\n"
    absolute_from_violation = "from charlie_work.cross_family import _VERDICT_FENCE_RE\n"
    innocent = (
        '"""A docstring that merely mentions cross_family.py and '
        'charlie_work.cross_family.foo."""\n'
    )

    assert _cross_family_imports_in(relative_violation) != []
    assert _cross_family_imports_in(relative_package_violation) != []
    assert _cross_family_imports_in(absolute_violation) != []
    assert _cross_family_imports_in(absolute_from_violation) != []
    assert _cross_family_imports_in(innocent) == [], "prose mention must not be flagged"


def test_verdict_parsing_module_actually_imports_cleanly() -> None:
    import importlib

    module = importlib.import_module("charlie_work.verdict_parsing")
    assert module.__name__ == "charlie_work.verdict_parsing"

    markers = module._DEFAULT_REVIEW_SESSION_LIMIT_MARKERS
    assert isinstance(markers, (list, tuple)), (
        "_DEFAULT_REVIEW_SESSION_LIMIT_MARKERS must be constructed from "
        "OrchestratorConfig().runtime.session_limit_markers at import time"
    )


def test_all_verdict_parsing_names_are_reexported_by_identity() -> None:
    import charlie_work.verdict_parsing as verdict_parsing
    import charlie_work.workflow as workflow

    names = _module_level_defined_names(_VERDICT_PARSING_PATH)
    assert names, "AST derivation found zero module-level names -- derivation is broken"
    assert len(names) == 34, (
        f"expected 34 moved units (17 functions + ReviewSessionOutcome + 16 constants), "
        f"found {len(names)}: {sorted(names)}"
    )

    facade_exempt = {
        "_legacy_extract_verdict_from_text",
        "_scan_extract_verdict_from_text",
        "_strip_fenced_blocks",
    }
    assert facade_exempt <= set(names), (
        "facade_exempt names a unit verdict_parsing no longer defines"
    )
    facaded = [n for n in names if n not in facade_exempt]

    missing_from_facade = [n for n in facaded if not hasattr(workflow, n)]
    assert missing_from_facade == [], (
        f"workflow.py's facade does not re-export: {sorted(missing_from_facade)}"
    )

    not_identical = [n for n in facaded if getattr(workflow, n) is not getattr(verdict_parsing, n)]
    assert not_identical == [], (
        "workflow.py re-exports these names as objects DIFFERENT from "
        f"verdict_parsing.py's own -- the facade must import, never redeclare: "
        f"{sorted(not_identical)}"
    )


def test_verdict_log_extraction_names_are_reexported_by_identity() -> None:
    import charlie_work.verdict_log_extraction as verdict_log_extraction
    import charlie_work.workflow as workflow

    expected = {
        "_REVIEW_THROTTLE_TAIL_CHARS",
        "_log_died_on_provider_error",
        "_log_tail_throttled",
    }
    vle_defined = set(_module_level_defined_names(_VERDICT_LOG_EXTRACTION_PATH))
    assert expected <= vle_defined, (
        "expected facade names no longer defined in verdict_log_extraction.py "
        f"-- update the tripwire: {sorted(expected - vle_defined)}"
    )

    facade_vle = _facade_reexported_names_from(_WORKFLOW_PATH, "verdict_log_extraction")
    assert expected <= facade_vle, (
        "workflow.py's verdict_log_extraction facade block is missing moved names "
        f"(or was deleted outright): {sorted(expected - facade_vle)}"
    )

    not_identical = [
        n for n in facade_vle if getattr(workflow, n) is not getattr(verdict_log_extraction, n)
    ]
    assert not_identical == [], (
        "workflow.py re-exports these names as objects DIFFERENT from "
        "verdict_log_extraction.py's own -- the facade must import, never "
        f"redeclare: {sorted(not_identical)}"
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
    candidates = set(_module_level_defined_names(_VERDICT_PARSING_PATH))
    candidates |= _facade_reexported_names_from(_WORKFLOW_PATH, "verdict_log_extraction")
    referenced = _consumer_referenced_names(
        candidates,
        [_REPO_ROOT / "tests", _REPO_ROOT / "scripts", _REPO_ROOT / "src"],
    )

    assert referenced, (
        "no consumer under tests/scripts/src references any verdict-parsing name "
        "through charlie_work.workflow -- the scan itself is broken"
    )

    facade_names = _facade_reexported_names(_WORKFLOW_PATH)
    missing = {n: f for n, f in sorted(referenced.items()) if n not in facade_names}

    assert missing == {}, (
        "workflow.py's facade re-export block is missing names real consumers still "
        f"reach through charlie_work.workflow: {missing}"
    )


def test_consumer_reference_scan_finds_the_known_anchors() -> None:
    candidates = set(_module_level_defined_names(_VERDICT_PARSING_PATH))
    referenced = _consumer_referenced_names(candidates, [_REPO_ROOT / "tests"])

    assert "_extract_verdict_from_text" in referenced
    assert referenced["_extract_verdict_from_text"] == "tests/test_fix_fabricated_verdicts.py"

    assert "_validate_review_verdict" in referenced
    assert referenced["_validate_review_verdict"] == "tests/test_fix_fabricated_verdicts.py"

    assert "_parse_review_verdict_from_files" in referenced
    assert (
        referenced["_parse_review_verdict_from_files"] == "tests/test_fix_fabricated_verdicts.py"
    )

    assert "_parse_review_verdict_from_log" in referenced
    assert (
        referenced["_parse_review_verdict_from_log"]
        == "tests/test_charlie_work_verdict_parsing.py"
    )

    assert "_parse_review_verdict_from_events" in referenced
    assert (
        referenced["_parse_review_verdict_from_events"] == "tests/test_fix_verdict_stream_json.py"
    )

    assert "_extract_review_session_summary" in referenced
    assert (
        referenced["_extract_review_session_summary"]
        == "tests/test_fix_escalated_dispatch_gate.py"
    )


@pytest.mark.parametrize(
    "source",
    [
        pytest.param(
            'monkeypatch.setattr("charlie_work.workflow._extract_verdict_from_text", x)\n',
            id="setattr-string",
        ),
        pytest.param(
            "from charlie_work.workflow import _extract_verdict_from_text\n",
            id="absolute-import",
        ),
        pytest.param("from .workflow import _extract_verdict_from_text\n", id="relative-import"),
        pytest.param("workflow._extract_verdict_from_text(text)\n", id="attribute-access"),
        pytest.param("wf._extract_verdict_from_text(text)\n", id="wf-alias-attribute-access"),
    ],
)
def test_reference_scan_recognizes_every_documented_form(tmp_path: Path, source: str) -> None:
    probe = tmp_path / "probe.py"
    probe.write_text(source, encoding="utf-8")

    referenced = _consumer_referenced_names({"_extract_verdict_from_text"}, [tmp_path])

    assert "_extract_verdict_from_text" in referenced


def test_reference_scan_ignores_a_backtick_docstring_mention(tmp_path: Path) -> None:
    probe = tmp_path / "probe.py"
    probe.write_text(
        "def f():\n"
        '    """Companion to ``charlie_work.workflow._extract_verdict_from_text``."""\n'
        "    return None\n",
        encoding="utf-8",
    )

    referenced = _consumer_referenced_names({"_extract_verdict_from_text"}, [tmp_path])

    assert referenced == {}


_WRITE_EVENT_SURFACE_RE = re.compile(
    r"record_review\("
    r'|"review-decision\.json"'
    r'|"rework-prompt\.md"'
    r'|"rework-dispatch-note\.txt"'
    r"|_write_json"
    r"|write_text"
    r"|write_bytes"
    r"|append_event"
    r"|log_event"
)


@_SPLIT_MODULE_PATHS
def test_split_modules_have_zero_write_or_event_surface(module_path: Path) -> None:
    source = module_path.read_text(encoding="utf-8")
    hits = _WRITE_EVENT_SURFACE_RE.findall(source)
    assert hits == [], (
        f"{module_path.name} contains write/event-emission surface: {hits} -- "
        "this family should only parse verdict text, never write state or emit events"
    )


def test_write_event_surface_pattern_has_a_positive_control() -> None:
    workflow_source = _WORKFLOW_PATH.read_text(encoding="utf-8")
    hits = _WRITE_EVENT_SURFACE_RE.findall(workflow_source)
    assert hits, (
        "the write/event-emission pattern found zero hits in workflow.py itself -- "
        "the pattern is broken, not evidence that verdict_parsing.py is clean"
    )


def test_body_has_crash_signature_matches_a_synthetic_summary_heading() -> None:
    from charlie_work.verdict_parsing import (
        REVIEW_SESSION_SUMMARY_HEADING,
        body_has_crash_signature,
    )

    body = (
        f"{REVIEW_SESSION_SUMMARY_HEADING}\n\n"
        "The automated reviewer ran for 4 turns (2 tool calls) but did not "
        "produce a structured verdict.\n"
    )
    assert body_has_crash_signature(body) is True


def test_body_has_crash_signature_matches_a_synthetic_failed_heading() -> None:
    from charlie_work.verdict_parsing import (
        REVIEW_SESSION_FAILED_HEADING,
        body_has_crash_signature,
    )

    body = (
        f"{REVIEW_SESSION_FAILED_HEADING}\n\n"
        "The automated reviewer exited before running a single turn, so no "
        "review was performed.\n"
    )
    assert body_has_crash_signature(body) is True


def test_review_session_failed_heading_exact_literal() -> None:
    from charlie_work.verdict_parsing import REVIEW_SESSION_FAILED_HEADING

    assert REVIEW_SESSION_FAILED_HEADING == "## Reviewer session failed to start"


def test_body_has_crash_signature_real_captured_specimen_with_crlf() -> None:
    from charlie_work.verdict_parsing import body_has_crash_signature

    real_specimen = (
        "## Reviewer session summary (no verdict produced)\r\n"
        "\r\n"
        "The automated reviewer did not produce a structured verdict.\r\n"
        "\r\n"
        "\r\n"
        "### Recent analysis from the reviewer:\r\n"
        "\r\n"
        "Error: When using --print, --output-format=stream-json requires --verbose\r\n"
        "\r\n"
        "---\r\n"
        "\r\n"
        'SessionEnd hook ["C:\\WINDOWS\\System32\\WindowsPowerShell\\v1.0\\powershell.exe" '
        '-NoProfile -File "C:\\Users\\operator\\hooks\\session-end.ps1"] '
        "failed: Hook cancelled\r\n"
        "\r\n"
        "---\r\n"
    )
    assert "\r\n" in real_specimen, "control: this specimen must actually carry CRLF"
    assert body_has_crash_signature(real_specimen) is True


def test_body_has_crash_signature_prefix_not_substring() -> None:
    from charlie_work.verdict_parsing import (
        REVIEW_SESSION_SUMMARY_HEADING,
        body_has_crash_signature,
    )

    quoted_reply = (
        f"> {REVIEW_SESSION_SUMMARY_HEADING}\n"
        "> \n"
        "> The automated reviewer ran for 4 turns...\n"
        "\n"
        "This looks like a session crash, not a real review -- can we re-run it?\n"
    )
    assert body_has_crash_signature(quoted_reply) is False


def test_body_has_crash_signature_false_for_unrelated_finding() -> None:
    from charlie_work.verdict_parsing import body_has_crash_signature

    assert body_has_crash_signature("The retry loop does not cap its backoff.") is False
    assert body_has_crash_signature("") is False


def test_body_has_crash_signature_tolerates_leading_blank_lines() -> None:
    from charlie_work.verdict_parsing import (
        REVIEW_SESSION_FAILED_HEADING,
        body_has_crash_signature,
    )

    assert body_has_crash_signature(f"\n\n{REVIEW_SESSION_FAILED_HEADING}\nbody\n") is True

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from _src_ast import parsed, parsed_source, source_text
from _workflow_consumer_scan import consumer_referenced_names

_REPO_ROOT = Path(__file__).parents[1]
_REWORK_PROMPTS_PATH = _REPO_ROOT / "src" / "charlie_work" / "rework_prompts.py"
_WORKFLOW_PATH = _REPO_ROOT / "src" / "charlie_work" / "workflow.py"
_ORCHESTRATION_DIR = _REPO_ROOT / "src" / "charlie_work" / "orchestration"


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
            and node.module == "rework_prompts"
        ):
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


def test_rework_prompts_has_no_workflow_import() -> None:
    offenders = _workflow_imports_in(
        _REWORK_PROMPTS_PATH.read_text(encoding="utf-8"),
        filename=str(_REWORK_PROMPTS_PATH),
    )
    assert offenders == [], (
        "rework_prompts.py imports from charlie_work.workflow -- this creates an "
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


def test_rework_prompts_module_actually_imports_cleanly() -> None:
    import importlib

    module = importlib.import_module("charlie_work.rework_prompts")
    assert module.__name__ == "charlie_work.rework_prompts"

    assert callable(module._write_rework_prompt)
    assert isinstance(module._ROUND_COMPARE_KEYS, tuple)


def test_all_rework_prompts_names_are_reexported_by_identity() -> None:
    import charlie_work.rework_prompts as rework_prompts
    import charlie_work.workflow as workflow

    names = _module_level_defined_names(_REWORK_PROMPTS_PATH)
    assert names, "AST derivation found zero module-level names -- derivation is broken"
    assert len(names) == 17, (
        f"expected 17 moved/added units (12 core-chain functions + "
        f"_write_text_atomic + 4 constants, after issue #1362 Stage 1 hoisted "
        f"_round_history_entries out to review_decision.py), found {len(names)}: "
        f"{sorted(names)}"
    )

    missing_from_facade = [n for n in names if not hasattr(workflow, n)]
    assert missing_from_facade == [], (
        f"workflow.py's facade does not re-export: {sorted(missing_from_facade)}"
    )

    not_identical = [n for n in names if getattr(workflow, n) is not getattr(rework_prompts, n)]
    assert not_identical == [], (
        "workflow.py re-exports these names as objects DIFFERENT from "
        f"rework_prompts.py's own -- the facade must import, never redeclare: "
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
    candidates = set(_module_level_defined_names(_REWORK_PROMPTS_PATH))
    referenced = _consumer_referenced_names(
        candidates,
        [_REPO_ROOT / "tests", _REPO_ROOT / "scripts", _REPO_ROOT / "src"],
    )

    assert referenced, (
        "no consumer under tests/scripts/src references any rework-prompts name "
        "through charlie_work.workflow -- the scan itself is broken"
    )

    facade_names = _facade_reexported_names(_WORKFLOW_PATH)
    missing = {n: f for n, f in sorted(referenced.items()) if n not in facade_names}

    assert missing == {}, (
        "workflow.py's facade re-export block is missing names real consumers still "
        f"reach through charlie_work.workflow: {missing}"
    )


def test_consumer_reference_scan_finds_the_known_anchors() -> None:
    candidates = set(_module_level_defined_names(_REWORK_PROMPTS_PATH))
    referenced = _consumer_referenced_names(candidates, [_REPO_ROOT / "tests"])
    referenced_all = _consumer_referenced_names(
        candidates, [_REPO_ROOT / "tests", _REPO_ROOT / "scripts", _REPO_ROOT / "src"]
    )

    assert "_render_required_changes_section" in referenced
    assert (
        referenced["_render_required_changes_section"]
        == "tests/test_charlie_work_record_review_findings.py"
    )

    assert "_is_verdict_newer_than_brief" in referenced
    assert (
        referenced["_is_verdict_newer_than_brief"] == "tests/test_backfill_stale_rework_briefs.py"
    )

    assert "_read_review_decision" not in referenced
    assert "_read_review_decision" in referenced_all
    assert referenced_all["_read_review_decision"] == "scripts/backfill_stale_rework_briefs.py"

    assert "_existing_round_numbers" in referenced
    assert referenced["_existing_round_numbers"] == "tests/test_review_round_archive.py"

    assert "_write_text_atomic" in referenced
    assert referenced["_write_text_atomic"] == "tests/test_review_event_payload.py"

    assert "_write_rework_prompt" in referenced
    assert referenced["_write_rework_prompt"] == "tests/test_charlie_work_classify_dead_rework.py"


@pytest.mark.parametrize(
    "source",
    [
        pytest.param(
            'monkeypatch.setattr("charlie_work.workflow._render_required_changes_section", x)\n',
            id="setattr-string",
        ),
        pytest.param(
            "from charlie_work.workflow import _render_required_changes_section\n",
            id="absolute-import",
        ),
        pytest.param(
            "from .workflow import _render_required_changes_section\n", id="relative-import"
        ),
        pytest.param(
            "workflow._render_required_changes_section(decision)\n", id="attribute-access"
        ),
        pytest.param(
            "wf._render_required_changes_section(decision)\n", id="wf-alias-attribute-access"
        ),
    ],
)
def test_reference_scan_recognizes_every_documented_form(tmp_path: Path, source: str) -> None:
    probe = tmp_path / "probe.py"
    probe.write_text(source, encoding="utf-8")

    referenced = _consumer_referenced_names({"_render_required_changes_section"}, [tmp_path])

    assert "_render_required_changes_section" in referenced


def test_reference_scan_ignores_a_backtick_docstring_mention(tmp_path: Path) -> None:
    probe = tmp_path / "probe.py"
    probe.write_text(
        "def f():\n"
        '    """Companion to ``charlie_work.workflow._render_required_changes_section``."""\n'
        "    return None\n",
        encoding="utf-8",
    )

    referenced = _consumer_referenced_names({"_render_required_changes_section"}, [tmp_path])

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
        def __init__(self) -> None:
            self.scope_stack: list[dict[str, str]] = [{}]

        def _enter_scope(self, node: ast.AST) -> None:
            assigned_rhs: dict[str, str] = {}
            for child in ast.walk(node):
                if isinstance(child, ast.Assign):
                    for target in child.targets:
                        if isinstance(target, ast.Name):
                            assigned_rhs[target.id] = ast.unparse(child.value)
            self.scope_stack.append(assigned_rhs)
            self.generic_visit(node)
            self.scope_stack.pop()

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:  # noqa: N802
            self._enter_scope(node)

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:  # noqa: N802
            self._enter_scope(node)

        def visit_Call(self, node: ast.Call) -> None:
            func = node.func
            name = None
            if isinstance(func, ast.Name):
                name = func.id
            elif isinstance(func, ast.Attribute):
                name = func.attr
            if name in _WRITE_EVENT_CALL_NAMES or name in _RAW_WRITE_ATTRS:
                assigned_rhs = self.scope_stack[-1]
                if node.args:
                    first_arg = node.args[0]
                    if isinstance(first_arg, ast.Name) and first_arg.id in assigned_rhs:
                        arg_text = f"{first_arg.id} = {assigned_rhs[first_arg.id]}"
                    else:
                        arg_text = ast.unparse(first_arg)
                else:
                    arg_text = ""
                hits.append({"lineno": node.lineno, "name": name, "first_arg": arg_text})
            self.generic_visit(node)

    _Visitor().visit(tree)
    return hits


def _scan_until_covered(corpus: list[Path], names: set[str]) -> tuple[set[str], list[Path]]:
    texts = {path: source_text(path) for path in corpus}
    found: set[str] = set()
    scanned: list[Path] = []
    for name in sorted(names):
        for path in corpus:
            if name in found:
                break
            if path in scanned or name not in texts[path]:
                continue
            scanned.append(path)
            hits = _write_event_call_sites(texts[path], filename=str(path))
            found |= {str(hit["name"]) for hit in hits}
    return found, scanned


def test_rework_prompts_write_event_surface_is_exactly_the_two_known_atomic_writes() -> None:
    source = _REWORK_PROMPTS_PATH.read_text(encoding="utf-8")
    hits = _write_event_call_sites(source, filename=str(_REWORK_PROMPTS_PATH))

    names = sorted(h["name"] for h in hits)
    assert names == ["_write_text_atomic", "_write_text_atomic"], (
        f"expected exactly two _write_text_atomic call sites and nothing else, found: {hits}"
    )

    targets = sorted(str(h["first_arg"]) for h in hits)
    assert any("rework-prompt.md" in t for t in targets), (
        f"no _write_text_atomic call targets rework-prompt.md: {targets}"
    )
    assert any("rework-dispatch-note.txt" in t for t in targets), (
        f"no _write_text_atomic call targets rework-dispatch-note.txt: {targets}"
    )

    raw_write_hits = [h for h in hits if h["name"] in _RAW_WRITE_ATTRS]
    assert raw_write_hits == [], (
        f"found raw write_text/write_bytes call(s) bypassing _write_text_atomic: {raw_write_hits}"
    )

    event_hits = [
        h
        for h in hits
        if h["name"] in ("append_event", "log_event", "_record_event", "_write_json")
    ]
    assert event_hits == [], (
        f"found event-emission or _write_json call(s) inside rework_prompts.py: {event_hits} -- "
        "this family should only write the rework brief and its sidecar, never emit events or "
        "write review-decision.json (that stays in OrchestratorApp.record_review, workflow.py)"
    )


def test_write_event_call_scanner_has_a_positive_control() -> None:
    corpus = [_WORKFLOW_PATH, *sorted(_ORCHESTRATION_DIR.glob("*.py"))]
    expected_broad_coverage = {"_write_json", "_write_text_atomic", "append_event", "log_event"}
    found_names, _scanned = _scan_until_covered(corpus, expected_broad_coverage)
    assert found_names, "the scanner found zero call sites in the corpus -- the scanner is broken"
    missing = expected_broad_coverage - found_names
    assert missing == set(), (
        f"scanner found zero call sites for {sorted(missing)} across the orchestrator corpus, "
        "which is known to contain calls to all of them -- the scanner's Call-node matching "
        "is broken"
    )


def _write_corpus(tmp_path: Path, sources: dict[str, str]) -> list[Path]:
    paths: list[Path] = []
    for filename, source in sources.items():
        path = tmp_path / filename
        path.write_text(source, encoding="utf-8")
        paths.append(path)
    return paths


_PROSE_ONLY = 'def f():\n    """Mentions log_event and append_event in prose only."""\n'
_CALLS_LOG_EVENT = "def g(x):\n    log_event(x)\n"
_CALLS_APPEND_EVENT = "def h(x):\n    append_event(x)\n"


def test_scan_until_covered_skips_prose_mentions_and_stops_once_covered(tmp_path: Path) -> None:
    prose, real, later_real, no_needle = _write_corpus(
        tmp_path,
        {
            "a_prose.py": _PROSE_ONLY,
            "b_real.py": _CALLS_LOG_EVENT,
            "c_later_real.py": _CALLS_LOG_EVENT,
            "d_no_needle.py": "def k():\n    return 1\n",
        },
    )
    assert _write_event_call_sites(prose.read_text(encoding="utf-8")) == []
    assert [h["name"] for h in _write_event_call_sites(real.read_text(encoding="utf-8"))] == [
        "log_event"
    ]

    found, scanned = _scan_until_covered([prose, real, later_real, no_needle], {"log_event"})

    assert "log_event" in found
    assert scanned == [prose, real]


def test_scan_until_covered_fails_closed_on_a_name_with_no_real_call(tmp_path: Path) -> None:
    prose, no_needle = _write_corpus(
        tmp_path, {"a_prose.py": _PROSE_ONLY, "b_none.py": "def k():\n    return 1\n"}
    )

    found, scanned = _scan_until_covered([prose, no_needle], {"append_event"})
    assert found == set()
    assert scanned == [prose]

    found, scanned = _scan_until_covered([prose, no_needle], {"_write_json"})
    assert (found, scanned) == (set(), [])


def test_scan_until_covered_never_rescans_a_file_and_covers_every_name(tmp_path: Path) -> None:
    prose, append_real, log_real = _write_corpus(
        tmp_path,
        {
            "a_prose.py": _PROSE_ONLY,
            "b_append_real.py": _CALLS_APPEND_EVENT,
            "c_log_real.py": _CALLS_LOG_EVENT,
        },
    )

    found, scanned = _scan_until_covered(
        [prose, append_real, log_real], {"append_event", "log_event"}
    )

    assert {"append_event", "log_event"} <= found
    assert scanned == [prose, append_real, log_real]


def test_write_event_call_scanner_ignores_docstring_mentions() -> None:
    probe_source = (
        "def f(path):\n"
        '    """Mirrors OrchestratorApp._write_json\'s tmp+replace shape.\n\n'
        "    A plain write_text here would be the same failure class that\n"
        "    _write_text_atomic exists to close -- see append_event too.\n"
        '    """\n'
        "    return None\n"
    )
    hits = _write_event_call_sites(probe_source)
    assert hits == [], (
        f"scanner counted prose-only mentions as call sites: {hits} -- it must walk ast.Call "
        "nodes only, never search raw source text"
    )

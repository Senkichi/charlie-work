from __future__ import annotations

import ast
from pathlib import Path
from _src_ast import parsed, parsed_source, source_text
from _workflow_consumer_scan import consumer_referenced_names

_REPO_ROOT = Path(__file__).parents[1]
_BACKLOG_REACHABILITY_PATH = _REPO_ROOT / "src" / "charlie_work" / "backlog_reachability.py"
_WORKFLOW_PATH = _REPO_ROOT / "src" / "charlie_work" / "workflow.py"
_ORCHESTRATION_DIR = _REPO_ROOT / "src" / "charlie_work" / "orchestration"

_MOVED_NAMES = (
    "_get_open_blockers_for_issue",
    "classify_backlog_reachability",
    "compute_mention_coverage_map",
    "fetch_merged_prs_fail_open",
    "resolve_dispatch_mention_coverage",
    "scan_merged_pr_references",
    "mention_scan_repo_context",
    "_MergedPRListOutcome",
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
        if (
            isinstance(node, ast.ImportFrom)
            and node.level == 1
            and node.module == "backlog_reachability"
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


def test_backlog_reachability_has_no_workflow_import() -> None:
    offenders = _workflow_imports_in(
        _BACKLOG_REACHABILITY_PATH.read_text(encoding="utf-8"),
        filename=str(_BACKLOG_REACHABILITY_PATH),
    )
    assert offenders == [], (
        "backlog_reachability.py imports from charlie_work.workflow -- this creates an "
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


def test_backlog_reachability_module_actually_imports_cleanly() -> None:
    import importlib

    module = importlib.import_module("charlie_work.backlog_reachability")
    assert module.__name__ == "charlie_work.backlog_reachability"

    assert callable(module._get_open_blockers_for_issue)
    assert callable(module.classify_backlog_reachability)


def test_all_backlog_reachability_names_are_reexported_by_identity() -> None:
    import charlie_work.backlog_reachability as backlog_reachability
    import charlie_work.workflow as workflow

    names = _module_level_defined_names(_BACKLOG_REACHABILITY_PATH)
    assert names, "AST derivation found zero module-level names -- derivation is broken"
    assert len(names) == len(_MOVED_NAMES), (
        f"expected {len(_MOVED_NAMES)} module-level units, found {len(names)}: {sorted(names)}"
    )
    assert set(names) == set(_MOVED_NAMES), (
        f"AST-derived names {sorted(names)} do not match the expected moved set "
        f"{sorted(_MOVED_NAMES)}"
    )

    missing_from_facade = [n for n in names if not hasattr(workflow, n)]
    assert missing_from_facade == [], (
        f"workflow.py's facade does not re-export: {sorted(missing_from_facade)}"
    )

    not_identical = [
        n for n in names if getattr(workflow, n) is not getattr(backlog_reachability, n)
    ]
    assert not_identical == [], (
        "workflow.py re-exports these names as objects DIFFERENT from "
        f"backlog_reachability.py's own -- the facade must import, never redeclare: "
        f"{sorted(not_identical)}"
    )


def test_identity_check_would_fail_on_a_redefined_name() -> None:
    def helper_a() -> int:
        return 1

    def helper_b() -> int:
        return 1

    assert helper_a is not helper_b


def _display_path(path: Path) -> str:
    try:
        display = path.relative_to(_REPO_ROOT)
    except ValueError:
        display = path
    return display.as_posix()


def _consumer_referenced_names(candidates: set[str], search_roots: list[Path]) -> dict[str, str]:
    return consumer_referenced_names(candidates, search_roots, display=_display_path)


def test_facade_reexports_every_name_consumers_reach_through_workflow() -> None:
    candidates = set(_module_level_defined_names(_BACKLOG_REACHABILITY_PATH))
    referenced = _consumer_referenced_names(
        candidates,
        [_REPO_ROOT / "tests", _REPO_ROOT / "scripts", _REPO_ROOT / "src"],
    )

    assert referenced, (
        "no consumer under tests/scripts/src references any backlog-reachability name "
        "through charlie_work.workflow -- the scan itself is broken"
    )

    facade_names = _facade_reexported_names(_WORKFLOW_PATH)
    missing = {n: f for n, f in sorted(referenced.items()) if n not in facade_names}

    assert missing == {}, (
        "workflow.py's facade re-export block is missing names real consumers still "
        f"reach through charlie_work.workflow: {missing}"
    )


def test_consumer_reference_scan_finds_the_known_anchor() -> None:
    candidates = set(_module_level_defined_names(_BACKLOG_REACHABILITY_PATH))
    referenced = _consumer_referenced_names(candidates, [_REPO_ROOT / "tests"])
    referenced_all = _consumer_referenced_names(
        candidates, [_REPO_ROOT / "tests", _REPO_ROOT / "scripts", _REPO_ROOT / "src"]
    )

    assert "classify_backlog_reachability" in referenced
    assert referenced["classify_backlog_reachability"] == "tests/test_backlog_reachability.py"

    assert "resolve_dispatch_mention_coverage" in referenced
    assert referenced["resolve_dispatch_mention_coverage"] == "tests/test_backlog_reachability.py"

    assert "_get_open_blockers_for_issue" not in referenced, (
        "_get_open_blockers_for_issue unexpectedly has a tests/-only anchor"
    )
    assert "_get_open_blockers_for_issue" not in referenced_all, (
        "_get_open_blockers_for_issue unexpectedly has an anchor even with scripts/src"
    )

    assert (
        set(referenced.keys())
        == set(referenced_all.keys())
        == {
            "classify_backlog_reachability",
            "resolve_dispatch_mention_coverage",
            "_MergedPRListOutcome",
        }
    )


def test_reference_scan_recognizes_the_import_form(tmp_path: Path) -> None:
    probe = tmp_path / "probe.py"
    probe.write_text(
        "from charlie_work.workflow import classify_backlog_reachability\n",
        encoding="utf-8",
    )

    referenced = _consumer_referenced_names({"classify_backlog_reachability"}, [tmp_path])

    assert "classify_backlog_reachability" in referenced


def test_reference_scan_ignores_a_backtick_docstring_mention(tmp_path: Path) -> None:
    probe = tmp_path / "probe.py"
    probe.write_text(
        "def f():\n"
        '    """Companion to ``charlie_work.workflow.classify_backlog_reachability``."""\n'
        "    return None\n",
        encoding="utf-8",
    )

    referenced = _consumer_referenced_names({"classify_backlog_reachability"}, [tmp_path])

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


def test_backlog_reachability_write_event_surface_is_exactly_empty() -> None:
    source = _BACKLOG_REACHABILITY_PATH.read_text(encoding="utf-8")
    hits = _write_event_call_sites(source, filename=str(_BACKLOG_REACHABILITY_PATH))

    assert hits == [], (
        f"backlog_reachability.py has {len(hits)} write/event-emission call site(s), expected "
        f"zero: {hits} -- this pair should only read via the GitHub client, never write files "
        "or emit events"
    )


def _wanted_names_the_scanner_finds(paths: list[Path], wanted: set[str]) -> set[str]:
    found: set[str] = set()
    for path in paths:
        unfound = wanted - found
        source = source_text(path)
        if not any(name in source for name in unfound):
            continue
        found |= {str(hit["name"]) for hit in _write_event_call_sites(source, filename=str(path))}
    return found & wanted


def test_write_event_call_scanner_has_a_positive_control() -> None:
    expected_broad_coverage = {"_write_json", "_write_text_atomic", "append_event", "log_event"}
    corpus = [_WORKFLOW_PATH, *sorted(_ORCHESTRATION_DIR.glob("*.py"))]
    found_names = _wanted_names_the_scanner_finds(corpus, expected_broad_coverage)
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
        '    """Reads via gh.issue_list; see append_event and\n'
        "    _write_text_atomic in workflow.py for the write-side counterpart\n"
        '    this function has no analog of.\n"""\n'
        "    return None\n"
    )
    hits = _write_event_call_sites(probe_source)
    assert hits == [], (
        f"scanner counted prose-only mentions as call sites: {hits} -- it must walk ast.Call "
        "nodes only, never search raw source text"
    )


_UNPARSEABLE = "def (:\n"


def test_wanted_name_scan_parses_only_files_that_spell_an_unfound_name(tmp_path: Path) -> None:
    no_needle = tmp_path / "a_no_needle.py"
    no_needle.write_text(_UNPARSEABLE, encoding="utf-8")
    caller = tmp_path / "b_caller.py"
    caller.write_text("append_event(1)\n", encoding="utf-8")
    after_covered = tmp_path / "c_after_covered.py"
    after_covered.write_text(_UNPARSEABLE + "# append_event\n", encoding="utf-8")

    found = _wanted_names_the_scanner_finds([no_needle, caller, after_covered], {"append_event"})

    assert found == {"append_event"}


def test_wanted_name_scan_finds_a_name_only_a_later_file_calls(tmp_path: Path) -> None:
    mention = tmp_path / "a_mention.py"
    mention.write_text("def log_event():\n    return None\n", encoding="utf-8")
    caller = tmp_path / "b_caller.py"
    caller.write_text("log_event()\n", encoding="utf-8")

    found = _wanted_names_the_scanner_finds([mention, caller], {"log_event"})

    assert found == {"log_event"}


def test_wanted_name_scan_does_not_report_names_that_are_never_called(tmp_path: Path) -> None:
    mention = tmp_path / "a_mention.py"
    mention.write_text('"""append_event and log_event."""\nx = 1\n', encoding="utf-8")
    empty = tmp_path / "b_empty.py"
    empty.write_text("", encoding="utf-8")

    found = _wanted_names_the_scanner_finds([mention, empty], {"append_event", "log_event"})

    assert found == set()


def test_wanted_name_scan_ignores_found_names_it_was_not_asked_for(tmp_path: Path) -> None:
    caller = tmp_path / "a_caller.py"
    caller.write_text("append_event(1)\nself._record_event(2)\n", encoding="utf-8")

    found = _wanted_names_the_scanner_finds([caller], {"append_event"})

    assert found == {"append_event"}

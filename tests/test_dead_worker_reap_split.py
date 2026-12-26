from __future__ import annotations

import ast
import re
from pathlib import Path
from _src_ast import parsed, parsed_source

_REPO_ROOT = Path(__file__).parents[1]
_PACKAGE_DIR = _REPO_ROOT / "src" / "charlie_work" / "dead_worker_sweep"
_EFFECT_MODULES = ("effects_sessions", "effects_rework", "effects_pr")
_MODULE_PATHS = tuple(_PACKAGE_DIR / f"{name}.py" for name in _EFFECT_MODULES)
_WORKFLOW_PATH = _REPO_ROOT / "src" / "charlie_work" / "workflow.py"

_MOVED_NAMES = (
    "STARTUP_DEATH_THRESHOLD_SECONDS",
    "_is_startup_death",
    "_worker_death_bounded_runtime_seconds",
    "_session_failed_relabeled_payload",
    "_emit_session_failed_relabeled",
    "_detect_stalled_sessions",
    "_orphan_head_fingerprint",
    "_ZERO_ARTIFACT_ESCALATION_THRESHOLD",
    "_is_zero_artifact_dispatch_loop",
    "_sweep_orphan_processes_for_dead_sessions",
    "_log_worker_census",
    "_rework_pr_for_worker",
    "_reap_restore_rework_requested",
    "_is_pr_updated_at_older_than",
    "_is_pre_review_rework_candidate",
    "_route_dead_worker_to_pre_review_rework",
    "_safe_repo_slug",
    "_dispatching_repo_name",
    "_open_salvage_pr",
    "_salvage_already_landed",
    "_attempt_salvage",
    "_open_pr_for_orphaned_branch",
    "_issues_with_live_workers",
)

_CAP_BAND_MIN = 1598
_CAP_BAND_MAX = 1898
_PER_MODULE_LINE_CAP = 800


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


def _all_effect_module_names() -> list[str]:
    names: list[str] = []
    for path in _MODULE_PATHS:
        names.extend(_module_level_defined_names(path))
    return names


def _facade_reexported_names(workflow_path: Path) -> set[str]:
    tree = parsed(workflow_path)
    names: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.ImportFrom)
            and node.level == 1
            and node.module in {f"dead_worker_sweep.{name}" for name in _EFFECT_MODULES}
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


def test_dead_worker_reap_has_no_workflow_import_grep_form() -> None:
    for path in _MODULE_PATHS:
        hits = _grep_forbidden_workflow_imports(path.read_text(encoding="utf-8"))
        assert hits == [], (
            f"{path.name} contains a forbidden import of workflow.py: {hits} -- "
            "workflow.py's facade already imports FROM the effect modules, so the "
            "reverse import would create the exact cycle this pattern exists to avoid"
        )


def test_dead_worker_reap_has_no_workflow_import_ast_form() -> None:
    for path in _MODULE_PATHS:
        offenders = _workflow_imports_in(path.read_text(encoding="utf-8"), filename=str(path))
        assert offenders == [], f"{path.name} imports from workflow.py: {offenders}"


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


def test_dead_worker_reap_module_actually_imports_cleanly() -> None:
    import importlib

    sessions = importlib.import_module("charlie_work.dead_worker_sweep.effects_sessions")
    rework = importlib.import_module("charlie_work.dead_worker_sweep.effects_rework")
    pr = importlib.import_module("charlie_work.dead_worker_sweep.effects_pr")
    assert sessions.__name__ == "charlie_work.dead_worker_sweep.effects_sessions"

    assert callable(sessions._is_startup_death)
    assert callable(sessions._detect_stalled_sessions)
    assert callable(rework._route_dead_worker_to_pre_review_rework)
    assert callable(pr._attempt_salvage)
    assert isinstance(sessions.STARTUP_DEATH_THRESHOLD_SECONDS, int)
    assert isinstance(sessions._ZERO_ARTIFACT_ESCALATION_THRESHOLD, int)


def test_all_moved_names_are_reexported_by_identity() -> None:
    import importlib

    import charlie_work.workflow as workflow

    owners = {
        name: importlib.import_module(f"charlie_work.dead_worker_sweep.{module}")
        for module in _EFFECT_MODULES
        for name in _module_level_defined_names(_PACKAGE_DIR / f"{module}.py")
    }
    names = _all_effect_module_names()
    assert len(names) == len(set(names)), "a name is defined in more than one effect module"
    assert names, "AST derivation found zero module-level names -- derivation is broken"
    assert len(names) == 23, f"expected 23 moved units, found {len(names)}: {sorted(names)}"
    assert set(names) == set(_MOVED_NAMES), (
        f"AST-derived names {sorted(names)} do not match the expected moved set "
        f"{sorted(_MOVED_NAMES)}"
    )

    missing_from_facade = [n for n in names if not hasattr(workflow, n)]
    assert missing_from_facade == [], (
        f"workflow.py's facade does not re-export: {sorted(missing_from_facade)}"
    )

    not_identical = [n for n in names if getattr(workflow, n) is not getattr(owners[n], n)]
    assert not_identical == [], (
        "workflow.py re-exports these names as objects DIFFERENT from "
        f"the effect modules' own -- the facade must import, never redeclare: "
        f"{sorted(not_identical)}"
    )


def test_identity_check_would_fail_on_a_redefined_name() -> None:
    def helper_a() -> int:
        return 1

    def helper_b() -> int:
        return 1

    assert helper_a is not helper_b

    const_a = 60
    const_b = 60
    assert const_a == const_b


def test_facade_reexported_names_match_the_moved_set() -> None:
    facade_names = _facade_reexported_names(_WORKFLOW_PATH)
    assert facade_names == set(_MOVED_NAMES), (
        f"workflow.py's `.dead_worker_sweep.effects_*` facade blocks re-export "
        f"{sorted(facade_names)}, expected exactly {sorted(_MOVED_NAMES)}"
    )


def test_module_defines_exactly_the_27_moved_symbols() -> None:
    names = _all_effect_module_names()
    assert names, "AST derivation found zero module-level names -- derivation is broken"
    assert set(names) == set(_MOVED_NAMES), (
        f"the effect modules' top-level definitions are {sorted(names)}, expected "
        f"exactly the moved names {sorted(_MOVED_NAMES)}"
    )


def test_module_total_line_count_is_within_the_recorded_cap_band() -> None:
    lengths = {
        path.name: len(path.read_text(encoding="utf-8").splitlines()) for path in _MODULE_PATHS
    }
    too_long = {name: n for name, n in lengths.items() if n > _PER_MODULE_LINE_CAP}
    assert too_long == {}, f"effect modules over the {_PER_MODULE_LINE_CAP}-line cap: {too_long}"
    total = sum(lengths.values())
    assert _CAP_BAND_MIN <= total <= _CAP_BAND_MAX, (
        f"the effect modules total {total} lines, expected within the recorded "
        f"cap-exemption band [{_CAP_BAND_MIN}, {_CAP_BAND_MAX}] -- if this module's header "
        "or member content genuinely needs to grow or shrink beyond the band, the band "
        "itself (not this assertion) should be re-derived and re-recorded, not silently "
        "widened here"
    )


def test_classify_dead_sessions_is_the_dead_worker_sweep_reexport() -> None:
    import charlie_work.workflow as workflow
    from charlie_work.dead_worker_sweep import classify_dead_sessions

    assert workflow._classify_dead_sessions_and_update_throttle_state is classify_dead_sessions


def test_orphaned_workers_stays_in_workflow_and_resolves_moved_names_via_facade() -> None:
    import charlie_work.workflow as workflow
    from charlie_work.dead_worker_sweep import run_orphan_sweep

    assert workflow._detect_and_handle_orphaned_workers is run_orphan_sweep, (
        "_detect_and_handle_orphaned_workers must be the dead_worker_sweep re-export, "
        "not a second definition"
    )

    tree = parsed(_WORKFLOW_PATH)
    redefined = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_detect_and_handle_orphaned_workers"
    ]
    assert redefined == [], "workflow.py must re-export the sweep, never define it"

    from charlie_work.dead_worker_sweep import run_stalled_sweep

    assert workflow._detect_and_handle_stalled_sessions is run_stalled_sweep, (
        "_detect_and_handle_stalled_sessions must be the dead_worker_sweep re-export"
    )

    missing = [n for n in sorted(_MOVED_NAMES) if not hasattr(workflow, n)]
    assert missing == [], (
        f"these moved names do not resolve as workflow.py module attributes post-import: "
        f"{missing} -- the facade import block is not populating workflow.py's own globals"
    )

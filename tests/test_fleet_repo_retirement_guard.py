"""Structural guard: per-repo lanes actually enforce repo retirement.

Issue #2754. Retirement is only enforced if every function that builds a
per-repo ``OrchestratorApp`` from the fleet registry also goes through
``_select_repos`` (which derives ``retired``) or
``_iter_registered_repo_contexts`` (which skips retired repos), *and* the
lane itself acts on the flag. A new lane that re-reads ``fleet.json`` and
constructs an app directly would silently reintroduce the defect this issue
exists to remove.

The scanned set is every ``.py`` under the ``charlie_work`` package; nothing
is listed by hand except the two allowed selectors, which are imported from
their live modules.

Evidence is AST-shaped, never textual. An earlier version counted string
constants, dict keys and keyword names as "references to retirement", so
``fleet_loop`` still passed after both its ``retired_pass_disposition``
block and its ``retired=`` kwarg were deleted -- the ``"retired"`` summary
key alone satisfied it. That is exactly the failure this module must catch,
so the checks below accept only:

* a direct call to a retirement helper (``retired_pass_disposition`` etc.),
* an ``if``/``while``/``if-exp`` that branches on a read of the ``retired``
  registry field (``entry.get("retired")`` or ``entry["retired"]``) or on
  the typed registry's ``repo.read_retired()`` reader.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import charlie_work
from charlie_work.fleet_registry import (
    FleetRegistry,
    RegisteredRepo,
    _iter_registered_repo_contexts,
    _select_repos,
    read_fleet_registry,
)
from _src_ast import parsed, source_files, source_text

PACKAGE_ROOT = Path(charlie_work.__file__).resolve().parent
SELECTORS = {
    _select_repos.__name__,
    _iter_registered_repo_contexts.__name__,
    FleetRegistry.select.__name__,
}
REGISTRY_READS = {"_load_registry", read_fleet_registry.__name__}

# Calling one of these *is* a retirement check. ``retired_pass_disposition``
# is the pass-level wind-down/skip decision; ``run_wind_down`` is the
# retirement-only lane body; the rest are the shared derivations.
RETIREMENT_CALLS = {
    "retired_pass_disposition",
    "run_wind_down",
    "entry_is_retired",
    "config_is_retired",
    "touched_retired_flag",
    "mark_selection_retired",
    "active_registry_repos",
}

# Every known per-repo consumer must prove its own check at its own call
# site. ``call`` requires a direct call to that helper (fleet_loop's
# wind-down dispatch must not be able to disappear behind a helper that is
# merely imported); ``field`` requires branching on the derived registry
# field or the typed registry's retirement reader. Keyed by
# ``module:qualname`` so a rename fails loudly instead of silently shrinking
# the checked set.
REQUIRED_EVIDENCE: dict[str, tuple[str, str]] = {
    "charlie_work.fleet_lanes:open_lane": ("call", "retired_pass_disposition"),
    "charlie_work.fleet_lanes:_run_fleet_reap_sweep": ("field", "retired"),
    "charlie_work.cli:run_fleet_review_queue": ("field", "retired"),
    "charlie_work.cli:run_fleet_operator_queue": ("field", "retired"),
    "charlie_work.fleet_status:run_fleet_status": ("field", "retired"),
    # The config-retirement sweep consumes ``FleetRegistry.select`` output even
    # though it builds no app; a retired repo must not arm or block a
    # deprecated-key retirement.
    "charlie_work.config_retirement_sweep:_enumerate_layer_slots": ("field", "retired"),
}


def _module_name(path: Path) -> str:
    rel = path.relative_to(PACKAGE_ROOT.parent).with_suffix("")
    return ".".join(rel.parts)


def _direct_calls(node: ast.AST) -> set[str]:
    """Names called directly inside *node*, not inside nested defs/classes."""
    calls: set[str] = set()

    def visit(current: ast.AST) -> None:
        if current is not node and isinstance(
            current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ):
            return
        if isinstance(current, ast.Call):
            func = current.func
            if isinstance(func, ast.Name):
                calls.add(func.id)
            elif isinstance(func, ast.Attribute):
                calls.add(func.attr)
        for child in ast.iter_child_nodes(current):
            visit(child)

    visit(node)
    return calls


def _same_scope_nodes(node: ast.AST):
    """Yield *node* and its descendants without descending into nested defs/classes."""
    yield node
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        yield from _same_scope_nodes(child)


def _is_retired_key(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value == "retired"


def _reads_retired_field(node: ast.AST) -> bool:
    """Whether *node* reads retirement through a registry field or typed reader."""
    read_retired = RegisteredRepo.read_retired.__name__
    for current in _same_scope_nodes(node):
        if isinstance(current, ast.Subscript) and _is_retired_key(current.slice):
            return True
        if not isinstance(current, ast.Call):
            continue
        func = current.func
        if (isinstance(func, ast.Attribute) and func.attr == read_retired) or (
            isinstance(func, ast.Name) and func.id == read_retired
        ):
            return True
        if (
            isinstance(func, ast.Attribute)
            and func.attr == "get"
            and current.args
            and _is_retired_key(current.args[0])
        ):
            return True
        if (
            isinstance(func, ast.Name)
            and func.id == "getattr"
            and len(current.args) >= 2
            and _is_retired_key(current.args[1])
        ):
            return True
    return False


def _branches_on_retired_field(node: ast.AST) -> bool:
    """Whether *node* has an if/while/ternary whose condition reads ``retired``."""
    return any(
        isinstance(current, (ast.If, ast.While, ast.IfExp)) and _reads_retired_field(current.test)
        for current in _same_scope_nodes(node)
    )


def _has_retirement_evidence(node: ast.AST) -> bool:
    return bool(_direct_calls(node) & RETIREMENT_CALLS) or _branches_on_retired_field(node)


def _app_building_scopes(module: str, tree: ast.AST) -> list[tuple[str, str, ast.AST, int]]:
    """The app-building ``(module, qualname, node, line)`` scopes in one parsed tree.

    One walk: attribute each Call to its innermost enclosing def. The
    innermost-scope attribution is exactly what ``_direct_calls`` computes
    for a def (a Call directly in the def, not inside a nested def), and
    class scopes do not extend the qualname or swallow the calls in their
    methods, so the reported ``(module, qualname, node, line)`` set matches
    the previous two-walk-per-file version; see the #3040 ledger fix.
    """
    found: list[tuple[str, str, ast.AST, int]] = []

    def visit(node: ast.AST, qualname: str, calls: set[str]) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            child_name = f"{qualname}.{node.name}" if qualname else node.name
            inner: set[str] = set()
            for child in ast.iter_child_nodes(node):
                visit(child, child_name, inner)
            if inner & REGISTRY_READS and "OrchestratorApp" in inner:
                found.append((module, child_name, node, node.lineno))
            return
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                calls.add(func.id)
            elif isinstance(func, ast.Attribute):
                calls.add(func.attr)
        elif isinstance(node, ast.ClassDef):
            # ``_direct_calls`` never descends into a class scope: calls
            # written directly in a nested class body belong to no def.
            for child in ast.iter_child_nodes(node):
                visit(child, qualname, set())
            return
        for child in ast.iter_child_nodes(node):
            visit(child, qualname, calls)

    visit(tree, "", set())
    return found


def test_app_building_scopes_flags_only_the_innermost_def_and_never_a_class_body() -> None:
    """Unit test of the single-pass walk: call attribution is per enclosing def.

    The walk must attribute every ``Call`` to its innermost enclosing def --
    a call inside a nested ``def`` belongs to that nested def alone and must
    not leak into the enclosing ``def``'s call set (a leak would flag a lane
    whose helpers only sit behind a nested helper); a call written directly
    in a nested ``class`` body belongs to no ``def``; and a method inside a
    class is still discovered as its own def, with the class name kept out
    of the qualname -- the scope ``_direct_calls`` computes for the same
    node must stay identical (#3040).
    """
    module = "unit_test_module"
    tree = ast.parse(
        "\n".join(
            [
                "def lane():",
                "    _load_registry()",
                "    OrchestratorApp(r)",
                "",
                "def owner():",
                "    _load_registry()",
                "    class Klass:",
                "        OrchestratorApp(r)",
                "",
                "def outsider():",
                "    def nested():",
                "        _load_registry()",
                "        OrchestratorApp(r)",
                "",
                "def host():",
                "    class Prod:",
                "        def build(self):",
                "            _load_registry()",
                "            OrchestratorApp(r)",
            ]
        )
    )

    found = _app_building_scopes(module, tree)

    scopes = {(found_module, qualname) for found_module, qualname, _node, _line in found}
    assert scopes == {
        (module, "lane"),  # the plain positive: both helpers called directly
        (module, "outsider.nested"),  # a nested def is its own scope, found there only
        (module, "host.build"),  # methods inside a class are found, class names omitted
    }, "call attribution leaked across a nested def or class boundary"


def _scan_lane_scopes() -> list[tuple[str, str, ast.AST, int]]:
    """``(module, qualname, node, line)`` for every app-building per-repo scope.

    A scope needs one of ``REGISTRY_READS`` *and* ``OrchestratorApp`` as
    direct call names, and ``_direct_calls`` reads those names only off
    ``ast.Name`` ids and ``ast.Attribute`` attrs -- every such identifier
    appears verbatim in the file text. A file missing those tokens cannot
    hold a matching scope, so it is skipped before ``parsed()`` (the
    sibling-filter shape of issue #2606's family; the residual -- an
    identifier assembled from adjacent string literals -- is out of scope:
    this guard does tripwire duty for accidental bypasses, not
    adversarial ones).

    One walk per file: see ``_app_building_scopes`` for the attribution.
    """
    found: list[tuple[str, str, ast.AST, int]] = []
    for path in source_files(PACKAGE_ROOT):
        text = source_text(path)
        if not any(token in text for token in REGISTRY_READS) or "OrchestratorApp" not in text:
            continue
        tree = parsed(path)
        found.extend(_app_building_scopes(_module_name(path), tree))
    return found


_LANE_SCOPE_CACHE: list[tuple[str, str, ast.AST, int]] | None = None


def _lane_scopes() -> list[tuple[str, str, ast.AST, int]]:
    """``(module, qualname, node, line)`` for every app-building per-repo scope.

    Scanned once per pytest process: the scan is one read-only walk per file
    over the whole package, and three tests in this module consume the same
    result (the trees come from ``_src_ast`` and are never mutated).
    """
    global _LANE_SCOPE_CACHE
    if _LANE_SCOPE_CACHE is None:
        _LANE_SCOPE_CACHE = _scan_lane_scopes()
    return _LANE_SCOPE_CACHE


def _scope_by_name(module: str, qualname: str) -> ast.AST:
    """Resolve one ``module:qualname`` to its function AST node.

    Used to check consumers that never build an app themselves (the config
    sweep's slot enumerator, ``fleet status``), which the discovery scan
    cannot classify as lanes.
    """
    for path in source_files(PACKAGE_ROOT):
        if _module_name(path) != module:
            continue
        tree = parsed(path)

        def visit(node: ast.AST, scope: list[str]) -> ast.AST | None:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = ".".join([*scope, node.name])
                if name == qualname:
                    return node
                for child in ast.iter_child_nodes(node):
                    found = visit(child, [*scope, node.name])
                    if found is not None:
                        return found
            else:
                for child in ast.iter_child_nodes(node):
                    found = visit(child, scope)
                    if found is not None:
                        return found
            return None

        found = visit(tree, [])
        if found is not None:
            return found
    raise AssertionError(f"{module}:{qualname} not found -- update the guard's symbol")


@pytest.fixture(scope="module")
def lane_scopes() -> list[tuple[str, str, ast.AST, int]]:
    """The app-building per-repo scope scan, shared by the module's consumers.

    Scanning the package is the module's dominant cost and three of its
    tests spend exactly the same scan, so they charge it to this module
    fixture instead of repeating it per call (the accepted #2662/#2867/
    #2875/#2882 remedy family; the scan now runs once per module instead
    of up to three times). The scan's output is shared, read-only data:
    the consumers only read/iterate it and never mutate the handed-out
    trees (the ``_src_ast`` shared-tree discipline). The first consumer's
    setup owns the scan; if it ever flags, ``ci-fleet ledger report
    --section slow-fixtures`` is its owner.
    """
    return _lane_scopes()


def test_scan_sees_the_known_lane(lane_scopes) -> None:
    """Positive control: the scan must find the Reap sweep's app construction."""
    scopes = {(module, scope) for module, scope, _node, _line in lane_scopes}
    assert ("charlie_work.fleet_lanes", "_run_fleet_reap_sweep") in scopes


def test_scan_sees_the_reap_sweep(lane_scopes) -> None:
    """The typed registry read keeps the Reap sweep in the discovered scopes."""
    scopes = {(module, scope) for module, scope, _node, _line in lane_scopes}
    assert ("charlie_work.fleet_lanes", "_run_fleet_reap_sweep") in scopes


def test_scan_sees_the_typed_registry_lanes(lane_scopes) -> None:
    """The queue commands stay scanned when they read the typed registry."""
    scopes = {(module, scope) for module, scope, _node, _line in lane_scopes}
    assert ("charlie_work.cli", "run_fleet_review_queue") in scopes
    assert ("charlie_work.cli", "run_fleet_operator_queue") in scopes


def test_retired_field_reader_accepts_read_retired_call() -> None:
    branching = ast.parse("def lane(repo):\n    if repo.read_retired():\n        return\n").body[0]
    bare_call = ast.parse("def lane(repo):\n    repo.read_retired()\n").body[0]

    assert _branches_on_retired_field(branching)
    assert not _branches_on_retired_field(bare_call)


def test_every_per_repo_lane_uses_retirement_aware_selection(lane_scopes) -> None:
    offenders = [
        f"{module}:{line} {scope}"
        for module, scope, node, line in lane_scopes
        if not (_direct_calls(node) & SELECTORS)
    ]
    assert not offenders, (
        "per-repo lane(s) construct OrchestratorApp from the fleet registry "
        "without going through _select_repos/_iter_registered_repo_contexts, "
        "bypassing repo retirement (issue #2754):\n  " + "\n  ".join(offenders)
    )


def test_every_per_repo_lane_actually_checks_retirement(lane_scopes) -> None:
    """Removing a lane's own skip/wind-down check must fail this guard.

    Selecting a retired repo through ``_select_repos`` only labels it; each
    lane still needs its own early return (the full-loop skip, the reap
    sweep's skip, the queue commands' skip). The selector-only guard passed
    even when every one of those checks was deleted.
    """
    offenders = [
        f"{module}:{line} {scope}"
        for module, scope, node, line in lane_scopes
        if not _has_retirement_evidence(node)
    ]
    assert not offenders, (
        "per-repo lane(s) build OrchestratorApp without calling a retirement "
        "helper or branching on the retired field, so removing retirement "
        "enforcement would be invisible (issue #2754):\n  " + "\n  ".join(offenders)
    )


def test_required_lanes_prove_their_retirement_evidence() -> None:
    """Pin the exact AST evidence for every known consumer.

    ``open_lane`` must call ``retired_pass_disposition``; the reap sweep
    branches on ``repo.read_retired()`` while the queue commands, status and
    config sweep branch on the retired field. A bare ``"retired"`` string
    constant or a ``retired=`` keyword does not count (see the module
    docstring).
    """
    failures: list[str] = []
    for symbol, (kind, expected) in REQUIRED_EVIDENCE.items():
        module, qualname = symbol.split(":", 1)
        node = _scope_by_name(module, qualname)
        if kind == "call":
            ok = expected in _direct_calls(node)
        else:
            ok = _branches_on_retired_field(node)
        if not ok:
            failures.append(f"{symbol} (expected {kind} evidence: {expected})")
    assert not failures, (
        "per-repo consumer(s) lost their retirement check (issue #2754):\n  "
        + "\n  ".join(failures)
    )

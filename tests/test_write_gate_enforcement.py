from __future__ import annotations

import ast
import re
import textwrap
from dataclasses import dataclass
from pathlib import Path

import pytest
from _src_ast import parsed, source_files, source_text

from charlie_work.ratchet_baseline import BaselineFormatError, load_count_baseline

_SRC_ROOT = Path(__file__).parents[1] / "src" / "charlie_work"

_GATED_PRIMITIVE_NAMES = {
    "save_state",
    "append_event",
    "record_event",
    "log_event",
    "transition",
    "apply_issue_labels",
    "kill_orphan_pid",
    "kill_process",
}

_PRIMITIVE_DEFINING_MODULES = {"state.py", "instrumentation.py", "labels.py", "process_utils.py"}

_WRITE_GATE_MODULE = "write_gate.py"


def _is_exempt_module(rel_path: str) -> bool:
    return rel_path == _WRITE_GATE_MODULE or rel_path in _PRIMITIVE_DEFINING_MODULES


def _primitive_name(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Name) and func.id in _GATED_PRIMITIVE_NAMES:
        return func.id
    if isinstance(func, ast.Attribute) and func.attr in _GATED_PRIMITIVE_NAMES:
        return func.attr
    return None


def _bare_primitive_name(expr: ast.expr) -> str | None:
    if isinstance(expr, ast.Name) and expr.id in _GATED_PRIMITIVE_NAMES:
        return expr.id
    if isinstance(expr, ast.Attribute) and expr.attr in _GATED_PRIMITIVE_NAMES:
        return expr.attr
    return None


def _collect_function_param_aliases(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> dict[str, str]:
    aliases: dict[str, str] = {}
    args = func_node.args
    posargs = [*args.posonlyargs, *args.args]
    paired = zip(posargs[-len(args.defaults) :], args.defaults)
    for arg, default in paired:
        prim = _bare_primitive_name(default)
        if prim is not None:
            aliases[arg.arg] = prim
    for arg, default in zip(args.kwonlyargs, args.kw_defaults):
        if default is None:
            continue
        prim = _bare_primitive_name(default)
        if prim is not None:
            aliases[arg.arg] = prim
    return aliases


def _collect_module_aliases(tree: ast.Module) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            prim = _bare_primitive_name(stmt.value)
            if prim is None:
                continue
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    aliases[target.id] = prim
    return aliases


def _is_write_gate_receiver(value: ast.expr) -> bool:
    if isinstance(value, ast.Name) and value.id == "write_gate":
        return True
    if isinstance(value, ast.Attribute) and value.attr == "write_gate":
        return True
    return False


def _is_gate_covered_call(node: ast.Call) -> bool:
    func = node.func
    if not isinstance(func, ast.Attribute):
        return False
    return _is_write_gate_receiver(func.value)


def _calls_write_gate_directly(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and _is_write_gate_receiver(node.func.value)
    )


def _function_own_body_uses_write_gate(func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    all_args = [
        *func_node.args.posonlyargs,
        *func_node.args.args,
        *func_node.args.kwonlyargs,
    ]
    if any(a.arg == "write_gate" for a in all_args):
        return True

    def scan(node: ast.AST) -> bool:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if _calls_write_gate_directly(child):
                return True
            if scan(child):
                return True
        return False

    return scan(func_node)


@dataclass(frozen=True)
class _RawPrimitiveSite:
    path: str
    scope: str
    primitive: str
    call_source: str
    occurrence: int = 0
    lineno: int = 0
    in_predicate: bool = False

    @property
    def key(self) -> tuple[str, str, str, str, int]:
        return (self.path, self.scope, self.primitive, self.call_source, self.occurrence)


def _scan_module_for_raw_primitive_calls(
    tree: ast.Module | ast.AST, rel_path: str
) -> list[_RawPrimitiveSite]:
    sites: list[_RawPrimitiveSite] = []
    occurrence_counts: dict[tuple[str, str, str], int] = {}
    scope_uses_write_gate: dict[str, bool] = {}
    scope_param_aliases: dict[str, dict[str, str]] = {}
    module_aliases: dict[str, str] = (
        _collect_module_aliases(tree) if isinstance(tree, ast.Module) else {}
    )

    def _resolve_call_primitive(node: ast.Call, scope_name: str) -> str | None:
        prim = _primitive_name(node)
        if prim is not None:
            return prim
        func = node.func
        if not isinstance(func, ast.Name):
            return None
        param_aliases = scope_param_aliases.get(scope_name)
        if param_aliases is not None and func.id in param_aliases:
            return param_aliases[func.id]
        if func.id in module_aliases:
            return module_aliases[func.id]
        return None

    def walk(node: ast.AST, scope_name: str) -> None:
        if isinstance(node, ast.Call):
            primitive = _resolve_call_primitive(node, scope_name)
            if primitive is not None and not _is_gate_covered_call(node):
                call_source = ast.unparse(node)
                shape_key = (scope_name, primitive, call_source)
                occurrence = occurrence_counts.get(shape_key, 0)
                occurrence_counts[shape_key] = occurrence + 1
                sites.append(
                    _RawPrimitiveSite(
                        path=rel_path,
                        scope=scope_name,
                        primitive=primitive,
                        call_source=call_source,
                        occurrence=occurrence,
                        lineno=node.lineno,
                        in_predicate=scope_uses_write_gate.get(scope_name, False),
                    )
                )
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            scope_uses_write_gate[node.name] = _function_own_body_uses_write_gate(node)
            scope_param_aliases[node.name] = _collect_function_param_aliases(node)
            for child in ast.iter_child_nodes(node):
                walk(child, node.name)
            return
        for child in ast.iter_child_nodes(node):
            walk(child, scope_name)

    walk(tree, "<module>")
    return sites


def _scan_gated_mutator_layer(root: Path) -> list[_RawPrimitiveSite]:
    sites: list[_RawPrimitiveSite] = []
    for path in source_files(root):
        rel_path = path.relative_to(root).as_posix()
        if _is_exempt_module(rel_path):
            continue
        if not any(name in source_text(path) for name in _GATED_PRIMITIVE_NAMES):
            continue
        try:
            tree = parsed(path)
        except SyntaxError:
            continue
        sites.extend(_scan_module_for_raw_primitive_calls(tree, rel_path))
    return sites


def _ratchet_violations(actual_counts: dict[str, int], baseline: dict[str, int]) -> list[str]:
    violations = []
    for module, actual in actual_counts.items():
        if actual > baseline.get(module, 0):
            violations.append(module)
    return sorted(violations)


# write-gate-exempt(issue=<N>): <reason>

_MARKER_PREFIX = "write-gate-exempt"
_MARKER_RE = re.compile(
    r"^\s*#\s*write-gate-exempt\(issue=(?P<issue>[^)]*)\)\s*:\s*(?P<reason>.*?)\s*$"
)


class _MarkerError(ValueError): ...


@dataclass(frozen=True)
class _ExemptionMarker:
    path: str
    lineno: int
    issue: int
    reason: str


def _parse_marker_comment(line: str, *, path: str, lineno: int) -> _ExemptionMarker | None:
    stripped = line.strip()
    if not stripped.startswith("#"):
        return None
    body = stripped[1:].strip()
    if not body.startswith(_MARKER_PREFIX):
        return None
    match = _MARKER_RE.match(line)
    if match is None:
        raise _MarkerError(
            f"{path}:{lineno}: malformed write-gate-exempt marker -- expected "
            f"'# write-gate-exempt(issue=<N>): <reason>', got {line.strip()!r}"
        )
    issue_text = match.group("issue").strip()
    reason = match.group("reason").strip()
    if not issue_text.isdigit():
        raise _MarkerError(
            f"{path}:{lineno}: write-gate-exempt marker issue ref must be a positive "
            f"integer (got {issue_text!r}): {line.strip()!r}"
        )
    if not reason:
        raise _MarkerError(
            f"{path}:{lineno}: write-gate-exempt marker is missing a reason: {line.strip()!r}"
        )
    return _ExemptionMarker(path=path, lineno=lineno, issue=int(issue_text), reason=reason)


def _scan_text_for_markers(
    text: str, *, path: str
) -> tuple[dict[int, _ExemptionMarker], list[str]]:
    module_markers: dict[int, _ExemptionMarker] = {}
    errors: list[str] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        try:
            marker = _parse_marker_comment(line, path=path, lineno=lineno)
        except _MarkerError as exc:
            errors.append(str(exc))
            continue
        if marker is not None:
            module_markers[lineno] = marker
    return module_markers, errors


def _scan_exemption_markers(
    root: Path,
) -> tuple[dict[str, dict[int, _ExemptionMarker]], list[str]]:
    markers: dict[str, dict[int, _ExemptionMarker]] = {}
    errors: list[str] = []
    for path in source_files(root):
        rel_path = path.relative_to(root).as_posix()
        text = source_text(path)
        module_markers, module_errors = _scan_text_for_markers(text, path=rel_path)
        errors.extend(module_errors)
        if module_markers:
            markers[rel_path] = module_markers
    return markers, errors


def _resolve_exemptions(
    sites: list[_RawPrimitiveSite],
    markers: dict[str, dict[int, _ExemptionMarker]],
) -> tuple[set[tuple[str, str, str, str, int]], set[tuple[str, int]]]:
    exempted_keys: set[tuple[str, str, str, str, int]] = set()
    matched: set[tuple[str, int]] = set()
    for site in sites:
        module_markers = markers.get(site.path)
        if not module_markers:
            continue
        marker = module_markers.get(site.lineno - 1)
        if marker is not None:
            exempted_keys.add(site.key)
            matched.add((site.path, marker.lineno))
    return exempted_keys, matched


def _stale_markers(
    markers: dict[str, dict[int, _ExemptionMarker]],
    matched: set[tuple[str, int]],
) -> list[_ExemptionMarker]:
    stale = [
        marker
        for module_markers in markers.values()
        for lineno, marker in module_markers.items()
        if (marker.path, lineno) not in matched
    ]
    return sorted(stale, key=lambda m: (m.path, m.lineno))


_RATCHET_BASELINE_DIR = Path(__file__).parent / "baselines" / "write_gate"


def _load_ratchet_baseline() -> dict[str, int]:
    try:
        return load_count_baseline(_RATCHET_BASELINE_DIR)
    except BaselineFormatError as exc:
        pytest.fail(
            f"write-gate ratchet baseline is missing or malformed at "
            f"{_RATCHET_BASELINE_DIR} (fail closed): {exc}"
        )


def _format_inventory(sites: list[_RawPrimitiveSite]) -> str:
    by_path: dict[str, list[_RawPrimitiveSite]] = {}
    for site in sites:
        by_path.setdefault(site.path, []).append(site)
    lines = [f"{len(sites)} unaccounted raw primitive call(s) across {len(by_path)} module(s):"]
    for path in sorted(by_path):
        module_sites = sorted(by_path[path], key=lambda s: s.lineno)
        lines.append(f"  {path} ({len(module_sites)}):")
        for site in module_sites:
            lines.append(f"    :{site.lineno} {site.scope}() -- {site.primitive}(...)")
    return "\n".join(lines)


def test_scanner_module_and_primitive_definitions_are_exempt() -> None:
    assert _is_exempt_module("write_gate.py")
    assert _is_exempt_module("state.py")
    assert _is_exempt_module("instrumentation.py")
    assert _is_exempt_module("labels.py")
    assert _is_exempt_module("process_utils.py")
    assert not _is_exempt_module("workflow.py")
    assert not _is_exempt_module("stalled_review_reap.py")


def test_scanner_detects_a_seeded_bare_primitive_call() -> None:
    source = textwrap.dedent(
        """
        def _do_something(state):
            state = append_event(state, "some_kind", {"x": 1})
            return state
        """
    )
    tree = ast.parse(source)
    sites = _scan_module_for_raw_primitive_calls(tree, "synthetic_fixture.py")

    assert len(sites) == 1, f"expected exactly one seeded violation, found: {sites}"
    (site,) = sites
    assert site.primitive == "append_event"
    assert site.scope == "_do_something"
    assert site.path == "synthetic_fixture.py"
    assert not site.in_predicate, "a function with no write_gate reference is never in-predicate"
    assert site.key == (
        "synthetic_fixture.py",
        "_do_something",
        "append_event",
        "append_event(state, 'some_kind', {'x': 1})",
        0,
    )


def test_scanner_detects_a_seeded_violation_nested_several_frames_deep() -> None:
    source = textwrap.dedent(
        """
        def _sweep(items, flag):
            for item in items:
                if flag:
                    with open("x") as _f:
                        save_state(path, {"item": item})
        """
    )
    tree = ast.parse(source)
    sites = _scan_module_for_raw_primitive_calls(tree, "synthetic_fixture.py")

    assert len(sites) == 1, f"nested seeded violation not detected: {sites}"
    assert sites[0].primitive == "save_state"
    assert sites[0].scope == "_sweep"


def test_scanner_assigns_distinct_occurrence_indices_to_identical_call_shapes() -> None:
    source = textwrap.dedent(
        """
        def _do_something(state):
            state = save_state(path, state)
            state["a"] = 1
            state = save_state(path, state)
            return state
        """
    )
    tree = ast.parse(source)
    sites = _scan_module_for_raw_primitive_calls(tree, "synthetic_fixture.py")

    assert len(sites) == 2, f"expected two distinct call sites, found: {sites}"
    assert sites[0].call_source == sites[1].call_source, (
        "test premise requires byte-identical call text between the two sites"
    )
    assert {s.occurrence for s in sites} == {0, 1}, (
        f"identical-shaped calls must get distinct occurrence indices, got: {sites}"
    )
    assert len({s.key for s in sites}) == 2, (
        f"identical-shaped calls collapsed onto the same key: {sites}"
    )


@pytest.mark.parametrize(
    "source,description",
    [
        pytest.param(
            'def m(self, state):\n    self.write_gate.append_event(state, "k", {})\n',
            "convention-a-bound-method",
            id="convention-a",
        ),
        pytest.param(
            "def f(state, write_gate):\n"
            "    write_gate = require_write_gate(write_gate)\n"
            '    write_gate.append_event(state, "k", {})\n',
            "convention-b-free-function",
            id="convention-b",
        ),
        pytest.param(
            'def m(self):\n    self.write_gate.transition(gh, labels, 1, "e")\n',
            "convention-a-transition",
            id="convention-a-transition",
        ),
        pytest.param(
            "def f(pid, write_gate):\n"
            "    write_gate = require_write_gate(write_gate)\n"
            "    write_gate.kill_process(pid)\n",
            "convention-b-kill-process",
            id="convention-b-kill-process",
        ),
    ],
)
def test_scanner_does_not_flag_gate_routed_calls(source: str, description: str) -> None:
    tree = ast.parse(source)
    sites = _scan_module_for_raw_primitive_calls(tree, "synthetic_fixture.py")
    assert sites == [], f"gate-routed call incorrectly flagged ({description}): {sites}"


def test_scanner_flags_mixed_usage_inside_a_write_gate_function_as_a_violation() -> None:
    source = textwrap.dedent(
        """
        class OrchestratorApp:
            def m(self, state):
                self.write_gate.append_event(state, "k", {})
                state = save_state(path, state)
                return state
        """
    )
    tree = ast.parse(source)
    sites = _scan_module_for_raw_primitive_calls(tree, "synthetic_fixture.py")

    assert len(sites) == 1, f"expected exactly the raw save_state call, found: {sites}"
    (site,) = sites
    assert site.primitive == "save_state"
    assert site.scope == "m"
    assert site.in_predicate, (
        "a raw call inside a function that also references self.write_gate "
        "must be classified in-predicate -- it is subject to the exclusive-use rule"
    )


def test_scanner_does_not_treat_write_gate_argument_forwarding_as_convention_a() -> None:
    source = textwrap.dedent(
        """
        class OrchestratorApp:
            def m(self, state):
                helper(state, write_gate=self.write_gate)
                state = save_state(path, state)
                return state
        """
    )
    tree = ast.parse(source)
    sites = _scan_module_for_raw_primitive_calls(tree, "synthetic_fixture.py")

    assert len(sites) == 1, f"expected exactly the raw save_state call, found: {sites}"
    (site,) = sites
    assert site.primitive == "save_state"
    assert site.scope == "m"
    assert not site.in_predicate, (
        "forwarding self.write_gate as an argument to another call is not Convention A "
        "usage -- the raw call must be ratchet-only, not swept into the zero-tolerance bucket"
    )


def test_scanner_marks_convention_b_function_in_predicate_even_before_reassignment() -> None:
    source = textwrap.dedent(
        """
        def f(state, write_gate):
            state = append_event(state, "k", {})
            write_gate = require_write_gate(write_gate)
            return state
        """
    )
    tree = ast.parse(source)
    sites = _scan_module_for_raw_primitive_calls(tree, "synthetic_fixture.py")

    assert len(sites) == 1
    assert sites[0].in_predicate, (
        "the write_gate parameter alone marks the whole function in-predicate, "
        "regardless of where inside the body the raw call textually appears"
    )


def test_scanner_does_not_launder_a_nested_closures_raw_call_into_the_parent_predicate() -> None:
    source = textwrap.dedent(
        """
        class OrchestratorApp:
            def m(self, items):
                self.write_gate.append_event({}, "k", {})

                def _inner(item):
                    return save_state(path, item)

                return [_inner(i) for i in items]
        """
    )
    tree = ast.parse(source)
    sites = _scan_module_for_raw_primitive_calls(tree, "synthetic_fixture.py")

    assert len(sites) == 1, f"expected exactly the nested raw save_state call: {sites}"
    (site,) = sites
    assert site.scope == "_inner", "the raw call must be attributed to the closure's own scope"
    assert not site.in_predicate, (
        "a closure that never itself references write_gate is out-of-predicate, "
        "even though its enclosing function uses write_gate"
    )


def test_scanner_recognizes_a_write_gate_referencing_closure_as_its_own_in_predicate_scope() -> (
    None
):
    source = textwrap.dedent(
        """
        def f(items, write_gate):
            write_gate = require_write_gate(write_gate)

            def _inner(item):
                write_gate.append_event({}, "k", {})
                return save_state(path, item)

            return [_inner(i) for i in items]
        """
    )
    tree = ast.parse(source)
    sites = _scan_module_for_raw_primitive_calls(tree, "synthetic_fixture.py")

    assert len(sites) == 1, f"expected exactly the raw save_state call inside _inner: {sites}"
    (site,) = sites
    assert site.scope == "_inner"
    assert site.in_predicate, (
        "a closure that itself references write_gate is in-predicate on its own terms"
    )


def test_scanner_detects_injectable_default_alias_call() -> None:
    source = textwrap.dedent(
        """
        def emit_preflight_refusal(state_path, check, *, log_event_fn=log_event):
            log_event_fn(state_path, "loop_refused_preflight", {"check": check.name})
        """
    )
    tree = ast.parse(source)
    sites = _scan_module_for_raw_primitive_calls(tree, "synthetic_fixture.py")

    assert len(sites) == 1, f"expected the alias call to be visible, found: {sites}"
    (site,) = sites
    assert site.primitive == "log_event", (
        "the alias call must be classified as the underlying primitive, not the alias name"
    )
    assert site.scope == "emit_preflight_refusal"
    assert site.call_source.startswith("log_event_fn("), (
        "call_source must be the actual call text (alias name), not the resolved primitive"
    )
    assert not site.in_predicate, (
        "a function whose only WriteGate-shaped reference is a primitive alias "
        "(not a write_gate param or self.write_gate call) is NOT in-predicate -- "
        "the alias is a raw primitive reference, not WriteGate usage"
    )


def test_scanner_detects_injectable_default_alias_keyword_only_param() -> None:
    source = textwrap.dedent(
        """
        def f(state, *, emit=append_event):
            state = emit(state, "k", {})
            return state
        """
    )
    tree = ast.parse(source)
    sites = _scan_module_for_raw_primitive_calls(tree, "synthetic_fixture.py")

    assert len(sites) == 1, f"kw-only alias not detected: {sites}"
    assert sites[0].primitive == "append_event"


def test_scanner_detects_injectable_default_alias_attribute_default() -> None:
    source = textwrap.dedent(
        """
        def f(state, fn=instrumentation.log_event):
            fn(state, "k", {})
        """
    )
    tree = ast.parse(source)
    sites = _scan_module_for_raw_primitive_calls(tree, "synthetic_fixture.py")

    assert len(sites) == 1, f"Attribute-default alias not detected: {sites}"
    assert sites[0].primitive == "log_event"


def test_scanner_detects_module_level_alias_call() -> None:
    source = textwrap.dedent(
        """
        _LOG = log_event

        def f(state_path):
            _LOG(state_path, "kind", {"x": 1})
        """
    )
    tree = ast.parse(source)
    sites = _scan_module_for_raw_primitive_calls(tree, "synthetic_fixture.py")

    assert len(sites) == 1, f"module-level alias call not detected: {sites}"
    (site,) = sites
    assert site.primitive == "log_event"
    assert site.scope == "f", "the call inside f() is attributed to f, not <module>"
    assert site.call_source.startswith("_LOG(")


def test_scanner_detects_module_level_alias_at_module_scope() -> None:
    source = textwrap.dedent(
        """
        _SAVE = save_state
        _SAVE(path, {"init": True})
        """
    )
    tree = ast.parse(source)
    sites = _scan_module_for_raw_primitive_calls(tree, "synthetic_fixture.py")

    assert len(sites) == 1, f"module-scope alias call not detected: {sites}"
    (site,) = sites
    assert site.primitive == "save_state"
    assert site.scope == "<module>"
    assert not site.in_predicate


def test_scanner_detects_module_level_alias_with_attribute_value() -> None:
    source = textwrap.dedent(
        """
        _LOG = instrumentation.log_event

        def f(state_path):
            _LOG(state_path, "kind", {})
        """
    )
    tree = ast.parse(source)
    sites = _scan_module_for_raw_primitive_calls(tree, "synthetic_fixture.py")

    assert len(sites) == 1, f"Attribute-value module alias not detected: {sites}"
    assert sites[0].primitive == "log_event"


def test_scanner_does_not_flag_a_non_primitive_default_alias() -> None:
    source = textwrap.dedent(
        """
        def f(msg, emit=print):
            emit(msg)
        """
    )
    tree = ast.parse(source)
    sites = _scan_module_for_raw_primitive_calls(tree, "synthetic_fixture.py")
    assert sites == [], f"non-primitive default alias incorrectly flagged: {sites}"


def test_scanner_does_not_flag_a_module_level_alias_to_non_primitive() -> None:
    source = textwrap.dedent(
        """
        _PRINT = print

        def f(msg):
            _PRINT(msg)
        """
    )
    tree = ast.parse(source)
    sites = _scan_module_for_raw_primitive_calls(tree, "synthetic_fixture.py")
    assert sites == [], f"non-primitive module alias incorrectly flagged: {sites}"


def test_scanner_param_alias_does_not_leak_into_nested_closure() -> None:
    source = textwrap.dedent(
        """
        def outer(state, emit=log_event):
            def inner(emit=print):
                emit(state, "k", {})
            return inner
        """
    )
    tree = ast.parse(source)
    sites = _scan_module_for_raw_primitive_calls(tree, "synthetic_fixture.py")
    assert sites == [], (
        f"parent param alias leaked into closure whose own param shadows it: {sites}"
    )


def test_scanner_module_alias_applies_inside_nested_closure() -> None:
    source = textwrap.dedent(
        """
        _LOG = log_event

        def outer():
            def inner(state_path):
                _LOG(state_path, "k", {})
            return inner
        """
    )
    tree = ast.parse(source)
    sites = _scan_module_for_raw_primitive_calls(tree, "synthetic_fixture.py")

    assert len(sites) == 1, f"module alias not detected inside nested closure: {sites}"
    (site,) = sites
    assert site.scope == "inner"
    assert site.primitive == "log_event"


def test_scanner_param_alias_shadows_module_alias() -> None:
    source = textwrap.dedent(
        """
        _FN = save_state

        def f(state, fn=append_event):
            state = fn(state, "k", {})
            return state
        """
    )
    tree = ast.parse(source)
    sites = _scan_module_for_raw_primitive_calls(tree, "synthetic_fixture.py")

    assert len(sites) == 1, f"param-alias-shadow not resolved: {sites}"
    assert sites[0].primitive == "append_event", (
        "the local param alias (append_event) must shadow the module alias (save_state)"
    )


def test_scanner_alias_call_in_predicate_function_is_in_predicate() -> None:
    source = textwrap.dedent(
        """
        def f(state, write_gate, emit=log_event):
            write_gate = require_write_gate(write_gate)
            write_gate.append_event(state, "k", {})
            emit(state, "other", {})
            return state
        """
    )
    tree = ast.parse(source)
    sites = _scan_module_for_raw_primitive_calls(tree, "synthetic_fixture.py")

    alias_sites = [s for s in sites if s.primitive == "log_event"]
    assert len(alias_sites) == 1, f"alias call not detected in predicate function: {sites}"
    assert alias_sites[0].in_predicate, (
        "an alias call inside a WriteGate-using function is in-predicate -- "
        "it is subject to the exclusive-use rule, not merely ratcheted"
    )


def test_scanner_assigns_distinct_occurrences_to_identical_alias_calls() -> None:
    source = textwrap.dedent(
        """
        def f(state, emit=append_event):
            state = emit(state, "k", {})
            state["a"] = 1
            state = emit(state, "k", {})
            return state
        """
    )
    tree = ast.parse(source)
    sites = _scan_module_for_raw_primitive_calls(tree, "synthetic_fixture.py")

    assert len(sites) == 2, f"expected two distinct alias call sites, found: {sites}"
    assert sites[0].call_source == sites[1].call_source
    assert {s.occurrence for s in sites} == {0, 1}
    assert len({s.key for s in sites}) == 2


@pytest.fixture(scope="module")
def _whole_tree_scan() -> tuple[
    list[_RawPrimitiveSite], dict[str, dict[int, _ExemptionMarker]], list[str]
]:
    markers, marker_errors = _scan_exemption_markers(_SRC_ROOT)
    sites = _scan_gated_mutator_layer(_SRC_ROOT)
    return sites, markers, marker_errors


def test_real_pr2_pr3_converted_sites_are_not_flagged(_whole_tree_scan) -> None:
    module_path = _SRC_ROOT / "stalled_review_reap.py"
    tree = parsed(module_path)
    sites = _scan_module_for_raw_primitive_calls(tree, "stalled_review_reap.py")

    scopes_found = {s.scope for s in sites}
    assert scopes_found <= {"_detect_and_handle_stalled_reviews"}, (
        f"unexpected raw call site outside the R4-marked scope "
        f"(R5 completion should have closed _append_sweep_events): {sites}"
    )
    _, markers, marker_errors = _whole_tree_scan
    assert not marker_errors, "malformed write-gate-exempt marker(s):\n" + "\n".join(marker_errors)
    exempted_keys, _ = _resolve_exemptions(sites, markers)
    non_exempted = [s for s in sites if s.key not in exempted_keys]
    assert non_exempted == [], (
        f"expected zero unaccounted raw sites in stalled_review_reap.py post-PR3, "
        f"found: {non_exempted}"
    )


def test_write_gate_allowlist_entries_are_not_stale(_whole_tree_scan) -> None:
    sites, markers, marker_errors = _whole_tree_scan
    assert not marker_errors, "malformed write-gate-exempt marker(s):\n" + "\n".join(marker_errors)

    _, matched = _resolve_exemptions(sites, markers)
    stale = _stale_markers(markers, matched)
    assert not stale, (
        "write-gate-exempt marker(s) do not match any real raw call site on the line "
        "directly below them -- remove the marker or move it to match the current source:\n"
        + "\n".join(f"  {m.path}:{m.lineno} (issue={m.issue}): {m.reason}" for m in stale)
    )


def test_write_gate_allowlist_staleness_check_detects_a_truly_dead_entry() -> None:
    source = textwrap.dedent(
        """
        def _do_something(state):
            # write-gate-exempt(issue=1837): no longer matches anything below
            return state
        """
    )
    tree = ast.parse(source)
    sites = _scan_module_for_raw_primitive_calls(tree, "synthetic_fixture.py")
    assert sites == [], "test premise: the fixture makes no raw primitive call at all"

    module_markers, errors = _scan_text_for_markers(source, path="synthetic_fixture.py")
    assert errors == []
    markers = {"synthetic_fixture.py": module_markers}
    _, matched = _resolve_exemptions(sites, markers)
    stale = _stale_markers(markers, matched)

    assert len(stale) == 1, f"expected exactly the seeded dead marker to be stale: {stale}"
    assert stale[0].issue == 1837


def test_marker_scanner_detects_a_seeded_exemption() -> None:
    source = textwrap.dedent(
        """
        def _do_something(state):
            # write-gate-exempt(issue=1837): condensed reason text
            state = append_event(state, "some_kind", {"x": 1})
            return state
        """
    )
    tree = ast.parse(source)
    sites = _scan_module_for_raw_primitive_calls(tree, "synthetic_fixture.py")
    module_markers, errors = _scan_text_for_markers(source, path="synthetic_fixture.py")
    assert errors == []
    markers = {"synthetic_fixture.py": module_markers}

    assert len(sites) == 1
    exempted_keys, matched = _resolve_exemptions(sites, markers)
    assert sites[0].key in exempted_keys
    assert matched == {("synthetic_fixture.py", sites[0].lineno - 1)}


def test_marker_scanner_requires_a_reason() -> None:
    with pytest.raises(_MarkerError, match="reason"):
        _parse_marker_comment(
            "    # write-gate-exempt(issue=1837):", path="synthetic_fixture.py", lineno=1
        )


def test_marker_scanner_requires_a_numeric_issue_ref() -> None:
    with pytest.raises(_MarkerError, match="issue ref"):
        _parse_marker_comment(
            "    # write-gate-exempt(issue=): some reason", path="synthetic_fixture.py", lineno=1
        )
    with pytest.raises(_MarkerError):
        _parse_marker_comment(
            "    # write-gate-exempt: missing parens entirely",
            path="synthetic_fixture.py",
            lineno=1,
        )


def test_marker_scanner_ignores_non_marker_comments() -> None:
    assert (
        _parse_marker_comment(
            "    # this write-gate change needs review", path="synthetic_fixture.py", lineno=1
        )
        is None
    )
    assert (
        _parse_marker_comment(
            "    state = 1  # write-gate-exempt(issue=1): not a standalone comment line",
            path="synthetic_fixture.py",
            lineno=1,
        )
        is None
    )


def test_marker_scanner_exempts_only_the_occurrence_directly_below_it() -> None:
    source = textwrap.dedent(
        """
        def _do_something(state):
            # write-gate-exempt(issue=1837): first call is fine
            state = save_state(path, state)
            state["a"] = 1
            state = save_state(path, state)
            return state
        """
    )
    tree = ast.parse(source)
    sites = _scan_module_for_raw_primitive_calls(tree, "synthetic_fixture.py")
    module_markers, errors = _scan_text_for_markers(source, path="synthetic_fixture.py")
    assert errors == []
    markers = {"synthetic_fixture.py": module_markers}

    assert len(sites) == 2
    exempted_keys, _ = _resolve_exemptions(sites, markers)
    exempted = [s for s in sites if s.key in exempted_keys]
    unaccounted = [s for s in sites if s.key not in exempted_keys]
    assert len(exempted) == 1
    assert len(unaccounted) == 1
    assert exempted[0].occurrence != unaccounted[0].occurrence


def test_ratchet_passes_when_module_count_holds_or_shrinks() -> None:
    baseline = {"workflow.py": 5, "reconcile.py": 3}
    holds = {"workflow.py": 5, "reconcile.py": 3}
    shrinks = {"workflow.py": 4, "reconcile.py": 0}

    assert _ratchet_violations(holds, baseline) == []
    assert _ratchet_violations(shrinks, baseline) == []


def test_ratchet_fails_when_module_count_increases() -> None:
    baseline = {"workflow.py": 5, "reconcile.py": 3}
    one_regressed = {"workflow.py": 6, "reconcile.py": 3}

    assert _ratchet_violations(one_regressed, baseline) == ["workflow.py"]


def test_ratchet_treats_a_brand_new_module_as_baseline_zero() -> None:
    baseline: dict[str, int] = {}
    actual = {"brand_new_module.py": 1}

    assert _ratchet_violations(actual, baseline) == ["brand_new_module.py"]


def test_write_gate_no_unaccounted_raw_primitive_calls(_whole_tree_scan) -> None:
    sites, markers, marker_errors = _whole_tree_scan
    assert not marker_errors, "malformed write-gate-exempt marker(s):\n" + "\n".join(marker_errors)
    exempted_keys, _ = _resolve_exemptions(sites, markers)

    in_predicate_unaccounted = [
        site for site in sites if site.in_predicate and site.key not in exempted_keys
    ]
    assert not in_predicate_unaccounted, (
        "Raw (un-gated) call(s) to a WriteGate primitive found inside a function that "
        "itself uses WriteGate (issue #1264 R9's exclusive-use predicate). Route through "
        "self.write_gate.<method>(...) (Convention A) or an explicit write_gate: WriteGate "
        "parameter validated by require_write_gate() (Convention B), or add a "
        "`# write-gate-exempt(issue=<N>): <reason>` marker on the line directly above the "
        "call if this site is deliberately raw by design:\n"
        + _format_inventory(in_predicate_unaccounted)
    )

    out_of_predicate_counts: dict[str, int] = {}
    for site in sites:
        if site.in_predicate or site.key in exempted_keys:
            continue
        out_of_predicate_counts[site.path] = out_of_predicate_counts.get(site.path, 0) + 1

    ratchet_baseline = _load_ratchet_baseline()
    regressed = _ratchet_violations(out_of_predicate_counts, ratchet_baseline)
    assert not regressed, (
        "Raw primitive call count increased in module(s) outside issue #1264's wave scope "
        "(R9's per-module shrink-only ratchet). A NEW raw write appeared in territory this "
        "wave does not convert -- either route it through WriteGate, or if it is genuinely "
        "out of scope, this ratchet is the wrong place to relax; file/expand the owning "
        "follow-up issue instead:\n"
        + "\n".join(
            f"  {module}: baseline={ratchet_baseline.get(module, 0)} "
            f"actual={out_of_predicate_counts[module]}"
            for module in regressed
        )
    )

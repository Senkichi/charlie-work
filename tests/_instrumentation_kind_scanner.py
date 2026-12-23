from __future__ import annotations

import ast
import inspect
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from charlie_work.instrumentation import _LEVEL_BY_KIND
from charlie_work.instrumentation import log_event as _instrumentation_log_event
from charlie_work.state import append_event as _state_append_event
from charlie_work.workflow import OrchestratorApp
from charlie_work.write_gate import WriteGate
from _instrumentation_kind_scopes import (
    LazyScopeAssignments,
    LocalAssignments,
    _collect_local_assignments,
)
from _src_ast import parsed, source_files, source_text


_EMIT_FUNCS = {"log_event", "append_event", "_record_event", "record_event"}

_WRAPPER_FUNCS = {"_route_to_rework", "_local_gate_event"}

_EMIT_NAMES = _EMIT_FUNCS | _WRAPPER_FUNCS

_VALID_LEVELS = {"info", "warning", "error"}


def _collect_param_names(node: ast.FunctionDef | ast.AsyncFunctionDef) -> frozenset[str]:
    args = node.args
    names = [a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)]
    if args.vararg is not None:
        names.append(args.vararg.arg)
    if args.kwarg is not None:
        names.append(args.kwarg.arg)
    return frozenset(names)


def _resolve_literal(
    node: ast.expr,
    local_assigns: LocalAssignments,
    module_constants: dict[str, set[str]],
    local_params: frozenset[str] = frozenset(),
) -> set[str] | None:
    if isinstance(node, ast.Constant):
        if isinstance(node.value, str):
            return {node.value}
        return None
    if isinstance(node, ast.IfExp):
        body = _resolve_literal(node.body, local_assigns, module_constants, local_params)
        orelse = _resolve_literal(node.orelse, local_assigns, module_constants, local_params)
        if body is None or orelse is None:
            return None
        return body | orelse
    if isinstance(node, ast.JoinedStr):
        parts: list[set[str]] = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append({value.value})
                continue
            if (
                isinstance(value, ast.FormattedValue)
                and value.format_spec is None
                and value.conversion in (-1, ord("s"))
            ):
                resolved = _resolve_literal(
                    value.value, local_assigns, module_constants, local_params
                )
                if resolved is not None:
                    parts.append(resolved)
                    continue
            return None
        combined = {""}
        for part in parts:
            combined = {prefix + suffix for prefix in combined for suffix in part}
        return combined or None
    if isinstance(node, ast.Name):
        if node.id in local_params:
            return None
        if node.id in local_assigns:
            values: set[str] = set()
            for value_node in local_assigns[node.id]:
                resolved = _resolve_literal(
                    value_node, local_assigns, module_constants, local_params
                )
                if resolved is None:
                    return None
                values |= resolved
            return values or None
        if node.id in module_constants:
            return module_constants[node.id] or None
        return None
    return None


@dataclass(frozen=True)
class _UnresolvedKindSite:
    path: str
    scope: str
    source: str
    lineno: int = 0
    reason: str = ""

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.path, self.scope, self.source)


def _emit_func_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name) and node.func.id in _EMIT_NAMES:
        return node.func.id
    if isinstance(node.func, ast.Attribute) and node.func.attr in _EMIT_NAMES:
        return node.func.attr
    return None


def _has_explicit_level(
    node: ast.Call,
    local_assigns: LocalAssignments,
    module_constants: dict[str, set[str]],
    local_params: frozenset[str],
) -> bool:
    for kw in node.keywords:
        if kw.arg != "level":
            continue
        resolved = _resolve_literal(kw.value, local_assigns, module_constants, local_params)
        if resolved is not None and resolved.issubset(_VALID_LEVELS):
            return True
    return False


_EMIT_CALLEES: dict[str, Callable[..., Any]] = {
    "log_event": _instrumentation_log_event,
    "append_event": _state_append_event,
    "_record_event": OrchestratorApp._record_event,
    "_route_to_rework": OrchestratorApp._route_to_rework,
    "_local_gate_event": OrchestratorApp._local_gate_event,
}

_KIND_PARAMS = {name: "kind" for name in _EMIT_FUNCS | _WRAPPER_FUNCS} | {
    "_route_to_rework": "event_kind"
}


def _is_write_gate_receiver(expr: ast.expr) -> bool:
    if isinstance(expr, ast.Name):
        return expr.id in {"write_gate", "WriteGate"}
    return isinstance(expr, ast.Attribute) and expr.attr == "write_gate"


def _emit_callee(node: ast.Call, func_name: str) -> Callable[..., Any] | None:
    func = node.func
    if isinstance(func, ast.Attribute) and _is_write_gate_receiver(func.value):
        return getattr(WriteGate, func_name, None)
    return _EMIT_CALLEES.get(func_name)


def _kind_param_index(func: Callable[..., Any], param: str) -> int | None:
    try:
        parameters = inspect.signature(func).parameters.values()
    except (TypeError, ValueError):
        return None
    positional = [
        p.name
        for p in parameters
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if positional and positional[0] == "self":
        positional.pop(0)
    try:
        return positional.index(param)
    except ValueError:
        return None


def _emit_kind_arg(node: ast.Call, func_name: str) -> ast.expr | None:
    param = _KIND_PARAMS[func_name]
    callee = _emit_callee(node, func_name)
    if callee is not None:
        index = _kind_param_index(callee, param)
        if index is not None and len(node.args) > index:
            return node.args[index]
    for kw in node.keywords:
        if kw.arg == param:
            return kw.value
    return None


def _record_kind_site(
    kind_node: ast.expr | None,
    call_node: ast.Call,
    module_constants: dict[str, set[str]],
    local_assigns: LocalAssignments,
    local_params: frozenset[str],
    scope_name: str,
    rel_path: str,
    used: set[str],
    unresolved: list[_UnresolvedKindSite],
) -> None:
    if kind_node is None:
        unresolved.append(
            _UnresolvedKindSite(
                path=rel_path,
                scope=scope_name,
                source="<no kind argument located>",
                lineno=call_node.lineno,
            )
        )
        return
    resolved = _resolve_literal(kind_node, local_assigns, module_constants, local_params)
    if resolved is not None:
        used.update(resolved)
        return
    unresolved.append(
        _UnresolvedKindSite(
            path=rel_path,
            scope=scope_name,
            source=ast.unparse(kind_node),
            lineno=call_node.lineno,
        )
    )


def _scan_node(
    node: ast.AST,
    module_constants: dict[str, set[str]],
    local_assigns: LocalAssignments,
    local_params: frozenset[str],
    scope_name: str,
    rel_path: str,
    used: set[str],
    unresolved: list[_UnresolvedKindSite],
) -> None:
    if isinstance(node, ast.Call):
        func_name = _emit_func_name(node)
        if func_name is not None and not _has_explicit_level(
            node, local_assigns, module_constants, local_params
        ):
            kind_node = _emit_kind_arg(node, func_name)
            _record_kind_site(
                kind_node,
                node,
                module_constants,
                local_assigns,
                local_params,
                scope_name,
                rel_path,
                used,
                unresolved,
            )

    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        scoped_assigns = LazyScopeAssignments(node)
        scoped_params = _collect_param_names(node)
        for child in ast.iter_child_nodes(node):
            _scan_node(
                child,
                module_constants,
                scoped_assigns,
                scoped_params,
                node.name,
                rel_path,
                used,
                unresolved,
            )
        return

    for child in ast.iter_child_nodes(node):
        _scan_node(
            child,
            module_constants,
            local_assigns,
            local_params,
            scope_name,
            rel_path,
            used,
            unresolved,
        )


def _scan_tree(tree: ast.Module, rel_path: str) -> tuple[set[str], list[_UnresolvedKindSite]]:
    used: set[str] = set()
    unresolved: list[_UnresolvedKindSite] = []
    module_local = _collect_local_assignments(tree)
    module_constants: dict[str, set[str]] = {}
    for name, value_nodes in module_local.items():
        parts: list[set[str]] = []
        for value_node in value_nodes:
            part = _resolve_literal(value_node, module_local, {}, frozenset())
            if part is None:
                parts = []
                break
            parts.append(part)
        if parts:
            module_constants[name] = set().union(*parts)
    _scan_node(
        tree, module_constants, module_local, frozenset(), "<module>", rel_path, used, unresolved
    )
    return used, unresolved


def _scan_event_kinds(root: Path) -> tuple[set[str], list[_UnresolvedKindSite]]:
    used: set[str] = set()
    unresolved: list[_UnresolvedKindSite] = []
    for path in source_files(root):
        text = source_text(path)
        if not any(name in text for name in _EMIT_NAMES):
            continue
        try:
            tree = parsed(path)
        except SyntaxError:
            continue
        file_used, file_unresolved = _scan_tree(tree, path.relative_to(root).as_posix())
        used |= file_used
        unresolved.extend(file_unresolved)
    return used, unresolved


def _known_level(kind: str) -> bool:
    if kind in _LEVEL_BY_KIND:
        return True
    if kind.endswith("_sweep") and kind[: -len("_sweep")] in _LEVEL_BY_KIND:
        return True
    return False


_ALLOWED_UNRESOLVED_KIND_SITES: tuple[_UnresolvedKindSite, ...] = (
    _UnresolvedKindSite(
        path="state.py",
        scope="append_event",
        source="kind",
        reason=(
            "append_event forwards its own `kind` parameter to log_event. "
            "The literal is chosen at each call site, and append_event is "
            "itself in _EMIT_FUNCS, so every call site is already scanned -- "
            "this is the same site observed from inside the callee."
        ),
    ),
    _UnresolvedKindSite(
        path="dead_worker_sweep/apply_commits.py",
        scope="_emit_under_lock",
        source="commit.kind",
        reason=(
            "The sweep apply shell forwards the ``Emit`` commit's kind to "
            "append_event. The literal is chosen where decide*.py builds the "
            "commit, and tests/test_dws_event_kinds.py verifies every one of "
            "those literals (and that the level-less ones are registered)."
        ),
    ),
    _UnresolvedKindSite(
        path="dead_worker_sweep/apply_requests_lock.py",
        scope="guarded_update",
        source="kind",
        reason=(
            "The sweep apply shell forwards the ``GuardedUpdate.event`` kind to "
            "append_event inside the write's lock window (#2113). The literal is "
            "chosen in decide_post.py, and tests/test_dws_event_kinds.py scans "
            "every ``event=(kind, ...)`` literal there."
        ),
    ),
    _UnresolvedKindSite(
        path="dead_worker_sweep/apply_stalled.py",
        scope="_state_txn",
        source="commit.event_kind",
        reason=(
            "The stalled-sweep apply shell forwards the ``StateTxn`` commit's "
            "event_kind to append_event. The literal is chosen in "
            "decide_stalled.py, verified by tests/test_dws_event_kinds.py."
        ),
    ),
    _UnresolvedKindSite(
        path="orchestration/helpers_merge_outcomes.py",
        scope="_record_event",
        source="kind",
        reason=(
            "OrchestratorApp._record_event forwards its own `kind` parameter "
            "to append_event. Same pass-through as append_event/log_event; "
            "every self._record_event(...) call site is scanned. "
            "Moved out of workflow.py to charlie_work.orchestration."
            "helpers_merge_outcomes by leaf L02 b3 (#1633); the allow-list "
            "path follows the member (design 4.1), scope/source/reason unchanged."
        ),
    ),
    _UnresolvedKindSite(
        path="orchestration/state_rework_routing.py",
        scope="_route_to_rework",
        source="event_kind",
        reason=(
            "_route_to_rework forwards its own `event_kind` parameter to "
            "self._record_event. Every self._route_to_rework(...) call site "
            "is scanned (it is in _WRAPPER_FUNCS, 5th positional argument). "
            "Moved out of workflow.py to charlie_work.orchestration."
            "state_rework_routing by leaf L01 b1 (#1632); the allow-list key "
            "follows the member to its new module -- scope/source/reason "
            "unchanged."
        ),
    ),
    _UnresolvedKindSite(
        path="orchestration/local_merge_gate.py",
        scope="_local_gate_event",
        source="kind",
        reason=(
            "_local_gate_event forwards its own `kind` parameter to "
            "self._record_event. Every self._local_gate_event(...) call site "
            "is scanned because the wrapper is in _WRAPPER_FUNCS, kind at "
            "slot 0, and a call site with a literal `level=` is "
            "self-classifying."
        ),
    ),
    _UnresolvedKindSite(
        path="orchestration/local_merge_gate.py",
        scope="_local_gate_update",
        source="kind",
        reason=(
            "_local_gate_update forwards the `kind` unpacked from its "
            "`event` tuple parameter to self._record_event. The kind arrives "
            "inside the `event` tuple argument, so the wrapper cannot join "
            "_WRAPPER_FUNCS and its call sites are not scanned; the literal "
            "kinds used there today are registered, and nothing but review "
            "keeps them so."
        ),
    ),
    _UnresolvedKindSite(
        path="stalled_review_reap.py",
        scope="_append_sweep_events",
        source="kind",
        reason=(
            "kind is the loop variable over sweep_events, a list built by "
            'many `sweep_events.append(("literal_kind", payload))` call '
            "sites elsewhere in this file. Those literals are independently "
            "verified by test_sweep_event_append_kinds_are_registered."
        ),
    ),
    _UnresolvedKindSite(
        path="stalled_review_reap.py",
        scope="_append_sweep_events",
        source="f'{kind}_sweep'",
        reason="Same `kind` loop variable as above, with the `_sweep` suffix appended.",
    ),
    _UnresolvedKindSite(
        path="supervise.py",
        scope="_log_self_deploy_outcome",
        source="_self_deploy_event_kind(result)",
        reason=(
            "_self_deploy_event_kind(result) returns one of "
            "self_deploy_{failed,succeeded,skipped}; every branch is "
            "verified by test_self_deploy_event_kind_only_returns_registered_kinds."
        ),
    ),
    _UnresolvedKindSite(
        path="write_gate.py",
        scope="append_event",
        source="kind",
        reason=(
            "WriteGate.append_event forwards its own `kind` parameter to "
            "state.append_event. Same pass-through as the existing "
            "state.py/append_event entry above; the literal is chosen at "
            "each call site, and every self.write_gate.append_event(...) "
            "call site is scanned there."
        ),
    ),
    _UnresolvedKindSite(
        path="write_gate.py",
        scope="record_event",
        source="kind",
        reason=(
            "WriteGate.record_event forwards its own `kind` parameter to "
            "state.append_event, mirroring OrchestratorApp._record_event's "
            "own forwarding shape (see the workflow.py/_record_event entry "
            "above). Every self.write_gate.record_event(...) call site is "
            "scanned there; `record_event` is itself in _EMIT_FUNCS so no "
            "coverage gap opens once a call site migrates onto it."
        ),
    ),
    _UnresolvedKindSite(
        path="write_gate.py",
        scope="log_event",
        source="kind",
        reason=(
            "WriteGate.log_event forwards its own `kind` parameter to "
            "instrumentation.log_event. The literal is chosen at each call "
            "site, and every self.write_gate.log_event(...) call site is "
            "scanned there."
        ),
    ),
    _UnresolvedKindSite(
        path="dead_worker_sweep/effects_pr.py",
        scope="_attempt_salvage",
        source="salvage_skip_event_kind(skip_reason)",
        reason=(
            "Issue #1241: salvage_skip_event_kind maps skip_reason to one of "
            "two registered literals (salvage_skipped_already_landed for the "
            "#1221 reasons, salvage_skipped_superseded for the new "
            "commits_reachable reason), both in _LEVEL_BY_KIND. The mapping "
            "is verified by test_salvage_skip_event_kind_only_returns_registered_kinds "
            "in tests/test_salvage_superseded_1241.py."
        ),
    ),
    _UnresolvedKindSite(
        path="reconcile_salvage.py",
        scope="apply_unpublished_work_salvage",
        source="salvage_skip_event_kind(skip_reason)",
        reason=(
            "Issue #1241: same salvage_skip_event_kind mapping as the "
            "dead_worker_sweep/effects_pr.py/_attempt_salvage entry above -- the reconcile "
            "salvage lane and the workflow salvage lane share the single "
            "enforcement point in salvage_superseded.py. Both target literals "
            "are in _LEVEL_BY_KIND and verified by "
            "test_salvage_skip_event_kind_only_returns_registered_kinds. "
            "Issue #2226: the site moved verbatim from "
            "reconcile.py/apply_fixes into reconcile_salvage.py when the "
            "salvage lane was extracted for the file-size ratchet."
        ),
    ),
    _UnresolvedKindSite(
        path="foreman/limits.py",
        scope="_emit",
        source="kind",
        reason=(
            "foreman.limits._emit forwards its own `kind` parameter to "
            "log_event. Every _emit call site in limits.py passes one of "
            "the module's EVENT_* literals, each registered under "
            "event_levels/ (issue #3123; same pass-through shape as "
            "append_event above)."
        ),
    ),
)


def _scan_sweep_append_kinds(root: Path) -> tuple[set[str], list[str]]:
    found: set[str] = set()
    unresolved: list[str] = []
    for path in source_files(root):
        if "sweep_events" not in source_text(path):
            continue
        tree = parsed(path)
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "append"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "sweep_events"
            ):
                continue
            if not node.args:
                continue
            arg = node.args[0]
            if isinstance(arg, ast.Tuple) and arg.elts:
                resolved = _resolve_literal(arg.elts[0], {}, {})
                if resolved is None:
                    unresolved.append(
                        f"{path.relative_to(root).as_posix()}:{node.lineno}: "
                        f"{ast.unparse(arg.elts[0])}"
                    )
                    continue
                found |= resolved
    return found, unresolved


def _call_node_for(source: str) -> tuple[ast.Call, dict[str, list[ast.expr]], frozenset[str]]:
    tree = ast.parse(source)
    func = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef))
    call = next(
        n for n in ast.walk(func) if isinstance(n, ast.Call) and _emit_func_name(n) == "log_event"
    )
    return call, _collect_local_assignments(func), _collect_param_names(func)

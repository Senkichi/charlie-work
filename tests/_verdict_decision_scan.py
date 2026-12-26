from __future__ import annotations

import ast
import unicodedata

_PROVENANCE_WRITER_EXEMPT_FUNCTIONS = frozenset({"merge_authorize"})


_RECORD_REVIEW_ATTRS = ("record_review", "record_local_review")


def _nfkc_text(text: str) -> str:
    return unicodedata.normalize("NFKC", text)


def _may_call_record_review(text: str) -> bool:
    return any(attr in _nfkc_text(text) for attr in _RECORD_REVIEW_ATTRS)


def _may_write_review_decision(text: str) -> bool:
    return "record_decision" in _nfkc_text(text)


def _build_parent_map(tree: ast.AST) -> dict[int, ast.AST]:
    parents: dict[int, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[id(child)] = node
    return parents


def _enclosing_function(node: ast.AST, parents: dict[int, ast.AST]) -> ast.AST | None:
    current = parents.get(id(node))
    while current is not None:
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return current
        current = parents.get(id(current))
    return None


def _dict_var_has_key(func_node: ast.AST, var_name: str, key: str) -> bool:
    for node in ast.walk(func_node):
        if isinstance(node, ast.AnnAssign):
            if (
                isinstance(node.target, ast.Name)
                and node.target.id == var_name
                and isinstance(node.value, ast.Dict)
                and any(isinstance(k, ast.Constant) and k.value == key for k in node.value.keys)
            ):
                return True
            continue
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if (
                isinstance(target, ast.Name)
                and target.id == var_name
                and isinstance(node.value, ast.Dict)
                and any(isinstance(k, ast.Constant) and k.value == key for k in node.value.keys)
            ):
                return True
            if (
                isinstance(target, ast.Subscript)
                and isinstance(target.value, ast.Name)
                and target.value.id == var_name
                and isinstance(target.slice, ast.Constant)
                and target.slice.value == key
            ):
                return True
    return False


def _write_site_supplies_provenance(call_node: ast.Call, func_node: ast.AST) -> bool:
    if len(call_node.args) < 2:
        return False
    value_arg = call_node.args[1]
    if isinstance(value_arg, ast.Dict):
        return any(
            isinstance(k, ast.Constant) and k.value == "verdict_provenance" for k in value_arg.keys
        )
    if isinstance(value_arg, ast.Name):
        return _dict_var_has_key(func_node, value_arg.id, "verdict_provenance")
    return False


def _review_decision_write_sites(
    tree: ast.AST,
) -> tuple[list[tuple[str, ast.Call, ast.AST]], list[tuple[str, ast.Call, ast.AST]]]:
    parents = _build_parent_map(tree)
    checked: list[tuple[str, ast.Call, ast.AST]] = []
    exempted: list[tuple[str, ast.Call, ast.AST]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or len(node.args) < 2:
            continue
        func = node.func
        is_record_decision = (isinstance(func, ast.Name) and func.id == "record_decision") or (
            isinstance(func, ast.Attribute) and func.attr == "record_decision"
        )
        if not is_record_decision:
            continue
        func_node = _enclosing_function(node, parents)
        if func_node is None:
            continue
        if func_node.name in _PROVENANCE_WRITER_EXEMPT_FUNCTIONS:
            exempted.append((func_node.name, node, func_node))
        else:
            checked.append((func_node.name, node, func_node))
    return checked, exempted

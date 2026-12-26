from __future__ import annotations

import ast
from pathlib import Path


def _scan_field_list_for_inline_literals(
    list_items: list[ast.AST], py_file: Path
) -> list[tuple[str, int, str]]:
    violations: list[tuple[str, int, str]] = []
    for i, item in enumerate(list_items):
        if isinstance(item, ast.Constant) and isinstance(item.value, str):
            if item.value == "--json" and i + 1 < len(list_items):
                next_item = list_items[i + 1]
                if isinstance(next_item, ast.Constant) and isinstance(next_item.value, str):
                    violations.append((str(py_file), next_item.lineno, next_item.value))
                elif isinstance(next_item, ast.JoinedStr):
                    violations.append((str(py_file), next_item.lineno, "f-string field list"))
    return violations


def _find_gh_field_list_violations(tree: ast.AST, py_file: Path) -> list[tuple[str, int, str]]:
    violations: list[tuple[str, int, str]] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        if node.func.attr != "run":
            continue
        args = node.args
        for i, arg in enumerate(args):
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                if arg.value == "--json" and i + 1 < len(args):
                    next_arg = args[i + 1]
                    if isinstance(next_arg, ast.Constant) and isinstance(next_arg.value, str):
                        violations.append((str(py_file), next_arg.lineno, next_arg.value))
                    elif isinstance(next_arg, ast.JoinedStr):
                        violations.append((str(py_file), next_arg.lineno, "f-string field list"))
        for keyword in node.keywords:
            if keyword.arg in ("args",) and isinstance(keyword.value, ast.List):
                violations.extend(
                    _scan_field_list_for_inline_literals(keyword.value.elts, py_file)
                )
        if args and isinstance(args[0], ast.List):
            violations.extend(_scan_field_list_for_inline_literals(args[0].elts, py_file))
    return violations

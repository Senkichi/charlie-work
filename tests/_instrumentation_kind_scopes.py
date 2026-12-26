from __future__ import annotations

import ast


def _is_scope_boundary(node: ast.AST) -> bool:
    return isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef))


def _collect_local_assignments(scope: ast.AST) -> dict[str, list[ast.expr]]:
    assigns: dict[str, list[ast.expr]] = {}

    def walk(node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            if _is_scope_boundary(child):
                continue
            if isinstance(child, ast.Assign):
                for target in child.targets:
                    if isinstance(target, ast.Name):
                        assigns.setdefault(target.id, []).append(child.value)
            walk(child)

    walk(scope)
    return assigns


class LazyScopeAssignments:
    def __init__(self, scope: ast.AST) -> None:
        self._scope = scope
        self._assigns: dict[str, list[ast.expr]] | None = None

    def _materialize(self) -> dict[str, list[ast.expr]]:
        if self._assigns is None:
            self._assigns = _collect_local_assignments(self._scope)
        return self._assigns

    def __contains__(self, name: object) -> bool:
        return name in self._materialize()

    def __getitem__(self, name: str) -> list[ast.expr]:
        return self._materialize()[name]


LocalAssignments = dict[str, list[ast.expr]] | LazyScopeAssignments

from __future__ import annotations

import ast
from pathlib import Path

from _src_ast import parsed, source_files, source_text

import charlie_work
from charlie_work.config import DETERMINISTIC_ESCALATION_FAILURE_KINDS


class _SourceIndex:
    def __init__(self) -> None:
        pkg_dir = Path(charlie_work.__file__).resolve().parent
        self._paths = source_files(pkg_dir)
        self._module_calls: dict[Path, dict[str | None, list[ast.Call]]] = {}
        self._trees: dict[Path, ast.Module] = {}
        self._texts: dict[Path, str] = {}
        self.assigns: dict[int, dict[str, list[ast.expr]]] = {}
        self.params: dict[int, tuple[list[str], dict[str, ast.expr]]] = {}
        self.parent_scope: dict[int, ast.Module] = {}
        self._parents: dict[int, dict[int, ast.AST]] = {}
        self._call_scope: dict[int, ast.AST] = {}
        self._top_level_defs_cache: dict[str, list[tuple[ast.Module, ast.AST]]] = {}

    def call_sites(self, name: str) -> list[tuple[ast.Module, ast.Call]]:
        out: list[tuple[ast.Module, ast.Call]] = []
        for path in self._paths:
            index = self._module_calls.get(path)
            if index is None:
                text = self._texts.get(path)
                if text is None:
                    text = self._texts[path] = source_text(path)
                if name not in text:
                    continue
                tree = self._trees.setdefault(path, parsed(path))
                index = {}
                for node in ast.walk(tree):
                    if isinstance(node, ast.Call):
                        index.setdefault(_callee_name(node), []).append(node)
                self._module_calls[path] = index
            for call in index.get(name, ()):
                out.append((self._trees[path], call))
        return out

    def scope_of(self, call: ast.Call, tree: ast.Module) -> ast.AST:
        scope = self._call_scope.get(id(call))
        if scope is not None:
            return scope
        parents = self._parents.get(id(tree))
        if parents is None:
            parents = {}
            for parent in ast.walk(tree):
                for child in ast.iter_child_nodes(parent):
                    parents[id(child)] = parent
            self._parents[id(tree)] = parents
        scope = tree
        node: ast.AST = call
        while True:
            parent = parents.get(id(node))
            if parent is None:
                break
            if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
                scope = parent
                break
            node = parent
        if not isinstance(scope, ast.Module):
            self.parent_scope[id(scope)] = tree
        self._call_scope[id(call)] = scope
        return scope

    def _scope_assigns(self, scope: ast.AST) -> dict[str, list[ast.expr]]:
        assigns = self.assigns.get(id(scope))
        if assigns is None:
            assigns = (
                self._module_assigns(scope)
                if isinstance(scope, ast.Module)
                else self._func_assigns(scope)
            )
            self.assigns[id(scope)] = assigns
        return assigns

    @staticmethod
    def _module_assigns(tree: ast.Module) -> dict[str, list[ast.expr]]:
        assigns: dict[str, list[ast.expr]] = {}
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        assigns.setdefault(target.id, []).append(node.value)
            elif (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and node.value is not None
            ):
                assigns.setdefault(node.target.id, []).append(node.value)
        return assigns

    @staticmethod
    def _func_assigns(func: ast.AST) -> dict[str, list[ast.expr]]:
        assigns: dict[str, list[ast.expr]] = {}

        def visit(node: ast.AST) -> None:
            for child in ast.iter_child_nodes(node):
                if isinstance(
                    child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
                ):
                    continue
                if isinstance(child, ast.Assign):
                    for target in child.targets:
                        if isinstance(target, ast.Name):
                            assigns.setdefault(target.id, []).append(child.value)
                elif (
                    isinstance(child, ast.AnnAssign)
                    and isinstance(child.target, ast.Name)
                    and child.value is not None
                ):
                    assigns.setdefault(child.target.id, []).append(child.value)
                elif isinstance(child, (ast.For, ast.AsyncFor)) and isinstance(
                    child.target, ast.Name
                ):
                    assigns.setdefault(child.target.id, []).append(child.iter)
                elif isinstance(child, (ast.With, ast.AsyncWith)):
                    for item in child.items:
                        if isinstance(item.optional_vars, ast.Name):
                            assigns.setdefault(item.optional_vars.id, []).append(item.context_expr)
                visit(child)

        visit(func)
        return assigns

    def _params_of(self, func: ast.AST) -> tuple[list[str], dict[str, ast.expr]]:
        cached = self.params.get(id(func))
        if cached is not None:
            return cached
        if isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = func.args
            names = [p.arg for p in (*args.posonlyargs, *args.args, *args.kwonlyargs)]
            defaults: dict[str, ast.expr] = {}
            positional = list(args.posonlyargs) + list(args.args)
            for param, default in zip(
                positional[len(positional) - len(args.defaults) :], args.defaults
            ):
                defaults[param.arg] = default
            for param, default in zip(args.kwonlyargs, args.kw_defaults):
                if default is not None:
                    defaults[param.arg] = default
            cached = (names, defaults)
        else:
            cached = ([], {})
        self.params[id(func)] = cached
        return cached

    def _top_level_defs(self, name: str) -> list[tuple[ast.Module, ast.AST]]:
        cached = self._top_level_defs_cache.get(name)
        if cached is not None:
            return cached
        matches: list[tuple[ast.Module, ast.AST]] = []
        for path in self._paths:
            text = self._texts.get(path)
            if text is None:
                text = self._texts[path] = source_text(path)
            if name not in text:
                continue
            tree = self._trees.setdefault(path, parsed(path))
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
                    self.parent_scope[id(node)] = tree
                    matches.append((tree, node))
        self._top_level_defs_cache[name] = matches
        return matches

    @staticmethod
    def _return_exprs(func: ast.AST) -> list[ast.expr]:
        returns: list[ast.expr] = []

        def visit(node: ast.AST) -> None:
            for child in ast.iter_child_nodes(node):
                if isinstance(
                    child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
                ):
                    continue
                if isinstance(child, ast.Return):
                    if child.value is not None and not (
                        isinstance(child.value, ast.Constant) and child.value.value is None
                    ):
                        returns.append(child.value)
                visit(child)

        visit(func)
        return returns

    def resolve(
        self, node: ast.expr, scope: ast.AST, in_progress: frozenset
    ) -> tuple[set[str], set[str]]:
        literals: set[str] = set()
        dynamics: set[str] = set()

        def merge(res: tuple[set[str], set[str]]) -> None:
            literals.update(res[0])
            dynamics.update(res[1])

        if isinstance(node, ast.Constant):
            if isinstance(node.value, str):
                literals.add(node.value)
        elif isinstance(node, ast.Name):
            merge(self._resolve_name(node.id, scope, in_progress))
        elif isinstance(node, ast.IfExp):
            merge(self.resolve(node.body, scope, in_progress))
            merge(self.resolve(node.orelse, scope, in_progress))
        elif isinstance(node, (ast.Tuple, ast.List)):
            for elt in node.elts:
                merge(self.resolve(elt, scope, in_progress))
        elif isinstance(node, ast.JoinedStr):
            merge(self._resolve_joined(node, scope, in_progress))
        elif isinstance(node, ast.Subscript) and isinstance(node.value, ast.Dict):
            for value in node.value.values:
                merge(self.resolve(value, scope, in_progress))
        elif isinstance(node, ast.Attribute) and node.attr == "failure_kind":
            literals.update(DETERMINISTIC_ESCALATION_FAILURE_KINDS)
        elif isinstance(node, ast.Call):
            callee = _callee_name(node)
            matches = self._top_level_defs(callee) if callee is not None else []
            if len(matches) == 1:
                _, func = matches[0]
                for return_expr in self._return_exprs(func):
                    merge(self.resolve(return_expr, func, in_progress))
            else:
                dynamics.add(f"expr:{ast.unparse(node)}")
        else:
            dynamics.add(f"expr:{ast.unparse(node)}")
        return literals, dynamics

    def _resolve_joined(
        self, node: ast.JoinedStr, scope: ast.AST, in_progress: frozenset
    ) -> tuple[set[str], set[str]]:
        segments: list[set[str]] = []
        dynamic = False
        for value in node.values:
            if isinstance(value, ast.Constant):
                segments.append({str(value.value)})
                continue
            lits, dyn = self.resolve(value.value, scope, in_progress)
            if dyn:
                dynamic = True
            segments.append(lits)
        if dynamic:
            skeleton = "".join(
                value.value if isinstance(value, ast.Constant) else "{*}" for value in node.values
            )
            return set(), {f"fstring:{skeleton}"}
        combos = [""]
        for segment in segments:
            combos = [c + s for c in combos for s in segment]
            if len(combos) > 64:
                skeleton = "".join(
                    value.value if isinstance(value, ast.Constant) else "{*}"
                    for value in node.values
                )
                return set(), {f"fstring:{skeleton}"}
        return set(combos), set()

    def _resolve_name(
        self, name: str, scope: ast.AST, in_progress: frozenset
    ) -> tuple[set[str], set[str]]:
        if name == "failure_kind":
            return set(DETERMINISTIC_ESCALATION_FAILURE_KINDS), set()
        seen_scope = scope
        while seen_scope is not None:
            scope_assigns = self._scope_assigns(seen_scope).get(name)
            if scope_assigns:
                literals: set[str] = set()
                dynamics: set[str] = set()
                for expr in scope_assigns:
                    lits, dyn = self.resolve(expr, seen_scope, in_progress)
                    literals |= lits
                    dynamics |= dyn
                if name in self._params_of(seen_scope)[0]:
                    lits, dyn = self._param_domain(seen_scope, name, in_progress)
                    literals |= lits
                    dynamics |= dyn
                return literals, dynamics
            if name in self._params_of(seen_scope)[0]:
                return self._param_domain(seen_scope, name, in_progress)
            seen_scope = self.parent_scope.get(id(seen_scope))
        return set(), {f"name:{name}"}

    def _param_domain(
        self, func: ast.AST, param: str, in_progress: frozenset
    ) -> tuple[set[str], set[str]]:
        key = (id(func), param)
        if key in in_progress:
            return set(), set()
        in_progress = in_progress | {key}
        func_name = getattr(func, "name", "")
        positional = [
            p.arg
            for p in (*func.args.posonlyargs, *func.args.args)  # type: ignore[attr-defined]
        ]
        literals: set[str] = set()
        dynamics: set[str] = set()
        bound_somewhere = False
        for tree, call in self.call_sites(func_name):
            arg = None
            for keyword in call.keywords:
                if keyword.arg == param:
                    arg = keyword.value
            if arg is None and param in positional:
                idx = positional.index(param)
                if idx < len(call.args):
                    arg = call.args[idx]
            if arg is None:
                if any(keyword.arg is None for keyword in call.keywords):
                    dynamics.add(f"param:{func_name}:{param}:**kwargs")
                continue
            bound_somewhere = True
            lits, dyn = self.resolve(arg, self.scope_of(call, tree), in_progress)
            literals |= lits
            dynamics |= dyn
        default = self._params_of(func)[1].get(param)
        if default is not None:
            lits, dyn = self.resolve(default, func, in_progress)
            literals |= lits
            dynamics |= dyn
        if not bound_somewhere and default is None:
            dynamics.add(f"param:{func_name}:{param}")
        return literals, dynamics


def _callee_name(call: ast.Call) -> str | None:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


_ESCALATION_SITE_CALLEES = frozenset({"_escalate_issue", "Escalate"})


def _mechanical_escalation_reasons() -> tuple[set[str], set[str]]:
    index = _SourceIndex()
    literal_reasons: set[str] = set()
    dynamic_sites: set[str] = set()
    site_calls = [
        (tree, call)
        for callee in _ESCALATION_SITE_CALLEES
        for tree, call in index.call_sites(callee)
    ]
    for tree, call in site_calls:
        scope = index.scope_of(call, tree)
        kwargs = {kw.arg: kw.value for kw in call.keywords if kw.arg is not None}
        class_lits, class_dyn = (
            index.resolve(kwargs["reason_class"], scope, frozenset())
            if "reason_class" in kwargs
            else (set(), {"missing:reason_class"})
        )
        if "mechanical" not in class_lits and not class_dyn:
            continue
        if "reason" not in kwargs:
            dynamic_sites.add("missing:reason")
            continue
        reason_lits, reason_dyn = index.resolve(kwargs["reason"], scope, frozenset())
        literal_reasons |= reason_lits
        dynamic_sites |= reason_dyn
    return literal_reasons, dynamic_sites

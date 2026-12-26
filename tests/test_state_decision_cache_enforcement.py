from __future__ import annotations

import ast
import textwrap
from pathlib import Path
from _src_ast import parsed, source_files, source_text

_DECISION_KEYS = {"decision", "reviewed_head_sha", "decision_path"}

_SANCTIONED_FUNCTIONS = frozenset(
    {
        "review",
        "_route_to_rework",
        "_update_approval_head",
        "_refresh_pr_decision_cache",
        "_local_build_packet",
    }
)

_SANCTIONED_MODULE_FUNCTIONS = frozenset(
    {
        ("merge_path/apply_stages.py", "carry_forward"),
        ("merge_path/apply_stages.py", "re_review"),
        ("verdict_rules.py", "record_verdict"),
    }
)


def _is_prs_subscript(node: ast.AST) -> bool:
    if not isinstance(node, ast.Subscript):
        return False
    outer = node.value
    if not isinstance(outer, ast.Subscript):
        return False
    key = outer.slice
    return isinstance(key, ast.Constant) and key.value == "prs"


def _resolve_dict_node(node: ast.AST, dict_aliases: dict[str, ast.Dict]) -> ast.Dict | None:
    if isinstance(node, ast.Dict):
        return node
    if isinstance(node, ast.Name) and node.id in dict_aliases:
        return dict_aliases[node.id]
    return None


def _dict_literal_decision_keys(
    node: ast.AST, dict_aliases: dict[str, ast.Dict] | None = None
) -> list[str]:
    dict_aliases = dict_aliases or {}
    resolved = _resolve_dict_node(node, dict_aliases)
    hits: list[str] = []
    if resolved is None:
        return hits
    for key, value in zip(resolved.keys, resolved.values):
        if key is not None:
            if isinstance(key, ast.Constant) and key.value in _DECISION_KEYS:
                hits.append(key.value)
            continue
        candidates: list[ast.AST] = []
        direct = _resolve_dict_node(value, dict_aliases)
        if direct is not None:
            candidates.append(direct)
        elif isinstance(value, ast.IfExp):
            for branch in (value.body, value.orelse):
                branch_resolved = _resolve_dict_node(branch, dict_aliases)
                if branch_resolved is not None:
                    candidates.append(branch_resolved)
        for candidate in candidates:
            hits.extend(_dict_literal_decision_keys(candidate, dict_aliases))
    return hits


class _PrStateWriteVisitor(ast.NodeVisitor):
    def __init__(self) -> None:
        self._func_stack: list[str] = []
        self._alias_stack: list[set[str]] = []
        self._dict_alias_stack: list[dict[str, ast.Dict]] = []
        self.hits: list[tuple[int, str, str]] = []

    def _enter_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self._func_stack.append(node.name)
        self._alias_stack.append(set())
        self._dict_alias_stack.append({})
        self.generic_visit(node)
        self._dict_alias_stack.pop()
        self._alias_stack.pop()
        self._func_stack.pop()

    visit_FunctionDef = _enter_function
    visit_AsyncFunctionDef = _enter_function

    def _current_function(self) -> str:
        return self._func_stack[-1] if self._func_stack else "<module>"

    def _current_aliases(self) -> set[str]:
        return self._alias_stack[-1] if self._alias_stack else set()

    def _current_dict_aliases(self) -> dict[str, ast.Dict]:
        return self._dict_alias_stack[-1] if self._dict_alias_stack else {}

    def _is_pr_state_like(self, node: ast.AST) -> bool:
        if _is_prs_subscript(node):
            return True
        return isinstance(node, ast.Name) and node.id in self._current_aliases()

    def _decision_keys(self, node: ast.AST) -> list[str]:
        return _dict_literal_decision_keys(node, self._current_dict_aliases())

    def visit_Assign(self, node: ast.Assign) -> None:
        for target in node.targets:
            if _is_prs_subscript(target):
                for key in self._decision_keys(node.value):
                    self.hits.append((node.lineno, self._current_function(), key))
            elif (
                isinstance(target, ast.Subscript)
                and self._is_pr_state_like(target.value)
                and isinstance(target.slice, ast.Constant)
                and target.slice.value in _DECISION_KEYS
            ):
                self.hits.append((node.lineno, self._current_function(), target.slice.value))
            elif isinstance(target, ast.Name) and self._is_pr_state_like(node.value):
                self._current_aliases().add(target.id)
            elif isinstance(target, ast.Name):
                resolved = _resolve_dict_node(node.value, self._current_dict_aliases())
                if resolved is not None:
                    self._current_dict_aliases()[target.id] = resolved
        self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        target = node.target
        if self._is_pr_state_like(target):
            for key in self._decision_keys(node.value):
                self.hits.append((node.lineno, self._current_function(), key))
        elif (
            isinstance(target, ast.Subscript)
            and self._is_pr_state_like(target.value)
            and isinstance(target.slice, ast.Constant)
            and target.slice.value in _DECISION_KEYS
        ):
            self.hits.append((node.lineno, self._current_function(), target.slice.value))
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Attribute) and self._is_pr_state_like(node.func.value):
            if node.func.attr == "update" and node.args:
                for key in self._decision_keys(node.args[0]):
                    self.hits.append((node.lineno, self._current_function(), key))
            elif (
                node.func.attr == "setdefault"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value in _DECISION_KEYS
            ):
                self.hits.append((node.lineno, self._current_function(), node.args[0].value))
        elif node.args and self._is_pr_state_like(node.args[0]):
            for arg in list(node.args[1:]) + [kw.value for kw in node.keywords]:
                if isinstance(arg, ast.Constant) and arg.value in _DECISION_KEYS:
                    self.hits.append((node.lineno, self._current_function(), arg.value))
        self.generic_visit(node)


def _scan(tree: ast.Module) -> list[tuple[int, str, str]]:
    visitor = _PrStateWriteVisitor()
    visitor.visit(tree)
    return visitor.hits


def test_pr_state_decision_writes_are_all_sanctioned() -> None:
    src_root = Path(__file__).resolve().parents[1] / "src" / "charlie_work"

    violations: list[str] = []
    functions_seen: set[str] = set()
    qualified_seen: set[tuple[str, str]] = set()
    for source_file in source_files(src_root):
        text = source_text(source_file)
        if '["prs"][' not in text and "['prs'][" not in text:
            continue
        tree = parsed(source_file)
        rel = source_file.relative_to(src_root).as_posix()
        for lineno, func_name, key in _scan(tree):
            functions_seen.add(func_name)
            qualified_seen.add((rel, func_name))
            if (
                func_name not in _SANCTIONED_FUNCTIONS
                and (rel, func_name) not in _SANCTIONED_MODULE_FUNCTIONS
            ):
                violations.append(
                    f"{source_file.relative_to(src_root)}:{lineno} in {func_name}() "
                    f"sets {key!r} on a PR-state dict but is not a sanctioned site"
                )

    assert not violations, (
        "New/unsanctioned production write(s) to a PR-state decision field:\n"
        + "\n".join(violations)
        + "\nIf this is a deliberate new writer, add it to _SANCTIONED_FUNCTIONS "
        "above with the same 'sourced from a fresh record_decision call, never "
        "a stale re-read' justification the existing six sites document."
    )

    stale = _SANCTIONED_FUNCTIONS - functions_seen
    stale_qualified = _SANCTIONED_MODULE_FUNCTIONS - qualified_seen
    assert not stale_qualified, (
        f"_SANCTIONED_MODULE_FUNCTIONS lists {sorted(stale_qualified)} but no production "
        "write to a PR-state decision field was found at that path/function anymore -- "
        "remove the stale entry."
    )
    assert not stale, (
        f"_SANCTIONED_FUNCTIONS lists {sorted(stale)} but no production write to a "
        "PR-state decision field was found in that function anymore -- remove the "
        "stale entry (or the write it guarded was deleted/renamed and this list is "
        "now over-permissive)."
    )


def test_scanner_fails_closed_on_a_rephrased_write() -> None:
    samples = {
        "whole_dict_replace": """
            def _rogue_writer(state, pr_number):
                state["prs"][str(pr_number)] = {"decision": "approved"}
        """,
        "bare_subscript": """
            def _rogue_writer(state, pr_number):
                state["prs"][str(pr_number)]["reviewed_head_sha"] = "deadbeef"
        """,
        "dot_update": """
            def _rogue_writer(state, pr_number):
                state["prs"][str(pr_number)].update({"decision_path": "x"})
        """,
        "setdefault": """
            def _rogue_writer(state, pr_number):
                state["prs"][str(pr_number)].setdefault("decision", "pending")
        """,
        "conditional_spread": """
            def _rogue_writer(state, pr_number, cond):
                state["prs"][str(pr_number)] = {
                    **state["prs"].get(str(pr_number), {}),
                    **({"decision": "pending"} if cond else {}),
                }
        """,
        "augassign_merge": """
            def _rogue_writer(state, pr_number):
                state["prs"][str(pr_number)] |= {"decision": "approved"}
        """,
        "augassign_bare_subscript": """
            def _rogue_writer(state, pr_number):
                state["prs"][str(pr_number)]["decision"] += ""
        """,
        "intermediate_alias": """
            def _rogue_writer(state, pr_number):
                entry = state["prs"][str(pr_number)]
                entry["decision"] = "approved"
        """,
        "chained_alias": """
            def _rogue_writer(state, pr_number):
                entry = state["prs"][str(pr_number)]
                entry2 = entry
                entry2.update({"decision": "approved"})
        """,
        "alias_augassign": """
            def _rogue_writer(state, pr_number):
                entry = state["prs"][str(pr_number)]
                entry |= {"decision": "approved"}
        """,
        "helper_indirection": """
            def _rogue_writer(state, pr_number):
                _set(state["prs"][str(pr_number)], "decision", "approved")
        """,
        "helper_indirection_aliased": """
            def _rogue_writer(state, pr_number):
                entry = state["prs"][str(pr_number)]
                _set(entry, "decision", "approved")
        """,
        "helper_indirection_keyword": """
            def _rogue_writer(state, pr_number):
                _set(state["prs"][str(pr_number)], key="reviewed_head_sha", value="deadbeef")
        """,
        "named_dict_update_arg": """
            def _rogue_writer(state, pr_number, sha):
                updates = {"decision": "approved", "reviewed_head_sha": sha}
                state["prs"][str(pr_number)].update(updates)
        """,
        "named_dict_spread": """
            def _rogue_writer(state, pr_number, existing, sha):
                updates = {"decision": "approved", "reviewed_head_sha": sha}
                state["prs"][str(pr_number)] = {**existing, **updates}
        """,
        "named_dict_augassign": """
            def _rogue_writer(state, pr_number, sha):
                updates = {"decision": "approved", "reviewed_head_sha": sha}
                state["prs"][str(pr_number)] |= updates
        """,
    }
    for name, source in samples.items():
        tree = ast.parse(textwrap.dedent(source))
        hits = _scan(tree)
        assert hits, f"scanner failed to catch the {name!r} rephrasing: {ast.dump(tree)}"
        assert all(func_name == "_rogue_writer" for _, func_name, _ in hits), (
            f"{name!r}: hit attributed to the wrong enclosing function: {hits}"
        )


def test_scanner_ignores_unrelated_local_dicts() -> None:
    source = """
        def _unrelated(state, key, candidate):
            record = state.get(key)
            record[str(candidate["pr"])] = {
                "decision": candidate.get("decision"),
                "reviewed_head_sha": candidate.get("reviewed_head_sha"),
            }
            entry = {"pr": candidate.get("pr")}
            entry.update({"decision": candidate.get("decision")})
    """
    tree = ast.parse(textwrap.dedent(source))
    assert _scan(tree) == []

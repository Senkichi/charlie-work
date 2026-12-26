from __future__ import annotations

import ast
import re
from collections.abc import Callable, Iterable
from pathlib import Path

from _src_ast import parsed, reuse_enabled, source_files, source_text

DEFAULT_RECEIVERS: tuple[str, ...] = ("workflow", "workflow_module", "cw_workflow", "wf")

_FROM_WORKFLOW_IMPORT = re.compile(r"workflow\s*(?:\\\r?\n\s*)*import\b")


def _reference_pattern(receivers: Iterable[str]) -> re.Pattern[str]:
    alternation = "|".join(re.escape(receiver) for receiver in receivers)
    return re.compile(
        rf"(?<![.\w])(?:{alternation})\.(?P<attribute>\w+)"
        rf"""|['"]charlie_work\.workflow\.(?P<literal>\w+)"""
    )


def _import_tree(path: Path, source: str) -> ast.Module | None:
    if not _FROM_WORKFLOW_IMPORT.search(source):
        return None
    try:
        return parsed(path)
    except SyntaxError:
        return None


_RESULT_CACHE: dict[tuple[object, ...], dict[str, str]] = {}


def _consumer_referenced_names_uncached(
    candidates: set[str],
    search_roots: list[Path],
    *,
    display: Callable[[Path], str],
    receivers: tuple[str, ...] = DEFAULT_RECEIVERS,
) -> dict[str, str]:
    reference = _reference_pattern(receivers)
    needles = ("workflow", *receivers)

    found: dict[str, str] = {}
    for root in search_roots:
        if not root.is_dir():
            continue
        for path in source_files(root):
            source = source_text(path)
            if not any(needle in source for needle in needles):
                continue
            tree = _import_tree(path, source)
            shown = display(path)
            if tree is not None:
                for node in ast.walk(tree):
                    if not isinstance(node, ast.ImportFrom):
                        continue
                    if node.module != "charlie_work.workflow" and not (
                        node.level == 1 and node.module == "workflow"
                    ):
                        continue
                    for alias in node.names:
                        if alias.name in candidates:
                            found.setdefault(alias.name, shown)
            for match in reference.finditer(source):
                name = match.group("attribute") or match.group("literal")
                if name in candidates:
                    found.setdefault(name, shown)
    return found


def consumer_referenced_names(
    candidates: set[str],
    search_roots: list[Path],
    *,
    display: Callable[[Path], str],
    receivers: tuple[str, ...] = DEFAULT_RECEIVERS,
) -> dict[str, str]:
    if not reuse_enabled():
        return _consumer_referenced_names_uncached(
            candidates, search_roots, display=display, receivers=receivers
        )
    key = (frozenset(candidates), tuple(search_roots), receivers, display)
    if key not in _RESULT_CACHE:
        _RESULT_CACHE[key] = _consumer_referenced_names_uncached(
            candidates, search_roots, display=display, receivers=receivers
        )
    return dict(_RESULT_CACHE[key])

from __future__ import annotations

import ast
import inspect
from pathlib import Path

import charlie_work.adapters as adapters
import charlie_work.dispatch_results as dispatch_results
from _src_ast import parsed

MOVED_NAMES = (
    "SessionDispatchResult",
    "_emit_launch_failed",
    "_launch_exc_result",
    "_record_result",
    "_result",
)


def test_adapters_reexports_the_moved_names() -> None:
    for name in MOVED_NAMES:
        moved = getattr(dispatch_results, name)
        assert getattr(adapters, name) is moved, name
        assert inspect.getmodule(moved) is dispatch_results, name


def test_dispatch_results_has_no_runtime_adapters_import() -> None:
    tree = parsed(Path(inspect.getfile(dispatch_results)))
    offenders = [
        node.lineno
        for node in tree.body
        if isinstance(node, (ast.Import, ast.ImportFrom))
        and any(
            "adapters" in alias.name or "adapters" in (node.module or "") for alias in node.names
        )
    ]
    assert not offenders, (
        "dispatch_results must late-bind nothing and import adapters only "
        f"under TYPE_CHECKING -- runtime import at line(s): {offenders}"
    )

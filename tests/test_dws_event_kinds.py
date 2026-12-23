from __future__ import annotations

import ast
from pathlib import Path

from _dws_emit_scan import literals, sweep_emit_kind
from _instrumentation_kind_scanner import _known_level
from _src_ast import parsed

_PACKAGE = Path(__file__).parents[1] / "src" / "charlie_work" / "dead_worker_sweep"


def _sweep_kinds() -> tuple[set[str], set[str], list[str]]:
    needs_registry: set[str] = set()
    explicit_level: set[str] = set()
    unresolved: list[str] = []
    for path in sorted(_PACKAGE.glob("decide*.py")):
        tree = parsed(path)
        for node in ast.walk(tree):
            site = sweep_emit_kind(node, path.name)
            if site is None:
                continue
            kind_node, leveled = site
            kinds = literals(kind_node, tree)
            if kinds is None:
                unresolved.append(f"{path.name}:{node.lineno}: {ast.unparse(kind_node)}")
            else:
                (explicit_level if leveled else needs_registry).update(kinds)
    return needs_registry, explicit_level, unresolved


def test_the_scan_reaches_both_emit_forms() -> None:
    needs_registry, explicit_level, _ = _sweep_kinds()
    everything = needs_registry | explicit_level
    assert "session_budget_exceeded" in everything
    assert {"session_stalled", "session_exited"} <= everything
    assert len(everything) > 10


def test_every_emitted_kind_resolves_to_literals() -> None:
    _, _, unresolved = _sweep_kinds()
    assert unresolved == [], f"sweep event kinds that are not literals: {unresolved}"


def test_every_kind_emitted_without_a_level_is_registered() -> None:
    needs_registry, _, _ = _sweep_kinds()
    unregistered = sorted(k for k in needs_registry if not _known_level(k))
    assert unregistered == [], f"unregistered sweep event kinds: {unregistered}"

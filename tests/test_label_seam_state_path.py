from __future__ import annotations

import ast
from pathlib import Path

import pytest
from _src_ast import parsed, source_files, source_text


@pytest.fixture(scope="module")
def label_seam_call_sites() -> list[tuple[str, bool]]:
    found: list[tuple[str, bool]] = []
    src_root = Path(__file__).parents[1] / "src" / "charlie_work"
    gate_receivers = {"write_gate", "gate", "wg"}
    for path in source_files(src_root):
        text = source_text(path)
        if "transition" not in text and "apply_issue_labels" not in text:
            continue
        tree = parsed(path)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func_expr = node.func
            call_name = (
                func_expr.attr
                if isinstance(func_expr, ast.Attribute)
                else getattr(func_expr, "id", "")
            )
            if call_name not in ("transition", "apply_issue_labels"):
                continue
            if isinstance(func_expr, ast.Attribute):
                receiver = func_expr.value
                if isinstance(receiver, ast.Attribute) and receiver.attr == "write_gate":
                    continue
                if isinstance(receiver, ast.Name) and receiver.id in gate_receivers:
                    continue
            found.append(
                (f"{path.name}:{node.lineno}", "state_path" in {kw.arg for kw in node.keywords})
            )
    return found


def test_production_label_seam_calls_pass_state_path(
    label_seam_call_sites: list[tuple[str, bool]],
) -> None:
    assert label_seam_call_sites, (
        "the scan found no transition/apply_issue_labels call sites under src/ "
        "-- the guard is blind, not green"
    )
    assert [loc for loc, passes_state_path in label_seam_call_sites if not passes_state_path] == []

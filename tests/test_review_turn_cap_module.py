"""Tests for the verbatim review turn-cap helper relocation (issue #3570)."""

from __future__ import annotations

import ast
from pathlib import Path


def test_workflow_reexports_the_moved_helpers() -> None:
    import charlie_work.review_turn_cap as review_turn_cap
    import charlie_work.workflow as workflow

    for name in (
        "_max_touched_file_line_count",
        "structure_turn_cap_multiplier",
        "resolve_review_turn_cap",
    ):
        assert getattr(workflow, name) is getattr(review_turn_cap, name)


def test_review_turn_cap_does_not_import_workflow() -> None:
    source_path = (
        Path(__file__).resolve().parents[1] / "src" / "charlie_work" / "review_turn_cap.py"
    )
    tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert all(
                alias.name not in {"workflow", "charlie_work.workflow"} for alias in node.names
            )
        elif isinstance(node, ast.ImportFrom):
            assert node.module not in {"workflow", "charlie_work.workflow"}
            assert all(alias.name != "workflow" for alias in node.names)

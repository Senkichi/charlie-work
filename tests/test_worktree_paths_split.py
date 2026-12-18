"""Seam integrity for the worktree managed-path extraction.

``worktree_paths.py`` owns branch-slug construction and the managed fallback
path; ``worktree.py`` must re-export the family by identity so existing
``charlie_work.worktree`` imports and monkeypatch targets keep resolving.
"""

from __future__ import annotations

import ast
from pathlib import Path

from _src_ast import parsed

_REPO_ROOT = Path(__file__).parents[1]
_MODULE_PATH = _REPO_ROOT / "src" / "charlie_work" / "worktree_paths.py"
_WORKTREE_PATH = _REPO_ROOT / "src" / "charlie_work" / "worktree.py"
_FACADE_NAMES = ("_slugify", "managed_worktree_path_for_branch")


def test_worktree_paths_has_no_module_level_worktree_import() -> None:
    offenders: list[str] = []
    for node in parsed(_MODULE_PATH).body:
        if isinstance(node, ast.ImportFrom) and (
            (node.level == 1 and node.module == "worktree")
            or node.module == "charlie_work.worktree"
        ):
            offenders.append(f"line {node.lineno}: {ast.unparse(node)}")
        elif isinstance(node, ast.Import):
            offenders.extend(
                f"line {node.lineno}: {ast.unparse(node)}"
                for alias in node.names
                if alias.name == "charlie_work.worktree"
            )
    assert offenders == []


def test_worktree_facade_reexports_managed_paths_by_identity() -> None:
    import charlie_work.worktree as worktree
    import charlie_work.worktree_paths as worktree_paths

    for name in _FACADE_NAMES:
        assert getattr(worktree, name) is getattr(worktree_paths, name)


def test_worktree_facade_block_covers_exactly_the_managed_path_family() -> None:
    facade_names: set[str] = set()
    for node in ast.walk(parsed(_WORKTREE_PATH)):
        if (
            isinstance(node, ast.ImportFrom)
            and node.level == 1
            and node.module == "worktree_paths"
        ):
            facade_names.update(alias.asname or alias.name for alias in node.names)
    assert facade_names == set(_FACADE_NAMES)

from __future__ import annotations

import ast
from pathlib import Path

from _src_ast import parsed

_REPO_ROOT = Path(__file__).parents[1]
_MODULE_PATH = _REPO_ROOT / "src" / "charlie_work" / "review_checkouts.py"
_WORKTREE_PATH = _REPO_ROOT / "src" / "charlie_work" / "worktree.py"

_FACADE_NAMES = (
    "create_review_checkout",
    "remove_review_checkout",
    "review_checkout_kwargs",
)


def _module_level_imports_of_worktree(path: Path) -> list[str]:
    offenders: list[str] = []
    for node in parsed(path).body:
        if isinstance(node, ast.ImportFrom):
            if (
                (node.level == 1 and node.module == "worktree")
                or (
                    node.level == 1
                    and node.module is None
                    and any(alias.name == "worktree" for alias in node.names)
                )
                or node.module == "charlie_work.worktree"
            ):
                offenders.append(f"line {node.lineno}: {ast.unparse(node)}")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "charlie_work.worktree":
                    offenders.append(f"line {node.lineno}: {ast.unparse(node)}")
    return offenders


def test_review_checkouts_has_no_module_level_worktree_import() -> None:
    offenders = _module_level_imports_of_worktree(_MODULE_PATH)
    assert offenders == [], (
        f"review_checkouts.py imports worktree at module level: {offenders} -- "
        "worktree.py's facade already imports FROM review_checkouts.py, so the "
        "reverse import would create the exact cycle this pattern exists to avoid"
    )


def test_module_level_import_detector_flags_a_real_violation() -> None:
    import tempfile

    violations = (
        "from .worktree import remove_worktree\n",
        "from . import worktree\n",
        "import charlie_work.worktree\n",
        "from charlie_work.worktree import remove_worktree\n",
    )
    with tempfile.TemporaryDirectory() as td:
        probe = Path(td) / "probe.py"
        for violation in violations:
            probe.write_text(violation, encoding="utf-8")
            assert _module_level_imports_of_worktree(probe) != [], violation

        probe.write_text(
            "def f():\n    from .worktree import remove_worktree\n    return remove_worktree\n",
            encoding="utf-8",
        )
        assert _module_level_imports_of_worktree(probe) == []


def test_review_checkouts_module_imports_cleanly() -> None:
    import importlib

    module = importlib.import_module("charlie_work.review_checkouts")
    assert module.__name__ == "charlie_work.review_checkouts"
    assert callable(module.create_review_checkout)
    assert callable(module.remove_review_checkout)
    assert callable(module.review_checkout_kwargs)


def test_worktree_facade_reexports_the_family_by_identity() -> None:
    import charlie_work.review_checkouts as review_checkouts
    import charlie_work.worktree as worktree

    for name in _FACADE_NAMES:
        assert getattr(worktree, name) is getattr(review_checkouts, name), (
            f"worktree.{name} is not review_checkouts.{name} -- the facade must "
            "import, never redeclare"
        )


def test_worktree_facade_block_covers_exactly_the_public_family() -> None:
    facade_names: set[str] = set()
    for node in ast.walk(parsed(_WORKTREE_PATH)):
        if (
            isinstance(node, ast.ImportFrom)
            and node.level == 1
            and node.module == "review_checkouts"
        ):
            facade_names.update(alias.asname or alias.name for alias in node.names)
    assert facade_names == set(_FACADE_NAMES), (
        f"worktree.py's `.review_checkouts` facade block re-exports "
        f"{sorted(facade_names)}, expected exactly {sorted(_FACADE_NAMES)}"
    )

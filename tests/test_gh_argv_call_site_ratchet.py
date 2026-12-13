"""Ratchet for the remaining GitHub-client ``.run(...)`` call sites.

Census rule:

- Walk every ``*.py`` file under ``src/charlie_work`` (using ``source_files``
  from ``tests/_src_ast.py``), skipping the parse for files whose text cannot
  contain a ``.run`` attribute reference.
- Count each ``ast.Call`` whose ``func`` is an ``ast.Attribute`` with
  ``attr == "run"`` and whose receiver, rendered with
  ``ast.unparse(func.value)``, is ``gh``, ``self.gh`` or ``repo_gh``; or is
  ``self`` when the innermost enclosing class is named ``GitHub`` or
  ``LocalFileGitHub``, or lists ``CapabilityCollaborator`` among its bases
  (matching the last dotted part of each base).
- Do not count anything else. In particular ``subprocess.run``,
  ``asyncio.run`` and a call whose receiver is itself a call (such as
  ``self.gh.ci_fleet_client().run(...)``) are not counted.
- Key the counts by the path relative to ``src/charlie_work``, in POSIX form.

Converting a call site means lowering that file's entry in the same PR. An
entry reaching zero is deleted. An entry is never added or raised.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterable
from pathlib import Path

import pytest

from _src_ast import parsed, parsed_source, source_files, source_text

_SRC = Path(__file__).resolve().parents[1] / "src" / "charlie_work"
_COUNTED_RECEIVERS = frozenset({"gh", "self.gh", "repo_gh"})
_COUNTED_CLASS_NAMES = frozenset({"GitHub", "LocalFileGitHub"})

# Inside brackets, whitespace and comments may separate the dot from the
# attribute name: ``(obj.  # note\nrun())`` is valid Python.
_RUN_ATTRIBUTE_PREFILTER = re.compile(r"\.\s*(?:#[^\n]*\n\s*)*run\b")

EXPECTED_RUN_CALL_SITES: dict[str, int] = {
    "aggregate_job_heal.py": 2,
    "doctor.py": 4,
    "fleet_registry.py": 1,
    "github.py": 2,
    "github_capabilities/issues.py": 2,
    "main_ci_reclaim.py": 3,
    "merge_path/gather.py": 1,
    "orchestration/misc_checks.py": 1,
    "pr_body_closing_autofix.py": 1,
    "reconcile.py": 2,
    "workflow.py": 3,
    "worktree_closed_reclaim.py": 1,
    "worktree_pr_lanes.py": 1,
    "worktree_pr_lookup.py": 1,
}


def _base_leaf(base: ast.expr) -> str | None:
    if isinstance(base, ast.Name):
        return base.id
    if isinstance(base, ast.Attribute):
        return base.attr
    return None


def _counts_as_client_run(call: ast.Call, enclosing: ast.ClassDef | None) -> bool:
    func = call.func
    if not isinstance(func, ast.Attribute) or func.attr != "run":
        return False
    receiver = ast.unparse(func.value)
    if receiver in _COUNTED_RECEIVERS:
        return True
    if receiver != "self" or enclosing is None:
        return False
    return enclosing.name in _COUNTED_CLASS_NAMES or any(
        _base_leaf(base) == "CapabilityCollaborator" for base in enclosing.bases
    )


def _count_client_run_calls(tree: ast.AST) -> int:
    class Census(ast.NodeVisitor):
        def __init__(self) -> None:
            self.count = 0
            self._classes: list[ast.ClassDef] = []

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            self._classes.append(node)
            self.generic_visit(node)
            self._classes.pop()

        def visit_Call(self, node: ast.Call) -> None:
            enclosing = self._classes[-1] if self._classes else None
            if _counts_as_client_run(node, enclosing):
                self.count += 1
            self.generic_visit(node)

    census = Census()
    census.visit(tree)
    return census.count


def _may_contain_run_attribute(text: str) -> bool:
    return _RUN_ATTRIBUTE_PREFILTER.search(text) is not None


def _run_call_counts_by_path(paths: Iterable[Path]) -> dict[Path, int]:
    counts: dict[Path, int] = {}
    for path in paths:
        if not _may_contain_run_attribute(source_text(path)):
            continue
        count = _count_client_run_calls(parsed(path))
        if count:
            counts[path] = count
    return counts


def _live_census() -> dict[str, int]:
    return {
        path.relative_to(_SRC).as_posix(): count
        for path, count in _run_call_counts_by_path(source_files(_SRC)).items()
    }


@pytest.fixture(scope="module")
def live_run_census() -> dict[str, int]:
    """The package census, charged to setup rather than the ledger-timed call phase."""
    return _live_census()


def test_gh_client_run_call_sites_only_shrink(live_run_census: dict[str, int]) -> None:
    live = live_run_census
    if live == EXPECTED_RUN_CALL_SITES:
        return
    differences = []
    for path in sorted(set(live) | set(EXPECTED_RUN_CALL_SITES)):
        live_count = live.get(path, 0)
        expected_count = EXPECTED_RUN_CALL_SITES.get(path, 0)
        if live_count != expected_count:
            differences.append(f"{path}: live {live_count}, expected {expected_count}")
    pytest.fail(
        "gh client .run call-site census changed:\n"
        + "\n".join(differences)
        + "\nlower or delete the entry when a site was converted; never raise one.",
        pytrace=False,
    )


def test_census_rule_counts_client_receivers_only() -> None:
    tree = parsed_source(
        """
gh.run(["api", "x"])
self.gh.run(["api", "x"])
repo_gh.run(["api", "x"])

class Issues(CapabilityCollaborator):
    def read(self):
        self.run(["api", "x"])

class LocalFileGitHub:
    def read(self):
        self.run(["api", "x"])

class Runner:
    def read(self):
        self.run(["api", "x"])

subprocess.run(["x"])
asyncio.run(main())
self.gh.ci_fleet_client().run(["api", "x"])
"""
    )

    assert _count_client_run_calls(tree) == 5


@pytest.mark.parametrize(
    "source",
    [
        "gh.run([])",
        "(gh . run([]))",
        "(gh.\nrun([]))",
        "(gh. # why\nrun([]))",
        "(gh # before\n . # after\n run([]))",
    ],
)
def test_run_attribute_prefilter_accepts_counted_spellings(source: str) -> None:
    assert _count_client_run_calls(parsed_source(source)) == 1
    assert _may_contain_run_attribute(source)


def test_census_scan_does_not_parse_files_without_run_attribute(tmp_path: Path) -> None:
    without_run = tmp_path / "a_without_run.py"
    without_run.write_text("def (:\n", encoding="utf-8")
    with_run = tmp_path / "b_with_run.py"
    with_run.write_text("gh.run([])\n", encoding="utf-8")

    assert _run_call_counts_by_path((without_run, with_run)) == {with_run: 1}

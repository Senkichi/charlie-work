"""Ratchet for the remaining GitHub-client ``.run(...)`` call sites.

Census rule:

- Walk every ``*.py`` file under ``src/charlie_work`` (using ``source_files``
  and ``parsed`` from ``tests/_src_ast.py``).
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
from pathlib import Path

import pytest

from _src_ast import parsed, parsed_source, source_files

_SRC = Path(__file__).resolve().parents[1] / "src" / "charlie_work"
_COUNTED_RECEIVERS = frozenset({"gh", "self.gh", "repo_gh"})
_COUNTED_CLASS_NAMES = frozenset({"GitHub", "LocalFileGitHub"})

EXPECTED_RUN_CALL_SITES: dict[str, int] = {
    "aggregate_job_heal.py": 2,
    "ci_fleet_provisioning_client.py": 1,
    "doctor.py": 4,
    "fleet_registry.py": 1,
    "github.py": 2,
    "github_capabilities/issues.py": 2,
    "github_capabilities/transport.py": 1,
    "local_issues.py": 1,
    "main_ci_reclaim.py": 3,
    "merge_path/gather.py": 1,
    "orchestration/misc_checks.py": 1,
    "pr_body_closing_autofix.py": 1,
    "reconcile.py": 3,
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


def _live_census() -> dict[str, int]:
    counts: dict[str, int] = {}
    for path in source_files(_SRC):
        count = _count_client_run_calls(parsed(path))
        if count:
            counts[path.relative_to(_SRC).as_posix()] = count
    return counts


def test_gh_client_run_call_sites_only_shrink() -> None:
    live = _live_census()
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

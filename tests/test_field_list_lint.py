from __future__ import annotations

import ast
from pathlib import Path

from _field_list_lint import _find_gh_field_list_violations


def test_field_list_lint_detects_single_positional_list_shape() -> None:
    synthetic = (
        "def probe(gh):\n"
        "    return gh.run(\n"
        '        ["pr", "list", "--state", "all", "--limit", "1", "--json", "number"],\n'
        "        json_output=True,\n"
        "    )\n"
    )
    tree = ast.parse(synthetic, filename="<synthetic>")
    probe_path = Path("<synthetic>")

    violations = _find_gh_field_list_violations(tree, probe_path)

    assert len(violations) == 1, (
        f"expected one violation for the single-positional-list shape, got {violations}"
    )
    _file_str, lineno, literal = violations[0]
    assert literal == "number"
    assert lineno == 3


def test_field_list_lint_passes_single_positional_list_with_constant() -> None:
    synthetic = (
        "from charlie_work.github import PROBE_NUMBER_FIELDS\n"
        "\n"
        "def probe(gh):\n"
        "    return gh.run(\n"
        '        ["pr", "list", "--state", "all", "--limit", "1", "--json", PROBE_NUMBER_FIELDS],\n'
        "        json_output=True,\n"
        "    )\n"
    )
    tree = ast.parse(synthetic, filename="<synthetic>")
    probe_path = Path("<synthetic>")

    violations = _find_gh_field_list_violations(tree, probe_path)

    assert violations == [], f"expected no violation when a constant is used, got {violations}"

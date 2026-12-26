"""Janitor external-API check: the typed Request construction arm.

The ``_check_external_api_fixtures`` warning matched only argv-shaped calls
(``<x>.run(["api", ...])``, ``gh api``, HTTP client libraries). Product code
now reaches GitHub by building typed requests, so an added construction of
``RestRequest(``, ``RestRequest.of(``, ``GraphQLRequest.of(``, ``JsonRead(``,
``RunListRead(`` or ``CliRequest(`` in a product file must warn the same way.
A request moved unchanged is cleared by naming its source line in the PR body
with the phrase ``verbatim move from <path>.py:<line>``. The check still only
warns; it never blocks.
"""

from __future__ import annotations

import pytest
from _janitor_fixtures import _config, _green_checks, _green_pr

from charlie_work.janitor import run_janitor

_WARNING = "external API/library call"


def _product_diff(*added: str, path: str = "src/charlie_work/example.py") -> str:
    body = "\n".join(f"+{line}" for line in added)
    return (
        f"diff --git a/{path} b/{path}\n"
        "index 123..456 100644\n"
        f"--- a/{path}\n"
        f"+++ b/{path}\n"
        f"@@ -1,2 +1,{2 + len(added)} @@\n"
        " def read(gh):\n"
        f"{body}\n"
        "     return result\n"
    )


_CONSTRUCTIONS = [
    pytest.param(
        '    request = RestRequest("GET", "repos/{owner}/{repo}/actions/runs")',
        "RestRequest(",
        id="RestRequest",
    ),
    pytest.param(
        '    request = RestRequest.of("POST", f"repos/{{owner}}/{{repo}}/actions/runs/{run_id}/cancel")',
        "RestRequest.of(",
        id="RestRequest.of",
    ),
    pytest.param(
        '    request = GraphQLRequest.of(_QUERY, {"number": number})',
        "GraphQLRequest.of(",
        id="GraphQLRequest.of",
    ),
    pytest.param(
        '    request = JsonRead("pr", "view", "number,state", number=number)',
        "JsonRead(",
        id="JsonRead",
    ),
    pytest.param(
        '    request = RunListRead("databaseId,headSha", workflow="ci.yml", branch="main")',
        "RunListRead(",
        id="RunListRead",
    ),
    pytest.param(
        "    request = CliRequest(CliCommand.AUTH_STATUS)",
        "CliRequest(",
        id="CliRequest",
    ),
]


@pytest.mark.parametrize(("line", "named"), _CONSTRUCTIONS)
def test_request_construction_in_product_file_warns(line: str, named: str) -> None:
    """Each of the six typed constructions, added to a product file, warns and is named."""
    verdict = run_janitor(_green_pr(), _green_checks(), _config(), pr_diff=_product_diff(line))

    assert verdict.ok is True
    matching = [w for w in verdict.warnings if _WARNING in w]
    assert matching, verdict.warnings
    assert any(named in w and "src/charlie_work/example.py" in w for w in matching), matching


def test_request_construction_split_over_lines_warns() -> None:
    """A construction whose arguments start on the next line still warns."""
    diff = _product_diff(
        "    request = RestRequest.of(",
        '        "GET",',
        '        "repos/{owner}/{repo}/actions/workflows/ci.yml/runs",',
        '        query={"branch": "main", "per_page": 30},',
        "    )",
    )
    verdict = run_janitor(_green_pr(), _green_checks(), _config(), pr_diff=diff)

    assert verdict.ok is True
    assert any(_WARNING in w and "RestRequest.of(" in w for w in verdict.warnings)


def test_request_construction_in_test_file_does_not_warn() -> None:
    """Test files stay excluded: a construction added under tests/ never warns."""
    diff = _product_diff(
        '    request = RestRequest.of("GET", "repos/{owner}/{repo}/pulls")',
        path="tests/test_example.py",
    )
    verdict = run_janitor(_green_pr(), _green_checks(), _config(), pr_diff=diff)

    assert verdict.ok is True
    assert not any(_WARNING in w for w in verdict.warnings)


def test_request_name_without_a_call_does_not_warn() -> None:
    """Naming a request type without constructing it (isinstance, annotation) never warns."""
    diff = _product_diff(
        "    if isinstance(request, RestRequest):",
        "        typed: CliRequest | None = None",
    )
    verdict = run_janitor(_green_pr(), _green_checks(), _config(), pr_diff=diff)

    assert verdict.ok is True
    assert not any(_WARNING in w for w in verdict.warnings)


def test_verbatim_move_source_line_in_body_clears_the_warning() -> None:
    """Naming the source line of a verbatim move in the PR body suppresses the warning."""
    diff = _product_diff(
        '    request = RestRequest.of("GET", "repos/{owner}/{repo}/actions/runs")'
    )

    without = run_janitor(_green_pr(), _green_checks(), _config(), pr_diff=diff)
    assert any(_WARNING in w for w in without.warnings), without.warnings

    body = (
        _green_pr()["body"] + "\n\nVerbatim move from src/charlie_work/github.py:655, unchanged."
    )
    pr = _green_pr(body=body)
    verdict = run_janitor(pr, _green_checks(), _config(), pr_diff=diff)

    assert verdict.ok is True
    assert not any(_WARNING in w for w in verdict.warnings)


def test_warning_text_names_the_verbatim_move_clearance() -> None:
    """The warning tells the author how a verbatim move is cleared."""
    diff = _product_diff("    request = CliRequest(CliCommand.AUTH_STATUS)")
    verdict = run_janitor(_green_pr(), _green_checks(), _config(), pr_diff=diff)

    matching = [w for w in verdict.warnings if _WARNING in w]
    assert matching, verdict.warnings
    assert "verbatim move from <path>.py:<line>" in matching[0]

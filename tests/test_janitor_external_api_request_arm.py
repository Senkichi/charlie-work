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
    verdict = run_janitor(_green_pr(), _green_checks(), _config(), pr_diff=_product_diff(line))

    assert verdict.ok is True
    matching = [w for w in verdict.warnings if _WARNING in w]
    assert matching, verdict.warnings
    assert any(named in w and "src/charlie_work/example.py" in w for w in matching), matching


def test_request_construction_split_over_lines_warns() -> None:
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
    diff = _product_diff(
        '    request = RestRequest.of("GET", "repos/{owner}/{repo}/pulls")',
        path="tests/test_example.py",
    )
    verdict = run_janitor(_green_pr(), _green_checks(), _config(), pr_diff=diff)

    assert verdict.ok is True
    assert not any(_WARNING in w for w in verdict.warnings)


def test_request_name_without_a_call_does_not_warn() -> None:
    diff = _product_diff(
        "    if isinstance(request, RestRequest):",
        "        typed: CliRequest | None = None",
    )
    verdict = run_janitor(_green_pr(), _green_checks(), _config(), pr_diff=diff)

    assert verdict.ok is True
    assert not any(_WARNING in w for w in verdict.warnings)


def test_verbatim_move_source_line_in_body_clears_the_warning() -> None:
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
    diff = _product_diff("    request = CliRequest(CliCommand.AUTH_STATUS)")
    verdict = run_janitor(_green_pr(), _green_checks(), _config(), pr_diff=diff)

    matching = [w for w in verdict.warnings if _WARNING in w]
    assert matching, verdict.warnings
    assert "verbatim move from <path>.py:<line>" in matching[0]

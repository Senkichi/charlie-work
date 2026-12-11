"""doctor must not read a failed probe-target lookup as "no PR/issue exists".

``_validate_gh_field_lists`` lists one PR and one issue to probe the view and
checks field lists against. A failed lookup is a failing probe row; only a
successful, empty list is "no PR/issue available to probe".
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from _fake_transport import FakeAdapter, graphql_ok, make_github, ok
from charlie_work import doctor
from charlie_work.github_transport import GraphQLRequest, RestRequest

_DEPENDENT_ROWS = [
    ("gh field list: PR_VIEW_FIELDS", "no PR available"),
    ("gh field list: PR_CHECKS_FIELDS", "no PR available"),
    ("gh field list: ISSUE_VIEW_FIELDS", "no issue available"),
]
_EMPTY = {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}


def _doctor_checks(gh: Any) -> dict[str, tuple[bool, str, str]]:
    checks: dict[str, tuple[bool, str, str]] = {}

    def add(name: str, passed: bool, detail: str, *, severity: str = "error") -> None:
        checks[name] = (passed, detail, severity)

    doctor._validate_gh_field_lists(add, gh)
    return checks


def _github(tmp_path: Path, graphql_reply: Any) -> Any:
    def handler(request: Any) -> Any:
        if isinstance(request, RestRequest) and request.route.endswith("/labels"):
            return ok([{"name": "agent:queued"}])
        if isinstance(request, GraphQLRequest):
            return graphql_reply
        return ok([])

    gh, _, _ = make_github(tmp_path, http=FakeAdapter("http", handler=handler))
    return gh


def _failing_reads(tmp_path: Path) -> Any:
    return _github(tmp_path, ok('{"message": "Validation Failed"}', status=422))


@pytest.mark.parametrize(("row", "false_claim"), _DEPENDENT_ROWS)
def test_a_failed_target_lookup_is_not_reported_as_no_target(
    tmp_path: Path, row: str, false_claim: str
) -> None:
    checks = _doctor_checks(_failing_reads(tmp_path))

    _passed, detail, _severity = checks[row]
    assert false_claim not in detail, (row, detail)


@pytest.mark.parametrize(("row", "_false_claim"), _DEPENDENT_ROWS)
def test_a_failed_target_lookup_is_a_failing_probe_row(
    tmp_path: Path, row: str, _false_claim: str
) -> None:
    checks = _doctor_checks(_failing_reads(tmp_path))

    passed, detail, severity = checks[row]
    assert passed is False, (row, detail)
    assert severity == "error", (row, severity)
    assert detail.startswith("probe failed (could not find a target to probe): "), (row, detail)
    assert "422" in detail or "Validation Failed" in detail, (row, detail)


@pytest.mark.parametrize(("row", "empty_claim"), _DEPENDENT_ROWS)
def test_a_successful_empty_list_is_still_a_passing_skip(
    tmp_path: Path, row: str, empty_claim: str
) -> None:
    gh = _github(tmp_path, graphql_ok({"repository": {"pullRequests": _EMPTY, "issues": _EMPTY}}))

    passed, detail, severity = _doctor_checks(gh)[row]
    assert passed is True, (row, detail)
    assert severity == "warning", (row, severity)
    assert detail == f"skipped ({empty_claim} to probe)", (row, detail)

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from _fake_transport import FakeAdapter, make_github, ok
from charlie_work import doctor
from charlie_work.github_transport import GraphQLRequest, RestRequest

_DEPENDENT_ROWS = [
    ("gh field list: PR_VIEW_FIELDS", "no PR available"),
    ("gh field list: PR_CHECKS_FIELDS", "no PR available"),
    ("gh field list: ISSUE_VIEW_FIELDS", "no issue available"),
]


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

<!-- Held issue draft. Waits on: GH-D1. Not filed. File with labels bug and automated-ready once decided, then delete this file. -->

# doctor reports a failed PR or issue lookup as 'skipped (no PR/issue available to probe)' and marks the row passed

## Decision needed

When `charlie doctor` cannot look up a PR or issue to probe, should the dependent rows (`PR_VIEW_FIELDS`, `PR_CHECKS_FIELDS`, `ISSUE_VIEW_FIELDS`) be:

- **Option A (recommended):** failing findings, `passed=False` with severity `error` and detail `probe failed (could not find a target to probe): <error>`, or
- **Option B:** warning rows that still pass but name the lookup failure instead of claiming nothing exists.

Recommendation and reasoning: Option A. Every other field-list row in `_validate_gh_field_lists` reports a failed read as `passed=False` with `probe failed (...)`, so this matches the module's own convention, and doctor exists to surface exactly this kind of failure. The cost: a transient rate limit or auth failure during the list probe adds up to three more failing rows, and may flip the overall verdict in a run where every other row passed. Under either option, the text "no PR available" / "no issue available" must appear only after a successful, empty list. The Change and Tests below are written for Option A. Under Option B, drop `test_a_failed_target_lookup_is_a_failing_probe_row` and keep the other test.

Today, if the `pr list`/`issue list --json number` probe fails (transient error, auth, rate limit, or field drift on `PROBE_NUMBER_FIELDS`), doctor reports `PR_VIEW_FIELDS`, `PR_CHECKS_FIELDS` and `ISSUE_VIEW_FIELDS` as passed with "skipped (no PR available to probe)" or "skipped (no issue available to probe)". That is a false negative answer: the read failed, it did not show that the repository has no PRs or issues. Diagnostic only, never destructive.

## Evidence

- `src/charlie_work/doctor.py`, `_validate_gh_field_lists`, nested `_find_pr_number` and `_find_issue_number`: each catches `GitHubError` and falls through to `return None`. Their docstrings define `None` as "no PRs exist" / "no issues exist".
- Same function, the `field_lists` map: a `None` number makes the `ISSUE_VIEW_FIELDS`, `PR_VIEW_FIELDS` and `PR_CHECKS_FIELDS` command `None`.
- Same function, the loop: a `None` command calls `add(name, True, "skipped (no PR available to probe)", severity="warning")` (or the issue wording) and `continue`s.
- Same function, the `except GitHubError` branch of the loop: every other failed probe reports `add(name, False, f"probe failed (not a field error): {error_msg}")` or `invalid field(s): ...`.
- Reproduced: with every GraphQL read answering HTTP 422 "Validation Failed", all three rows come back as `(True, "skipped (no ... available to probe)")`. The list probe's raised error text in that setup is `gh: Validation Failed (HTTP 422)`.

## Cause

The two target-lookup helpers collapse "the read failed" and "the read succeeded and was empty" into the same `None`, and the loop can only render `None` as "nothing to probe".

## Change

- In `src/charlie_work/doctor.py`, `_validate_gh_field_lists`: change `_find_pr_number` and `_find_issue_number` to return `tuple[int | None, str | None]`, meaning `(number, error)`. On `GitHubError` return `(None, str(exc))`. On success return `(number_or_None, None)`. Update the docstrings: `(None, None)` means the list succeeded and was empty; a non-`None` error means the lookup failed.
- Unpack into `pr_number, pr_lookup_error` and `issue_number, issue_lookup_error`. Keep building `field_lists` from the numbers exactly as today.
- In the `base_cmd is None` branch: for `ISSUE_VIEW_FIELDS`, if `issue_lookup_error` is set call `add(f"gh field list: {list_name}", False, f"probe failed (could not find a target to probe): {issue_lookup_error}")` (default severity, which is `error`); otherwise keep today's `add(..., True, "skipped (no issue available to probe)", severity="warning")`. Do the same for `PR_VIEW_FIELDS` and `PR_CHECKS_FIELDS` with `pr_lookup_error` and the existing "skipped (no PR available to probe)" text.
- Must not change: the row names (`gh field list: <NAME>`), the existing "skipped (...)" strings for the empty-list case, the `add` callback signature, any other row, or `_validate_gh_field_lists`'s signature. The helpers are nested in this function and have no other callers.

## Tests

Add `tests/test_doctor_probe_target_lookup_failure.py`. All six cases fail today (detail is `skipped (no PR available to probe)` / `skipped (no issue available to probe)`, passed is `True`) and must pass after the fix.

```python
"""doctor must not read a failed probe-target lookup as "no PR/issue exists"."""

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

    def add(name: str, passed: bool, detail: str = "", severity: str = "error") -> None:
        checks[name] = (passed, detail, severity)

    doctor._validate_gh_field_lists(add, gh)
    return checks


def _failing_reads(tmp_path: Path) -> Any:
    def handler(request: Any) -> Any:
        if isinstance(request, RestRequest) and request.route.endswith("/labels"):
            return ok([{"name": "agent:queued"}])
        if isinstance(request, GraphQLRequest):
            return ok('{"message": "Validation Failed"}', status=422)
        return ok([])

    gh, _, _ = make_github(tmp_path, http=FakeAdapter("http", handler=handler))
    return gh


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
```

No existing test pins the "skipped (no ... available to probe)" text: the only occurrences are in `src/charlie_work/doctor.py`. `tests/test_doctor_label_probe.py` and `tests/test_doctor_local_backend.py` cover other rows and must stay green unchanged.

## Out of scope

- Replacing the target lookup with number-0 probes or otherwise removing these rows.
- Changing the error-phrase classification in the loop's `except GitHubError` branch.
- Changing how the overall doctor verdict or exit code is computed.

Background: docs/design/2026-12-11-deepening-gh-argv-edge.md (proposed design, not yet merged).

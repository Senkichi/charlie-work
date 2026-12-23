from __future__ import annotations

import json

from charlie_work.attachment_contracts.hook_entry import (
    ADVISORY_COMMENT_MARKER,
    parse_advisories_comment,
)
from charlie_work.attachment_contracts.model import AdvisoryRecord


def _comment(records: list[dict]) -> str:
    body = ADVISORY_COMMENT_MARKER + "\n```json\n" + json.dumps(records) + "\n```\n"
    return body


def test_non_marker_body_returns_none() -> None:
    assert parse_advisories_comment("just a regular review comment") is None
    assert parse_advisories_comment("") is None
    assert parse_advisories_comment("see " + ADVISORY_COMMENT_MARKER + " below") is None


def test_marker_present_empty_array_returns_empty_tuple() -> None:
    result = parse_advisories_comment(_comment([]))
    assert result is not None
    assert result == ()


def test_marker_present_parses_records() -> None:
    records = [
        {
            "severity": "block",
            "file": "src/foo.py",
            "identity": "Foo",
            "message": "Foo is saturated",
            "redirect": "src/foo_extra.py",
            "timestamp": "2026-08-25T00:00:00+00:00",
        },
        {
            "severity": "error",
            "file": "src/bar.py",
            "identity": "Bar",
            "message": "Bar tamper",
            "redirect": None,
            "timestamp": None,
        },
    ]
    result = parse_advisories_comment(_comment(records))
    assert result is not None
    assert result == (
        AdvisoryRecord(
            severity="block",
            file="src/foo.py",
            identity="Foo",
            message="Foo is saturated",
            redirect="src/foo_extra.py",
            timestamp="2026-08-25T00:00:00+00:00",
        ),
        AdvisoryRecord(
            severity="error",
            file="src/bar.py",
            identity="Bar",
            message="Bar tamper",
            redirect=None,
            timestamp=None,
        ),
    )


def test_old_shape_record_without_redirect_or_timestamp_parses() -> None:
    result = parse_advisories_comment(
        _comment(
            [
                {
                    "severity": "block",
                    "file": "src/old.py",
                    "identity": "Old",
                    "message": "old shape",
                }
            ]
        )
    )
    assert result is not None
    assert len(result) == 1
    rec = result[0]
    assert rec.redirect is None
    assert rec.timestamp is None


def test_malformed_elements_are_skipped_best_effort() -> None:
    result = parse_advisories_comment(
        _comment(
            [
                "not an object",
                {"severity": "block"},
                {
                    "severity": "block",
                    "file": "src/ok.py",
                    "identity": "Ok",
                    "message": "fine",
                },
            ]
        )
    )
    assert result is not None
    assert len(result) == 1
    assert result[0].identity == "Ok"


def test_marker_present_no_fence_returns_empty_tuple() -> None:
    result = parse_advisories_comment(ADVISORY_COMMENT_MARKER + "\nno fence here\n")
    assert result is not None
    assert result == ()


def test_marker_present_malformed_json_returns_empty_tuple() -> None:
    body = ADVISORY_COMMENT_MARKER + "\n```json\nnot json {{{\n```\n"
    result = parse_advisories_comment(body)
    assert result is not None
    assert result == ()


def test_marker_present_json_object_not_array_returns_empty_tuple() -> None:
    body = (
        ADVISORY_COMMENT_MARKER
        + "\n```json\n"
        + json.dumps({"severity": "block", "file": "x", "identity": "y", "message": "z"})
        + "\n```\n"
    )
    result = parse_advisories_comment(body)
    assert result is not None
    assert result == ()


def test_leading_whitespace_before_marker_still_matches() -> None:
    body = "  \n" + _comment([{"severity": "block", "file": "x", "identity": "y", "message": "z"}])
    result = parse_advisories_comment(body)
    assert result is not None
    assert len(result) == 1


def test_untagged_fence_still_parsed() -> None:
    body = (
        ADVISORY_COMMENT_MARKER
        + "\n```\n"
        + json.dumps([{"severity": "block", "file": "x", "identity": "y", "message": "z"}])
        + "\n```\n"
    )
    result = parse_advisories_comment(body)
    assert result is not None
    assert len(result) == 1

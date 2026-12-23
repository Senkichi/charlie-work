from __future__ import annotations

import json

import pytest

from _heartbeat_check_fixtures import _load_heartbeat_check
from charlie_work.attachment_contracts.hook_entry import (
    ADVISORY_COMMENT_MARKER,
    parse_advisories_comment,
)
from charlie_work.attachment_contracts.model import AdvisoryRecord
from charlie_work.cross_repo_gate import _nearest_preceding_heading
from charlie_work.github_body_scan import _fenced_block_ranges
from charlie_work.github_prose_dependencies import _is_blockquote_line
from charlie_work.rescue_review import _VERDICT_RE, _find_json_verdict, _scan_find_json_verdict
from charlie_work.rescue_review import CrossFamilyVerdict
from charlie_work.verdict_parsing import (
    _extract_verdict_from_text,
    _scan_extract_verdict_from_text,
)


@pytest.fixture(scope="module")
def hb():
    return _load_heartbeat_check()


def test_github_body_scan_fence_indent_is_container_tolerant() -> None:
    text = "prose before\n    ```\n    #999 inside over-indented fence\n    ```\nprose after\n"

    ((start, end),) = _fenced_block_ranges(text)
    assert text[start:end] == "    ```\n    #999 inside over-indented fence\n"


def test_flip_github_body_scan_backtick_in_info_string_opens_fence() -> None:
    text = "```code`sample\nshould be prose here, not code\n```\nafter\n"

    assert _fenced_block_ranges(text) == [(46, 56)]


def test_flip_cross_repo_gate_backtick_info_string_no_longer_swallows_heading() -> None:
    text = "## Real Heading\n```code`sample\n# References\nmore text\n"

    assert _nearest_preceding_heading(text) == "References"


def test_flip_verdict_parsing_desync_embedded_backticks_drops_verdict() -> None:
    payload = {"decision": "approved", "summary": "see ```py\nx=1\n``` above"}
    text = "```json\n" + json.dumps(payload) + "\n```\n"

    assert _extract_verdict_from_text(text) is None
    assert _scan_extract_verdict_from_text(text) == {
        "decision": "approved",
        "summary": "see ```py\nx=1\n``` above",
        "required_changes": [],
    }


def test_flip_verdict_parsing_tilde_fence_unsupported() -> None:
    payload = {"decision": "approved", "summary": "ok"}
    text = "~~~json\n" + json.dumps(payload) + "\n~~~\n"

    assert _extract_verdict_from_text(text) is None
    assert _scan_extract_verdict_from_text(text) == {
        "decision": "approved",
        "summary": "ok",
        "required_changes": [],
    }


def test_flip_verdict_parsing_unclosed_fence_drops_verdict() -> None:
    payload = {"decision": "approved", "summary": "ok"}
    text = "```json\n" + json.dumps(payload) + "\n"

    assert _extract_verdict_from_text(text) is None
    assert _scan_extract_verdict_from_text(text) == {
        "decision": "approved",
        "summary": "ok",
        "required_changes": [],
    }


def test_flip_rescue_review_desync_embedded_backticks_drops_verdict() -> None:
    payload = {"decision": "approved", "summary": "see ```py\nx=1\n``` above"}
    body = "```json\n" + json.dumps(payload) + "\n```\n"

    assert _find_json_verdict(body) is None
    assert _scan_find_json_verdict(body) == CrossFamilyVerdict(
        decision="approved",
        summary="see ```py\nx=1\n``` above",
        required_changes=(),
    )


def test_flip_rescue_review_tilde_fence_unsupported() -> None:
    payload = {"decision": "approved", "summary": "ok"}
    body = "~~~json\n" + json.dumps(payload) + "\n~~~\n"

    assert _find_json_verdict(body) is None
    assert _scan_find_json_verdict(body) == CrossFamilyVerdict(
        decision="approved", summary="ok", required_changes=()
    )


def test_flip_rescue_review_verdict_heading_allows_no_space() -> None:
    text = "###verdict\nApprove.\n"

    assert _VERDICT_RE.search(text) is not None


def test_flip_hook_entry_closer_length_mismatch_drops_second_record() -> None:
    first_record = [
        {
            "severity": "advise",
            "file": "x.py",
            "identity": "id1",
            "message": "first record",
            "redirect": None,
            "timestamp": "2026-01-01T00:00:00Z",
        }
    ]
    second_record = [
        {
            "severity": "block",
            "file": "y.py",
            "identity": "id2",
            "message": "second record",
            "redirect": None,
            "timestamp": "2026-01-01T00:00:00Z",
        }
    ]
    body = (
        ADVISORY_COMMENT_MARKER
        + "\n````json\n"
        + json.dumps(first_record)
        + "\n```\n"
        + json.dumps(second_record)
        + "\n````\n"
    )

    result = parse_advisories_comment(body)

    assert result == ()


def test_flip_hook_entry_tilde_fence_unsupported() -> None:
    records = [
        {
            "severity": "advise",
            "file": "x.py",
            "identity": "id1",
            "message": "m",
            "redirect": None,
            "timestamp": "2026-01-01T00:00:00Z",
        }
    ]
    body = ADVISORY_COMMENT_MARKER + "\n~~~json\n" + json.dumps(records) + "\n~~~\n"

    assert parse_advisories_comment(body) == (
        AdvisoryRecord(
            severity="advise",
            file="x.py",
            identity="id1",
            message="m",
            redirect=None,
            timestamp="2026-01-01T00:00:00Z",
        ),
    )


def test_flip_heartbeat_check_desync_embedded_backticks_leaks_mention(hb) -> None:
    text = '```json\n{"note": "```see #111 inside```", "id": 2}\n```\nAlso mentions #222 here.\n'

    assert hb._mentioned_issue_numbers(text) == {222}


def test_flip_heartbeat_check_tilde_fence_unsupported_leaks_mention(hb) -> None:
    text = "~~~\n#123 mentioned inside a tilde-fenced block\n~~~\nalso #456\n"

    assert hb._mentioned_issue_numbers(text) == {456}


def test_github_prose_dependencies_blockquote_is_container_tolerant() -> None:
    line = "     > deeply indented quote (5 spaces)"

    assert _is_blockquote_line(line) is True
    assert _is_blockquote_line("\t> tab-indented quote") is True
    assert _is_blockquote_line("not > a quote") is False


def _advisory_record_json() -> str:
    return json.dumps(
        [
            {
                "severity": "advise",
                "file": "x.py",
                "identity": "id1",
                "message": "the record",
                "redirect": None,
                "timestamp": "2026-01-01T00:00:00Z",
            }
        ]
    )


@pytest.mark.parametrize(
    "fences",
    [
        "~~~\nnote\n~~~\n```json\n{payload}\n```",
        "\t```json\n{payload}\n\t```",
    ],
    ids=["unrelated-earlier-fence", "tab-indented-payload-fence"],
)
def test_hook_entry_finds_payload_fence_beyond_first_or_indented(fences: str) -> None:
    body = f"{ADVISORY_COMMENT_MARKER}\n" + fences.format(payload=_advisory_record_json())
    result = parse_advisories_comment(body)
    assert result is not None and len(result) == 1

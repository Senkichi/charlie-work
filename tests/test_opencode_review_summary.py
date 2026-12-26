from __future__ import annotations

from pathlib import Path

import pytest

FINAL_ERROR = (
    '{"type":"error","error":{"name":"APIError","data":{"message":"Usage limit reached",'
    '"statusCode":429,"isRetryable":true,"responseBody":"{\\"type\\":\\"error\\",'
    '\\"error\\":{\\"type\\":\\"GoUsageLimitError\\"}}"}}}'
)


def test_review_session_summary_decodes_opencode_log(tmp_path: Path) -> None:
    from charlie_work.verdict_parsing import (
        REVIEW_MISS_DIED_MID_SESSION,
        _extract_review_session_summary,
    )

    log = tmp_path / "issue-7-review.claude.log"
    log.write_text(
        "\n".join(
            [
                '{"type":"step_start","part":{"id":"s1"}}',
                '{"type":"text","part":{"text":"reviewing the diff"}}',
                '{"type":"tool_use","part":{"tool":"bash"}}',
                '{"type":"step_finish","part":{}}',
                '{"type":"step_start","part":{"id":"s2"}}',
                '{"type":"text","part":{"text":"final analysis text"}}',
            ]
        ),
        encoding="utf-8",
    )
    outcome = _extract_review_session_summary(tmp_path / "missing.events.jsonl", log, 10)
    assert outcome is not None
    assert outcome.turn_count == 2
    assert outcome.tool_call_count == 1
    assert outcome.reason == REVIEW_MISS_DIED_MID_SESSION
    assert "final analysis text" in outcome.text
    assert '{"type"' not in outcome.text


def test_review_session_summary_opencode_quota_death_at_first_step_is_launch_failed(
    tmp_path: Path,
) -> None:
    from charlie_work.verdict_parsing import (
        REVIEW_MISS_LAUNCH_FAILED,
        _extract_review_session_summary,
    )

    log = tmp_path / "issue-7-review.claude.log"
    log.write_text(
        "\n".join(['{"type":"step_start","part":{"id":"s1"}}', FINAL_ERROR]),
        encoding="utf-8",
    )
    outcome = _extract_review_session_summary(tmp_path / "missing.events.jsonl", log, 10)
    assert outcome is not None
    assert outcome.reason == REVIEW_MISS_LAUNCH_FAILED
    assert outcome.did_substantial_work is False


def test_review_session_summary_opencode_quota_death_after_text_is_launch_failed(
    tmp_path: Path,
) -> None:
    from charlie_work.verdict_parsing import (
        REVIEW_MISS_LAUNCH_FAILED,
        _extract_review_session_summary,
    )

    log = tmp_path / "issue-7-review.claude.log"
    log.write_text(
        "\n".join(
            [
                '{"type":"step_start","part":{"id":"s1"}}',
                '{"type":"text","part":{"text":"starting review"}}',
                FINAL_ERROR,
            ]
        ),
        encoding="utf-8",
    )
    outcome = _extract_review_session_summary(tmp_path / "missing.events.jsonl", log, 10)
    assert outcome is not None
    assert outcome.turn_count == 1
    assert outcome.tool_call_count == 0
    assert outcome.reason == REVIEW_MISS_LAUNCH_FAILED
    assert outcome.did_substantial_work is False


_FINAL_ERROR_V2 = (
    '{"type":"error","error":{"type":"provider.quota",'
    '"message":"Usage limit reached","status":429,'
    '"response":{"body":"{\\"error\\":{\\"message\\":\\"Usage limit reached\\",'
    '\\"type\\":\\"GoUsageLimitError\\"}}"}},"retryAfterMs":3600000}'
)
_RETRY_EVENT_V2 = (
    '{"type":"retry","messageID":"msg_1","attempt":1,"nextRetryAt":1763473200000,'
    '"error":{"type":"provider.quota","message":"Usage limit reached","status":429,'
    '"response":{"body":"{\\"error\\":{\\"message\\":\\"Usage limit reached\\",'
    '\\"type\\":\\"GoUsageLimitError\\"}}"}},"retryAfterMs":3600000}'
)
_PRINT_LOG_ERROR_V2 = (
    "timestamp=2026-11-18T11:45:00.000Z level=ERROR run=ses_x "
    'message="Failed to drain Session" cause="AI.Error: Usage limit reached"'
)


@pytest.mark.parametrize(
    "death_line",
    [
        pytest.param(_FINAL_ERROR_V2, id="v2-flat-error-event"),
        pytest.param(_RETRY_EVENT_V2, id="v2-retry-event"),
        pytest.param(_PRINT_LOG_ERROR_V2, id="v2-cause-print-log"),
    ],
)
def test_review_session_summary_v2_quota_death_after_text_is_launch_failed(
    tmp_path: Path, death_line: str
) -> None:
    from charlie_work.verdict_parsing import (
        REVIEW_MISS_LAUNCH_FAILED,
        _extract_review_session_summary,
    )

    log = tmp_path / "issue-7-review.claude.log"
    log.write_text(
        "\n".join(
            [
                '{"type":"step_start","part":{"id":"s1"}}',
                '{"type":"text","part":{"text":"starting review"}}',
                death_line,
            ]
        ),
        encoding="utf-8",
    )
    outcome = _extract_review_session_summary(tmp_path / "missing.events.jsonl", log, 10)
    assert outcome is not None
    assert outcome.reason == REVIEW_MISS_LAUNCH_FAILED
    assert outcome.did_substantial_work is False
    assert "Usage limit reached" in outcome.text


def test_review_session_summary_opencode_non_quota_error_with_no_tools_is_mid_session(
    tmp_path: Path,
) -> None:
    from charlie_work.verdict_parsing import (
        REVIEW_MISS_DIED_MID_SESSION,
        _extract_review_session_summary,
    )

    log = tmp_path / "issue-7-review.claude.log"
    log.write_text(
        "\n".join(
            [
                '{"type":"step_start","part":{"id":"s1"}}',
                '{"type":"text","part":{"text":"inspecting"}}',
                '{"type":"error","error":{"name":"APIError","data":{"message":'
                '"connection reset by peer","statusCode":0}}}',
            ]
        ),
        encoding="utf-8",
    )
    outcome = _extract_review_session_summary(tmp_path / "missing.events.jsonl", log, 10)
    assert outcome is not None
    assert outcome.reason == REVIEW_MISS_DIED_MID_SESSION


def test_review_session_summary_opencode_tool_only_death_dumps_no_jsonl(
    tmp_path: Path,
) -> None:
    from charlie_work.verdict_parsing import (
        REVIEW_MISS_DIED_MID_SESSION,
        _extract_review_session_summary,
    )

    log = tmp_path / "issue-7-review.claude.log"
    log.write_text(
        "\n".join(
            [
                '{"type":"step_start","part":{"id":"s1"}}',
                '{"type":"tool_use","part":{"tool":"read","state":{"output":"x"}}}',
            ]
        ),
        encoding="utf-8",
    )
    outcome = _extract_review_session_summary(tmp_path / "missing.events.jsonl", log, 10)
    assert outcome is not None
    assert outcome.reason == REVIEW_MISS_DIED_MID_SESSION
    assert '{"type"' not in outcome.text


PRINT_LOG_ERROR = (
    "timestamp=2026-10-06T12:00:00.000Z level=ERROR "
    'message="stream error" error.error="AI_APICallError: Usage limit reached"'
)


def _oc_review_outcome(tmp_path: Path, jsonl: str, max_turns: int):
    from charlie_work.workflow import _extract_review_session_summary

    events_path = tmp_path / "issue-100-review.events.jsonl"
    log_path = tmp_path / "issue-100-review.claude.log"
    log_path.write_text(jsonl, encoding="utf-8")
    return _extract_review_session_summary(events_path, log_path, max_turns)


def test_extract_review_session_summary_bare_step_start_is_launch_failed(
    tmp_path: Path,
) -> None:
    outcome = _oc_review_outcome(
        tmp_path, '{"type":"step_start","part":{"id":"s1"}}\n', max_turns=10
    )
    assert outcome is not None
    assert outcome.turn_count == 0
    assert outcome.tool_call_count == 0
    assert outcome.reason == "launch_failed"
    assert outcome.did_substantial_work is False


def test_extract_review_session_summary_print_log_only_error_is_launch_failed(
    tmp_path: Path,
) -> None:
    outcome = _oc_review_outcome(
        tmp_path,
        '{"type":"step_start"}\n' + PRINT_LOG_ERROR + "\n",
        max_turns=10,
    )
    assert outcome is not None
    assert outcome.turn_count == 0
    assert outcome.tool_call_count == 0
    assert outcome.reason == "launch_failed"
    assert outcome.did_substantial_work is False
    assert "Usage limit reached" in outcome.text
    assert "no assistant text" not in outcome.text


def test_extract_review_session_summary_provider_death_beats_max_turns_1(
    tmp_path: Path,
) -> None:
    outcome = _oc_review_outcome(
        tmp_path,
        '{"type":"step_start","part":{"id":"s1"}}\n'
        '{"type":"text","part":{"text":"reading the diff"}}\n' + FINAL_ERROR + "\n",
        max_turns=1,
    )
    assert outcome is not None
    assert outcome.turn_count == 1
    assert outcome.tool_call_count == 0
    assert outcome.reason == "launch_failed"
    assert outcome.did_substantial_work is False


def test_claude_turn_limit_precedence_is_unchanged(tmp_path: Path) -> None:
    from charlie_work.verdict_parsing import (
        REVIEW_MISS_TURN_LIMIT,
        _extract_review_session_summary,
    )

    events = tmp_path / "issue-9-review.events.jsonl"
    events.write_text(
        '{"type":"assistant","message":{"content":[{"type":"text","text":"analysis"}]}}\n',
        encoding="utf-8",
    )
    log = tmp_path / "issue-9-review.claude.log"
    log.write_text(
        "You've hit your session limit · resets 4:40pm (America/Los_Angeles)\n",
        encoding="utf-8",
    )
    outcome = _extract_review_session_summary(events, log, max_turns=1)
    assert outcome is not None
    assert outcome.turn_count == 1
    assert outcome.tool_call_count == 0
    assert outcome.reason == REVIEW_MISS_TURN_LIMIT


def test_extract_review_session_summary_retry_steps_then_error_is_launch_failed(
    tmp_path: Path,
) -> None:
    outcome = _oc_review_outcome(
        tmp_path,
        '{"type":"step_start"}\n'
        + PRINT_LOG_ERROR
        + '\n{"type":"step_start"}\n'
        + FINAL_ERROR
        + "\n",
        max_turns=10,
    )
    assert outcome is not None
    assert outcome.turn_count == 0
    assert outcome.tool_call_count == 0
    assert outcome.reason == "launch_failed"


def test_extract_review_session_summary_retry_killed_mid_attempt_keeps_digest(
    tmp_path: Path,
) -> None:
    outcome = _oc_review_outcome(
        tmp_path,
        '{"type":"step_start"}\n' + PRINT_LOG_ERROR + '\n{"type":"step_start"}\n',
        max_turns=10,
    )
    assert outcome is not None
    assert outcome.turn_count == 0
    assert outcome.reason == "launch_failed"
    assert "Usage limit reached" in outcome.text


def test_extract_review_session_summary_post_error_text_flush_keeps_digest(
    tmp_path: Path,
) -> None:
    outcome = _oc_review_outcome(
        tmp_path,
        '{"type":"step_start"}\n' + PRINT_LOG_ERROR + '\n{"type":"text","part":{"text":""}}\n',
        max_turns=10,
    )
    assert outcome is not None
    assert outcome.turn_count == 0
    assert outcome.reason == "launch_failed"
    assert "Usage limit reached" in outcome.text


def test_extract_review_session_summary_blank_text_does_not_hide_digest(
    tmp_path: Path,
) -> None:
    outcome = _oc_review_outcome(
        tmp_path,
        '{"type":"step_start"}\n{"type":"text","part":{"text":"   "}}\n' + PRINT_LOG_ERROR + "\n",
        max_turns=10,
    )
    assert outcome is not None
    assert outcome.turn_count == 0
    assert outcome.reason == "launch_failed"
    assert "Usage limit reached" in outcome.text
    assert "no assistant text" not in outcome.text


def test_provider_digest_implies_recoverable_progress() -> None:
    from charlie_work.opencode_log import provider_error_digest
    from charlie_work.verdict_log_extraction import recover_review_log_texts

    for log in (
        FINAL_ERROR,
        '{"type":"retry","error":{"type":"provider.quota",'
        '"message":"Usage limit"},"retryAfterMs":3600000}',
        PRINT_LOG_ERROR,
    ):
        assert provider_error_digest(log) != ""
        _texts, oc = recover_review_log_texts(log)
        assert oc is not None


def test_default_throttle_markers_are_resolved_per_call_not_at_import() -> None:
    import charlie_work.verdict_log_extraction as vle
    from charlie_work.config import OrchestratorConfig

    assert not hasattr(vle, "_DEFAULT_REVIEW_THROTTLE_ERROR_MARKERS")
    assert not hasattr(vle, "_DEFAULT_REVIEW_QUOTA_ERROR_MARKERS")
    runtime = OrchestratorConfig().runtime
    assert vle._default_review_throttle_error_markers() == tuple(runtime.throttle_error_markers)
    assert vle._default_review_quota_error_markers() == tuple(runtime.quota_error_markers)

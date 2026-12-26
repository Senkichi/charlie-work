from __future__ import annotations

import json
from pathlib import Path

import pytest

from charlie_work.opencode_log import (
    carries_work_output,
    last_text_event,
    opencode_data_dir,
    provider_error_digest,
    session_progress,
)
from charlie_work.opencode_worker import DEFAULT_COMMAND_TEMPLATE

FINAL_ERROR = (
    '{"type":"error","error":{"name":"APIError","data":{"message":"Usage limit reached",'
    '"statusCode":429,"isRetryable":true,"responseBody":"{\\"type\\":\\"error\\",'
    '\\"error\\":{\\"type\\":\\"GoUsageLimitError\\"}}"}}}'
)
PRINT_LOG_ERROR = (
    "timestamp=2026-10-06T12:00:00.000Z level=ERROR "
    'message="stream error" error.error="AI_APICallError: Usage limit reached"'
)
FINAL_ERROR_V2 = (
    '{"type":"error","error":{"type":"provider.quota",'
    '"message":"Usage limit reached -- you have used your monthly budget",'
    '"status":429,"response":{"body":"{\\"error\\":{\\"message\\":'
    '\\"Usage limit reached\\",\\"type\\":\\"GoUsageLimitError\\"}}"}},"retryAfterMs":3600000}'
)
RETRY_EVENT_V2 = (
    '{"type":"retry","messageID":"msg_1","attempt":1,'
    '"nextRetryAt":1763473200000,"error":{"type":"provider.quota",'
    '"message":"Usage limit reached","status":429,'
    '"response":{"body":"{\\"error\\":{\\"message\\":\\"Usage limit reached\\",'
    '\\"type\\":\\"GoUsageLimitError\\"}}"}},"retryAfterMs":3600000}'
)
PRINT_LOG_ERROR_V2 = (
    'timestamp=2026-11-18T11:45:00.000Z level=ERROR run=ses_x message="Failed to drain Session" '
    'cause="AI.Error: Usage limit reached -- you have used your monthly budget"'
)
TOOL_OUTPUT_ONLY = (
    '{"type":"step_start"}\n'
    '{"type":"tool_use","part":{"tool":"read","state":{"output":'
    '"if \\"usage limit\\" in tail: rate limit exceeded; quota exhausted"}}}\n'
)


def _log(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "issue-1.claude.log"
    path.write_text(text, encoding="utf-8")
    return path


def test_default_command_template_is_json_stream_with_print_logs() -> None:
    assert DEFAULT_COMMAND_TEMPLATE[:2] == ("opencode", "run")
    assert "--standalone" in DEFAULT_COMMAND_TEMPLATE
    assert "--print-logs" in DEFAULT_COMMAND_TEMPLATE
    assert "--format" in DEFAULT_COMMAND_TEMPLATE
    assert "--log-level" in DEFAULT_COMMAND_TEMPLATE
    assert DEFAULT_COMMAND_TEMPLATE[DEFAULT_COMMAND_TEMPLATE.index("--log-level") + 1] == "warn"


def test_opencode_data_dir_layout(tmp_path: Path) -> None:
    assert opencode_data_dir(tmp_path, 12) == tmp_path / "opencode-data" / "issue-12"


def test_digest_keeps_final_error_event_with_status_and_body() -> None:
    digest = provider_error_digest('{"type":"step_start"}\n' + FINAL_ERROR + "\n")
    assert "Usage limit reached" in digest
    assert "status=429" in digest
    assert "GoUsageLimitError" in digest


def test_digest_keeps_print_logs_error_lines() -> None:
    digest = provider_error_digest(PRINT_LOG_ERROR + "\n")
    assert "Usage limit reached" in digest


def test_digest_drops_tool_output_and_forged_level_error_in_tool_json() -> None:
    forged = (
        '{"type":"tool_use","part":{"state":{"output":"timestamp=x level=ERROR '
        'error.error=\\"usage limit\\""}}}\n'
    )
    assert provider_error_digest(TOOL_OUTPUT_ONLY) == ""
    assert provider_error_digest(forged) == ""


def test_carries_work_output_is_the_raw_tail_precondition() -> None:
    assert carries_work_output(TOOL_OUTPUT_ONLY) is True
    assert carries_work_output('{"type":"text","part":{"text":"rate limit"}}') is True
    assert carries_work_output('{"type":"step_start"}\n{"type":"error"}') is False
    assert carries_work_output('{"type":"text","part":{"text":"   "}}') is False
    assert carries_work_output("") is False


def test_digest_resets_on_progress_event() -> None:
    text = PRINT_LOG_ERROR + '\n{"type":"text","part":{"text":"recovered"}}\n'
    assert provider_error_digest(text) == ""
    text = FINAL_ERROR + '\n{"type":"step_start"}\n' + PRINT_LOG_ERROR + "\n"
    assert provider_error_digest(text).count("Usage limit reached") == 2
    text = (
        FINAL_ERROR
        + '\n{"type":"step_start"}\n'
        + '{"type":"text","part":{"text":"working"}}\n'
        + PRINT_LOG_ERROR
        + "\n"
    )
    assert provider_error_digest(text).count("Usage limit reached") == 1


def test_last_text_event_returns_final_text_part() -> None:
    log = "\n".join(
        [
            '{"type":"step_start","part":{"id":"s1"}}',
            '{"type":"text","part":{"text":"first draft"}}',
            '{"type":"step_finish","part":{}}',
            '{"type":"step_start","part":{"id":"s2"}}',
            '{"type":"text","part":{"text":"final answer"}}',
            '{"type":"step_finish","part":{}}',
        ]
    )
    assert last_text_event(log) == "final answer"


def test_last_text_event_resets_on_later_step_tool_or_error() -> None:
    for tail in (
        '{"type":"step_start","part":{"id":"s2"}}',
        '{"type":"tool_use","part":{"tool":"bash"}}',
        '{"type":"error","error":{"name":"ProviderError","data":{}}}',
    ):
        log = "\n".join(
            [
                '{"type":"step_start","part":{"id":"s1"}}',
                '{"type":"text","part":{"text":"draft verdict here"}}',
                '{"type":"step_finish","part":{}}',
                tail,
            ]
        )
        assert last_text_event(log) is None, tail


def test_last_text_event_keeps_text_before_step_finish() -> None:
    log = "\n".join(
        [
            '{"type":"step_start"}',
            '{"type":"text","part":{"text":"the verdict"}}',
            '{"type":"step_finish"}',
        ]
    )
    assert last_text_event(log) == "the verdict"


def test_last_text_event_resets_on_print_log_error_line() -> None:
    log = "\n".join(
        [
            '{"type":"step_start","part":{"id":"s1"}}',
            '{"type":"text","part":{"text":"draft verdict"}}',
            '{"type":"step_finish","part":{}}',
            PRINT_LOG_ERROR,
        ]
    )
    assert last_text_event(log) is None


def test_last_text_event_resets_on_non_stop_step_finish() -> None:
    log = "\n".join(
        [
            '{"type":"step_start","part":{"id":"s1"}}',
            '{"type":"text","part":{"text":"mid-turn draft"}}',
            '{"type":"step_finish","part":{"reason":"tool-calls"}}',
        ]
    )
    assert last_text_event(log) is None


@pytest.mark.parametrize("reason", ["stop", "end-turn", "", None])
def test_last_text_event_keeps_text_before_terminal_step_finish(
    reason: str | None,
) -> None:
    part = {} if reason is None else {"reason": reason}
    log = "\n".join(
        [
            '{"type":"step_start","part":{"id":"s1"}}',
            '{"type":"text","part":{"text":"final answer"}}',
            json.dumps({"type": "step_finish", "part": part}),
        ]
    )
    assert last_text_event(log) == "final answer"


def test_last_text_event_skips_malformed_lines() -> None:
    log = "\n".join(
        [
            '{"type":"text","part":{"text":"good"}}',
            '{"type":"text","part":{"text":"TRUNCATED',
        ]
    )
    assert last_text_event(log) == "good"


def test_session_progress_counts_turns_tools_and_texts() -> None:
    log = "\n".join(
        [
            '{"type":"step_start","part":{"id":"s1"}}',
            '{"type":"text","part":{"text":"looking at diff"}}',
            '{"type":"tool_use","part":{"tool":"read"}}',
            '{"type":"tool_use","part":{"tool":"bash"}}',
            '{"type":"text","part":{"text":"final analysis"}}',
            '{"type":"step_finish","part":{}}',
        ]
    )
    progress = session_progress(log)
    assert progress is not None
    assert progress.turn_count == 1
    assert progress.tool_call_count == 2
    assert progress.texts == ("looking at diff", "final analysis")


def test_session_progress_includes_error_events_as_text() -> None:
    progress = session_progress(FINAL_ERROR)
    assert progress is not None
    assert progress.turn_count == 0
    assert progress.tool_call_count == 0
    assert progress.texts and "opencode error:" in progress.texts[0]


def test_session_progress_discounts_step_that_died_before_any_output() -> None:
    log = "\n".join(
        [
            '{"type":"step_start","part":{"id":"s1"}}',
            FINAL_ERROR,
        ]
    )
    progress = session_progress(log)
    assert progress is not None
    assert progress.turn_count == 0
    assert progress.tool_call_count == 0


def test_session_progress_second_error_does_not_double_discount() -> None:
    log = "\n".join(
        [
            '{"type":"step_start","part":{"id":"s1"}}',
            '{"type":"error","error":{"name":"APIError","data":{}}}',
            FINAL_ERROR,
        ]
    )
    progress = session_progress(log)
    assert progress is not None
    assert progress.turn_count == 0


def test_session_progress_step_with_output_counts_before_error() -> None:
    for output in (
        '{"type":"text","part":{"text":"looking"}}',
        '{"type":"tool_use","part":{"tool":"read"}}',
    ):
        log = "\n".join(['{"type":"step_start","part":{"id":"s1"}}', output, FINAL_ERROR])
        progress = session_progress(log)
        assert progress is not None
        assert progress.turn_count == 1, output


def test_session_progress_bare_step_start_is_not_a_turn() -> None:
    progress = session_progress('{"type":"step_start","part":{"id":"s1"}}\n')
    assert progress is not None
    assert progress.turn_count == 0
    assert progress.tool_call_count == 0


def test_session_progress_retry_step_starts_all_discount() -> None:
    log = (
        '{"type":"step_start"}\n'
        + PRINT_LOG_ERROR
        + '\n{"type":"step_start"}\n'
        + FINAL_ERROR
        + "\n"
    )
    progress = session_progress(log)
    assert progress is not None
    assert progress.turn_count == 0
    assert progress.tool_call_count == 0


def test_session_progress_print_log_error_surfaces_digest_text() -> None:
    progress = session_progress('{"type":"step_start"}\n' + PRINT_LOG_ERROR + "\n")
    assert progress is not None
    assert progress.turn_count == 0
    assert progress.tool_call_count == 0
    assert any("Usage limit reached" in t for t in progress.texts)


@pytest.mark.parametrize("blank", ["", "   ", " \t "])
def test_session_progress_ignores_blank_text_parts(blank: str) -> None:
    log = (
        '{"type":"step_start"}\n'
        + json.dumps({"type": "text", "part": {"text": blank}}, separators=(",", ":"))
        + "\n"
    )
    progress = session_progress(log)
    assert progress is not None
    assert progress.turn_count == 0
    assert progress.texts == ()


def test_session_progress_truncated_text_line_is_not_step_output() -> None:
    log = '{"type":"step_start"}\n{"type":"text","part":{"text":"TRUNC'
    progress = session_progress(log)
    assert progress is not None
    assert progress.turn_count == 0
    assert progress.texts == ()


def test_last_text_event_blank_text_does_not_displace_final() -> None:
    log = "\n".join(
        [
            '{"type":"step_start"}',
            '{"type":"text","part":{"text":"the verdict"}}',
            '{"type":"text","part":{"text":"   "}}',
        ]
    )
    assert last_text_event(log) == "the verdict"


def test_last_text_event_truncated_step_finish_resets() -> None:
    log = "\n".join(
        [
            '{"type":"step_start"}',
            '{"type":"text","part":{"text":"mid-turn draft"}}',
            '{"type":"step_finish","part":{"reason":"tool-calls',
        ]
    )
    assert last_text_event(log) is None


def test_digest_keeps_stream_error_past_bare_step_start() -> None:
    log = '{"type":"step_start"}\n' + PRINT_LOG_ERROR + '\n{"type":"step_start"}\n'
    digest = provider_error_digest(log)
    assert "Usage limit reached" in digest


def test_digest_keeps_stream_error_past_empty_text_flush() -> None:
    log = '{"type":"step_start"}\n' + PRINT_LOG_ERROR + '\n{"type":"text","part":{"text":""}}\n'
    digest = provider_error_digest(log)
    assert "Usage limit reached" in digest


def test_digest_keeps_error_past_step_finish() -> None:
    log = FINAL_ERROR + '\n{"type":"step_finish","part":{"reason":"error"}}\n'
    assert provider_error_digest(log).count("Usage limit reached") == 1
    progress = session_progress(
        '{"type":"step_start"}\n'
        + PRINT_LOG_ERROR
        + '\n{"type":"step_finish","part":{"reason":"stop"}}\n'
    )
    assert progress is not None
    assert any("Usage limit reached" in t for t in progress.texts)


def test_digest_keeps_error_past_unknown_future_kind() -> None:
    log = PRINT_LOG_ERROR + '\n{"type":"futurekind"}\n'
    assert provider_error_digest(log) != ""


def test_digest_still_resets_on_tool_use() -> None:
    log = PRINT_LOG_ERROR + '\n{"type":"tool_use"}\n'
    assert provider_error_digest(log) == ""


def test_session_progress_returns_none_for_claude_stream_json() -> None:
    claude_log = "\n".join(
        [
            '{"type":"system","subtype":"init"}',
            '{"type":"assistant","message":{"content":[{"type":"text","text":"hi"}]}}',
            '{"type":"result","result":"done"}',
        ]
    )
    assert session_progress(claude_log) is None


def test_extract_verdict_from_log_text_decodes_opencode_jsonl() -> None:
    from charlie_work.verdict_log_extraction import extract_verdict_from_log_text

    fence = (
        'Final verdict:\n```json\n{\n  "decision": "approved",\n'
        '  "summary": "lgtm",\n  "required_changes": []\n}\n```\n'
    )
    log = "\n".join(
        [
            '{"type":"step_start","part":{"id":"s1"}}',
            json.dumps(
                {"type": "text", "part": {"text": "analysis first\n\n" + fence}},
                separators=(",", ":"),
            ),
            '{"type":"step_finish","part":{}}',
        ]
    )
    verdict = extract_verdict_from_log_text(log)
    assert verdict is not None
    assert verdict["decision"] == "approved"
    assert verdict["summary"] == "lgtm"


def test_extract_verdict_ignores_draft_before_failed_final_step() -> None:
    from charlie_work.verdict_log_extraction import extract_verdict_from_log_text

    draft = '```json\n{"decision":"approved","summary":"draft","required_changes":[]}\n```'
    log = "\n".join(
        [
            json.dumps(
                {"type": "text", "part": {"text": "maybe:\n" + draft}},
                separators=(",", ":"),
            ),
            '{"type":"step_finish","part":{}}',
            '{"type":"step_start","part":{"id":"s2"}}',
            '{"type":"tool_use","part":{"tool":"bash"}}',
            '{"type":"error","error":{"name":"ProviderError","data":{}}}',
        ]
    )
    assert extract_verdict_from_log_text(log) is None


def test_extract_verdict_prefers_final_text_over_earlier_echo() -> None:
    from charlie_work.verdict_log_extraction import extract_verdict_from_log_text

    echo = '```json\n{"decision":"approved","summary":"echo","required_changes":[]}\n```'
    real = '```json\n{"decision":"request_changes","summary":"real","required_changes":["x"]}\n```'
    log = "\n".join(
        [
            json.dumps(
                {"type": "text", "part": {"text": "the format:\n" + echo}},
                separators=(",", ":"),
            ),
            '{"type":"step_finish","part":{}}',
            '{"type":"step_start","part":{"id":"s2"}}',
            '{"type":"tool_use","part":{"tool":"read"}}',
            json.dumps(
                {"type": "text", "part": {"text": "Verdict:\n" + real}},
                separators=(",", ":"),
            ),
            '{"type":"step_finish","part":{}}',
        ]
    )
    verdict = extract_verdict_from_log_text(log)
    assert verdict is not None
    assert verdict["decision"] == "request_changes"


def test_digest_decodes_v2_flat_error_event() -> None:
    digest = provider_error_digest('{"type":"step_start"}\n' + FINAL_ERROR_V2 + "\n")
    assert "provider.quota" in digest
    assert "status=429" in digest
    assert "Usage limit reached" in digest
    assert "GoUsageLimitError" in digest
    assert "retry-after-ms=3600000" in digest


def test_digest_collects_v2_retry_events() -> None:
    log = "\n".join(
        ['{"type":"step_start","part":{"id":"s1"}}', RETRY_EVENT_V2, '{"type":"step_start"}']
    )
    digest = provider_error_digest(log)
    assert "provider.quota" in digest
    assert "retry-after-ms=3600000" in digest
    log = RETRY_EVENT_V2 + '\n{"type":"text","part":{"text":"recovered"}}\n'
    assert provider_error_digest(log) == ""


def test_digest_decodes_v2_print_log_cause_line() -> None:
    digest = provider_error_digest(PRINT_LOG_ERROR_V2 + "\n")
    assert "Usage limit reached" in digest


@pytest.mark.parametrize(
    "log_text",
    [
        pytest.param('{"type":"step_start"}\n' + FINAL_ERROR_V2 + "\n", id="flat-error-event"),
        pytest.param(RETRY_EVENT_V2 + "\n", id="retry-event"),
        pytest.param(PRINT_LOG_ERROR_V2 + "\n", id="cause-print-log"),
    ],
)
def test_v2_shapes_classify_quota_and_throttle(tmp_path: Path, log_text: str) -> None:
    from charlie_work.config import OrchestratorConfig
    from charlie_work.verdict_log_extraction import _log_died_on_provider_error

    runtime = OrchestratorConfig().runtime
    path = _log(tmp_path, log_text)
    assert _log_died_on_provider_error(
        path, runtime.throttle_error_markers, runtime.quota_error_markers
    )


def test_last_text_event_resets_on_v2_retry_event() -> None:
    log = "\n".join(
        [
            '{"type":"step_start","part":{"id":"s1"}}',
            '{"type":"text","part":{"text":"Verdict:\\ndraft"}}',
            RETRY_EVENT_V2,
        ]
    )
    assert last_text_event(log) is None


def test_last_text_event_resets_on_v2_error_event() -> None:
    log = "\n".join(
        [
            '{"type":"step_start","part":{"id":"s1"}}',
            '{"type":"text","part":{"text":"Verdict:\\ndraft"}}',
            FINAL_ERROR_V2,
        ]
    )
    assert last_text_event(log) is None


def test_session_progress_v2_retry_is_not_a_turn() -> None:
    log = "\n".join(
        [
            '{"type":"step_start","part":{"id":"s1"}}',
            RETRY_EVENT_V2,
            '{"type":"step_start","part":{"id":"s2"}}',
            FINAL_ERROR_V2,
        ]
    )
    progress = session_progress(log)
    assert progress is not None
    assert progress.turn_count == 0
    assert progress.tool_call_count == 0
    assert progress.texts and "Usage limit reached" in progress.texts[-1]


def test_session_progress_v2_retry_after_text_discounts_open_step() -> None:
    log = "\n".join(
        [
            '{"type":"step_start","part":{"id":"s1"}}',
            '{"type":"text","part":{"text":"starting review"}}',
            RETRY_EVENT_V2,
            '{"type":"step_start","part":{"id":"s2"}}',
        ]
    )
    progress = session_progress(log)
    assert progress is not None
    assert progress.turn_count == 1

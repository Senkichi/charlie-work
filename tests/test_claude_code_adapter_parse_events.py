from __future__ import annotations

from pathlib import Path

from charlie_work.claude_code import (
    ClaudeProgress,
    parse_claude_events,
)


def test_parse_claude_events_file_not_exists(tmp_path: Path) -> None:
    events_path = tmp_path / "issue-1.events.jsonl"
    result: ClaudeProgress | None = parse_claude_events(events_path)
    assert result is None


def test_parse_claude_events_empty_file(tmp_path: Path) -> None:
    events_path = tmp_path / "issue-1.events.jsonl"
    events_path.write_text("", encoding="utf-8")
    result: ClaudeProgress | None = parse_claude_events(events_path)
    assert result is None


def test_parse_claude_events_wellformed(tmp_path: Path) -> None:
    events_path = tmp_path / "issue-1.events.jsonl"
    events = [
        '{"type": "user_message"}',
        '{"type": "assistant_message"}',
        '{"type": "tool_call"}',
        '{"type": "tool_call"}',
        '{"type": "assistant_message", "tokens": 1000, "cost_usd": 0.01}',
        '{"type": "tool_call"}',
        '{"type": "assistant_message", "tokens": 1500, "cost_usd": 0.015}',
    ]
    events_path.write_text("\n".join(events), encoding="utf-8")

    result: ClaudeProgress | None = parse_claude_events(events_path)
    assert result is not None
    assert result.tool_call_count == 3
    assert result.turn_count == 4
    assert result.tokens == 1500
    assert result.cost_usd == 0.015


def test_parse_claude_events_truncated_final_line(tmp_path: Path) -> None:
    events_path = tmp_path / "issue-1.events.jsonl"
    events = [
        '{"type": "user_message"}',
        '{"type": "tool_call"}',
        '{"type": "assistant_message", "tokens": 500',
    ]
    events_path.write_text("\n".join(events), encoding="utf-8")

    result: ClaudeProgress | None = parse_claude_events(events_path)
    assert result is not None
    assert result.tool_call_count == 1
    assert result.turn_count == 1
    assert result.tokens is None


def test_parse_claude_events_malformed_lines_skipped(tmp_path: Path) -> None:
    events_path = tmp_path / "issue-1.events.jsonl"
    events = [
        '{"type": "user_message"}',
        "not valid json",
        '{"type": "tool_call"}',
        '{"type": "assistant_message"}',
        "also not json",
        '{"type": "tool_call"}',
    ]
    events_path.write_text("\n".join(events), encoding="utf-8")

    result: ClaudeProgress | None = parse_claude_events(events_path)
    assert result is not None
    assert result.tool_call_count == 2
    assert result.turn_count == 2


def test_parse_claude_events_only_malformed_returns_none(tmp_path: Path) -> None:
    events_path = tmp_path / "issue-1.events.jsonl"
    events_path.write_text("not json\nalso not json", encoding="utf-8")

    result: ClaudeProgress | None = parse_claude_events(events_path)
    assert result is None


def test_parse_claude_events_non_dict_events_skipped(tmp_path: Path) -> None:
    events_path = tmp_path / "issue-1.events.jsonl"
    events = [
        '{"type": "user_message"}',
        '["array", "value"]',
        '{"type": "tool_call"}',
        '"string value"',
        '{"type": "assistant_message"}',
    ]
    events_path.write_text("\n".join(events), encoding="utf-8")

    result: ClaudeProgress | None = parse_claude_events(events_path)
    assert result is not None
    assert result.tool_call_count == 1
    assert result.turn_count == 2

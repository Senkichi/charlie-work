from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

from charlie_work.claude_code import parse_claude_events
from charlie_work.state import load_state
from charlie_work.workflow import (
    _parse_review_verdict_from_events,
    _parse_review_verdict_from_files,
    _parse_review_verdict_from_log,
)
from _review_fixtures import (
    _dispatch_reviews_app,
    _make_dead_review_sidecar,
    _set_review_dispatched_state,
    _write_review_packet,
)

VERDICT_TEXT = (
    "Review complete. Final verdict:\n\n```json\n"
    '{\n  "decision": "approved",\n  "summary": "lgtm",\n  "required_changes": []\n}\n```\n'
)


def _assistant_event(*blocks: dict) -> str:
    return json.dumps(
        {"type": "assistant", "message": {"role": "assistant", "content": list(blocks)}}
    )


def _result_event(result_text: str) -> str:
    return json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "result": result_text,
            "num_turns": 20,
            "total_cost_usd": 1.51,
            "usage": {"input_tokens": 1200, "output_tokens": 900},
        }
    )


def _stream_json_log(*lines: str) -> str:
    return "\n".join(lines) + "\n"


def test_log_parser_finds_verdict_in_stream_json_result_event(tmp_path: Path) -> None:
    log = tmp_path / "review.claude.log"
    log.write_text(
        _stream_json_log(
            json.dumps({"type": "system", "subtype": "init"}),
            _assistant_event({"type": "text", "text": "Analyzing the diff..."}),
            _result_event(VERDICT_TEXT),
        ),
        encoding="utf-8",
    )

    verdict = _parse_review_verdict_from_log(log)

    assert verdict is not None
    assert verdict["decision"] == "approved"
    assert verdict["summary"] == "lgtm"
    assert verdict["required_changes"] == []


def test_log_parser_finds_verdict_in_stream_json_assistant_text(tmp_path: Path) -> None:
    log = tmp_path / "review.claude.log"
    log.write_text(
        _stream_json_log(
            _assistant_event({"type": "text", "text": "Looking at tests..."}),
            _assistant_event({"type": "text", "text": VERDICT_TEXT}),
        ),
        encoding="utf-8",
    )

    verdict = _parse_review_verdict_from_log(log)

    assert verdict is not None
    assert verdict["decision"] == "approved"


def test_log_parser_prefers_final_output_over_earlier_draft(tmp_path: Path) -> None:
    draft = VERDICT_TEXT.replace('"approved"', '"blocked"').replace(
        '"lgtm"', '"draft — do not use"'
    )
    log = tmp_path / "review.claude.log"
    log.write_text(
        _stream_json_log(
            _assistant_event({"type": "text", "text": draft}),
            _result_event(VERDICT_TEXT),
        ),
        encoding="utf-8",
    )

    verdict = _parse_review_verdict_from_log(log)

    assert verdict is not None
    assert verdict["decision"] == "approved"


def test_log_parser_no_final_verdict_does_not_resurrect_earlier_fence(tmp_path: Path) -> None:
    prompt_echo = (
        "The output format I must follow at the end is:\n```json\n"
        '{"decision": "approved", "summary": "<concise summary>", "required_changes": []}\n```\n'
    )
    log = tmp_path / "review.claude.log"
    log.write_text(
        _stream_json_log(
            _assistant_event({"type": "text", "text": prompt_echo}),
            _assistant_event({"type": "text", "text": "Still reviewing the diff..."}),
            _result_event("I ran out of turns before finishing my review."),
        ),
        encoding="utf-8",
    )

    assert _parse_review_verdict_from_log(log) is None


def test_log_parser_killed_session_only_last_assistant_text_counts(tmp_path: Path) -> None:
    log = tmp_path / "review.claude.log"
    log.write_text(
        _stream_json_log(
            _assistant_event({"type": "text", "text": VERDICT_TEXT.replace("lgtm", "draft")}),
            _assistant_event({"type": "text", "text": "Re-checking one more file..."}),
        ),
        encoding="utf-8",
    )

    assert _parse_review_verdict_from_log(log) is None


def test_log_parser_ignores_verdict_in_thinking_blocks(tmp_path: Path) -> None:
    log = tmp_path / "review.claude.log"
    log.write_text(
        _stream_json_log(
            _assistant_event({"type": "thinking", "thinking": VERDICT_TEXT, "signature": "x"}),
        ),
        encoding="utf-8",
    )

    assert _parse_review_verdict_from_log(log) is None


def test_log_parser_plain_text_log_unchanged(tmp_path: Path) -> None:
    log = tmp_path / "review.claude.log"
    log.write_text(VERDICT_TEXT, encoding="utf-8")

    verdict = _parse_review_verdict_from_log(log)

    assert verdict is not None
    assert verdict["decision"] == "approved"


def test_events_parser_handles_real_stream_json_schema(tmp_path: Path) -> None:
    events = tmp_path / "review.events.jsonl"
    events.write_text(
        _stream_json_log(
            json.dumps({"type": "system", "subtype": "init"}),
            _result_event(VERDICT_TEXT),
        ),
        encoding="utf-8",
    )

    verdict = _parse_review_verdict_from_events(events, started_at=_session_start())

    assert verdict is not None
    assert verdict["decision"] == "approved"


def test_events_parser_still_handles_legacy_assistant_message(tmp_path: Path) -> None:
    events = tmp_path / "review.events.jsonl"
    events.write_text(
        json.dumps({"type": "assistant_message", "content": VERDICT_TEXT}) + "\n",
        encoding="utf-8",
    )

    verdict = _parse_review_verdict_from_events(events, started_at=_session_start())

    assert verdict is not None
    assert verdict["decision"] == "approved"


def _session_start() -> str:
    return _utc_iso(datetime.now(UTC) - timedelta(minutes=10))


def test_events_parser_ignores_events_file_from_an_earlier_round(tmp_path: Path) -> None:
    events = tmp_path / "review.events.jsonl"
    events.write_text(_stream_json_log(_result_event(VERDICT_TEXT)), encoding="utf-8")
    stale = (datetime.now(UTC) - timedelta(hours=1)).timestamp()
    os.utime(events, (stale, stale))

    assert _parse_review_verdict_from_events(events, started_at=_session_start()) is None


def test_events_parser_requires_started_at(tmp_path: Path) -> None:
    events = tmp_path / "review.events.jsonl"
    events.write_text(_stream_json_log(_result_event(VERDICT_TEXT)), encoding="utf-8")

    assert _parse_review_verdict_from_events(events, started_at=None) is None
    assert _parse_review_verdict_from_events(events, started_at="not-a-time") is None


def _utc_iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def test_file_fallback_recovers_verdict_from_referenced_md(tmp_path: Path) -> None:
    md = tmp_path / "adversarial-review-packet.md"
    md.write_text("# Review\n\nDetails...\n\n" + VERDICT_TEXT, encoding="utf-8")

    log = tmp_path / "review.claude.log"
    log.write_text(
        _stream_json_log(_result_event(f"Full review written to `{md}` with the verdict.")),
        encoding="utf-8",
    )

    started_at = _utc_iso(datetime.now(UTC) - timedelta(minutes=10))
    hit = _parse_review_verdict_from_files(log, tmp_path / "no-packet-dir", started_at)

    assert hit is not None
    verdict, source = hit
    assert verdict["decision"] == "approved"
    assert source == str(md)


def test_file_fallback_ignores_stale_md(tmp_path: Path) -> None:
    md = tmp_path / "adversarial-review-packet.md"
    md.write_text(VERDICT_TEXT, encoding="utf-8")
    stale = (datetime.now(UTC) - timedelta(hours=6)).timestamp()
    os.utime(md, (stale, stale))

    log = tmp_path / "review.claude.log"
    log.write_text(
        _stream_json_log(_result_event(f"Full review written to `{md}`.")),
        encoding="utf-8",
    )

    started_at = _utc_iso(datetime.now(UTC) - timedelta(minutes=10))
    assert _parse_review_verdict_from_files(log, tmp_path / "no-packet-dir", started_at) is None


def test_file_fallback_never_reads_the_packet_dir(tmp_path: Path) -> None:
    packet_dir = tmp_path / "pr-100"
    packet_dir.mkdir()
    (packet_dir / "review-prompt.md").write_text(VERDICT_TEXT, encoding="utf-8")

    log = tmp_path / "review.claude.log"
    log.write_text(
        _stream_json_log(_result_event("Review done, see the packet directory.")),
        encoding="utf-8",
    )

    started_at = _utc_iso(datetime.now(UTC) - timedelta(minutes=10))
    assert _parse_review_verdict_from_files(log, packet_dir, started_at) is None


def test_file_fallback_bogus_mentions_do_not_starve_a_real_file(tmp_path: Path) -> None:
    packet_dir = tmp_path / "pr-100"
    packet_dir.mkdir()
    real = tmp_path / "reviewer-notes.md"
    real.write_text(VERDICT_TEXT, encoding="utf-8")

    bogus = " ".join(f"`C:\\reviewed\\file-{i}.md`" for i in range(10))
    log = tmp_path / "review.claude.log"
    log.write_text(
        _stream_json_log(_result_event(f"Files I examined: {bogus}. Review at `{real}`.")),
        encoding="utf-8",
    )

    started_at = _utc_iso(datetime.now(UTC) - timedelta(minutes=10))
    hit = _parse_review_verdict_from_files(log, packet_dir, started_at)

    assert hit is not None
    verdict, source = hit
    assert verdict["decision"] == "approved"
    assert source == str(real)


def test_file_fallback_requires_started_at(tmp_path: Path) -> None:
    md = tmp_path / "review.md"
    md.write_text(VERDICT_TEXT, encoding="utf-8")
    log = tmp_path / "review.claude.log"
    log.write_text(
        _stream_json_log(_result_event(f"see `{md}`")),
        encoding="utf-8",
    )

    assert _parse_review_verdict_from_files(log, tmp_path, None) is None
    assert _parse_review_verdict_from_files(log, tmp_path, "not-a-timestamp") is None


def _suppress_events_db_writes(monkeypatch) -> None:
    for target in (
        "charlie_work.instrumentation.log_event",
        "charlie_work.labels.log_event",
        "charlie_work.write_gate.log_event",
    ):
        monkeypatch.setattr(target, lambda *a, **k: None)


def test_reap_records_verdict_from_stream_json_log(monkeypatch, tmp_path: Path) -> None:
    prs = [
        {
            "number": 100,
            "title": "Fix #10",
            "url": "https://example.test/pull/100",
            "headRefName": "agent/issue-10-fix",
            "baseRefName": "main",
            "headRefOid": "sha-100",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #10",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        }
    ]
    app = _dispatch_reviews_app(tmp_path, prs=prs)
    _write_review_packet(tmp_path, 100, "sha-100")
    reviews_dir = app._layout.reviews_dir

    log_text = _stream_json_log(
        json.dumps({"type": "system", "subtype": "init"}),
        _assistant_event({"type": "text", "text": "Reviewing..."}),
        _result_event(VERDICT_TEXT),
    )
    _make_dead_review_sidecar(reviews_dir, 100, log_text)
    _set_review_dispatched_state(app, 100, 10, "2026-07-06T12:00:00Z")
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: False)
    _suppress_events_db_writes(monkeypatch)

    result = app._reap_review_verdicts(reviews_dir)

    assert result["recorded"] == [
        {"pr": 100, "issue": 10, "decision": "approved", "verdict_source": "log"}
    ]
    state = load_state(app.paths.state_file)
    assert state["prs"]["100"]["review_dispatch_status"] == "review_dispatch_completed"


def test_reap_records_verdict_via_file_fallback(monkeypatch, tmp_path: Path) -> None:
    prs = [
        {
            "number": 100,
            "title": "Fix #10",
            "url": "https://example.test/pull/100",
            "headRefName": "agent/issue-10-fix",
            "baseRefName": "main",
            "headRefOid": "sha-100",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #10",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        }
    ]
    app = _dispatch_reviews_app(tmp_path, prs=prs)
    _write_review_packet(tmp_path, 100, "sha-100")
    reviews_dir = app._layout.reviews_dir

    md = tmp_path / "plans" / "adversarial-review-notes.md"
    md.parent.mkdir(parents=True)
    md.write_text("# Full review\n\n...analysis...\n\n" + VERDICT_TEXT, encoding="utf-8")

    log_text = _stream_json_log(
        _result_event(f"Full review written to `{md}` with the verdict JSON block at the end.")
    )
    started_at = _utc_iso(datetime.now(UTC) - timedelta(minutes=5))
    _make_dead_review_sidecar(reviews_dir, 100, log_text, started_at=started_at)
    _set_review_dispatched_state(app, 100, 10, started_at)
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: False)
    _suppress_events_db_writes(monkeypatch)

    result = app._reap_review_verdicts(reviews_dir)

    assert result["recorded"] == [
        {"pr": 100, "issue": 10, "decision": "approved", "verdict_source": f"file:{md}"}
    ]
    state = load_state(app.paths.state_file)
    assert state["prs"]["100"]["review_dispatch_status"] == "review_dispatch_completed"


def test_reap_does_not_record_previous_rounds_events_verdict(monkeypatch, tmp_path: Path) -> None:
    prs = [
        {
            "number": 100,
            "title": "Fix #10",
            "url": "https://example.test/pull/100",
            "headRefName": "agent/issue-10-fix",
            "baseRefName": "main",
            "headRefOid": "sha-100",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #10",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        }
    ]
    app = _dispatch_reviews_app(tmp_path, prs=prs)
    _write_review_packet(tmp_path, 100, "sha-100")
    reviews_dir = app._layout.reviews_dir
    reviews_dir.mkdir(parents=True, exist_ok=True)

    previous_round = reviews_dir / "issue-100-review.events.jsonl"
    previous_round.write_text(_stream_json_log(_result_event(VERDICT_TEXT)), encoding="utf-8")
    stale = (datetime.now(UTC) - timedelta(hours=1)).timestamp()
    os.utime(previous_round, (stale, stale))

    started_at = _utc_iso(datetime.now(UTC) - timedelta(minutes=5))
    _make_dead_review_sidecar(
        reviews_dir, 100, "Tool execution was rejected by the user\n", started_at=started_at
    )
    _set_review_dispatched_state(app, 100, 10, started_at)
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: False)
    _suppress_events_db_writes(monkeypatch)

    result = app._reap_review_verdicts(reviews_dir)

    assert result["recorded"] == []
    state = load_state(app.paths.state_file)
    assert state["prs"]["100"].get("decision") is None
    assert state["prs"]["100"]["review_dispatch_status"] != "review_dispatch_completed"


def test_reap_still_records_verdict_from_this_sessions_events_file(
    monkeypatch, tmp_path: Path
) -> None:
    prs = [
        {
            "number": 100,
            "title": "Fix #10",
            "url": "https://example.test/pull/100",
            "headRefName": "agent/issue-10-fix",
            "baseRefName": "main",
            "headRefOid": "sha-100",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #10",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        }
    ]
    app = _dispatch_reviews_app(tmp_path, prs=prs)
    _write_review_packet(tmp_path, 100, "sha-100")
    reviews_dir = app._layout.reviews_dir
    reviews_dir.mkdir(parents=True, exist_ok=True)
    (reviews_dir / "issue-100-review.events.jsonl").write_text(
        _stream_json_log(_result_event(VERDICT_TEXT)), encoding="utf-8"
    )

    started_at = _utc_iso(datetime.now(UTC) - timedelta(minutes=5))
    _make_dead_review_sidecar(reviews_dir, 100, "truncated log\n", started_at=started_at)
    _set_review_dispatched_state(app, 100, 10, started_at)
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: False)
    _suppress_events_db_writes(monkeypatch)

    result = app._reap_review_verdicts(reviews_dir)

    assert result["recorded"] == [
        {"pr": 100, "issue": 10, "decision": "approved", "verdict_source": "events"}
    ]


def test_parse_claude_events_real_stream_json_metrics(tmp_path: Path) -> None:
    events = tmp_path / "review.events.jsonl"
    events.write_text(
        _stream_json_log(
            json.dumps({"type": "system", "subtype": "init"}),
            _assistant_event(
                {"type": "text", "text": "Working..."},
                {"type": "tool_use", "id": "t1", "name": "Read", "input": {}},
                {"type": "tool_use", "id": "t2", "name": "Grep", "input": {}},
            ),
            _assistant_event({"type": "text", "text": "Done."}),
            _result_event("final"),
        ),
        encoding="utf-8",
    )

    progress = parse_claude_events(events)

    assert progress is not None
    assert progress.tool_call_count == 2
    assert progress.turn_count == 20
    assert progress.tokens == 2100
    assert progress.cost_usd == 1.51

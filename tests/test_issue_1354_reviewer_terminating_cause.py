from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from charlie_work.state import load_state, state_lock
from charlie_work.verdict_parsing import (
    CAUSE_UNKNOWN,
    _extract_terminating_cause,
    _extract_review_session_summary,
)

from _review_fixtures import (
    _dispatch_reviews_app,
    _make_dead_review_sidecar,
    _set_review_dispatched_state,
    _write_review_events,
    _write_review_packet,
)

_PR = {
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


def test_extract_terminating_cause_from_result_event(tmp_path: Path) -> None:
    result_event = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "api_error_status": None,
        "terminal_reason": "completed",
        "stop_reason": "end_turn",
        "num_turns": 14,
        "total_cost_usd": 0.96,
        "result": "## Decision: Approved",
    }
    events_path = tmp_path / "issue-100-review.events.jsonl"
    events_path.write_text(json.dumps(result_event) + "\n", encoding="utf-8")

    cause = _extract_terminating_cause(events_path, events_path)

    assert cause["result_event"] == "present"
    assert cause["is_error"] is False
    assert cause["subtype"] == "success"
    assert cause["terminal_reason"] == "completed"
    assert cause["stop_reason"] == "end_turn"
    assert cause["api_error_status"] is None
    assert cause["cause"] == "result_ok:completed"


def test_extract_terminating_cause_from_error_result_event(tmp_path: Path) -> None:
    result_event = {
        "type": "result",
        "subtype": "error",
        "is_error": True,
        "api_error_status": 529,
        "terminal_reason": "api_error",
        "stop_reason": "api_error",
        "result": "API overloaded",
    }
    events_path = tmp_path / "issue-100-review.events.jsonl"
    events_path.write_text(json.dumps(result_event) + "\n", encoding="utf-8")

    cause = _extract_terminating_cause(events_path, events_path)

    assert cause["result_event"] == "present"
    assert cause["is_error"] is True
    assert cause["api_error_status"] == 529
    assert cause["cause"] == "result_error:error"


def test_extract_terminating_cause_absent_result_event_stream_cut(
    tmp_path: Path,
) -> None:
    lines = [
        json.dumps(
            {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": "Analyzing..."}]},
            }
        ),
        json.dumps({"type": "system", "subtype": "thinking_tokens"}),
    ]
    events_path = tmp_path / "issue-100-review.events.jsonl"
    events_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    cause = _extract_terminating_cause(events_path, events_path)

    assert cause["result_event"] == "absent"
    assert cause["last_event_type"] == "system"
    assert cause["cause"] == "stream_cut_no_result_event"


def test_extract_terminating_cause_with_exit_code_only(tmp_path: Path) -> None:
    events_path = tmp_path / "nonexistent.events.jsonl"
    log_path = tmp_path / "nonexistent.claude.log"

    cause = _extract_terminating_cause(events_path, log_path, exit_code=137)

    assert cause["exit_code"] == 137
    assert cause["cause"] == "exit_code:137"


def test_extract_terminating_cause_unknown_when_nothing_available(
    tmp_path: Path,
) -> None:
    events_path = tmp_path / "nonexistent.events.jsonl"
    log_path = tmp_path / "nonexistent.claude.log"

    cause = _extract_terminating_cause(events_path, log_path)

    assert cause == CAUSE_UNKNOWN
    assert cause["cause"] == "unknown"


def test_extract_terminating_cause_combines_result_event_and_exit_code(
    tmp_path: Path,
) -> None:
    result_event = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "terminal_reason": "completed",
        "stop_reason": "end_turn",
    }
    events_path = tmp_path / "issue-100-review.events.jsonl"
    events_path.write_text(json.dumps(result_event) + "\n", encoding="utf-8")

    cause = _extract_terminating_cause(events_path, events_path, exit_code=0)

    assert cause["result_event"] == "present"
    assert cause["exit_code"] == 0
    assert cause["cause"] == "result_ok:completed"


def test_review_session_summary_carries_terminating_cause(
    tmp_path: Path,
) -> None:
    lines: list[str] = []
    for index in range(3):
        content: list[dict[str, Any]] = [{"type": "text", "text": f"Analysis step {index + 1}."}]
        if index < 2:
            content.append({"type": "tool_use", "id": f"t{index}", "name": "Read", "input": {}})
        lines.append(json.dumps({"type": "assistant", "message": {"content": content}}))
    jsonl = "\n".join(lines) + "\n"
    events_path = tmp_path / "issue-100-review.events.jsonl"
    log_path = tmp_path / "issue-100-review.claude.log"
    events_path.write_text(jsonl, encoding="utf-8")
    log_path.write_text(jsonl, encoding="utf-8")

    outcome = _extract_review_session_summary(events_path, log_path, max_turns=20)

    assert outcome is not None
    assert outcome.reason == "died_mid_session"
    assert outcome.terminating_cause["result_event"] == "absent"
    assert outcome.terminating_cause["last_event_type"] == "assistant"
    assert outcome.terminating_cause["cause"] == "stream_cut_no_result_event"


def test_review_session_summary_with_exit_code(tmp_path: Path) -> None:
    lines = [
        json.dumps(
            {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": "Analyzing..."}]},
            }
        ),
    ]
    jsonl = "\n".join(lines) + "\n"
    events_path = tmp_path / "issue-100-review.events.jsonl"
    log_path = tmp_path / "issue-100-review.claude.log"
    events_path.write_text(jsonl, encoding="utf-8")
    log_path.write_text(jsonl, encoding="utf-8")

    outcome = _extract_review_session_summary(events_path, log_path, max_turns=20, exit_code=1)

    assert outcome is not None
    assert outcome.terminating_cause["exit_code"] == 1
    assert outcome.terminating_cause["result_event"] == "absent"


def _events(state: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    return [e for e in state.get("events", []) if e.get("kind") == kind]


def test_review_verdict_missed_payload_carries_cause(monkeypatch, tmp_path: Path) -> None:
    app = _dispatch_reviews_app(tmp_path, prs=[_PR])
    _write_review_packet(tmp_path, 100, "sha-100")
    _set_review_dispatched_state(app, 100, 10, "2026-07-06T12:00:00Z")

    reviews_dir = app._layout.reviews_dir
    _write_review_events(reviews_dir, 100, turns=3, tool_calls=2)
    _make_dead_review_sidecar(reviews_dir, 100, "log text")

    monkeypatch.setattr(app, "_comment_pr", lambda *a, **kw: None)

    result = app._reap_review_verdicts(reviews_dir)

    missed = result.get("missed", [])
    assert len(missed) == 1
    assert missed[0]["reason"] == "died_mid_session"
    assert "cause" in missed[0]
    assert missed[0]["cause"]["result_event"] == "absent"
    assert missed[0]["cause"]["cause"] == "stream_cut_no_result_event"

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
    events = _events(state, "review_verdict_missed")
    assert len(events) == 1
    payload = events[0].get("payload", {})
    assert payload["reason"] == "died_mid_session"
    assert "cause" in payload
    assert payload["cause"]["result_event"] == "absent"


def test_fleet_attention_event_preserves_cause(tmp_path: Path) -> None:
    from charlie_work.fleet_dispatch import _add_review_verdict_events

    data = {
        "missed_verdicts": [
            {
                "pr": 100,
                "issue": 10,
                "reason": "died_mid_session",
                "cause": {
                    "cause": "stream_cut_no_result_event",
                    "result_event": "absent",
                    "last_event_type": "system",
                },
            }
        ]
    }
    events: list[dict[str, Any]] = []
    _add_review_verdict_events("repo-key", data, events)

    assert len(events) == 1
    event = events[0]
    assert event["type"] == "review_verdict_missed"
    assert event["reason"] == "died_mid_session"
    assert "cause" in event
    assert event["cause"]["cause"] == "stream_cut_no_result_event"
    assert event["cause"]["result_event"] == "absent"


def test_fleet_attention_event_without_cause_still_works(tmp_path: Path) -> None:
    from charlie_work.fleet_dispatch import _add_review_verdict_events

    data = {
        "missed_verdicts": [
            {
                "pr": 100,
                "issue": 10,
                "reason": "record_review failed: escalated",
            }
        ]
    }
    events: list[dict[str, Any]] = []
    _add_review_verdict_events("repo-key", data, events)

    assert len(events) == 1
    event = events[0]
    assert event["type"] == "review_verdict_missed"
    assert event["reason"] == "record_review failed: escalated"
    assert "cause" not in event


def test_reap_review_verdicts_releases_checkout_same_pass(monkeypatch, tmp_path: Path) -> None:
    app = _dispatch_reviews_app(tmp_path, prs=[_PR])
    _write_review_packet(tmp_path, 100, "sha-100")
    _set_review_dispatched_state(app, 100, 10, "2026-07-06T12:00:00Z")

    reviews_dir = app._layout.reviews_dir
    _write_review_events(reviews_dir, 100, turns=3, tool_calls=2)
    _make_dead_review_sidecar(reviews_dir, 100, "log text")

    checkout_path = reviews_dir / "pr-100"
    checkout_path.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(app, "_comment_pr", lambda *a, **kw: None)

    removed_prs: list[int] = []
    original_remove = None
    from charlie_work import workflow as wf_module

    original_remove = wf_module.remove_review_checkout

    def tracking_remove(repo_root, pr_number, *, reviews_dir):
        removed_prs.append(pr_number)
        return original_remove(repo_root, pr_number, reviews_dir=reviews_dir)

    monkeypatch.setattr(wf_module, "remove_review_checkout", tracking_remove)

    app._reap_review_verdicts(reviews_dir)

    assert 100 in removed_prs


def test_reap_review_verdicts_does_not_reap_sidecar_same_pass(monkeypatch, tmp_path: Path) -> None:
    app = _dispatch_reviews_app(tmp_path, prs=[_PR])
    _write_review_packet(tmp_path, 100, "sha-100")
    _set_review_dispatched_state(app, 100, 10, "2026-07-06T12:00:00Z")

    reviews_dir = app._layout.reviews_dir
    _write_review_events(reviews_dir, 100, turns=3, tool_calls=2)
    sidecar_path = _make_dead_review_sidecar(reviews_dir, 100, "log text")

    monkeypatch.setattr(app, "_comment_pr", lambda *a, **kw: None)

    app._reap_review_verdicts(reviews_dir)

    assert sidecar_path.exists(), (
        "Sidecar was reaped in _reap_review_verdicts -- the stalled-review "
        "sweep needs it for throttle classification"
    )


def test_reap_review_verdicts_exit_code_from_reviewer_terminal_record(
    monkeypatch, tmp_path: Path
) -> None:
    from charlie_work.process_utils import (
        worker_terminal_status_path,
        write_worker_terminal_status,
    )

    app = _dispatch_reviews_app(tmp_path, prs=[_PR])
    _write_review_packet(tmp_path, 100, "sha-100")
    _set_review_dispatched_state(app, 100, 10, "2026-07-06T12:00:00Z")

    reviews_dir = app._layout.reviews_dir
    _write_review_events(reviews_dir, 100, turns=3, tool_calls=2)
    _make_dead_review_sidecar(reviews_dir, 100, "log text")

    write_worker_terminal_status(
        worker_terminal_status_path(reviews_dir, 100, "claude"),
        pid=99999,
        exit_code=137,
        started_at="2026-07-06T12:00:00Z",
        ended_at="2026-07-06T12:05:00Z",
        duration_seconds=300.0,
    )

    sessions_dir = app._layout.sessions_dir
    write_worker_terminal_status(
        worker_terminal_status_path(sessions_dir, 10, "claude"),
        pid=88888,
        exit_code=0,
        started_at="2026-07-06T11:00:00Z",
        ended_at="2026-07-06T11:30:00Z",
        duration_seconds=1800.0,
    )

    monkeypatch.setattr(app, "_comment_pr", lambda *a, **kw: None)

    result = app._reap_review_verdicts(reviews_dir)

    missed = result.get("missed", [])
    assert len(missed) == 1
    assert missed[0]["reason"] == "died_mid_session"
    cause = missed[0]["cause"]
    assert cause["exit_code"] == 137, (
        f"expected reviewer's exit_code=137 from reviews_dir terminal record, "
        f"got {cause.get('exit_code')!r} -- _reap_review_verdicts is reading "
        f"from the wrong directory/key"
    )

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
    events = _events(state, "review_verdict_missed")
    assert len(events) == 1
    payload = events[0].get("payload", {})
    assert payload["cause"]["exit_code"] == 137

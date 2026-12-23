from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from charlie_work.state import load_state, save_state, state_lock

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


def _events(state: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    return [e for e in state.get("events", []) if e.get("kind") == kind]


def _seed_pr_state(paths, **fields: Any) -> None:
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["prs"]["100"] = {"number": 100, "issue_number": 10, **fields}
        save_state(paths.state_file, state)


def _seed_issue_state(paths, **fields: Any) -> None:
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["10"] = {"number": 10, **fields}
        save_state(paths.state_file, state)


def _no_launch(monkeypatch) -> list[tuple[tuple[Any, ...], dict[str, Any]]]:
    launched: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def fake_launch(*args: Any, **kwargs: Any) -> Any:
        launched.append((args, kwargs))
        raise AssertionError("launch_claude_worker must not be called for an escalated PR")

    monkeypatch.setattr("charlie_work.workflow.launch_claude_worker", fake_launch)
    return launched


def test_dispatch_reviews_skips_pr_state_escalated(monkeypatch, tmp_path: Path) -> None:
    app = _dispatch_reviews_app(tmp_path, prs=[_PR])
    _write_review_packet(tmp_path, 100, "sha-100")
    _seed_pr_state(app.paths, status="escalated")
    launched = _no_launch(monkeypatch)

    result = app.dispatch_reviews()

    assert result.ok is True
    assert launched == []
    assert result.data["escalated_skipped"] == [100]
    assert result.data["launched_count"] == 0
    assert result.data["selected_count"] == 0

    state = load_state(app.paths.state_file)
    pr_state = state["prs"]["100"]
    assert pr_state.get("review_dispatch_status") is None
    assert int(pr_state.get("review_dispatch_attempt_count", 0)) == 0
    assert pr_state["status"] == "escalated"
    assert _events(state, "review_dispatch_claim") == []


def test_dispatch_reviews_skips_linked_issue_escalated(monkeypatch, tmp_path: Path) -> None:
    app = _dispatch_reviews_app(tmp_path, prs=[_PR])
    _write_review_packet(tmp_path, 100, "sha-100")
    _seed_issue_state(app.paths, status="escalated")
    launched = _no_launch(monkeypatch)

    result = app.dispatch_reviews()

    assert result.ok is True
    assert launched == []
    assert result.data["escalated_skipped"] == [100]
    assert result.data["launched_count"] == 0

    state = load_state(app.paths.state_file)
    pr_state = state["prs"].get("100", {})
    assert pr_state.get("review_dispatch_status") is None
    assert int(pr_state.get("review_dispatch_attempt_count", 0)) == 0
    assert state["issues"]["10"]["status"] == "escalated"


def test_dispatch_reviews_skips_issue_escalated_pr_at_attempt_cap_without_re_escalating(
    monkeypatch, tmp_path: Path
) -> None:
    app = _dispatch_reviews_app(tmp_path, prs=[_PR])
    _write_review_packet(tmp_path, 100, "sha-100")
    max_attempts = app.config.review_dispatch.max_review_dispatch_attempts
    _seed_pr_state(app.paths, review_dispatch_attempt_count=max_attempts)
    _seed_issue_state(app.paths, status="escalated")
    launched = _no_launch(monkeypatch)

    result = app.dispatch_reviews()

    assert result.ok is True
    assert launched == []
    assert result.data["escalated_skipped"] == [100]

    state = load_state(app.paths.state_file)
    assert _events(state, "review_dispatch_escalated") == []
    assert state["prs"]["100"].get("status") != "escalated"
    assert int(state["prs"]["100"]["review_dispatch_attempt_count"]) == max_attempts


def test_dispatch_reviews_still_dispatches_non_escalated_pr(monkeypatch, tmp_path: Path) -> None:
    app = _dispatch_reviews_app(tmp_path, prs=[_PR])
    _write_review_packet(tmp_path, 100, "sha-100")

    from _review_fixtures import _fake_claude_worker_record

    launched: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def fake_launch(*args: Any, **kwargs: Any) -> Any:
        launched.append((args, kwargs))
        return _fake_claude_worker_record(
            kwargs.get("issue_number") or args[0],
            kwargs.get("branch") or args[1],
        )

    monkeypatch.setattr("charlie_work.workflow.launch_claude_worker", fake_launch)

    result = app.dispatch_reviews()

    assert result.ok is True
    assert result.data["escalated_skipped"] == []
    assert result.data["launched_count"] == 1
    assert len(launched) == 1

    state = load_state(app.paths.state_file)
    assert state["prs"]["100"]["review_dispatch_status"] == "review_dispatch_dispatched"
    assert int(state["prs"]["100"]["review_dispatch_attempt_count"]) == 1


def test_reap_review_verdicts_emits_event_when_record_review_refuses_escalated(
    monkeypatch, tmp_path: Path
) -> None:
    app = _dispatch_reviews_app(tmp_path, prs=[_PR])
    _write_review_packet(tmp_path, 100, "sha-100")
    reviews_dir = app._layout.reviews_dir

    verdict_log = (
        "Final verdict:\n```json\n{\n"
        '  "decision": "approved",\n'
        '  "summary": "lgtm",\n'
        '  "required_changes": []\n'
        "}\n```\n"
    )
    _make_dead_review_sidecar(reviews_dir, 100, verdict_log)
    _set_review_dispatched_state(app, 100, 10, "2026-07-06T12:00:00Z")
    _seed_issue_state(app.paths, status="escalated")

    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: False)

    result = app._reap_review_verdicts(reviews_dir)

    assert result["recorded"] == []
    assert len(result["missed"]) == 1
    missed = result["missed"][0]
    assert missed["pr"] == 100
    assert missed["issue"] == 10
    assert missed["reason"] == "pr_escalated"
    assert "escalated" in missed["detail"]

    state = load_state(app.paths.state_file)
    missed_events = _events(state, "review_verdict_missed")
    assert len(missed_events) == 1
    payload = missed_events[0]["payload"]
    assert payload["pr_number"] == 100
    assert payload["issue_number"] == 10
    assert payload["reason"] == "pr_escalated"
    assert "escalated" in payload["detail"]

    decision_path = app.paths.prs / "pr-100" / "review-decision.json"
    assert not decision_path.exists()
    assert state["prs"]["100"]["review_dispatch_status"] == "review_dispatch_dispatched"


def test_reap_review_verdicts_launch_failure_is_not_reported_as_turn_limit(
    monkeypatch, tmp_path: Path
) -> None:
    from datetime import UTC, datetime, timedelta

    app = _dispatch_reviews_app(tmp_path, prs=[_PR])
    _write_review_packet(tmp_path, 100, "sha-100")
    reviews_dir = app._layout.reviews_dir

    old_dispatched = (datetime.now(UTC) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    _make_dead_review_sidecar(
        reviews_dir,
        100,
        "Error: When using --print, --output-format=stream-json requires --verbose",
    )
    _set_review_dispatched_state(app, 100, 10, old_dispatched)

    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: False)

    result = app._reap_review_verdicts(reviews_dir)

    assert len(result["missed"]) == 1
    assert result["missed"][0]["reason"] == "launch_failed"

    state = load_state(app.paths.state_file)
    missed_events = _events(state, "review_verdict_missed")
    assert len(missed_events) == 1
    payload = missed_events[0]["payload"]
    assert payload["pr_number"] == 100
    assert payload["issue_number"] == 10
    assert payload["reason"] == "launch_failed"
    assert payload["turn_count"] == 0
    assert payload["tool_call_count"] == 0
    assert "cause" in payload
    assert "cause" in payload["cause"]

    pr_state = state["prs"]["100"]
    assert pr_state.get("review_turn_limit_summary_posted") is False
    assert pr_state.get("review_miss_summary_posted") is True


def test_reap_review_verdicts_turn_limit_miss_emits_event(monkeypatch, tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    app = _dispatch_reviews_app(tmp_path, prs=[_PR])
    _write_review_packet(tmp_path, 100, "sha-100")
    reviews_dir = app._layout.reviews_dir

    max_turns = app.config.review_dispatch.review_max_turns
    old_dispatched = (datetime.now(UTC) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    _make_dead_review_sidecar(reviews_dir, 100, "Truncated log with no verdict block")
    _write_review_events(reviews_dir, 100, turns=max_turns, tool_calls=3)
    _set_review_dispatched_state(app, 100, 10, old_dispatched)

    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: False)

    result = app._reap_review_verdicts(reviews_dir)

    assert len(result["missed"]) == 1
    assert result["missed"][0]["reason"] == "turn_limit_summary_posted"

    state = load_state(app.paths.state_file)
    missed_events = _events(state, "review_verdict_missed")
    assert len(missed_events) == 1
    payload = missed_events[0]["payload"]
    assert payload["pr_number"] == 100
    assert payload["issue_number"] == 10
    assert payload["reason"] == "turn_limit_summary_posted"
    assert payload["turn_count"] == max_turns
    assert payload["tool_call_count"] == 3
    assert "cause" in payload
    assert "cause" in payload["cause"]
    assert state["prs"]["100"].get("review_turn_limit_summary_posted") is True


def test_reap_review_verdicts_death_after_partial_work_is_its_own_bucket(
    monkeypatch, tmp_path: Path
) -> None:
    from datetime import UTC, datetime, timedelta

    app = _dispatch_reviews_app(tmp_path, prs=[_PR])
    _write_review_packet(tmp_path, 100, "sha-100")
    reviews_dir = app._layout.reviews_dir

    old_dispatched = (datetime.now(UTC) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    _make_dead_review_sidecar(reviews_dir, 100, "Truncated log with no verdict block")
    _write_review_events(reviews_dir, 100, turns=3, tool_calls=2)
    _set_review_dispatched_state(app, 100, 10, old_dispatched)

    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: False)

    result = app._reap_review_verdicts(reviews_dir)

    assert result["missed"][0]["reason"] == "died_mid_session"
    state = load_state(app.paths.state_file)
    assert state["prs"]["100"].get("review_turn_limit_summary_posted") is True


_SESSION_LIMIT_NOTICE = "You've hit your session limit \u00b7 resets 4:40pm (America/Los_Angeles)"


def _session_limit_jsonl() -> str:
    return (
        json.dumps(
            {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": _SESSION_LIMIT_NOTICE}]},
            }
        )
        + "\n"
    )


def _write_session_limit_events(reviews_dir: Path, pr_number: int) -> Path:
    reviews_dir.mkdir(parents=True, exist_ok=True)
    events_path = reviews_dir / f"issue-{pr_number}-review.events.jsonl"
    events_path.write_text(_session_limit_jsonl(), encoding="utf-8")
    return events_path


def test_reap_review_verdicts_session_limit_notice_is_launch_failure(
    monkeypatch, tmp_path: Path
) -> None:
    from datetime import UTC, datetime, timedelta

    app = _dispatch_reviews_app(tmp_path, prs=[_PR])
    _write_review_packet(tmp_path, 100, "sha-100")
    reviews_dir = app._layout.reviews_dir

    old_dispatched = (datetime.now(UTC) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    _make_dead_review_sidecar(reviews_dir, 100, _session_limit_jsonl())
    _write_session_limit_events(reviews_dir, 100)
    _set_review_dispatched_state(app, 100, 10, old_dispatched)

    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: False)

    result = app._reap_review_verdicts(reviews_dir)

    assert len(result["missed"]) == 1
    assert result["missed"][0]["reason"] == "launch_failed"

    state = load_state(app.paths.state_file)
    missed_events = _events(state, "review_verdict_missed")
    assert len(missed_events) == 1
    payload = missed_events[0]["payload"]
    assert payload["pr_number"] == 100
    assert payload["issue_number"] == 10
    assert payload["reason"] == "launch_failed"
    assert payload["turn_count"] == 1
    assert payload["tool_call_count"] == 0
    assert "cause" in payload
    assert "cause" in payload["cause"]

    pr_state = state["prs"]["100"]
    assert pr_state.get("review_turn_limit_summary_posted") is False
    assert pr_state.get("review_miss_summary_posted") is True


def test_extract_review_session_summary_session_limit_notice_no_substantial_work(
    tmp_path: Path,
) -> None:
    from charlie_work.workflow import _extract_review_session_summary

    line = _session_limit_jsonl()
    events_path = tmp_path / "issue-100-review.events.jsonl"
    log_path = tmp_path / "issue-100-review.claude.log"
    events_path.write_text(line, encoding="utf-8")
    log_path.write_text(line, encoding="utf-8")

    outcome = _extract_review_session_summary(events_path, log_path, max_turns=20)

    assert outcome is not None
    assert outcome.turn_count == 1
    assert outcome.tool_call_count == 0
    assert outcome.reason == "launch_failed"
    assert outcome.did_substantial_work is False


def test_extract_review_session_summary_substantial_work_with_session_limit_marker_in_log_tail(
    tmp_path: Path,
) -> None:
    from charlie_work.workflow import _extract_review_session_summary

    lines: list[str] = []
    for index in range(3):
        content: list[dict[str, Any]] = [
            {
                "type": "text",
                "text": f"Analysis step {index + 1}: reviewing the changes.",
            }
        ]
        if index < 2:
            content.append({"type": "tool_use", "id": f"t{index}", "name": "Read", "input": {}})
        if index == 2:
            content[0]["text"] = _SESSION_LIMIT_NOTICE
        lines.append(json.dumps({"type": "assistant", "message": {"content": content}}))
    jsonl = "\n".join(lines) + "\n"
    events_path = tmp_path / "issue-100-review.events.jsonl"
    log_path = tmp_path / "issue-100-review.claude.log"
    events_path.write_text(jsonl, encoding="utf-8")
    log_path.write_text(jsonl, encoding="utf-8")

    outcome = _extract_review_session_summary(events_path, log_path, max_turns=20)

    assert outcome is not None
    assert outcome.turn_count == 3
    assert outcome.tool_call_count == 2
    assert outcome.reason == "died_mid_session"
    assert outcome.did_substantial_work is True


def test_extract_review_session_summary_generic_marker_in_review_commentary_not_reclassified(
    tmp_path: Path,
) -> None:
    from charlie_work.workflow import _extract_review_session_summary

    line = (
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "text",
                            "text": "This PR adjusts the rate limit config in config.py.",
                        }
                    ]
                },
            }
        )
        + "\n"
    )
    events_path = tmp_path / "issue-100-review.events.jsonl"
    log_path = tmp_path / "issue-100-review.claude.log"
    events_path.write_text(line, encoding="utf-8")
    log_path.write_text(line, encoding="utf-8")

    outcome = _extract_review_session_summary(events_path, log_path, max_turns=20)

    assert outcome is not None
    assert outcome.turn_count == 1
    assert outcome.tool_call_count == 0
    assert outcome.reason == "died_mid_session"
    assert outcome.did_substantial_work is True

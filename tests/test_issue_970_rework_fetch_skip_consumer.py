from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from charlie_work.config import ReviewConfig
from charlie_work.github import GitHubError
from charlie_work.state import load_state, save_state
from charlie_work.workflow import _build_rework_issue_fetch_skip_payload

from _janitor_routing_fixtures import _conflicting_app, _set_decision


def _write_skip_event(
    paths,
    ts: str,
    *,
    issue_numbers: list[int],
    reason: str,
    error_type: str = "GitHubError",
    reasons: list[dict] | None = None,
) -> None:
    db_path = paths.state_file.parent / "events.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS events (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                ts              TEXT    NOT NULL,
                kind            TEXT    NOT NULL,
                payload         TEXT    NOT NULL,
                repo            TEXT,
                correlation_id  TEXT,
                pr_number       INTEGER,
                issue_number    INTEGER,
                level           TEXT DEFAULT 'info'
            );
            """
        )
        payload_dict: dict = {
            "issue_numbers": issue_numbers,
            "issue_numbers_truncated": 0,
            "reason": reason,
            "error_type": error_type,
        }
        if reasons is not None:
            payload_dict["reasons"] = reasons
            payload_dict["reasons_truncated"] = 0
        payload = json.dumps(payload_dict, sort_keys=True)
        conn.execute(
            """INSERT INTO events
               (ts, kind, payload, repo, correlation_id, pr_number, issue_number, level)
               VALUES (?, 'rework_issue_fetch_skipped', ?, NULL, NULL, NULL, NULL, 'warning')""",
            (ts, payload),
        )
        conn.commit()
    finally:
        conn.close()


def test_stall_escalation_surfaces_fetch_skips_in_payload_and_message(
    tmp_path: Path,
) -> None:
    app = _conflicting_app(
        tmp_path,
        review=ReviewConfig(max_conflict_rework_attempts=2, rework_stall_minutes=60),
    )
    _set_decision(app, 456, "request_changes")
    result1 = app.review(456)
    assert result1.data["routed_to_rework"] is True

    stall_since = (datetime.now(UTC) - timedelta(minutes=61)).isoformat()
    state = load_state(app.paths.state_file)
    state["prs"]["456"]["conflict_rework_attempts_stall_since"] = stall_since
    state["prs"]["456"]["conflict_rework_attempts_stall_head"] = app.gh.prs[0].get("headRefOid")
    save_state(app.paths.state_file, state)

    since_dt = datetime.fromisoformat(stall_since)
    _write_skip_event(
        app.paths,
        (since_dt + timedelta(minutes=10)).isoformat(),
        issue_numbers=[123],
        reason="gh: command not found",
        reasons=[{"reason": "gh: command not found", "error_type": "GitHubError"}],
    )
    _write_skip_event(
        app.paths,
        (since_dt + timedelta(minutes=30)).isoformat(),
        issue_numbers=[123, 456],
        reason="gh: timeout",
        reasons=[{"reason": "gh: timeout", "error_type": "GitHubError"}],
    )

    result2 = app.review(456)

    assert result2.ok is False
    assert result2.data["escalated"] is True

    assert result2.data["rework_fetch_skips"] == 2
    assert result2.data["last_rework_fetch_skip_reason"] == "gh: timeout"
    assert result2.data["last_rework_fetch_skip_issue_numbers"] == [123, 456]
    assert (
        result2.data["last_rework_fetch_skip_at"] == (since_dt + timedelta(minutes=30)).isoformat()
    )
    assert result2.data["last_rework_fetch_skip_reasons"] == [
        {"reason": "gh: timeout", "error_type": "GitHubError"}
    ]

    assert "rework stalled" in result2.message
    assert "could not fetch" in result2.message
    assert "2 rework pass(es)" in result2.message
    assert "gh: timeout" in result2.message
    assert "[123, 456]" in result2.message

    state = load_state(app.paths.state_file)
    stalled = [e for e in state["events"] if e["kind"] == "janitor_rework_stalled"]
    assert len(stalled) == 1
    payload = stalled[0]["payload"]
    assert payload["rework_fetch_skips"] == 2
    assert payload["last_rework_fetch_skip_reason"] == "gh: timeout"
    assert payload["last_rework_fetch_skip_issue_numbers"] == [123, 456]
    assert payload["last_rework_fetch_skip_reasons"] == [
        {"reason": "gh: timeout", "error_type": "GitHubError"}
    ]


def test_stall_escalation_window_excludes_skips_before_stall_since(
    tmp_path: Path,
) -> None:
    app = _conflicting_app(
        tmp_path,
        review=ReviewConfig(max_conflict_rework_attempts=2, rework_stall_minutes=60),
    )
    _set_decision(app, 456, "request_changes")
    app.review(456)

    stall_since = (datetime.now(UTC) - timedelta(minutes=61)).isoformat()
    state = load_state(app.paths.state_file)
    state["prs"]["456"]["conflict_rework_attempts_stall_since"] = stall_since
    state["prs"]["456"]["conflict_rework_attempts_stall_head"] = app.gh.prs[0].get("headRefOid")
    save_state(app.paths.state_file, state)

    since_dt = datetime.fromisoformat(stall_since)
    _write_skip_event(
        app.paths,
        (since_dt - timedelta(hours=2)).isoformat(),
        issue_numbers=[999],
        reason="pre-stall outage",
    )
    _write_skip_event(
        app.paths,
        (since_dt + timedelta(minutes=5)).isoformat(),
        issue_numbers=[123],
        reason="in-window outage",
    )

    result = app.review(456)

    assert result.data["escalated"] is True
    assert result.data["rework_fetch_skips"] == 1, (
        "only the in-window skip should count; the pre-stall skip must be excluded"
    )
    assert result.data["last_rework_fetch_skip_reason"] == "in-window outage"


def test_stall_escalation_ignores_unrelated_issue_fetch_skips(
    tmp_path: Path,
) -> None:
    app = _conflicting_app(
        tmp_path,
        review=ReviewConfig(max_conflict_rework_attempts=2, rework_stall_minutes=60),
    )
    _set_decision(app, 456, "request_changes")
    app.review(456)

    stall_since = (datetime.now(UTC) - timedelta(minutes=61)).isoformat()
    state = load_state(app.paths.state_file)
    state["prs"]["456"]["conflict_rework_attempts_stall_since"] = stall_since
    state["prs"]["456"]["conflict_rework_attempts_stall_head"] = app.gh.prs[0].get("headRefOid")
    save_state(app.paths.state_file, state)

    since_dt = datetime.fromisoformat(stall_since)
    _write_skip_event(
        app.paths,
        (since_dt + timedelta(minutes=10)).isoformat(),
        issue_numbers=[789],
        reason="gh: timeout for 789",
        reasons=[{"reason": "gh: timeout for 789", "error_type": "GitHubError"}],
    )
    _write_skip_event(
        app.paths,
        (since_dt + timedelta(minutes=30)).isoformat(),
        issue_numbers=[789, 999],
        reason="gh: 404 for 999",
        reasons=[{"reason": "gh: 404 for 999", "error_type": "GitHubError"}],
    )

    result = app.review(456)

    assert result.data["escalated"] is True
    assert result.data["rework_fetch_skips"] == 0, (
        "unrelated issue's fetch skips must not be attributed to this PR's stall escalation"
    )
    assert result.data["last_rework_fetch_skip_at"] is None
    assert result.data["last_rework_fetch_skip_reason"] is None
    assert result.data["last_rework_fetch_skip_issue_numbers"] is None
    assert result.data["last_rework_fetch_skip_reasons"] is None
    assert "could not fetch" not in result.message
    assert "rework stalled" in result.message

    state = load_state(app.paths.state_file)
    stalled = [e for e in state["events"] if e["kind"] == "janitor_rework_stalled"]
    assert len(stalled) == 1
    payload = stalled[0]["payload"]
    assert payload["rework_fetch_skips"] == 0
    assert payload["last_rework_fetch_skip_reason"] is None
    assert payload["last_rework_fetch_skip_issue_numbers"] is None
    assert payload["last_rework_fetch_skip_reasons"] is None


def test_stall_escalation_no_skips_reports_zero_and_omits_warning_clause(
    tmp_path: Path,
) -> None:
    app = _conflicting_app(
        tmp_path,
        review=ReviewConfig(max_conflict_rework_attempts=2, rework_stall_minutes=60),
    )
    _set_decision(app, 456, "request_changes")
    app.review(456)

    state = load_state(app.paths.state_file)
    state["prs"]["456"]["conflict_rework_attempts_stall_since"] = (
        datetime.now(UTC) - timedelta(minutes=61)
    ).isoformat()
    state["prs"]["456"]["conflict_rework_attempts_stall_head"] = app.gh.prs[0].get("headRefOid")
    save_state(app.paths.state_file, state)

    result = app.review(456)

    assert result.data["escalated"] is True
    assert result.data["rework_fetch_skips"] == 0
    assert result.data["last_rework_fetch_skip_at"] is None
    assert result.data["last_rework_fetch_skip_reason"] is None
    assert result.data["last_rework_fetch_skip_issue_numbers"] is None
    assert result.data["last_rework_fetch_skip_reasons"] is None
    assert "could not fetch" not in result.message
    assert "rework stalled" in result.message


def test_skip_payload_keeps_distinct_reasons_not_single_representative() -> None:
    failures = [
        (101, GitHubError("HTTP 404: Not Found")),
        (102, GitHubError("gh: timeout")),
        (103, GitHubError("HTTP 404: Not Found")),
    ]
    payload = _build_rework_issue_fetch_skip_payload(failures)

    assert payload["reason"] == "HTTP 404: Not Found"
    assert payload["error_type"] == "GitHubError"

    reasons = payload["reasons"]
    assert len(reasons) == 2, "the duplicated 404 must collapse, leaving 2 distinct"
    assert reasons[0] == {"reason": "HTTP 404: Not Found", "error_type": "GitHubError"}
    assert reasons[1] == {"reason": "gh: timeout", "error_type": "GitHubError"}
    assert payload["reasons_truncated"] == 0


def test_skip_payload_reasons_capped_with_truncated_count() -> None:
    failures = [(n, GitHubError(f"err mode {n}")) for n in range(1, 9)]
    payload = _build_rework_issue_fetch_skip_payload(failures, max_reasons=5)

    assert len(payload["reasons"]) == 5
    assert payload["reasons_truncated"] == 3
    assert payload["reasons"][0]["reason"] == "err mode 1"
    assert payload["reason"] == "err mode 1"


def test_skip_payload_empty_failures_has_empty_reasons() -> None:
    payload = _build_rework_issue_fetch_skip_payload([])
    assert payload["reasons"] == []
    assert payload["reasons_truncated"] == 0
    assert payload["reason"] == ""
    assert payload["error_type"] == ""


def test_skip_payload_distinct_reasons_preserve_first_as_representative() -> None:
    failures = [
        (1, GitHubError("first failure")),
        (2, GitHubError("second failure")),
    ]
    payload = _build_rework_issue_fetch_skip_payload(failures)
    assert payload["reason"] == payload["reasons"][0]["reason"]
    assert payload["error_type"] == payload["reasons"][0]["error_type"]

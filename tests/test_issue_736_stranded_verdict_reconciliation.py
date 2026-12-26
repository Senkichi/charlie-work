from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from charlie_work.instrumentation import close_db, query_events
from charlie_work.state import load_state, save_state, state_lock

from _review_fixtures import (
    _dispatch_reviews_app,
    _write_review_packet,
)


def _seed_stranded_pr(
    app: Any,
    tmp_path: Path,
    pr_number: int,
    issue_number: int,
    *,
    head_sha: str = "sha-100",
    decision: dict[str, Any] | None = None,
    pr_status: str = "reviewing",
    state_decision: str | None = None,
    state_reviewed_head_sha: str | None = None,
) -> Path:
    pr_dir = _write_review_packet(tmp_path, pr_number, head_sha)
    decision_path = pr_dir / "review-decision.json"
    if decision is not None:
        decision_path.write_text(json.dumps(decision), encoding="utf-8")

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        pr_entry: dict[str, Any] = {
            "number": pr_number,
            "issue_number": issue_number,
            "status": pr_status,
            "prompt_path": str(pr_dir / "review-prompt.md"),
            "decision_path": str(decision_path),
        }
        if state_decision is not None:
            pr_entry["decision"] = state_decision
        if state_reviewed_head_sha is not None:
            pr_entry["reviewed_head_sha"] = state_reviewed_head_sha
        state["prs"][str(pr_number)] = pr_entry
        save_state(app.paths.state_file, state)
    return pr_dir


def test_stranded_request_changes_verdict_ingested_when_dispatch_disabled(
    tmp_path: Path,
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
    app = _dispatch_reviews_app(tmp_path, prs=prs, enabled=False)

    verdict = {
        "decision": "request_changes",
        "issue_number": 10,
        "pr_number": 100,
        "reviewed_at": (datetime.now(UTC) - timedelta(days=7)).isoformat(),
        "reviewed_head_sha": "sha-100",
        "summary": "Address issue #10 acceptance criterion #2",
        "required_changes": ["Fix the salary_floor rows"],
    }
    _seed_stranded_pr(app, tmp_path, 100, 10, decision=verdict)

    result = app.dispatch_reviews()

    assert result.ok is True
    assert result.data["disabled"] is True
    assert len(result.data["reconciled_verdicts"]) == 1
    assert result.data["reconciled_verdicts"][0]["pr_number"] == 100
    assert result.data["reconciled_verdicts"][0]["decision"] == "request_changes"
    assert result.data["reconciled_verdicts"][0]["ok"] is True

    state = load_state(app.paths.state_file)
    pr_state = state["prs"]["100"]
    assert pr_state["decision"] == "request_changes"
    assert pr_state["status"] == "request_changes"
    assert pr_state["review_dispatch_status"] == "review_dispatch_completed"
    assert state["issues"]["10"]["status"] == "rework_requested"

    close_db(app.paths.state_file)
    events = query_events(app.paths.state_file, kind="review_verdict_reconciled")
    assert len(events) == 1
    assert events[0]["payload"]["pr_number"] == 100
    assert events[0]["payload"]["decision"] == "request_changes"


def test_stranded_verdict_not_reingested_when_state_already_has_decision(
    tmp_path: Path,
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
    app = _dispatch_reviews_app(tmp_path, prs=prs, enabled=False)

    verdict = {
        "decision": "request_changes",
        "issue_number": 10,
        "pr_number": 100,
        "reviewed_at": (datetime.now(UTC) - timedelta(days=7)).isoformat(),
        "reviewed_head_sha": "sha-100",
        "summary": "fix A",
        "required_changes": ["fix A"],
    }
    _seed_stranded_pr(
        app,
        tmp_path,
        100,
        10,
        decision=verdict,
        state_decision="request_changes",
        state_reviewed_head_sha="sha-100",
    )

    result = app.dispatch_reviews()

    assert result.ok is True
    assert result.data["reconciled_verdicts"] == []

    close_db(app.paths.state_file)
    events = query_events(app.paths.state_file, kind="review_verdict_reconciled")
    assert len(events) == 0


def test_pending_on_disk_verdict_not_reconciled(tmp_path: Path) -> None:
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
    app = _dispatch_reviews_app(tmp_path, prs=prs, enabled=False)

    verdict = {
        "decision": "pending",
        "issue_number": 10,
        "pr_number": 100,
        "reviewed_head_sha": "sha-100",
    }
    _seed_stranded_pr(app, tmp_path, 100, 10, decision=verdict)

    result = app.dispatch_reviews()

    assert result.ok is True
    assert result.data["reconciled_verdicts"] == []

    state = load_state(app.paths.state_file)
    assert "decision" not in state["prs"]["100"]
    assert state["prs"]["100"]["status"] == "reviewing"


def test_terminal_pr_not_reconciled(tmp_path: Path) -> None:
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
    app = _dispatch_reviews_app(tmp_path, prs=prs, enabled=False)

    verdict = {
        "decision": "approved",
        "issue_number": 10,
        "pr_number": 100,
        "reviewed_head_sha": "sha-100",
        "summary": "looks good",
    }
    _seed_stranded_pr(app, tmp_path, 100, 10, decision=verdict, pr_status="merged")

    result = app.dispatch_reviews()

    assert result.ok is True
    assert result.data["reconciled_verdicts"] == []

    state = load_state(app.paths.state_file)
    assert "decision" not in state["prs"]["100"]
    assert state["prs"]["100"]["status"] == "merged"


def test_stranded_verdict_ingested_when_dispatch_enabled(
    tmp_path: Path,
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
    app = _dispatch_reviews_app(tmp_path, prs=prs, enabled=True)

    verdict = {
        "decision": "request_changes",
        "issue_number": 10,
        "pr_number": 100,
        "reviewed_at": (datetime.now(UTC) - timedelta(days=7)).isoformat(),
        "reviewed_head_sha": "sha-100",
        "summary": "fix A",
        "required_changes": ["fix A"],
    }
    _seed_stranded_pr(app, tmp_path, 100, 10, decision=verdict)

    result = app.dispatch_reviews()

    assert result.ok is True
    assert len(result.data["reconciled_verdicts"]) == 1
    assert result.data["reconciled_verdicts"][0]["ok"] is True

    state = load_state(app.paths.state_file)
    assert state["prs"]["100"]["decision"] == "request_changes"
    assert state["prs"]["100"]["status"] == "request_changes"
    assert state["issues"]["10"]["status"] == "rework_requested"

    close_db(app.paths.state_file)
    skip_events = query_events(app.paths.state_file, kind="review_stale_claim_recovery_skipped")
    decision_skips = [
        e for e in skip_events if e["payload"].get("reason") == "decision_already_recorded"
    ]
    assert len(decision_skips) == 0


def test_stranded_verdict_not_ingested_when_live_head_advanced(tmp_path: Path) -> None:
    prs = [
        {
            "number": 100,
            "title": "Fix #10",
            "url": "https://example.test/pull/100",
            "headRefName": "agent/issue-10-fix",
            "baseRefName": "main",
            "headRefOid": "sha-200",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #10",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        }
    ]
    app = _dispatch_reviews_app(tmp_path, prs=prs, enabled=False)

    verdict = {
        "decision": "request_changes",
        "issue_number": 10,
        "pr_number": 100,
        "reviewed_at": (datetime.now(UTC) - timedelta(days=7)).isoformat(),
        "reviewed_head_sha": "sha-100",
        "summary": "fix A",
        "required_changes": ["fix A"],
    }
    _seed_stranded_pr(app, tmp_path, 100, 10, head_sha="sha-100", decision=verdict)

    result = app.dispatch_reviews()

    assert result.ok is True
    assert len(result.data["reconciled_verdicts"]) == 1
    assert result.data["reconciled_verdicts"][0]["pr_number"] == 100
    assert result.data["reconciled_verdicts"][0]["ok"] is False

    state = load_state(app.paths.state_file)
    assert "decision" not in state["prs"]["100"]
    assert state["prs"]["100"]["status"] == "reviewing"

    close_db(app.paths.state_file)
    failed_events = query_events(app.paths.state_file, kind="review_verdict_reconcile_failed")
    assert len(failed_events) == 1
    assert failed_events[0]["payload"]["pr_number"] == 100
    assert failed_events[0]["payload"]["decision"] == "request_changes"


def test_stranded_later_round_verdict_ingested_despite_prior_terminal_decision(
    tmp_path: Path,
) -> None:
    prs = [
        {
            "number": 100,
            "title": "Fix #10",
            "url": "https://example.test/pull/100",
            "headRefName": "agent/issue-10-fix",
            "baseRefName": "main",
            "headRefOid": "sha-200",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #10",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        }
    ]
    app = _dispatch_reviews_app(tmp_path, prs=prs, enabled=False)

    verdict = {
        "decision": "approved",
        "issue_number": 10,
        "pr_number": 100,
        "reviewed_at": (datetime.now(UTC) - timedelta(hours=2)).isoformat(),
        "reviewed_head_sha": "sha-200",
        "summary": "round 2 looks good",
    }
    _seed_stranded_pr(
        app,
        tmp_path,
        100,
        10,
        head_sha="sha-200",
        decision=verdict,
        state_decision="request_changes",
        state_reviewed_head_sha="sha-100",
    )

    result = app.dispatch_reviews()

    assert result.ok is True
    assert len(result.data["reconciled_verdicts"]) == 1
    assert result.data["reconciled_verdicts"][0]["pr_number"] == 100
    assert result.data["reconciled_verdicts"][0]["decision"] == "approved"
    assert result.data["reconciled_verdicts"][0]["ok"] is True

    state = load_state(app.paths.state_file)
    pr_state = state["prs"]["100"]
    assert pr_state["decision"] == "approved"
    assert pr_state["reviewed_head_sha"] == "sha-200"
    assert pr_state["status"] == "approved"

    close_db(app.paths.state_file)
    events = query_events(app.paths.state_file, kind="review_verdict_reconciled")
    assert len(events) == 1
    assert events[0]["payload"]["pr_number"] == 100
    assert events[0]["payload"]["decision"] == "approved"

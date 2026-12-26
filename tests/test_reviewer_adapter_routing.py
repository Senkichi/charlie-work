from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from _review_fixtures import (
    _dispatch_reviews_app,
    _set_review_dispatched_state,
    _write_review_packet,
)

from charlie_work.devin_shell import SessionRecord
from charlie_work.state import load_state


def test_dispatch_reviews_routes_through_devin_shell_when_configured(
    monkeypatch, tmp_path: Path
) -> None:
    from dataclasses import replace

    from charlie_work.config import ReviewerRoleConfig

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
        },
    ]
    app = _dispatch_reviews_app(tmp_path, prs=prs)
    app.config = replace(app.config, reviewer=ReviewerRoleConfig(harness="devin-shell"))
    _write_review_packet(tmp_path, 100, "sha-100")

    captured: list[dict[str, Any]] = []

    def fake_devin_launch(*args: Any, **kwargs: Any) -> SessionRecord:
        captured.append(kwargs)
        return SessionRecord(
            issue_number=args[0],
            branch=args[1],
            worktree_path="/fake/review-checkout",
            prompt_path=str(args[2]),
            command=("devin", "--prompt-file", "{prompt_path}", "--print"),
            pid=12345,
            started_at="2026-07-06T12:00:00Z",
            log_path="/fake/log.log",
            error=None,
            process_start_time=1.0,
        )

    def fail_if_claude_launched(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("launch_claude_worker must not be called for a devin-shell reviewer")

    monkeypatch.setattr("charlie_work.workflow.launch_devin_session", fake_devin_launch)
    monkeypatch.setattr("charlie_work.workflow.launch_claude_worker", fail_if_claude_launched)

    result = app.dispatch_reviews()

    assert result.ok is True
    assert len(captured) == 1
    launch_kwargs = captured[0]
    assert launch_kwargs.get("review") is True
    assert launch_kwargs.get("head_sha") == "sha-100"

    state = load_state(app.paths.state_file)
    assert state["prs"]["100"]["review_dispatch_status"] == "review_dispatch_dispatched"


def test_reap_review_verdicts_records_dead_devin_reviewer_verdict(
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
        },
    ]
    app = _dispatch_reviews_app(tmp_path, prs=prs)
    _write_review_packet(tmp_path, 100, "sha-100")
    _set_review_dispatched_state(app, 100, 10, "2026-07-06T11:50:00Z")

    reviews_dir = app._layout.reviews_dir
    reviews_dir.mkdir(parents=True, exist_ok=True)
    log_path = reviews_dir / "issue-100.log"
    log_path.write_text(
        'Review complete.\n```json\n{"decision": "approved", "summary": "LGTM"}\n```',
        encoding="utf-8",
    )
    sidecar_path = reviews_dir / "issue-100.json"
    sidecar_path.write_text(
        json.dumps(
            {
                "issue_number": 100,
                "branch": "agent/issue-10-fix",
                "worktree_path": str(tmp_path / "review-checkout"),
                "prompt_path": str(tmp_path / "review-prompt.md"),
                "command": ["devin", "--prompt-file", "{prompt_path}", "--print"],
                "pid": 0,
                "started_at": "2026-07-06T11:50:00Z",
                "log_path": str(log_path),
                "process_start_time": None,
            }
        ),
        encoding="utf-8",
    )

    def fail_if_launched(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("no reviewer should be (re)launched in this pass")

    monkeypatch.setattr("charlie_work.workflow.launch_claude_worker", fail_if_launched)
    monkeypatch.setattr("charlie_work.workflow.launch_devin_session", fail_if_launched)

    app.dispatch_reviews()

    decision_path = app.paths.prs / "pr-100" / "review-decision.json"
    decision = json.loads(decision_path.read_text(encoding="utf-8"))
    assert decision.get("decision") == "approved"

    state = load_state(app.paths.state_file)
    assert state["prs"]["100"]["review_dispatch_status"] == "review_dispatch_completed"

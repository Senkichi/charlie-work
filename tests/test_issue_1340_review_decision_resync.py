from __future__ import annotations

import json
from pathlib import Path

from _fakes_github import FakeGitHub
from _review_fixtures import (
    _dispatch_reviews_app,
    _make_dead_review_sidecar,
    _set_review_dispatched_state,
    _write_review_packet,
)
from charlie_work.config import OrchestratorConfig
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state
from charlie_work.workflow import OrchestratorApp


def test_log_extracted_verdict_persists_verdict_source_in_decision_file(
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

    verdict_log = (
        "Final verdict:\n```json\n{\n"
        '  "decision": "approved",\n'
        '  "summary": "lgtm",\n'
        '  "required_changes": []\n'
        "}\n```\n"
    )
    _make_dead_review_sidecar(reviews_dir, 100, verdict_log)
    _set_review_dispatched_state(app, 100, 10, "2026-07-06T12:00:00Z")

    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: False)

    result = app._reap_review_verdicts(reviews_dir)

    assert result["recorded"] == [
        {"pr": 100, "issue": 10, "decision": "approved", "verdict_source": "log"}
    ]

    decision_path = app.paths.prs / "pr-100" / "review-decision.json"
    decision = json.loads(decision_path.read_text(encoding="utf-8"))
    assert decision["decision"] == "approved"
    assert decision["verdict_source"] == "log", (
        "issue #1340: a log-extracted verdict must persist verdict_source='log' "
        "in the decision file so a later reader can distinguish it from a clean "
        "structured completion"
    )
    assert decision["verdict_provenance"] == "fresh_llm_review"

    state = load_state(app.paths.state_file)
    assert state["prs"]["100"]["decision"] == "approved", (
        "issue #1340: state.json and review-decision.json must agree on the "
        "decision after a log-extracted verdict"
    )


def test_review_pending_reset_keeps_file_and_state_in_agreement_after_log_verdict(
    monkeypatch, tmp_path: Path
) -> None:
    prs = [
        {
            "number": 100,
            "title": "fix: search bug",
            "url": "https://example.test/pull/100",
            "headRefName": "agent/issue-10-fix",
            "baseRefName": "main",
            "headRefOid": "sha-100",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #10\n\nTests: regression coverage added.",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        }
    ]
    app = _dispatch_reviews_app(tmp_path, prs=prs)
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

    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: False)

    app._reap_review_verdicts(reviews_dir)

    decision_path = app.paths.prs / "pr-100" / "review-decision.json"
    state = load_state(app.paths.state_file)
    assert json.loads(decision_path.read_text(encoding="utf-8"))["decision"] == "approved"
    assert state["prs"]["100"]["decision"] == "approved"

    app.gh.issues.append(
        {
            "number": 10,
            "title": "Fix the bug",
            "url": "https://example.test/issues/10",
            "body": "Bug description",
            "labels": [],
            "state": "OPEN",
        }
    )
    app.gh.pr_head_shas[100] = "sha-200"
    result = app.review(100)
    assert result.ok, result.message

    after_decision = json.loads(decision_path.read_text(encoding="utf-8"))
    after_state = load_state(app.paths.state_file)

    assert after_decision["decision"] == "pending", (
        "the stale approval must be voided back to pending in the decision file"
    )
    assert after_state["prs"]["100"]["decision"] == "pending", (
        "issue #1340: state.json must also be reset to 'pending' when the "
        "decision file is voided -- without this, the file says 'pending' "
        "while state.json carries the stale 'approved', and the packet-current "
        "skip in loop() (file-trusting) diverges from state-trusting consumers"
    )


def test_review_fresh_packet_does_not_clear_existing_state_decision(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, FakeGitHub())

    decision_path = paths.prs / "pr-456" / "review-decision.json"
    assert not decision_path.exists()

    result = app.review(456)
    assert result.ok, result.message

    after_decision = json.loads(decision_path.read_text(encoding="utf-8"))
    assert after_decision["decision"] == "pending"

    state = load_state(app.paths.state_file)
    assert "decision" not in state["prs"]["456"], (
        "the fresh-packet pending write must not inject a decision key into "
        "state.json -- only the stale-void path clears state, and only when "
        "a terminal verdict was actually voided"
    )

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from charlie_work.config import OrchestratorConfig, ReviewDispatchConfig
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state, state_lock
from charlie_work.command_result import CommandResult
from charlie_work.workflow import OrchestratorApp

from _fakes_github import FakeGitHub


def _write_review_packet(paths, pr_number: int, head_sha: str) -> None:
    pr_dir = paths.prs / f"pr-{pr_number}"
    pr_dir.mkdir(parents=True, exist_ok=True)
    (pr_dir / "pr.json").write_text(
        f'{{"number": {pr_number}, "headRefOid": "{head_sha}"}}', encoding="utf-8"
    )
    (pr_dir / "review-prompt.md").write_text("review prompt", encoding="utf-8")


def _write_decision(paths, pr_number: int, payload: dict[str, Any]) -> None:
    pr_dir = paths.prs / f"pr-{pr_number}"
    pr_dir.mkdir(parents=True, exist_ok=True)
    (pr_dir / "review-decision.json").write_text(json.dumps(payload), encoding="utf-8")


def _seed_reviewing_pr(paths, pr_number: int, issue_number: int) -> None:
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"][str(issue_number)] = {
            "number": issue_number,
            "status": "reviewing",
        }
        state["prs"][str(pr_number)] = {
            "number": pr_number,
            "issue_number": issue_number,
        }
        save_state(paths.state_file, state)


def test_record_review_refuses_on_merged_pr_preserving_decision_file(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_number = 456
    issue_number = 123
    pr_dir = paths.prs / f"pr-{pr_number}"
    pr_dir.mkdir(parents=True)
    decision_path = pr_dir / "review-decision.json"
    approved_decision = {
        "pr_number": pr_number,
        "issue_number": issue_number,
        "decision": "approved",
        "summary": "lgtm",
        "required_changes": [],
        "reviewed_head_sha": "sha-abc123",
    }
    decision_path.write_text(json.dumps(approved_decision), encoding="utf-8")

    fake_gh.prs[0]["state"] = "MERGED"

    result = app.record_review(
        pr_number,
        "request_changes",
        summary="please fix the naming",
        reviewed_head="sha-abc123",
        verdict_provenance="fresh_llm_review",
    )

    assert result.ok is False
    assert result.data["terminal_state"] == "MERGED"
    after = json.loads(decision_path.read_text(encoding="utf-8"))
    assert after["decision"] == "approved"
    assert after["reviewed_head_sha"] == "sha-abc123"


def test_record_review_refuses_on_closed_pr(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_dir = paths.prs / "pr-456"
    pr_dir.mkdir(parents=True)
    decision_path = pr_dir / "review-decision.json"
    decision_path.write_text(
        json.dumps({"decision": "approved", "reviewed_head_sha": "sha-abc123"}),
        encoding="utf-8",
    )

    fake_gh.prs[0]["state"] = "CLOSED"

    result = app.record_review(
        456,
        "request_changes",
        summary="rework needed",
        reviewed_head="sha-abc123",
        verdict_provenance="fresh_llm_review",
    )

    assert result.ok is False
    assert result.data["terminal_state"] == "CLOSED"
    assert json.loads(decision_path.read_text(encoding="utf-8"))["decision"] == "approved"


def test_record_review_records_normally_on_open_pr(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.diffs[456] = "diff --git a/file b/file\n+packet diff"
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    assert app.review(456).ok is True

    result = app.record_review(
        456,
        "approved",
        summary="lgtm",
        reviewed_head="sha-abc123",
        verdict_provenance="fresh_llm_review",
    )

    assert result.ok is True
    decision = json.loads(
        (paths.prs / "pr-456" / "review-decision.json").read_text(encoding="utf-8")
    )
    assert decision["decision"] == "approved"


def _stale_queue_review_queue(pr_number: int, issue_number: int, head_sha: str):
    def _queue(self) -> CommandResult:
        return CommandResult(
            True,
            "review queue: 1 PR(s) awaiting verdict",
            {
                "queue": [
                    {
                        "pr": pr_number,
                        "issue": issue_number,
                        "packet_head_sha": head_sha,
                        "decision": "pending",
                        "reviewed_head_sha": None,
                        "mergeable": "MERGEABLE",
                        "mergeStateStatus": "CLEAN",
                    }
                ]
            },
        )

    return _queue


def test_dispatch_reviews_skips_already_approved_pr_at_claim_time(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(
        review_dispatch=ReviewDispatchConfig(enabled=True),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_number = 456
    issue_number = 123
    head_sha = "sha-abc123"
    _write_review_packet(paths, pr_number, head_sha)
    _seed_reviewing_pr(paths, pr_number, issue_number)
    _write_decision(
        paths,
        pr_number,
        {
            "pr_number": pr_number,
            "issue_number": issue_number,
            "decision": "approved",
            "summary": "lgtm",
            "required_changes": [],
            "reviewed_head_sha": head_sha,
        },
    )

    app.review_queue = _stale_queue_review_queue(pr_number, issue_number, head_sha).__get__(  # type: ignore[method-assign]
        app
    )

    result = app.dispatch_reviews()

    assert result.ok is True
    assert result.data["skipped_already_approved"] == [pr_number]
    state = load_state(paths.state_file)
    pr_state = state["prs"].get(str(pr_number), {})
    assert pr_state.get("review_dispatch_status") != "review_dispatch_pending"
    assert pr_state.get("review_dispatch_status") != "review_dispatch_dispatched"
    assert pr_state.get("review_dispatch_attempt_count", 0) == 0
    skip_events = [
        e
        for e in state.get("events", [])
        if e["kind"] == "review_dispatch_skipped_already_approved"
    ]
    assert len(skip_events) == 1
    assert skip_events[0]["payload"]["pr_number"] == pr_number
    assert skip_events[0]["payload"]["reviewed_head_sha"] == head_sha


def test_dispatch_reviews_dispatches_pending_pr_without_approved_decision(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(
        review_dispatch=ReviewDispatchConfig(enabled=True),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_number = 456
    issue_number = 123
    head_sha = "sha-abc123"
    _write_review_packet(paths, pr_number, head_sha)
    _seed_reviewing_pr(paths, pr_number, issue_number)

    app.review_queue = _stale_queue_review_queue(pr_number, issue_number, head_sha).__get__(  # type: ignore[method-assign]
        app
    )

    result = app.dispatch_reviews()

    assert result.data.get("skipped_already_approved", []) == []
    assert result.data["selected_count"] >= 1
    state = load_state(paths.state_file)
    claim_events = [e for e in state.get("events", []) if e["kind"] == "review_dispatch_claim"]
    assert any(456 in c["payload"]["pr_numbers"] for c in claim_events)


def test_dispatch_reviews_dry_run_skips_already_approved_pr(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(
        review_dispatch=ReviewDispatchConfig(enabled=True),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=True)

    pr_number = 456
    issue_number = 123
    head_sha = "sha-abc123"
    _write_review_packet(paths, pr_number, head_sha)
    _seed_reviewing_pr(paths, pr_number, issue_number)
    _write_decision(
        paths,
        pr_number,
        {
            "pr_number": pr_number,
            "issue_number": issue_number,
            "decision": "approved",
            "summary": "lgtm",
            "required_changes": [],
            "reviewed_head_sha": head_sha,
        },
    )

    app.review_queue = _stale_queue_review_queue(pr_number, issue_number, head_sha).__get__(  # type: ignore[method-assign]
        app
    )

    result = app.dispatch_reviews()

    assert result.ok is True
    assert result.data["skipped_already_approved"] == [pr_number]
    assert result.data["selected_count"] == 0
    assert result.data["attempted_count"] == 0
    state = load_state(paths.state_file)
    pr_state = state["prs"].get(str(pr_number), {})
    assert pr_state.get("review_dispatch_status") != "review_dispatch_pending"
    assert pr_state.get("review_dispatch_status") != "review_dispatch_dispatched"
    assert pr_state.get("review_dispatch_attempt_count", 0) == 0
    skip_events = [
        e
        for e in state.get("events", [])
        if e["kind"] == "review_dispatch_skipped_already_approved"
    ]
    assert skip_events == []


def test_record_review_does_not_label_closed_issue_needs_rework(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.diffs[456] = "diff --git a/file b/file\n+packet diff"
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    fake_gh.issues[0]["state"] = "CLOSED"

    assert app.review(456).ok is True

    result = app.record_review(
        456,
        "request_changes",
        summary="please fix the naming",
        reviewed_head="sha-abc123",
        verdict_provenance="fresh_llm_review",
    )

    assert result.ok is True
    assert (123, config.labels.needs_rework) not in fake_gh.labels_added
    state = load_state(paths.state_file)
    skip_events = [
        e for e in state.get("events", []) if e["kind"] == "rework_label_skipped_issue_closed"
    ]
    assert len(skip_events) == 1
    assert skip_events[0]["payload"]["issue_number"] == 123


def test_record_review_labels_open_issue_needs_rework(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.diffs[456] = "diff --git a/file b/file\n+packet diff"
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    assert app.review(456).ok is True

    result = app.record_review(
        456,
        "request_changes",
        summary="please fix the naming",
        reviewed_head="sha-abc123",
        verdict_provenance="fresh_llm_review",
    )

    assert result.ok is True
    assert (123, config.labels.needs_rework) in fake_gh.labels_added

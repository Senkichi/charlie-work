from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from charlie_work.adapters import SessionDispatchResult
from charlie_work.config import DevinConfig, OrchestratorConfig, ReviewConfig, WorkerRoleConfig
from charlie_work.host.fakes import FakeWorkerLauncher
from charlie_work.paths import runtime_paths
from charlie_work.state import (
    clear_escalation,
    load_state,
    save_state,
    state_lock,
)
from charlie_work.workflow import OrchestratorApp, _escalate_issue

from _fakes_github import FakeGitHub


def _closed_pr_app(tmp_path: Path) -> tuple[OrchestratorApp, FakeGitHub]:
    config = OrchestratorConfig(
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "import sys; sys.exit(1)")),
        worker=WorkerRoleConfig(harness="command"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs[0]["state"] = "CLOSED"
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    return app, fake_gh


def _fake_dispatch_sessions_factory(failure_kind: str | None):
    def fake_dispatch_sessions(_repo_root, _manifest, _results, _settings, requests):
        return [
            SessionDispatchResult(
                issue_number=request.issue_number,
                issue_title=request.issue_title,
                prompt_path=str(request.prompt_path),
                branch_name=request.branch_name,
                adapter="command",
                ok=False,
                error="launch failed",
                failure_kind=failure_kind,
            )
            for request in requests
        ]

    return fake_dispatch_sessions


def test_escalate_issue_and_clear_escalation_pair_fields() -> None:
    state: dict[str, Any] = {
        "issues": {"123": {"number": 123, "status": "rework_requested"}},
        "prs": {},
    }

    state = _escalate_issue(
        state,
        123,
        reason="some_reason",
        reason_class="mechanical",
    )
    issue = state["issues"]["123"]
    assert issue["status"] == "escalated"
    assert issue["escalation_reason"] == "some_reason"
    assert issue["reason_class"] == "mechanical"

    clear_escalation(issue)
    assert "escalation_reason" not in issue
    assert "reason_class" not in issue

    clear_escalation({})

    with pytest.raises(ValueError):
        _escalate_issue(
            {"issues": {"1": {"number": 1}}, "prs": {}},
            1,
            reason="x",
            reason_class="invalid",
        )


def test_escalate_issue_rejects_blocked_with_non_judgment_reason_class() -> None:
    with pytest.raises(ValueError, match="blocked"):
        _escalate_issue(
            {"issues": {"1": {"number": 1}}, "prs": {}},
            1,
            reason="x",
            reason_class="mechanical",
            status="blocked",
        )

    state = _escalate_issue(
        {"issues": {"1": {"number": 1}}, "prs": {}},
        1,
        reason="x",
        reason_class="judgment",
        status="blocked",
    )
    assert state["issues"]["1"]["status"] == "blocked"


def test_state_integrity_no_paired_field_without_the_other() -> None:
    state = {
        "issues": {
            "123": {
                "number": 123,
                "status": "escalated",
                "escalation_reason": "review_request_changes_cap_exceeded",
                "reason_class": "mechanical",
            },
            "124": {
                "number": 124,
                "status": "blocked",
                "escalation_reason": "review_blocked",
                "reason_class": "judgment",
            },
            "125": {
                "number": 125,
                "status": "rework_requested",
                "escalation_reason": "stale_reason",
                "reason_class": "stale_class",
            },
        }
    }

    with pytest.raises(AssertionError):
        _assert_issue_escalation_pairing(state)

    state["issues"]["125"] = clear_escalation(dict(state["issues"]["125"]))
    _assert_issue_escalation_pairing(state)


def _assert_issue_escalation_pairing(state: dict) -> None:
    for key, entry in state.get("issues", {}).items():
        if not isinstance(entry, dict):
            continue
        status = entry.get("status")
        has_reason = "escalation_reason" in entry
        has_class = "reason_class" in entry

        if has_reason:
            assert has_class, f"issue {key}: escalation_reason without reason_class"
            assert status in ("escalated", "blocked"), (
                f"issue {key}: escalation_reason on status {status}"
            )

        if status in ("escalated", "blocked") and has_class:
            assert has_reason, (
                f"issue {key}: {status} issue with reason_class but no escalation_reason"
            )


def test_dispatch_non_terminal_failure_clears_stale_reason_class(
    tmp_path: Path, fake_host
) -> None:
    app, _ = _closed_pr_app(tmp_path)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "status": "dispatch_failed",
            "dispatch_failed_at": [
                (datetime.now(UTC) - timedelta(hours=5)).isoformat().replace("+00:00", "Z")
            ],
            "escalation_reason": "redispatch_cap_exceeded",
            "reason_class": "mechanical",
        }
        save_state(app.paths.state_file, state)

    fake_host(worker_launch=FakeWorkerLauncher([_fake_dispatch_sessions_factory(None)]))

    result = app.dispatch(limit=1)
    assert result.ok is False

    state = load_state(app.paths.state_file)
    issue = state["issues"]["123"]
    assert issue["status"] == "dispatch_failed"
    assert "escalation_reason" not in issue
    assert "reason_class" not in issue


def test_record_review_request_changes_cap_writes_paired_fields(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(review=ReviewConfig(max_rework_cycles=2))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    fake_gh.pr_head_shas[456] = "sha-1"
    app.record_review(
        456, "request_changes", summary="fix A", verdict_provenance="fresh_llm_review"
    )
    fake_gh.pr_head_shas[456] = "sha-2"
    app.record_review(
        456, "request_changes", summary="fix B", verdict_provenance="fresh_llm_review"
    )
    fake_gh.pr_head_shas[456] = "sha-3"
    app.record_review(
        456, "request_changes", summary="fix C", verdict_provenance="fresh_llm_review"
    )

    state = load_state(paths.state_file)
    issue = state["issues"]["123"]
    assert issue["status"] == "escalated"
    assert issue["escalation_reason"] == "max_rework_cycles_exceeded"
    assert issue["reason_class"] == "mechanical"


def test_record_review_blocked_writes_paired_judgment_fields(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.record_review(
        456, "blocked", summary="security concern", verdict_provenance="fresh_llm_review"
    )
    assert result.ok is True

    state = load_state(paths.state_file)
    issue = state["issues"]["123"]
    assert issue["status"] == "blocked"
    assert issue["escalation_reason"] == "review_blocked"
    assert issue["reason_class"] == "judgment"


def test_deescalation_sweep_skips_blocked_review_verdict(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "blocked",
        }
        state["issues"]["123"] = {
            "number": 123,
            "status": "blocked",
            "escalation_reason": "review_blocked",
            "reason_class": "judgment",
        }
        save_state(app.paths.state_file, state)

    app._maybe_deescalate_mechanical()

    state = load_state(app.paths.state_file)
    issue = state["issues"]["123"]
    assert issue["status"] == "blocked"
    assert issue["reason_class"] == "judgment"
    assert issue["escalation_reason"] == "review_blocked"
    assert "auto_deescalation_count" not in issue

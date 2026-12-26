from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401
from _helpers import _STALE_CI_REQUIRED
from _orphan_sweep_fixtures import (
    _dead_worker_rework_bed,
    _run_orphan_sweep,
    _write_outcome,
)
from charlie_work import rework_outcome
from charlie_work.config import (
    AutoMergeConfig,
    DevinConfig,
    OrchestratorConfig,
    WatchdogConfig,
    WorkerRoleConfig,
)
from charlie_work.state import (
    load_state,
    save_state,
)
from charlie_work.command_result import CommandResult
from charlie_work.workflow import OrchestratorApp


def _outcome_payload() -> dict[str, Any]:
    return {
        "push_succeeded": True,
        "pr_created": False,
        "head_sha": "abc123",
        "pr_body": (
            "Closes #207\n\nCorrected PR body per review.\n\n"
            "## Tests\nuv run --extra dev pytest -q"
        ),
    }


def test_completed_outcome_stale_ci_verdict_reaches_reviewing_via_real_review(
    tmp_path: Path, monkeypatch
) -> None:
    from unittest.mock import patch

    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
        auto_merge=AutoMergeConfig(required_checks=_STALE_CI_REQUIRED),
    )
    config, paths, fake_gh, _dispatched_at = _dead_worker_rework_bed(
        tmp_path,
        config=config,
        janitor_green=True,
        flat_decision_extra={
            "required_changes": ["Tests passed: .github:18 - Process completed with exit code 1."],
            "verdict_provenance": "fresh_llm_review",
        },
    )
    fake_gh.prs[0]["body"] = "Closes #207\n\n## Tests\nuv run --extra dev pytest -q"
    _write_outcome(paths, tmp_path, _outcome_payload())

    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    with patch.object(rework_outcome, "remote_branch_head_sha", lambda *_a: "abc123"):
        _run_orphan_sweep(
            tmp_path, paths, config, fake_gh, review_callback=app.review, monkeypatch=monkeypatch
        )

    state = load_state(paths.state_file)
    entry = state["issues"]["207"]
    assert len(fake_gh.pr_edits) == 1
    assert entry.get("status") == "reviewing"
    assert entry.get("worker_death_at") is None
    pr_state = state["prs"]["100"]
    assert pr_state.get("status") is None
    assert pr_state.get("janitor_ok") is True
    assert (paths.prs / "pr-100" / "review-prompt.md").exists()
    assert pr_state.get("decision") == "request_changes"
    assert (
        json.loads((paths.prs / "pr-100" / "review-decision.json").read_text(encoding="utf-8"))[
            "decision"
        ]
        == "request_changes"
    )
    events = state.get("events", [])
    assert [e for e in events if e.get("kind") == "stale_ci_verdict_gate_pass"]
    routed = [e for e in events if e.get("kind") == "orphaned_worker_routed_to_review"]
    assert len(routed) == 1
    assert routed[0]["payload"]["reason"] == "dead_worker_completed_outcome"
    assert routed[0]["payload"]["routed"] is True


def test_completed_outcome_substantive_verdict_falls_back_and_redispatch_caps(
    tmp_path: Path, monkeypatch
) -> None:
    from unittest.mock import patch

    config = OrchestratorConfig(
        devin=DevinConfig(
            dispatch_command=(
                sys.executable,
                "-c",
                "import sys; print(sys.argv[1])",
                "{issue_number}",
            )
        ),
        worker=WorkerRoleConfig(harness="command"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
    )
    config, paths, fake_gh, _dispatched_at = _dead_worker_rework_bed(
        tmp_path,
        config=config,
        janitor_green=True,
        flat_decision_extra={
            "required_changes": ["src/foo.py: the retry loop drops the last batch"],
            "verdict_provenance": "fresh_llm_review",
        },
    )
    _write_outcome(paths, tmp_path, _outcome_payload())

    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    with patch.object(rework_outcome, "remote_branch_head_sha", lambda *_a: "abc123"):
        _run_orphan_sweep(
            tmp_path, paths, config, fake_gh, review_callback=app.review, monkeypatch=monkeypatch
        )

    state = load_state(paths.state_file)
    entry = state["issues"]["207"]
    assert len(fake_gh.pr_edits) == 1
    assert entry.get("status") == "rework_requested"
    assert entry.get("dispatched_at") is None
    assert entry.get("orphan_drift_at") is None
    assert entry.get("worker_death_at") is None
    assert (207, config.labels.needs_rework) in fake_gh.labels_added
    recovered = [
        e for e in state.get("events", []) if e.get("kind") == "orphaned_worker_recovered"
    ]
    assert len(recovered) == 1
    assert recovered[0]["payload"]["reason"] == "dead_worker_completed_outcome"

    (paths.prs / "pr-100" / "rework-prompt.md").write_text(
        "Address the recorded findings", encoding="utf-8"
    )
    result = app.dispatch_rework()
    assert result.ok is True
    state = load_state(paths.state_file)
    entry = state["issues"]["207"]
    assert entry.get("status") == "dispatched"
    assert len(entry.get("redispatch_at") or []) == 1

    state["issues"]["207"]["status"] = "rework_requested"
    state["issues"]["207"]["redispatch_at"] = [
        (datetime.now(UTC) - timedelta(minutes=30 - i)).isoformat().replace("+00:00", "Z")
        for i in range(3)
    ]
    save_state(paths.state_file, state)

    result = app.dispatch_rework()
    state = load_state(paths.state_file)
    entry = state["issues"]["207"]
    assert entry.get("status") == "escalated"
    assert entry.get("escalation_reason") == "redispatch_cap_exceeded"
    assert result.data.get("no_op_rework_escalated") == [207]
    escalated = [e for e in state.get("events", []) if e.get("kind") == "session_failed_escalated"]
    assert escalated
    assert escalated[-1]["payload"]["reason"] == "no_op_rework_cap_exceeded"
    assert (207, config.labels.operator_queue) in fake_gh.labels_added


def test_approved_rework_variant_completed_outcome_routes_via_real_review(
    tmp_path: Path, monkeypatch
) -> None:
    from unittest.mock import patch

    config, paths, fake_gh, _dispatched_at = _dead_worker_rework_bed(
        tmp_path,
        decision="approved",
        pr_state_status="rework_requested",
        janitor_green=True,
        flat_decision_extra={"verdict_provenance": "fresh_llm_review"},
    )
    fake_gh.prs[0]["body"] = "Closes #207\n\n## Tests\nuv run --extra dev pytest -q"
    _write_outcome(paths, tmp_path, _outcome_payload())

    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    with patch.object(rework_outcome, "remote_branch_head_sha", lambda *_a: "abc123"):
        _run_orphan_sweep(
            tmp_path, paths, config, fake_gh, review_callback=app.review, monkeypatch=monkeypatch
        )

    state = load_state(paths.state_file)
    entry = state["issues"]["207"]
    assert len(fake_gh.pr_edits) == 1
    assert entry.get("status") == "reviewing"
    assert entry.get("worker_death_at") is None
    events = state.get("events", [])
    routed = [e for e in events if e.get("kind") == "orphaned_worker_routed_to_review"]
    assert len(routed) == 1
    assert routed[0]["payload"]["reason"] == "dead_worker_completed_outcome"
    assert routed[0]["payload"]["routed"] is True
    pr_state = state["prs"]["100"]
    assert pr_state.get("decision") == "approved"
    assert pr_state.get("status") == "rework_requested"
    assert pr_state.get("janitor_ok") is True
    assert (paths.prs / "pr-100" / "review-prompt.md").exists()


def test_review_route_exception_does_not_starve_remaining_routes(
    tmp_path: Path, monkeypatch
) -> None:
    config, paths, fake_gh, _dispatched_at = _dead_worker_rework_bed(tmp_path)

    state = load_state(paths.state_file)
    state["issues"]["208"] = {
        "status": "dispatched",
        "worker_pid": 88888,
        "worker_process_start_time": 1234567890.0,
        "dispatched_at": _dispatched_at,
        "branch_name": "agent/issue-208",
    }
    state["prs"]["101"] = {
        "decision": "request_changes",
        "reviewed_head_sha": "abc123",
    }
    save_state(paths.state_file, state)
    pr101_dir = paths.prs / "pr-101"
    pr101_dir.mkdir(parents=True, exist_ok=True)
    (pr101_dir / "review-decision.json").write_text(
        json.dumps({"decision": "request_changes", "reviewed_head_sha": "abc123"}),
        encoding="utf-8",
    )
    fake_gh.prs.append(
        {
            "number": 101,
            "headRefOid": "def456",
            "isCrossRepository": False,
            "headRepository": {"owner": {"login": "test"}, "name": "repo"},
            "headRefName": "agent/issue-208",
        }
    )
    fake_gh.prs[0]["headRefOid"] = "aaa111"
    fake_gh.issues.append(
        {
            "number": 208,
            "title": "Second issue",
            "url": "https://example.test/issues/208",
            "body": "",
            "labels": [],
            "state": "OPEN",
        }
    )

    calls: list[int] = []

    def flaky_review(pr_number: int) -> Any:
        calls.append(pr_number)
        if pr_number == 100:
            raise RuntimeError("simulated gh api outage")
        return CommandResult(True, "review packet generated", {"pr_number": pr_number})

    _run_orphan_sweep(
        tmp_path, paths, config, fake_gh, review_callback=flaky_review, monkeypatch=monkeypatch
    )

    state = load_state(paths.state_file)
    assert calls == [100, 101]
    from charlie_work.instrumentation import query_events

    failed = query_events(paths.state_file, kind="orphaned_worker_review_route_failed")
    assert len(failed) == 1
    assert failed[0]["payload"]["issue_number"] == 207
    assert failed[0]["payload"]["pr_number"] == 100
    assert "RuntimeError" in failed[0]["payload"]["error"]
    entry207 = state["issues"]["207"]
    assert entry207.get("status") == "dispatched"
    assert entry207.get("orphan_drift_fingerprint") is None
    assert state["issues"]["208"]["status"] == "reviewing"
    events = state.get("events", [])
    routed = [e for e in events if e.get("kind") == "orphaned_worker_routed_to_review"]
    assert len(routed) == 1
    assert routed[0]["payload"]["issue_number"] == 208
    assert routed[0]["payload"]["routed"] is True


def test_rework_requested_label_failure_persists_label_error(tmp_path: Path, monkeypatch) -> None:
    from unittest.mock import patch

    config, paths, fake_gh, _dispatched_at = _dead_worker_rework_bed(tmp_path)
    _write_outcome(paths, tmp_path, _outcome_payload())

    fake_gh.add_issue_label = lambda _n, _l: False  # type: ignore[method-assign]

    def blocked_review(pr_number: int) -> Any:
        return CommandResult(False, "janitor gate blocked review", {"pr_number": pr_number})

    with patch.object(rework_outcome, "remote_branch_head_sha", lambda *_a: "abc123"):
        _run_orphan_sweep(
            tmp_path,
            paths,
            config,
            fake_gh,
            review_callback=blocked_review,
            monkeypatch=monkeypatch,
        )

    state = load_state(paths.state_file)
    entry = state["issues"]["207"]
    assert entry.get("status") == "rework_requested"
    assert entry.get("worker_death_at") is None
    label_error = entry.get("label_error")
    assert label_error is not None
    assert label_error["edge"] == "rework_requested"
    assert label_error["outcome"] != "applied"
    assert label_error["add_failures"] or label_error["remove_failures"]


def test_deferred_completed_outcome_route_reaps_via_orphan_drift_backstop(
    tmp_path: Path, monkeypatch
) -> None:
    from unittest.mock import patch

    config, paths, fake_gh, _dispatched_at = _dead_worker_rework_bed(tmp_path)
    _write_outcome(paths, tmp_path, _outcome_payload())

    review_calls: list[int] = []

    def never_called(pr_number: int) -> Any:
        review_calls.append(pr_number)
        return CommandResult(True, "review packet generated", {})

    with patch.object(rework_outcome, "remote_branch_head_sha", lambda *_a: "other-head"):
        _run_orphan_sweep(
            tmp_path, paths, config, fake_gh, review_callback=never_called, monkeypatch=monkeypatch
        )

    state = load_state(paths.state_file)
    entry = state["issues"]["207"]
    assert entry.get("status") == "dispatched"
    assert entry.get("worker_death_at") is None
    assert review_calls == []
    assert entry.get("orphan_drift_fingerprint") is None
    drift_at = entry.get("orphan_drift_at")
    assert drift_at is not None

    state["issues"]["207"]["orphan_drift_at"] = (
        (datetime.now(UTC) - timedelta(minutes=61)).isoformat().replace("+00:00", "Z")
    )
    save_state(paths.state_file, state)

    with patch.object(rework_outcome, "remote_branch_head_sha", lambda *_a: "other-head"):
        _run_orphan_sweep(
            tmp_path, paths, config, fake_gh, review_callback=never_called, monkeypatch=monkeypatch
        )

    state = load_state(paths.state_file)
    entry = state["issues"]["207"]
    assert entry.get("status") == "escalated"
    assert entry.get("escalation_reason") == "dead_dispatched_worker_reap"
    assert entry.get("orphan_drift_at") is None
    assert entry.get("orphan_drift_fingerprint") is None
    reaped = [
        e for e in state.get("events", []) if e.get("kind") == "dead_dispatched_worker_reaped"
    ]
    assert len(reaped) == 1
    assert reaped[0]["payload"]["reason"] == "dead_dispatched_worker_reap"
    assert (207, config.labels.operator_queue) in fake_gh.labels_added
    assert review_calls == []

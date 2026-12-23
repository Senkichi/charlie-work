from __future__ import annotations

import json
from pathlib import Path
import pytest
from _fakes_github import (
    FakeGitHub,
    FakeGitHubWithChecks,
)
from charlie_work.config import (
    OrchestratorConfig,
    WorkerRoleConfig,
)
from charlie_work.paths import runtime_paths
from charlie_work.state import (
    load_state,
    save_state,
    state_lock,
)
from charlie_work.workflow import OrchestratorApp
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401


def test_merge_ready_mergequeue_check_failure_still_routes_to_rework(tmp_path: Path) -> None:
    from charlie_work.config import AutoMergeConfig, DevinConfig

    required = ("Tests passed", "Lint & Format", "Pre-commit")
    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=required,
            require_approved_review=True,
            mergequeue_label="mergequeue",
            failed_attempt_alarm=1,
        ),
        devin=DevinConfig(dispatch_command="exit 0"),
        worker=WorkerRoleConfig(harness="command"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithChecks(
        checks=[{"name": name, "state": "SUCCESS"} for name in required]
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    app.record_review(456, "approved", summary="ok", verdict_provenance="fresh_llm_review")

    first = app.merge_ready(456, merge=True)
    assert first.data["mergequeue_label_applied"] is True
    assert load_state(paths.state_file)["prs"]["456"]["status"] == "mergequeue"

    fake_gh.checks = [
        {"name": "Tests passed", "state": "FAILURE"},
        {"name": "Lint & Format", "state": "SUCCESS"},
        {"name": "Pre-commit", "state": "SUCCESS"},
    ]
    second = app.merge_ready(456, merge=True)

    assert second.data["can_merge"] is False
    assert second.data["checks"]["failed"] == ("Tests passed",)
    assert second.data["merge_attempt_alarm"] is True

    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert state["prs"]["456"]["status"] == "rework_requested"
    check_failure_events = [
        e for e in state["events"] if e["kind"] == "check_failure_rework_requested"
    ]
    assert len(check_failure_events) == 1
    assert check_failure_events[0]["payload"]["pr_number"] == 456
    assert check_failure_events[0]["payload"]["issue_number"] == 123
    assert check_failure_events[0]["payload"]["failed_checks"] == ["Tests passed"]


def test_merge_ready_conflict_rework_debounces_and_preserves_approval(tmp_path: Path) -> None:
    from charlie_work.config import AutoMergeConfig, DevinConfig

    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests passed", "Lint & Format", "Pre-commit"),
            update_open_prs="next",
            failed_attempt_alarm=3,
        ),
        devin=DevinConfig(dispatch_command="exit 0"),
        worker=WorkerRoleConfig(harness="command"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs = [
        {
            "number": 456,
            "title": "Fix #123: search",
            "url": "https://example.test/pull/456",
            "headRefName": "agent/issue-123-fix-search",
            "baseRefName": "main",
            "headRefOid": "sha-abc123",
            "mergeStateStatus": "BEHIND",
            "mergeable": "CONFLICTING",
            "body": "Closes #123\n\nTests: regression coverage added.",
            "labels": [],
            "isCrossRepository": False,
        },
    ]
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.record_review(456, "approved", summary="lgtm", verdict_provenance="fresh_llm_review")
    decision_path = paths.prs / "pr-456" / "review-decision.json"
    original_decision = json.loads(decision_path.read_text())

    for _ in range(2):
        result = app.merge_ready(456, merge=False)
        assert result.ok is True
        assert result.data["can_merge"] is False
        assert result.data["merge_conflict"] is True
        assert result.data["merge_attempt_alarm"] is False
        state = load_state(paths.state_file)
        assert not any(e["kind"] == "merge_conflict_rework_requested" for e in state["events"])
        assert state["issues"]["123"]["status"] == "approved"
        current_decision = json.loads(decision_path.read_text())
        assert current_decision["decision"] == "approved"
        assert current_decision["reviewed_head_sha"] == original_decision["reviewed_head_sha"]
        assert current_decision["reviewed_patch_id"] == original_decision["reviewed_patch_id"]

    result = app.merge_ready(456, merge=False)
    assert result.ok is True
    assert result.data["can_merge"] is False
    assert result.data["merge_conflict"] is True
    assert result.data["merge_attempt_alarm"] is True

    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert state["prs"]["456"]["status"] == "rework_requested"
    conflict_events = [
        e for e in state["events"] if e["kind"] == "merge_conflict_rework_requested"
    ]
    assert len(conflict_events) == 1
    assert conflict_events[0]["payload"]["pr_number"] == 456
    assert conflict_events[0]["payload"]["issue_number"] == 123
    assert "conflict_rework_requested_at" in conflict_events[0]["payload"]

    current_decision = json.loads(decision_path.read_text())
    assert current_decision["decision"] == "approved"
    assert current_decision["reviewed_head_sha"] == original_decision["reviewed_head_sha"]
    assert current_decision["reviewed_patch_id"] == original_decision["reviewed_patch_id"]
    assert state["prs"]["456"]["decision"] == "approved"
    assert state["prs"]["456"]["reviewed_head_sha"] == original_decision["reviewed_head_sha"]
    assert state["prs"]["456"]["reviewed_patch_id"] == original_decision["reviewed_patch_id"]
    assert "conflict_rework_requested_at" in state["prs"]["456"]

    prompt_path = paths.prs / "pr-456" / "rework-prompt.md"
    assert prompt_path.exists()
    assert (123, config.labels.needs_rework) in fake_gh.labels_added


def test_merge_ready_merge_conflict_routes_to_rework(tmp_path: Path) -> None:
    from charlie_work.config import AutoMergeConfig, DevinConfig

    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests passed", "Lint & Format", "Pre-commit"),
            update_open_prs="next",
            failed_attempt_alarm=1,
        ),
        devin=DevinConfig(dispatch_command="exit 0"),
        worker=WorkerRoleConfig(harness="command"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs = [
        {
            "number": 456,
            "title": "Fix #123: search",
            "url": "https://example.test/pull/456",
            "headRefName": "agent/issue-123-fix-search",
            "baseRefName": "main",
            "headRefOid": "sha-abc123",
            "mergeStateStatus": "BEHIND",
            "mergeable": "CONFLICTING",
            "body": "Closes #123\n\nTests: regression coverage added.",
            "labels": [],
            "isCrossRepository": False,
        },
    ]
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.record_review(456, "approved", summary="lgtm", verdict_provenance="fresh_llm_review")
    decision_path = paths.prs / "pr-456" / "review-decision.json"
    original_decision = json.loads(decision_path.read_text())

    result = app.merge_ready(456, merge=False)

    assert result.ok is True
    assert result.data["can_merge"] is False
    assert result.data["merge_conflict"] is True
    assert result.data["merge_attempt_alarm"] is True
    assert result.data["merge_attempt_warning"] is not None
    assert fake_gh.prs[0]["headRefOid"] == "sha-abc123"

    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert state["prs"]["456"]["status"] == "rework_requested"
    assert state["events"][-1]["kind"] == "merge_ready"
    conflict_events = [
        e for e in state["events"] if e["kind"] == "merge_conflict_rework_requested"
    ]
    assert len(conflict_events) == 1
    assert conflict_events[0]["payload"]["pr_number"] == 456
    assert conflict_events[0]["payload"]["issue_number"] == 123

    current_decision = json.loads(decision_path.read_text())
    assert current_decision["decision"] == "approved"
    assert current_decision["reviewed_head_sha"] == original_decision["reviewed_head_sha"]
    assert current_decision["reviewed_patch_id"] == original_decision["reviewed_patch_id"]
    assert state["prs"]["456"]["decision"] == "approved"
    assert state["prs"]["456"]["reviewed_head_sha"] == original_decision["reviewed_head_sha"]
    assert state["prs"]["456"]["reviewed_patch_id"] == original_decision["reviewed_patch_id"]
    assert "conflict_rework_requested_at" in state["prs"]["456"]

    prompt_path = paths.prs / "pr-456" / "rework-prompt.md"
    assert prompt_path.exists()
    assert (123, config.labels.needs_rework) in fake_gh.labels_added

    dispatch = app.dispatch_rework()
    assert dispatch.data["selected_count"] == 1
    assert dispatch.data["sessions"][0]["issue_number"] == 123
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "dispatched"


def test_merge_ready_check_failure_routes_to_rework(tmp_path: Path) -> None:
    from charlie_work.config import AutoMergeConfig, DevinConfig

    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests passed", "Lint & Format", "Pre-commit"),
            update_open_prs="next",
            failed_attempt_alarm=1,
        ),
        devin=DevinConfig(dispatch_command="exit 0"),
        worker=WorkerRoleConfig(harness="command"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithChecks(
        checks=[
            {"name": "Tests passed", "state": "FAILURE"},
            {"name": "Lint & Format", "state": "SUCCESS"},
            {"name": "Pre-commit", "state": "SUCCESS"},
        ]
    )
    fake_gh.prs = [
        {
            "number": 456,
            "title": "Fix #123: search",
            "url": "https://example.test/pull/456",
            "headRefName": "agent/issue-123-fix-search",
            "baseRefName": "main",
            "headRefOid": "sha-abc123",
            "mergeStateStatus": "BLOCKED",
            "mergeable": "MERGEABLE",
            "body": "Closes #123\n\nTests: regression coverage added.",
            "labels": [],
            "isCrossRepository": False,
        },
    ]
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.record_review(456, "approved", summary="lgtm", verdict_provenance="fresh_llm_review")
    decision_path = paths.prs / "pr-456" / "review-decision.json"
    original_decision = json.loads(decision_path.read_text())

    result = app.merge_ready(456, merge=False)

    assert result.ok is True
    assert result.data["can_merge"] is False
    assert result.data["merge_conflict"] is False
    assert result.data["checks"]["failed"] == ("Tests passed",)
    assert result.data["merge_attempt_alarm"] is True
    assert result.data["merge_attempt_warning"] is not None
    assert "Tests passed" in result.data["merge_attempt_warning"]
    assert fake_gh.prs[0]["headRefOid"] == "sha-abc123"

    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert state["prs"]["456"]["status"] == "rework_requested"
    assert state["events"][-1]["kind"] == "merge_ready"
    check_failure_events = [
        e for e in state["events"] if e["kind"] == "check_failure_rework_requested"
    ]
    assert len(check_failure_events) == 1
    assert check_failure_events[0]["payload"]["pr_number"] == 456
    assert check_failure_events[0]["payload"]["issue_number"] == 123
    assert check_failure_events[0]["payload"]["failed_checks"] == ["Tests passed"]

    current_decision = json.loads(decision_path.read_text())
    assert current_decision["decision"] == "approved"
    assert current_decision["reviewed_head_sha"] == original_decision["reviewed_head_sha"]
    assert current_decision["reviewed_patch_id"] == original_decision["reviewed_patch_id"]
    assert state["prs"]["456"]["decision"] == "approved"
    assert state["prs"]["456"]["reviewed_head_sha"] == original_decision["reviewed_head_sha"]
    assert state["prs"]["456"]["reviewed_patch_id"] == original_decision["reviewed_patch_id"]
    assert "check_failure_rework_requested_at" in state["prs"]["456"]

    prompt_path = paths.prs / "pr-456" / "rework-prompt.md"
    assert prompt_path.exists()
    assert "Tests passed" in prompt_path.read_text(encoding="utf-8")
    assert (123, config.labels.needs_rework) in fake_gh.labels_added

    dispatch = app.dispatch_rework()
    assert dispatch.data["selected_count"] == 1
    assert dispatch.data["sessions"][0]["issue_number"] == 123
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "dispatched"


def test_merge_ready_stale_base_not_routed_to_rework(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work.config import AutoMergeConfig

    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests passed", "Lint & Format", "Pre-commit"),
            update_open_prs="next",
        )
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    post_merge_base = "main-merged-sha-abc123"
    fake_gh.base_head_sha = post_merge_base
    fake_gh.commits[post_merge_base] = {"parents": [{"sha": "base-sha"}, {"sha": "sha-abc123"}]}
    fake_gh.prs = [
        {
            "number": 456,
            "title": "Fix #123: search",
            "url": "https://example.test/pull/456",
            "headRefName": "agent/issue-123-fix-search",
            "baseRefName": "main",
            "headRefOid": "sha-abc123",
            "mergeStateStatus": "BEHIND",
            "mergeable": "MERGEABLE",
            "body": "Closes #123\n\nTests: regression coverage added.",
            "labels": [],
            "isCrossRepository": False,
        },
    ]
    monkeypatch.setattr(fake_gh, "pr_update_branch", lambda pr_number: True)
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.record_review(456, "approved", summary="lgtm", verdict_provenance="fresh_llm_review")
    result = app.merge_ready(456, merge=False)

    assert result.ok is True
    assert result.data["can_merge"] is False
    assert result.data["merge_conflict"] is False
    assert result.data.get("stale_base") is True
    assert result.data["merge_attempt_alarm"] is False
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "approved"
    assert not any(e["kind"] == "merge_conflict_rework_requested" for e in state["events"])
    assert (paths.prs / "pr-456" / "rework-prompt.md").exists() is False
    assert (123, config.labels.needs_rework) not in fake_gh.labels_added


def test_merge_ready_conflict_inflight_worker_returns_early(tmp_path: Path) -> None:
    from charlie_work.config import AutoMergeConfig

    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests passed", "Lint & Format", "Pre-commit"),
            update_open_prs="next",
            failed_attempt_alarm=1,
        )
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs = [
        {
            "number": 456,
            "title": "Fix #123: search",
            "url": "https://example.test/pull/456",
            "headRefName": "agent/issue-123-fix-search",
            "baseRefName": "main",
            "headRefOid": "sha-abc123",
            "mergeStateStatus": "DIRTY",
            "mergeable": "CONFLICTING",
            "body": "Closes #123\n\nTests: regression coverage added.",
            "labels": [],
            "isCrossRepository": False,
        },
    ]
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.record_review(456, "approved", summary="lgtm", verdict_provenance="fresh_llm_review")
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"]["status"] = "dispatched"
        save_state(paths.state_file, state)

    result = app.merge_ready(456, merge=False)

    assert result.ok is True
    assert result.data["can_merge"] is False
    assert result.data["merge_conflict"] is True
    assert result.data["merge_attempt_alarm"] is False
    assert result.data["merge_attempt_warning"] is None
    assert result.message == "PR #456 merge conflict is being resolved by a rework worker"

    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "dispatched"
    assert not any(e["kind"] == "merge_conflict_rework_requested" for e in state["events"])


def test_merge_ready_conflict_blocked_issue_not_rerouted(tmp_path: Path) -> None:
    from charlie_work.config import AutoMergeConfig

    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests passed", "Lint & Format", "Pre-commit"),
            update_open_prs="next",
            failed_attempt_alarm=1,
        )
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs = [
        {
            "number": 456,
            "title": "Fix #123: search",
            "url": "https://example.test/pull/456",
            "headRefName": "agent/issue-123-fix-search",
            "baseRefName": "main",
            "headRefOid": "sha-abc123",
            "mergeStateStatus": "DIRTY",
            "mergeable": "CONFLICTING",
            "body": "Closes #123\n\nTests: regression coverage added.",
            "labels": [],
            "isCrossRepository": False,
        },
    ]
    fake_gh.issues[0]["labels"] = [{"name": config.labels.human_needed}]
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.record_review(456, "approved", summary="lgtm", verdict_provenance="fresh_llm_review")
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"]["status"] = "blocked"
        save_state(paths.state_file, state)

    labels_removed_before = list(fake_gh.labels_removed)
    labels_added_before = list(fake_gh.labels_added)

    result = app.merge_ready(456, merge=False)

    assert result.ok is True
    assert result.data["can_merge"] is False
    assert result.data["merge_conflict"] is True
    assert result.data["merge_attempt_alarm"] is False
    assert result.data["merge_attempt_warning"] is None

    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "blocked"
    assert not any(e["kind"] == "merge_conflict_rework_requested" for e in state["events"])
    assert fake_gh.labels_removed == labels_removed_before
    assert fake_gh.labels_added == labels_added_before


def test_merge_ready_conflict_escalated_for_unrelated_reason_routes_to_rework(
    tmp_path: Path,
) -> None:
    from charlie_work.config import AutoMergeConfig

    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests passed", "Lint & Format", "Pre-commit"),
            update_open_prs="next",
            failed_attempt_alarm=1,
        )
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs = [
        {
            "number": 456,
            "title": "Fix #123: search",
            "url": "https://example.test/pull/456",
            "headRefName": "agent/issue-123-fix-search",
            "baseRefName": "main",
            "headRefOid": "sha-abc123",
            "mergeStateStatus": "DIRTY",
            "mergeable": "CONFLICTING",
            "body": "Closes #123\n\nTests: regression coverage added.",
            "labels": [],
            "isCrossRepository": False,
        },
    ]
    fake_gh.issues[0]["labels"] = [{"name": config.labels.operator_queue}]
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.record_review(456, "approved", summary="lgtm", verdict_provenance="fresh_llm_review")
    unrelated_redispatch_at = ["2026-07-01T00:00:00Z", "2026-07-02T00:00:00Z"]
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            **state["issues"]["123"],
            "status": "escalated",
            "escalation_reason": "redispatch_cap_exceeded",
            "reason_class": "mechanical",
            "redispatch_at": unrelated_redispatch_at,
        }
        save_state(paths.state_file, state)

    result = app.merge_ready(456, merge=False)

    assert result.ok is True
    assert result.data["merge_conflict"] is True

    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert state["prs"]["456"]["status"] == "rework_requested"
    assert state["prs"]["456"]["conflict_rework_attempts"] == 1
    conflict_events = [
        e for e in state["events"] if e["kind"] == "merge_conflict_rework_requested"
    ]
    assert len(conflict_events) == 1
    assert conflict_events[0]["payload"]["issue_number"] == 123
    assert (123, config.labels.needs_rework) in fake_gh.labels_added
    assert (123, config.labels.operator_queue) in fake_gh.labels_removed
    assert state["issues"]["123"]["redispatch_at"] == unrelated_redispatch_at

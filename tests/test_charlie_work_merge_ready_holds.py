from __future__ import annotations

from datetime import (
    UTC,
    datetime,
    timedelta,
)
from pathlib import Path
from _fakes_github import (
    FakeGitHub,
    FakeGitHubWithMissingRequired,
)
from _review_fixtures import _approved_automerge
from charlie_work.config import (
    AutoMergeConfig,
    OrchestratorConfig,
    ReviewConfig,
)
from charlie_work.paths import runtime_paths
from charlie_work.state import (
    load_state,
    save_state,
    state_lock,
)
from charlie_work.workflow import OrchestratorApp
from _merge_ready_fixtures import _mergequeue_automerge
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401


def test_merge_ready_readiness_gate_escalates_no_ci_stall(tmp_path: Path) -> None:
    from charlie_work.config import AutoMergeConfig

    required = ("Tests passed", "Lint & Format", "Pre-commit")
    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=required,
            require_approved_review=True,
            failed_attempt_alarm=3,
            readiness_no_ci_minutes=15,
        )
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithMissingRequired()
    stale_updated = (datetime.now(UTC) - timedelta(minutes=20)).isoformat().replace("+00:00", "Z")
    fake_gh.prs[0]["updatedAt"] = stale_updated
    fake_gh.prs[0]["mergeStateStatus"] = "CLEAN"
    fake_gh.prs[0]["mergeable"] = "MERGEABLE"

    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    app.record_review(456, "approved", summary="lgtm", verdict_provenance="fresh_llm_review")

    result = app.merge_ready(456, merge=False)

    assert result.data["can_merge"] is False
    assert result.data.get("readiness_no_ci_stall") is True
    assert result.data.get("merge_attempt_alarm") is False
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    no_ci_events = [e for e in state["events"] if e["kind"] == "readiness_no_ci_rework_requested"]
    assert len(no_ci_events) == 1
    missing = no_ci_events[0]["payload"]["missing_checks"]
    assert set(missing) == set(required)
    prompt_path = paths.prs / "pr-456" / "rework-prompt.md"
    assert prompt_path.exists()
    prompt_text = prompt_path.read_text(encoding="utf-8")
    for check in required:
        assert check in prompt_text


def test_merge_ready_readiness_gate_escalates_dirty_pr(tmp_path: Path) -> None:
    from charlie_work.config import AutoMergeConfig

    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=(),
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
            "mergeable": "UNKNOWN",
            "body": "Closes #123\n\nTests: regression coverage added.",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        },
    ]
    fake_gh._record_pr_heads(fake_gh.prs)
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    app.record_review(456, "approved", summary="lgtm", verdict_provenance="fresh_llm_review")

    result = app.merge_ready(456, merge=False)

    assert result.data["can_merge"] is False
    assert result.data["merge_conflict"] is True
    assert result.data.get("merge_attempt_alarm") is True
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    conflict_events = [
        e for e in state["events"] if e["kind"] == "merge_conflict_rework_requested"
    ]
    assert len(conflict_events) == 1
    assert (paths.prs / "pr-456" / "rework-prompt.md").exists()


def test_merge_ready_reads_escalated_from_persisted_decision(tmp_path: Path) -> None:
    config = OrchestratorConfig(review=ReviewConfig(max_rework_cycles=1))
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

    result = app.merge_ready(456)
    assert result.ok is True
    assert result.data["can_merge"] is False
    assert result.data["review_decision"]["decision"] == "request_changes"
    assert result.data["review_decision"]["escalated"] is True


def test_merge_ready_escalated_head_moved_makes_no_label_or_status_mutations(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(auto_merge=_approved_automerge())
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.record_review(456, "approved", summary="lgtm", verdict_provenance="fresh_llm_review")
    fake_gh.prs[0] = {**fake_gh.prs[0], "headRefOid": "sha-new-head"}
    fake_gh.pr_head_shas[456] = "sha-new-head"
    fake_gh.issues[0] = {
        **fake_gh.issues[0],
        "labels": [{"name": "agent:human-needed"}, {"name": "agent:reviewing"}],
    }
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            **state["issues"].get("123", {}),
            "status": "escalated",
            "escalation_reason": "redispatch_cap_exceeded",
        }
        save_state(paths.state_file, state)

    labels_added_before = list(fake_gh.labels_added)
    labels_removed_before = list(fake_gh.labels_removed)

    result = app.merge_ready(456, merge=True)

    assert result.ok is False
    assert "PR head moved since approval" in result.message
    assert result.data["merged"] is False
    assert result.data["can_merge"] is False
    assert result.data["head_moved"] is True
    assert result.data["escalated"] is True
    assert fake_gh.merged == []
    assert fake_gh.merged_merge_flags == []
    assert fake_gh.labels_added == labels_added_before
    assert fake_gh.labels_removed == labels_removed_before
    assert (123, "agent:reviewing") not in fake_gh.labels_added[len(labels_added_before) :]
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["status"] != "reviewing"
    assert state["issues"]["123"]["status"] == "escalated"


def test_merge_ready_escalated_issue_blocks_merge_of_otherwise_green_pr(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(auto_merge=_approved_automerge())
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.record_review(456, "approved", summary="lgtm", verdict_provenance="fresh_llm_review")
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            **state["issues"].get("123", {}),
            "status": "escalated",
            "escalation_reason": "redispatch_cap_exceeded",
        }
        save_state(paths.state_file, state)

    result = app.merge_ready(456, merge=True)

    assert result.data["merged"] is False
    assert fake_gh.merged == []
    assert result.data["can_merge"] is True
    assert result.data["escalated_merge_hold"] is True
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"


def test_merge_ready_escalated_pr_blocks_merge_of_otherwise_green_pr(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(auto_merge=_approved_automerge())
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.record_review(456, "approved", summary="lgtm", verdict_provenance="fresh_llm_review")
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["prs"]["456"] = {
            **state["prs"].get("456", {}),
            "status": "escalated",
        }
        save_state(paths.state_file, state)

    result = app.merge_ready(456, merge=True)

    assert result.data["merged"] is False
    assert fake_gh.merged == []
    assert result.data["can_merge"] is True
    assert result.data["escalated_merge_hold"] is True


def test_merge_ready_escalated_issue_counter_does_not_climb(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=(),
            require_approved_review=True,
            failed_attempt_alarm=3,
        )
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.record_review(456, "approved", summary="lgtm", verdict_provenance="fresh_llm_review")
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            **state["issues"].get("123", {}),
            "status": "escalated",
            "escalation_reason": "redispatch_cap_exceeded",
        }
        save_state(paths.state_file, state)

    for _ in range(5):
        result = app.merge_ready(456, merge=True)
        assert result.data["merged"] is False
        assert result.data["consecutive_failed_merge_attempts"] == 0
        assert result.data["merge_attempt_alarm"] is False
        assert result.data["merge_attempt_warning"] is None
        assert result.data["escalated_merge_hold"] is True

    assert fake_gh.merged == []


def test_merge_ready_escalated_issue_blocks_mergequeue_handoff(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(auto_merge=_mergequeue_automerge())
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.record_review(456, "approved", summary="ok", verdict_provenance="fresh_llm_review")
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            **state["issues"].get("123", {}),
            "status": "escalated",
            "escalation_reason": "redispatch_cap_exceeded",
        }
        save_state(paths.state_file, state)

    result = app.merge_ready(456, merge=True)

    assert result.data["merged"] is False
    assert result.data["mergequeue_label_applied"] is None
    assert "mergequeue" not in [label for _, label in fake_gh.labels_added]
    state = load_state(paths.state_file)
    assert state["prs"]["456"].get("status") != "mergequeue"
    assert result.data["can_merge"] is True
    assert result.data["escalated_merge_hold"] is True


def test_merge_ready_dry_run_escalated_issue_reports_hold(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=(),
            require_approved_review=True,
            enabled=False,
        )
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    app.dry_run = True

    app.record_review(456, "approved", summary="lgtm", verdict_provenance="fresh_llm_review")
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            **state["issues"].get("123", {}),
            "status": "escalated",
            "escalation_reason": "redispatch_cap_exceeded",
        }
        save_state(paths.state_file, state)

    result = app.merge_ready(456, merge=True)

    assert "would merge" not in result.message
    assert "escalated" in result.message
    assert result.data["dry_run"] is True
    assert result.data["can_merge"] is True
    assert result.data["escalated_merge_hold"] is True

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from _fakes_github import FakeGitHub
from _review_fixtures import (
    _approved_automerge,
    _required_checks_config,
)
from charlie_work.config import OrchestratorConfig
from charlie_work.paths import runtime_paths
from charlie_work.state import (
    load_state,
    save_state,
    state_lock,
)
from charlie_work.workflow import OrchestratorApp
from _merge_ready_fixtures import _mergequeue_automerge
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401


def test_merge_ready_dry_run_does_not_merge_or_persist(tmp_path: Path) -> None:
    config = OrchestratorConfig(auto_merge=_approved_automerge())
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=True)
    app.record_review(456, "approved", summary="ok", verdict_provenance="fresh_llm_review")

    result = app.merge_ready(456, merge=True)

    assert result.data["can_merge"] is True
    assert result.data["merged"] is False
    assert result.data["dry_run"] is True
    assert "would merge" in result.message
    assert fake_gh.merged == []
    assert fake_gh.deleted_branches == []
    state = load_state(paths.state_file)
    pr_state = state["prs"].get("456", {})
    assert pr_state.get("status") != "merged"
    assert pr_state.get("merged") is not True


def test_merge_ready_dry_run_mergequeue_does_not_label_or_persist(tmp_path: Path) -> None:
    config = OrchestratorConfig(auto_merge=_mergequeue_automerge())
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=True)
    app.record_review(456, "approved", summary="ok", verdict_provenance="fresh_llm_review")

    result = app.merge_ready(456, merge=True)

    assert result.data["can_merge"] is True
    assert result.data["merged"] is False
    assert result.data["dry_run"] is True
    assert result.data["mergequeue_label_applied"] is None
    assert "would hand off to mergequeue" in result.message
    assert fake_gh.pr_labels_added == []
    assert fake_gh.merged == []
    state = load_state(paths.state_file)
    pr_state = state["prs"].get("456", {})
    assert pr_state.get("status") != "mergequeue"
    assert pr_state.get("status") != "merged"


def test_merge_ready_dry_run_preserves_existing_state(tmp_path: Path) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=True)
    app.record_review(456, "approved", summary="ok", verdict_provenance="fresh_llm_review")

    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "approved",
            "consecutive_failed_merge_attempts": 3,
            "consecutive_stale_base_deferrals": 0,
        }
        save_state(paths.state_file, state)

    result = app.merge_ready(456, merge=True)

    assert result.data["dry_run"] is True
    assert result.data["consecutive_failed_merge_attempts"] == 3
    persisted = load_state(paths.state_file)["prs"]["456"]
    assert persisted["consecutive_failed_merge_attempts"] == 3
    assert persisted["status"] == "approved"


def test_merge_ready_dry_run_already_merged_is_noop(tmp_path: Path) -> None:
    config = OrchestratorConfig(auto_merge=_approved_automerge())
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=True)

    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "merged",
            "merged": True,
        }
        state["issues"]["123"] = {
            "number": 123,
            "merge_alert": "DEGRADED",
        }
        save_state(paths.state_file, state)

    result = app.merge_ready(456, merge=True)

    assert result.data["already_merged"] is True
    assert result.data["merged"] is True
    assert result.data["dry_run"] is True
    persisted_issue = load_state(paths.state_file)["issues"]["123"]
    assert persisted_issue["merge_alert"] == "DEGRADED"


def test_merge_ready_dry_run_unapproved_reports_can_merge_false(tmp_path: Path) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=True)

    result = app.merge_ready(456, merge=True)

    assert result.data["can_merge"] is False
    assert result.data["merged"] is False
    assert result.data["dry_run"] is True
    assert result.data["summary_ready"] is True
    assert result.data["approved"] is False
    assert result.data["require_approved_review"] is True
    assert result.data["sync_failed"] is False
    assert "456" not in load_state(paths.state_file)["prs"]


_PR = 456
_ISSUE = 123


def _mergequeue_dry_run_app(
    tmp_path: Path, cap: int = 3
) -> tuple[OrchestratorApp, FakeGitHub, object]:
    config = OrchestratorConfig(auto_merge=_mergequeue_automerge())
    if cap != config.auto_merge.mergequeue_requeue_cap:
        config = replace(
            config,
            auto_merge=replace(config.auto_merge, mergequeue_requeue_cap=cap),
        )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=True)
    app.record_review(_PR, "approved", summary="ok", verdict_provenance="fresh_llm_review")
    return app, fake_gh, paths


def _seed_reverted_requeue(paths) -> None:
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["prs"][str(_PR)] = {
            **state["prs"].get(str(_PR), {}),
            "number": _PR,
            "status": "mergequeue",
            "consecutive_mergequeue_requeues": 2,
            "mergequeue_requeues_head_sha": "sha-abc123",
        }
        save_state(paths.state_file, state)


def _assert_dry_run_never_climbs(app_result, paths) -> None:
    assert app_result.data["dry_run"] is True
    assert app_result.data["mergequeue_requeue_capped"] is False
    assert app_result.data["consecutive_mergequeue_requeues"] == 2
    assert "would hold and route to rework" not in app_result.message
    persisted = load_state(paths.state_file)["prs"][str(_PR)]
    assert persisted["consecutive_mergequeue_requeues"] == 2
    assert persisted["status"] == "mergequeue"


def test_merge_ready_dry_run_capped_requeue_reports_cap_and_rework_route(
    tmp_path: Path,
) -> None:
    app, fake_gh, paths = _mergequeue_dry_run_app(tmp_path)
    _seed_reverted_requeue(paths)

    result = app.merge_ready(_PR, merge=True)

    assert result.data["dry_run"] is True
    assert "capped (3/3)" in result.message
    assert "would hold and route to rework" in result.message
    assert "would hand off" not in result.message
    assert result.data["mergequeue_requeue_capped"] is True
    assert result.data["consecutive_mergequeue_requeues"] == 3
    assert fake_gh.pr_labels_added == []
    persisted = load_state(paths.state_file)["prs"][str(_PR)]
    assert persisted["consecutive_mergequeue_requeues"] == 2
    assert persisted["status"] == "mergequeue"


def test_merge_ready_dry_run_merge_hold_keeps_requeues_flat(tmp_path: Path) -> None:
    app, fake_gh, paths = _mergequeue_dry_run_app(tmp_path)
    _seed_reverted_requeue(paths)
    fake_gh.prs[0]["labels"] = [{"name": "agent:merge-hold"}]

    result = app.merge_ready(_PR, merge=True)

    assert result.data["merge_hold"] is True
    _assert_dry_run_never_climbs(result, paths)


def test_merge_ready_dry_run_should_merge_false_keeps_requeues_flat(
    tmp_path: Path,
) -> None:
    app, fake_gh, paths = _mergequeue_dry_run_app(tmp_path)
    _seed_reverted_requeue(paths)

    result = app.merge_ready(_PR, merge=False)

    assert result.data["auto_merge_enabled"] is True
    _assert_dry_run_never_climbs(result, paths)


def test_merge_ready_dry_run_escalated_hold_never_reports_capped(
    tmp_path: Path,
) -> None:
    app, fake_gh, paths = _mergequeue_dry_run_app(tmp_path)
    _seed_reverted_requeue(paths)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"][str(_ISSUE)] = {"number": _ISSUE, "status": "escalated"}
        save_state(paths.state_file, state)

    result = app.merge_ready(_PR, merge=True)

    assert result.data["escalated_merge_hold"] is True
    assert "escalated" in result.message
    _assert_dry_run_never_climbs(result, paths)

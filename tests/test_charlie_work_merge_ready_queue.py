from __future__ import annotations

from pathlib import Path
from typing import Any
import pytest
from _fakes_github import FakeGitHub
from _helpers import _second_mergequeue_pr
from _review_fixtures import _approved_automerge
from charlie_work.config import OrchestratorConfig
from charlie_work.paths import runtime_paths
from charlie_work.state import (
    load_state,
    save_state,
)
from charlie_work.workflow import OrchestratorApp
from _merge_ready_fixtures import _mergequeue_automerge
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401


def test_merge_ready_mergequeue_mode_labels_instead_of_merging(tmp_path: Path) -> None:
    config = OrchestratorConfig(auto_merge=_mergequeue_automerge())
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    app.record_review(456, "approved", summary="ok", verdict_provenance="fresh_llm_review")

    result = app.merge_ready(456, merge=True)

    assert result.data["can_merge"] is True
    assert (456, "mergequeue") in fake_gh.pr_labels_added
    assert fake_gh.merged == []
    assert result.data["merged"] is False
    assert result.data["mergequeue_label_applied"] is True
    persisted = load_state(paths.state_file)["prs"]["456"]
    assert persisted["status"] == "mergequeue"
    assert persisted["status"] != "merged"


def test_merge_ready_mergequeue_stamps_and_preserves_dwell_tracking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _utc_call = 0

    def _fake_utc_now() -> str:
        nonlocal _utc_call
        _utc_call += 1
        return f"2026-01-01T00:00:{_utc_call:02d}Z"

    monkeypatch.setattr("charlie_work.workflow.utc_now", _fake_utc_now)
    config = OrchestratorConfig(auto_merge=_mergequeue_automerge())
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    app.record_review(456, "approved", summary="ok", verdict_provenance="fresh_llm_review")

    app.merge_ready(456, merge=True)
    first = load_state(paths.state_file)["prs"]["456"]
    assert first["status"] == "mergequeue"
    assert first["mergequeue_head_sha"] == "sha-abc123"
    assert first["mergequeue_since"]
    first_since = first["mergequeue_since"]

    app.merge_ready(456, merge=True)
    second = load_state(paths.state_file)["prs"]["456"]
    assert second["mergequeue_head_sha"] == "sha-abc123"
    assert second["mergequeue_since"] == first_since

    fake_gh.pr_head_shas[456] = "sha-abc123-rebased"
    head_moved = app.merge_ready(456, merge=True)
    assert head_moved.data["head_moved"] is True
    app.record_review(
        456,
        "approved",
        summary="ok",
        verdict_provenance="fresh_llm_review",
        reviewed_head="sha-abc123-rebased",
    )
    app.merge_ready(456, merge=True)
    third = load_state(paths.state_file)["prs"]["456"]
    assert third["mergequeue_head_sha"] == "sha-abc123-rebased"
    assert third["mergequeue_since"] != first_since


def test_merge_ready_mergequeue_hold_label_on_pr_prevents_re_add(tmp_path: Path) -> None:
    config = OrchestratorConfig(auto_merge=_mergequeue_automerge())
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs[0]["labels"] = [{"name": config.labels.merge_hold}]
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    app.record_review(456, "approved", summary="ok", verdict_provenance="fresh_llm_review")

    result = app.merge_ready(456, merge=True)

    assert result.data["can_merge"] is True
    assert result.data["merge_hold"] is True
    assert result.data["mergequeue_label_applied"] is None
    assert fake_gh.pr_labels_added == []
    assert fake_gh.merged == []
    assert "left alone" in result.message
    assert load_state(paths.state_file)["prs"]["456"].get("status") != "mergequeue"


def test_merge_ready_mergequeue_hold_label_on_issue_prevents_re_add(tmp_path: Path) -> None:
    config = OrchestratorConfig(auto_merge=_mergequeue_automerge())
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.issues[0]["labels"] = [
        {"name": config.labels.ready},
        {"name": config.labels.merge_hold},
    ]
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    app.record_review(456, "approved", summary="ok", verdict_provenance="fresh_llm_review")

    result = app.merge_ready(456, merge=True)

    assert result.data["can_merge"] is True
    assert result.data["merge_hold"] is True
    assert fake_gh.pr_labels_added == []
    assert fake_gh.merged == []


def test_merge_ready_mergequeue_hold_label_removed_resumes_re_add(tmp_path: Path) -> None:
    config = OrchestratorConfig(auto_merge=_mergequeue_automerge())
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    hold_label = config.labels.merge_hold
    fake_gh.prs[0]["labels"] = [{"name": hold_label}]
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    app.record_review(456, "approved", summary="ok", verdict_provenance="fresh_llm_review")

    held = app.merge_ready(456, merge=True)
    assert held.data["merge_hold"] is True
    assert fake_gh.pr_labels_added == []

    fake_gh.prs[0]["labels"] = []
    resumed = app.merge_ready(456, merge=True)

    assert resumed.data["merge_hold"] is False
    assert resumed.data["mergequeue_label_applied"] is True
    assert (456, "mergequeue") in fake_gh.pr_labels_added


def test_merge_ready_mergequeue_hold_issue_check_unavailable_fails_closed(tmp_path: Path) -> None:
    from charlie_work.github import GitHubError as _GitHubError

    config = OrchestratorConfig(auto_merge=_mergequeue_automerge())
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class IssueViewFailGitHub(FakeGitHub):
        def issue_list(self, labels=None, state=None):
            return []

        def issue_view(self, number: int):
            if number == 123:
                raise _GitHubError("transient gh issue view failure")
            return super().issue_view(number)

    fake_gh = IssueViewFailGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    app.record_review(456, "approved", summary="ok", verdict_provenance="fresh_llm_review")

    result = app.merge_ready(456, merge=True)

    assert result.data["can_merge"] is True
    assert result.data["merge_hold"] is False
    assert result.data["merge_hold_check_unavailable"] is True
    assert result.data["mergequeue_label_applied"] is None
    assert result.data["merge_attempt_alarm"] is False
    assert result.data["merge_attempt_warning"] is None
    assert result.ok is False
    assert fake_gh.pr_labels_added == []
    assert fake_gh.merged == []
    assert "merge-hold check unavailable" in result.message
    assert "not handed off to Aviator" in result.message
    pr_state = load_state(paths.state_file)["prs"]["456"]
    assert pr_state.get("status") != "mergequeue"
    assert pr_state.get("consecutive_failed_merge_attempts", 0) == 0


@pytest.mark.parametrize("degraded_payload", [{}, {"number": 123}])
def test_merge_ready_mergequeue_hold_issue_degraded_payload_fails_closed(
    tmp_path: Path,
    degraded_payload: dict[str, Any],
) -> None:
    config = OrchestratorConfig(auto_merge=_mergequeue_automerge())
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class IssueViewDegradedGitHub(FakeGitHub):
        def issue_list(self, labels=None, state=None):
            return []

        def issue_view(self, number: int):
            if number == 123:
                return degraded_payload
            return super().issue_view(number)

    fake_gh = IssueViewDegradedGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    app.record_review(456, "approved", summary="ok", verdict_provenance="fresh_llm_review")

    result = app.merge_ready(456, merge=True)

    assert result.data["can_merge"] is True
    assert result.data["merge_hold"] is False
    assert result.data["merge_hold_check_unavailable"] is True
    assert result.data["mergequeue_label_applied"] is None
    assert result.data["merge_attempt_alarm"] is False
    assert result.data["merge_attempt_warning"] is None
    assert result.ok is False
    assert fake_gh.pr_labels_added == []
    assert fake_gh.merged == []


def test_merge_ready_mergequeue_mode_unapproved_pr_not_labeled(tmp_path: Path) -> None:
    config = OrchestratorConfig(auto_merge=_mergequeue_automerge())
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.merge_ready(456, merge=True)

    assert result.data["can_merge"] is False
    assert fake_gh.pr_labels_added == []
    assert fake_gh.merged == []
    assert result.data.get("mergequeue_label_applied") is None


def test_merge_ready_mergequeue_parked_pr_excluded_from_merge_train_head(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(auto_merge=_mergequeue_automerge())
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    _second_mergequeue_pr(fake_gh)
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    app.record_review(456, "approved", summary="ok", verdict_provenance="fresh_llm_review")
    app.record_review(789, "approved", summary="ok", verdict_provenance="fresh_llm_review")

    first = app.merge_ready(456, merge=True)
    assert first.data["can_merge"] is True
    assert first.data["mergequeue_label_applied"] is True
    assert (456, "mergequeue") in fake_gh.pr_labels_added

    second = app.merge_ready(789, merge=True)
    assert second.data["can_merge"] is True
    assert second.data["mergequeue_label_applied"] is True
    assert (789, "mergequeue") in fake_gh.pr_labels_added


def test_merge_train_candidates_no_state_read_when_mergequeue_label_unset(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config = OrchestratorConfig(auto_merge=_approved_automerge())
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    app.record_review(456, "approved", summary="ok", verdict_provenance="fresh_llm_review")

    def _fail_if_called(*_args, **_kwargs):
        raise AssertionError("load_state_locked called with mergequeue_label unset")

    monkeypatch.setattr("charlie_work.workflow.load_state_locked", _fail_if_called)

    candidates = app._merge_train_candidates(prs=fake_gh.prs)

    pr_numbers = [pr_number for _sort_key, pr_number, _pr, _decision, _head in candidates]
    assert 456 in pr_numbers


def test_merge_ready_mergequeue_parked_pr_skips_charlie_branch_sync(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(auto_merge=_mergequeue_automerge())
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    app.record_review(456, "approved", summary="ok", verdict_provenance="fresh_llm_review")

    first = app.merge_ready(456, merge=True)
    assert first.data["mergequeue_label_applied"] is True
    assert load_state(paths.state_file)["prs"]["456"]["status"] == "mergequeue"

    fake_gh.prs[0]["labels"] = [{"name": "mergequeue"}]

    fake_gh.compare_overrides[("main", "sha-abc123")] = {
        "base_commit": {"sha": "new-main-tip"},
        "merge_base_commit": {"sha": "stale-ancestor"},
    }

    second = app.merge_ready(456, merge=True)

    assert second.data["can_merge"] is False
    assert fake_gh.pr_update_branch_calls == []


def test_merge_ready_mergequeue_reverted_handoff_syncs_stale_base(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(auto_merge=_mergequeue_automerge())
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    app.record_review(456, "approved", summary="ok", verdict_provenance="fresh_llm_review")

    first = app.merge_ready(456, merge=True)
    assert first.data["mergequeue_label_applied"] is True
    assert load_state(paths.state_file)["prs"]["456"]["status"] == "mergequeue"

    fake_gh.compare_overrides[("main", "sha-abc123")] = {
        "base_commit": {"sha": "new-main-tip"},
        "merge_base_commit": {"sha": "stale-ancestor"},
    }

    second = app.merge_ready(456, merge=True)

    assert fake_gh.pr_update_branch_calls == [456]
    assert second.data.get("stale_base") is not True
    assert second.data["consecutive_stale_base_deferrals"] == 0
    assert second.data["can_merge"] is True
    assert second.data["mergequeue_label_applied"] is True
    assert second.data["consecutive_failed_merge_attempts"] == 1
    persisted = load_state(paths.state_file)
    assert persisted["prs"]["456"]["status"] == "mergequeue"
    assert not any(event["kind"] == "merge_deferred_stale_base" for event in persisted["events"])

    third = app.merge_ready(456, merge=True)
    assert fake_gh.pr_update_branch_calls == [456]
    assert third.data["mergequeue_label_applied"] is True
    assert third.data["consecutive_failed_merge_attempts"] == 2


def test_merge_ready_mergequeue_reverted_handoff_sync_failure_still_recovers(
    tmp_path: Path,
) -> None:
    class UpdateBranchFailGitHub(FakeGitHub):
        def pr_update_branch(self, pr_number: int) -> bool:
            self.pr_update_branch_calls.append(pr_number)
            return False

    config = OrchestratorConfig(auto_merge=_mergequeue_automerge())
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = UpdateBranchFailGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    app.record_review(456, "approved", summary="ok", verdict_provenance="fresh_llm_review")

    first = app.merge_ready(456, merge=True)
    assert first.data["mergequeue_label_applied"] is True
    assert load_state(paths.state_file)["prs"]["456"]["status"] == "mergequeue"

    fake_gh.compare_overrides[("main", "sha-abc123")] = {
        "base_commit": {"sha": "new-main-tip"},
        "merge_base_commit": {"sha": "stale-ancestor"},
    }

    second = app.merge_ready(456, merge=True)

    assert fake_gh.pr_update_branch_calls == [456]
    assert second.data.get("stale_base") is not True
    assert second.data["can_merge"] is False
    assert second.data["mergequeue_label_applied"] is None
    assert second.data["consecutive_failed_merge_attempts"] == 1
    assert second.data["consecutive_stale_base_deferrals"] == 0
    persisted = load_state(paths.state_file)
    assert not any(event["kind"] == "merge_deferred_stale_base" for event in persisted["events"])


def test_merge_ready_mergequeue_label_add_failure_does_not_advance_status(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(auto_merge=_mergequeue_automerge())
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.add_pr_label_ok = False
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    app.record_review(456, "approved", summary="ok", verdict_provenance="fresh_llm_review")

    result = app.merge_ready(456, merge=True)

    assert result.data["can_merge"] is True
    assert result.data["mergequeue_label_applied"] is False
    assert (456, "mergequeue") in fake_gh.pr_labels_added
    assert fake_gh.merged == []
    assert "FAILED to apply" in result.message
    persisted = load_state(paths.state_file)["prs"]["456"]
    assert persisted["status"] == "approved"
    assert persisted["status"] != "mergequeue"
    assert persisted["consecutive_failed_merge_attempts"] == 1


def test_merge_ready_mergequeue_label_add_failure_alarm_fires_at_threshold(
    tmp_path: Path,
) -> None:
    from charlie_work.config import AutoMergeConfig

    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=(),
            require_approved_review=True,
            mergequeue_label="mergequeue",
            failed_attempt_alarm=2,
        )
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.add_pr_label_ok = False
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    app.record_review(456, "approved", summary="ok", verdict_provenance="fresh_llm_review")

    first = app.merge_ready(456, merge=True)
    assert first.data["merge_attempt_alarm"] is False
    assert first.data["consecutive_failed_merge_attempts"] == 1

    second = app.merge_ready(456, merge=True)
    assert second.data["merge_attempt_alarm"] is True
    assert second.data["consecutive_failed_merge_attempts"] == 2
    assert "mergequeue" in (second.data["merge_attempt_warning"] or "")


def test_merge_ready_mergequeue_silent_revert_increments_counter_across_passes(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(auto_merge=_mergequeue_automerge())
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    app.record_review(456, "approved", summary="ok", verdict_provenance="fresh_llm_review")

    first = app.merge_ready(456, merge=True)
    assert first.data["mergequeue_label_applied"] is True
    assert first.data["consecutive_failed_merge_attempts"] == 0
    assert load_state(paths.state_file)["prs"]["456"]["status"] == "mergequeue"

    second = app.merge_ready(456, merge=True)
    assert second.data["mergequeue_label_applied"] is True
    assert second.data["consecutive_failed_merge_attempts"] == 1
    assert second.data["merge_attempt_alarm"] is False

    third = app.merge_ready(456, merge=True)
    assert third.data["mergequeue_label_applied"] is True
    assert third.data["consecutive_failed_merge_attempts"] == 2
    assert third.data["merge_attempt_alarm"] is False


def test_merge_ready_mergequeue_silent_revert_escalation_reachable(tmp_path: Path) -> None:
    from charlie_work.config import AutoMergeConfig

    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=(),
            require_approved_review=True,
            mergequeue_label="mergequeue",
            failed_attempt_alarm=2,
        )
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    app.record_review(456, "approved", summary="ok", verdict_provenance="fresh_llm_review")

    first = app.merge_ready(456, merge=True)
    assert first.data["merge_attempt_alarm"] is False
    assert first.data["consecutive_failed_merge_attempts"] == 0

    second = app.merge_ready(456, merge=True)
    assert second.data["merge_attempt_alarm"] is False
    assert second.data["consecutive_failed_merge_attempts"] == 1

    third = app.merge_ready(456, merge=True)
    assert third.data["merge_attempt_alarm"] is True
    assert third.data["consecutive_failed_merge_attempts"] == 2


def test_merge_ready_mergequeue_label_present_next_pass_not_treated_as_reverted(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(auto_merge=_mergequeue_automerge())
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    app.record_review(456, "approved", summary="ok", verdict_provenance="fresh_llm_review")

    first = app.merge_ready(456, merge=True)
    assert first.data["consecutive_failed_merge_attempts"] == 0
    assert load_state(paths.state_file)["prs"]["456"]["status"] == "mergequeue"

    fake_gh.prs[0]["labels"] = [{"name": "mergequeue"}]

    second = app.merge_ready(456, merge=True)
    assert second.data["mergequeue_label_applied"] is True
    assert second.data["consecutive_failed_merge_attempts"] == 0
    assert second.data["merge_attempt_alarm"] is False
    assert load_state(paths.state_file)["prs"]["456"]["status"] == "mergequeue"


def test_merge_ready_mergequeue_revert_detector_ignores_non_mergequeue_prior_status(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(auto_merge=_mergequeue_automerge())
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    app.record_review(456, "approved", summary="ok", verdict_provenance="fresh_llm_review")

    seed = load_state(paths.state_file)
    seed["prs"]["456"] = {
        "status": "approved",
        "issue_number": 123,
        "consecutive_failed_merge_attempts": 0,
    }
    save_state(paths.state_file, seed)

    result = app.merge_ready(456, merge=True)

    assert result.data["mergequeue_label_applied"] is True
    assert result.data["consecutive_failed_merge_attempts"] == 0
    assert result.data["merge_attempt_alarm"] is False
    assert load_state(paths.state_file)["prs"]["456"]["status"] == "mergequeue"


def test_merge_ready_mergequeue_handoff_does_not_emit_merge_succeeded(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(auto_merge=_mergequeue_automerge())
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    app.record_review(456, "approved", summary="ok", verdict_provenance="fresh_llm_review")

    result = app.merge_ready(456, merge=True)

    assert result.data["merged"] is False
    assert result.data["mergequeue_label_applied"] is True
    state = load_state(paths.state_file)
    success_events = [e for e in state["events"] if e["kind"] == "merge_succeeded"]
    assert success_events == []

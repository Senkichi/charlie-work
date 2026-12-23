from __future__ import annotations

import json
from pathlib import Path

import pytest
from _fakes_github import FakeGitHub
from _review_fixtures import _write_review_packet
from charlie_work.config import OrchestratorConfig, ReviewConfig
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state, state_lock
from charlie_work.workflow import OrchestratorApp
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401


def test_record_review_approved_transitions_labels(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.record_review(456, "approved", summary="lgtm", verdict_provenance="fresh_llm_review")

    assert (123, "agent:reviewing") in fake_gh.labels_removed
    assert load_state(paths.state_file)["prs"]["456"]["status"] == "approved"


def test_record_review_transition_failure_recorded(tmp_path: Path) -> None:
    from charlie_work.labels import TransitionOutcome

    config = OrchestratorConfig()

    class LabelFailGitHub(FakeGitHub):
        def remove_issue_label(self, number: int, label: str) -> bool:
            return False

    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = LabelFailGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.record_review(
        456, "approved", summary="lgtm", verdict_provenance="fresh_llm_review"
    )

    assert result.ok is True
    label_error = result.data["label_error"]
    assert label_error is not None
    assert label_error["edge"] == "review_approved"
    assert label_error["outcome"] == TransitionOutcome.PARTIAL_FAILURE.value
    assert len(label_error["remove_failures"]) > 0


def test_record_review_request_changes_transition_failure_recorded(tmp_path: Path) -> None:
    from charlie_work.labels import TransitionOutcome

    config = OrchestratorConfig()

    class LabelFailGitHub(FakeGitHub):
        def add_issue_label(self, number: int, label: str) -> bool:
            return False

    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = LabelFailGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.record_review(
        456, "request_changes", summary="fix it", verdict_provenance="fresh_llm_review"
    )

    assert result.ok is True
    label_error = result.data["label_error"]
    assert label_error is not None
    assert label_error["edge"] == "rework_requested"
    assert label_error["outcome"] == TransitionOutcome.PARTIAL_FAILURE.value
    assert len(label_error["add_failures"]) > 0


def test_record_review_blocked_transitions_to_human_needed(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.record_review(
        456, "blocked", summary="security concern", verdict_provenance="fresh_llm_review"
    )

    assert result.ok is True
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["reason_class"] == "judgment"
    assert (123, config.labels.human_needed) in fake_gh.labels_added
    assert (123, config.labels.operator_queue) not in fake_gh.labels_added


def test_record_review_blocked_transition_failure_recorded(tmp_path: Path) -> None:
    from charlie_work.labels import TransitionOutcome

    config = OrchestratorConfig()

    class LabelFailGitHub(FakeGitHub):
        def add_issue_label(self, number: int, label: str) -> bool:
            return False

    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = LabelFailGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.record_review(
        456, "blocked", summary="security issue", verdict_provenance="fresh_llm_review"
    )

    assert result.ok is True
    label_error = result.data["label_error"]
    assert label_error is not None
    assert label_error["edge"] == "blocked"
    assert label_error["outcome"] == TransitionOutcome.PARTIAL_FAILURE.value
    assert len(label_error["add_failures"]) > 0


def test_record_review_captures_reviewed_head_sha(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.record_review(
        456, "approved", summary="lgtm", verdict_provenance="fresh_llm_review"
    )

    decision_path = paths.prs / "pr-456" / "review-decision.json"
    decision = json.loads(decision_path.read_text(encoding="utf-8"))
    assert decision["reviewed_head_sha"] == "sha-abc123"
    assert decision["reviewed_head_source"] == "live"
    assert load_state(paths.state_file)["prs"]["456"]["reviewed_head_sha"] == "sha-abc123"
    assert result.data["reviewed_head_sha"] == "sha-abc123"
    assert result.data["reviewed_head_source"] == "live"


def test_record_review_requires_explicit_head_when_packet_and_live_differ(
    tmp_path: Path,
) -> None:
    from charlie_work.janitor import _calculate_patch_id

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.diffs[456] = "diff --git a/file b/file\n+packet diff"
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    review_result = app.review(456)
    assert review_result.ok is True
    packet_patch_id = _calculate_patch_id(fake_gh.diffs[456])

    fake_gh.pr_head_shas[456] = "sha-new789"
    fake_gh.diffs[456] = "diff --git a/file b/file\n+unreviewed change"
    live_patch_id = _calculate_patch_id(fake_gh.diffs[456])

    decision_path = paths.prs / "pr-456" / "review-decision.json"

    result = app.record_review(
        456, "approved", summary="lgtm", verdict_provenance="fresh_llm_review"
    )
    assert result.ok is False
    assert "sha-abc123" in result.message
    assert "sha-new789" in result.message
    assert "--reviewed-head" in result.message
    assert json.loads(decision_path.read_text(encoding="utf-8")).get("decision") == "pending"

    result = app.record_review(
        456,
        "approved",
        summary="lgtm",
        reviewed_head="sha-abc123",
        allow_stale_head=True,
        verdict_provenance="operator_manual",
    )
    assert result.ok is True
    decision = json.loads(decision_path.read_text(encoding="utf-8"))
    assert decision["reviewed_head_sha"] == "sha-abc123"
    assert decision["reviewed_head_source"] == "packet"
    assert decision["reviewed_patch_id"] == packet_patch_id
    assert result.data["reviewed_head_source"] == "packet"
    assert load_state(paths.state_file)["prs"]["456"]["reviewed_head_sha"] == "sha-abc123"

    decision_path.unlink()
    state = load_state(paths.state_file)
    state["prs"].pop("456", None)
    save_state(paths.state_file, state)

    result = app.record_review(
        456,
        "approved",
        summary="lgtm",
        reviewed_head="sha-new789",
        verdict_provenance="fresh_llm_review",
    )
    assert result.ok is True
    decision = json.loads(decision_path.read_text(encoding="utf-8"))
    assert decision["reviewed_head_sha"] == "sha-new789"
    assert decision["reviewed_head_source"] == "live"
    assert decision["reviewed_patch_id"] == live_patch_id
    assert result.data["reviewed_head_source"] == "live"


def test_record_review_blocked_persists_reviewed_patch_id(tmp_path: Path) -> None:
    from charlie_work.janitor import _calculate_patch_id

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n"
        "index 123..456 100644\n"
        "--- a/file\n"
        "+++ b/file\n"
        "@@ -1,2 +1,2 @@\n"
        " line1\n"
        "-line2\n"
        "+line2 blocked\n"
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    review_result = app.review(456)
    assert review_result.ok is True
    packet_patch_id = _calculate_patch_id(fake_gh.diffs[456])

    result = app.record_review(
        456, "blocked", summary="security concern", verdict_provenance="fresh_llm_review"
    )

    decision_path = paths.prs / "pr-456" / "review-decision.json"
    decision = json.loads(decision_path.read_text(encoding="utf-8"))
    assert decision["decision"] == "blocked"
    assert decision["reviewed_patch_id"] == packet_patch_id
    assert load_state(paths.state_file)["prs"]["456"]["reviewed_patch_id"] == packet_patch_id
    assert result.data["reviewed_head_sha"] == "sha-abc123"


def test_record_review_request_changes_updates_issue_status_to_rework_requested(
    tmp_path: Path,
) -> None:
    from charlie_work.issue_linking import linked_issue_number

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    issue_number = linked_issue_number(
        fake_gh.prs[0],
        is_cross_repository=fake_gh.prs[0].get("isCrossRepository"),
        branch_prefix=config.dispatch.branch_prefix,
    )
    assert issue_number == 123

    result = app.record_review(
        456, "request_changes", summary="fix A", verdict_provenance="fresh_llm_review"
    )

    assert result.ok is True
    assert result.data["escalated"] is False

    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"


def test_record_review_request_changes_resets_no_op_counters_on_head_advance(
    tmp_path: Path,
) -> None:
    from charlie_work.dispatch_selection import (
        _windowed_redispatch_at,
        _windowed_worker_death_at,
    )
    from charlie_work.janitor import _calculate_patch_id

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    stale_ts = "2026-01-01T00:00:00Z"
    old_diff = "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+prior"
    old_patch_id = _calculate_patch_id(old_diff)
    assert old_patch_id, "fixture must produce a non-empty prior patch id"
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "title": "Fix search",
            "url": "https://example.test/issues/123",
            "status": "rework_requested",
            "redispatch_at": [stale_ts, stale_ts],
            "worker_death_at": [stale_ts],
        }
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "reviewed_head_sha": "sha-old",
            "reviewed_patch_id": old_patch_id,
        }
        save_state(paths.state_file, state)

    fake_gh.pr_head_shas[456] = "sha-abc123"
    new_diff = "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    fake_gh.diffs[456] = new_diff
    new_patch_id = _calculate_patch_id(new_diff)
    assert new_patch_id != old_patch_id, "fixture must produce a genuinely different patch id"
    result = app.record_review(
        456,
        "request_changes",
        summary="still needs work",
        verdict_provenance="fresh_llm_review",
    )
    assert result.ok is True
    assert result.data["escalated"] is False

    state = load_state(paths.state_file)
    entry = state["issues"]["123"]
    assert entry["redispatch_at"] == [stale_ts, stale_ts]
    assert entry["worker_death_at"] == [stale_ts]
    assert entry.get("no_op_checkpoint_at") is not None
    assert (
        _windowed_redispatch_at(entry, window_minutes=config.watchdog.redispatch_window_minutes)
        == []
    )
    assert (
        _windowed_worker_death_at(entry, window_minutes=config.watchdog.redispatch_window_minutes)
        == []
    )


def test_record_review_ci_gate_auto_reject_does_not_reset_no_op_checkpoint(
    tmp_path: Path,
) -> None:
    from charlie_work.janitor import _calculate_patch_id

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    stale_ts = "2026-01-01T00:00:00Z"
    old_diff = "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+prior"
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "title": "Fix search",
            "url": "https://example.test/issues/123",
            "status": "rework_requested",
            "redispatch_at": [stale_ts, stale_ts],
            "worker_death_at": [stale_ts],
        }
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "reviewed_head_sha": "sha-old",
            "reviewed_patch_id": _calculate_patch_id(old_diff),
        }
        save_state(paths.state_file, state)

    fake_gh.pr_head_shas[456] = "sha-abc123"
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    )
    result = app.record_review(
        456,
        "request_changes",
        summary="CI failed",
        verdict_provenance="ci_gate_auto_reject",
    )
    assert result.ok is True

    state = load_state(paths.state_file)
    entry = state["issues"]["123"]
    assert entry.get("no_op_checkpoint_at") is None
    assert entry["redispatch_at"] == [stale_ts, stale_ts]
    assert entry["worker_death_at"] == [stale_ts]


def test_record_review_request_changes_keeps_no_op_counters_when_head_unchanged(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    stale_ts = "2026-01-01T00:00:00Z"
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "title": "Fix search",
            "url": "https://example.test/issues/123",
            "status": "rework_requested",
            "redispatch_at": [stale_ts, stale_ts],
            "worker_death_at": [stale_ts],
        }
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "reviewed_head_sha": "sha-abc123",
        }
        save_state(paths.state_file, state)

    result = app.record_review(
        456,
        "request_changes",
        summary="still broken",
        verdict_provenance="fresh_llm_review",
    )
    assert result.ok is True
    assert result.data["escalated"] is False

    state = load_state(paths.state_file)
    entry = state["issues"]["123"]
    assert entry["redispatch_at"] == [stale_ts, stale_ts]
    assert entry["worker_death_at"] == [stale_ts]
    assert entry.get("no_op_checkpoint_at") is None


def test_record_review_persists_escalated_in_decision_file(tmp_path: Path) -> None:
    config = OrchestratorConfig(review=ReviewConfig(max_rework_cycles=2))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    decision_path = paths.prs / "pr-456" / "review-decision.json"

    fake_gh.pr_head_shas[456] = "sha-1"
    app.record_review(
        456, "request_changes", summary="fix A", verdict_provenance="fresh_llm_review"
    )
    decision = json.loads(decision_path.read_text(encoding="utf-8"))
    assert "escalated" in decision
    assert decision["escalated"] is False
    assert app._review_decision(456)["escalated"] is False

    fake_gh.pr_head_shas[456] = "sha-2"
    app.record_review(
        456, "request_changes", summary="fix B", verdict_provenance="fresh_llm_review"
    )
    decision = json.loads(decision_path.read_text(encoding="utf-8"))
    assert decision["escalated"] is False

    fake_gh.pr_head_shas[456] = "sha-3"
    app.record_review(
        456, "request_changes", summary="fix C", verdict_provenance="fresh_llm_review"
    )
    decision = json.loads(decision_path.read_text(encoding="utf-8"))
    assert decision["escalated"] is True
    assert app._review_decision(456)["escalated"] is True


def test_record_review_session_metrics_none_preserves_prior_metrics(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    prior_metrics = {
        "tokens": 500,
        "cost_usd": 0.5,
        "turn_count": 2,
        "tool_call_count": 1,
        "verdict_source": "log",
    }
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["prs"]["456"] = {
            **state["prs"].get("456", {}),
            "review_session_metrics": prior_metrics,
        }
        save_state(paths.state_file, state)

    result = app.record_review(
        456,
        "approved",
        summary="lgtm",
        session_metrics=None,
        verdict_provenance="fresh_llm_review",
    )

    assert result.ok is True
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["review_session_metrics"] == prior_metrics


def test_record_review_session_metrics_replaces_prior_metrics(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    prior_metrics = {
        "tokens": 500,
        "cost_usd": 0.5,
        "turn_count": 2,
        "tool_call_count": 1,
        "verdict_source": "log",
    }
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["prs"]["456"] = {
            **state["prs"].get("456", {}),
            "review_session_metrics": prior_metrics,
        }
        save_state(paths.state_file, state)

    new_metrics = {
        "tokens": 900,
        "cost_usd": 0.9,
        "turn_count": 3,
        "tool_call_count": 2,
        "verdict_source": "events",
    }
    result = app.record_review(
        456,
        "approved",
        summary="lgtm",
        session_metrics=new_metrics,
        verdict_provenance="fresh_llm_review",
    )

    assert result.ok is True
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["review_session_metrics"] == new_metrics


def test_record_review_persists_required_changes(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.record_review(
        456,
        "request_changes",
        summary="fix A",
        required_changes=["add null check", "update tests"],
        verdict_provenance="fresh_llm_review",
    )

    decision = json.loads(
        (paths.prs / "pr-456" / "review-decision.json").read_text(encoding="utf-8")
    )
    assert decision["required_changes"] == ["add null check", "update tests"]


@pytest.mark.parametrize(
    ("expected_reason", "call", "prepare"),
    [
        pytest.param("invalid_decision", {"decision": "lgtm"}, None, id="invalid_decision"),
        pytest.param(
            "invalid_verdict_provenance",
            {"verdict_provenance": "made_up"},
            None,
            id="invalid_verdict_provenance",
        ),
        pytest.param(
            "missing_summary",
            {"decision": "request_changes", "summary": ""},
            None,
            id="missing_summary",
        ),
        pytest.param("pr_terminal_state", {}, "pr_merged", id="pr_terminal_state"),
        pytest.param("pr_escalated", {}, "issue_escalated", id="pr_escalated"),
        pytest.param(
            "head_moved_during_build", {}, "packet_then_head_moves", id="head_moved_during_build"
        ),
        pytest.param(
            "reviewed_head_mismatch",
            {"reviewed_head": "sha-nope"},
            None,
            id="reviewed_head_mismatch",
        ),
        pytest.param("no_head_available", {}, "no_live_head", id="no_head_available"),
    ],
)
def test_record_review_refusals_carry_reason_token(
    tmp_path: Path, expected_reason: str, call: dict, prepare: str | None
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    if prepare == "pr_merged":
        fake_gh.prs[0]["state"] = "MERGED"
    elif prepare == "issue_escalated":
        with state_lock(paths.state_file):
            state = load_state(paths.state_file)
            state["issues"]["123"] = {"number": 123, "status": "escalated"}
            save_state(paths.state_file, state)
    elif prepare == "packet_then_head_moves":
        _write_review_packet(tmp_path, 456, "sha-abc123")
        fake_gh.pr_head_shas[456] = "sha-new789"
    elif prepare == "no_live_head":
        fake_gh.prs[0].pop("headRefOid")

    kwargs = {"summary": "lgtm", "verdict_provenance": "fresh_llm_review", **call}
    result = app.record_review(
        kwargs.pop("pr_number", 456), kwargs.pop("decision", "approved"), **kwargs
    )

    assert result.ok is False
    assert result.data["reason"] == expected_reason

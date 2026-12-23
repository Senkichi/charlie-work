from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from _fakes_github import FakeGitHub, FakeGitHubWithChecks
from _review_fixtures import _dispatch_reviews_app, _required_checks_config, _write_review_packet
from _rework_dispatch_fixtures import _wg
from charlie_work.config import OrchestratorConfig, ReviewDispatchConfig
from charlie_work.paths import runtime_paths
from charlie_work.state import append_event, empty_state, load_state, save_state, state_lock
from charlie_work.workflow import OrchestratorApp, _append_sweep_events
from charlie_work.claude_code import ClaudeWorkerRecord
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401


def test_review_checks_unavailable_blocks_and_preserves_labels(tmp_path: Path) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class FakeGitHubWithChecksUnavailable(FakeGitHub):
        def pr_checks(self, number: int):
            return None

    fake_gh = FakeGitHubWithChecksUnavailable()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is False
    assert result.data["checks_unavailable"] is True
    assert fake_gh.labels_added == []
    assert fake_gh.labels_removed == []
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["status"] == "janitor_blocked"


def test_review_preserves_recorded_decision_in_state(tmp_path: Path) -> None:
    from charlie_work.state import load_state as _load
    from charlie_work.state import save_state as _save

    config = OrchestratorConfig(review_dispatch=ReviewDispatchConfig(enabled=True))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, FakeGitHub())
    state = _load(paths.state_file)
    state["prs"]["456"] = {"decision": "approved", "custom": "kept"}
    _save(paths.state_file, state)

    app.review(456)

    after = _load(paths.state_file)
    assert after["prs"]["456"]["decision"] == "approved"
    assert after["prs"]["456"]["custom"] == "kept"
    assert after["prs"]["456"]["status"] == "reviewing"


def test_review_label_transition_failure_persists_packet(tmp_path: Path) -> None:
    from charlie_work.labels import TransitionOutcome

    config = OrchestratorConfig(review_dispatch=ReviewDispatchConfig(enabled=True))
    reviewing_label = config.labels.reviewing

    class LabelFailReviewGitHub(FakeGitHub):
        def add_issue_label(self, number: int, label: str) -> bool:
            if label == reviewing_label:
                return False
            return super().add_issue_label(number, label)

    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = LabelFailReviewGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is True
    label_error = result.data["label_error"]
    assert label_error is not None
    assert label_error["edge"] == "review_started"
    assert label_error["outcome"] == TransitionOutcome.PARTIAL_FAILURE.value
    assert (123, reviewing_label) in label_error["add_failures"]
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["status"] == "reviewing"
    assert state["prs"]["456"]["label_error"]["outcome"] == TransitionOutcome.PARTIAL_FAILURE.value
    assert Path(state["prs"]["456"]["decision_path"]).exists()


def test_review_started_clears_needs_rework() -> None:
    from charlie_work.labels import transition, TransitionOutcome

    fake_gh = FakeGitHub()
    result = transition(
        fake_gh, OrchestratorConfig().labels, 123, "review_started", state_path=None
    )

    assert result.outcome == TransitionOutcome.APPLIED
    assert (123, "agent:pr-open") in fake_gh.labels_added
    assert (123, "agent:reviewing") in fake_gh.labels_added
    assert (123, "agent:needs-rework") in fake_gh.labels_removed


def test_review_started_skip_when_head_unchanged_after_request_changes(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True, exist_ok=True)
    (pr_dir / "pr.json").write_text(
        json.dumps(
            {
                "number": 456,
                "title": "PR for issue 123",
                "url": "https://example.test/pr/456",
                "headRefOid": "sha-abc123",
                "isCrossRepository": False,
                "headRefName": "agent/issue-123",
                "baseRefName": "main",
            }
        ),
        encoding="utf-8",
    )

    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    )

    app.record_review(
        456, "request_changes", summary="fix A", verdict_provenance="fresh_llm_review"
    )

    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        assert state["prs"]["456"]["decision"] == "request_changes"
        assert state["prs"]["456"]["reviewed_head_sha"] == "sha-abc123"
        assert "reviewed_patch_id" in state["prs"]["456"]

    fake_gh.labels_added.clear()
    fake_gh.labels_removed.clear()

    result = app.review(456)

    assert result.ok is False
    assert "PR diff unchanged since request_changes verdict" in result.message
    assert (123, "agent:pr-open") not in fake_gh.labels_added
    assert (123, "agent:reviewing") not in fake_gh.labels_added


def test_review_started_fires_when_head_advanced_after_request_changes(tmp_path: Path) -> None:
    config = OrchestratorConfig(review_dispatch=ReviewDispatchConfig(enabled=True))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True, exist_ok=True)
    (pr_dir / "pr.json").write_text(
        json.dumps(
            {
                "number": 456,
                "title": "PR for issue 123",
                "url": "https://example.test/pr/456",
                "headRefOid": "sha-abc123",
                "isCrossRepository": False,
                "headRefName": "agent/issue-123",
                "baseRefName": "main",
            }
        ),
        encoding="utf-8",
    )

    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    )

    app.record_review(
        456, "request_changes", summary="fix A", verdict_provenance="fresh_llm_review"
    )

    fake_gh.prs[0]["headRefOid"] = "sha-new-head"
    fake_gh.pr_head_shas[456] = "sha-new-head"
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+changed"
    )

    result = app.review(456)

    assert result.ok is True
    assert (123, "agent:pr-open") in fake_gh.labels_added
    assert (123, "agent:reviewing") in fake_gh.labels_added


def test_review_does_not_clobber_escalated_label_on_head_advance(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    fake_gh.pr_head_shas[456] = "1111111111111111111111111111111111111111"
    fake_gh.diffs[456] = "diff --git a/file b/file\n+change 1"
    app.record_review(
        456, "request_changes", summary="fix A", verdict_provenance="fresh_llm_review"
    )

    fake_gh.pr_head_shas[456] = "2222222222222222222222222222222222222222"
    fake_gh.diffs[456] = "diff --git a/file b/file\n+change 2"
    app.record_review(
        456, "request_changes", summary="fix B", verdict_provenance="fresh_llm_review"
    )

    fake_gh.pr_head_shas[456] = "3333333333333333333333333333333333333333"
    fake_gh.diffs[456] = "diff --git a/file b/file\n+change 3"
    app.record_review(
        456, "request_changes", summary="fix C", verdict_provenance="fresh_llm_review"
    )

    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert state["prs"]["456"]["status"] == "escalated"
    assert (123, config.labels.operator_queue) in fake_gh.labels_added

    fake_gh.labels_added.clear()
    fake_gh.labels_removed.clear()

    fake_gh.pr_head_shas[456] = "4444444444444444444444444444444444444444"
    fake_gh.diffs[456] = "diff --git a/file b/file\n+change new"

    result = app.review(456)

    assert result.ok is True
    assert (123, config.labels.operator_queue) not in fake_gh.labels_removed
    assert (123, config.labels.pr_open) not in fake_gh.labels_added
    assert (123, config.labels.reviewing) not in fake_gh.labels_added

    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert state["prs"]["456"]["status"] == "escalated"


def test_review_short_circuits_escalated_issue_less_pr(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    fake_gh.prs[0]["isCrossRepository"] = True

    fake_gh.pr_head_shas[456] = "1111111111111111111111111111111111111111"
    fake_gh.diffs[456] = "diff --git a/file b/file\n+change 1"
    app.record_review(
        456, "request_changes", summary="fix A", verdict_provenance="fresh_llm_review"
    )

    fake_gh.pr_head_shas[456] = "2222222222222222222222222222222222222222"
    fake_gh.diffs[456] = "diff --git a/file b/file\n+change 2"
    app.record_review(
        456, "request_changes", summary="fix B", verdict_provenance="fresh_llm_review"
    )

    fake_gh.pr_head_shas[456] = "3333333333333333333333333333333333333333"
    fake_gh.diffs[456] = "diff --git a/file b/file\n+change 3"
    result = app.record_review(
        456, "request_changes", summary="fix C", verdict_provenance="fresh_llm_review"
    )
    assert result.data["escalated"] is True

    state = load_state(paths.state_file)
    assert state["prs"]["456"]["status"] == "escalated"
    assert "123" not in state.get("issues", {})
    assert not fake_gh.labels_added
    assert not fake_gh.labels_removed

    fake_gh.labels_added.clear()
    fake_gh.labels_removed.clear()

    fake_gh.pr_head_shas[456] = "4444444444444444444444444444444444444444"
    fake_gh.diffs[456] = "diff --git a/file b/file\n+new change"
    review_result = app.review(456)

    assert review_result.ok is True
    assert review_result.data.get("pass_skipped") is True
    assert not fake_gh.labels_added
    assert not fake_gh.labels_removed

    pr_dir = paths.prs / "pr-456"
    assert not (pr_dir / "review-prompt.md").exists()

    state = load_state(paths.state_file)
    assert state["prs"]["456"]["status"] == "escalated"


def test_review_refreshes_janitor_diagnostics_while_issue_escalated(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithChecks()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    fake_gh.pr_head_shas[456] = "sha-1"
    fake_gh.diffs[456] = "diff --git a/file b/file\n+change 1"
    fake_gh.prs[0]["mergeable"] = "CONFLICTING"

    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "janitor_blocked",
            "janitor_ok": False,
            "janitor_failures": ["PR has merge conflicts (mergeable=CONFLICTING)"],
        }
        state["issues"]["123"] = {"number": 123, "status": "escalated"}
        save_state(paths.state_file, state)

    fake_gh.prs[0]["mergeable"] = "MERGEABLE"
    fake_gh.prs[0]["mergeStateStatus"] = "CLEAN"

    result = app.review(456)

    assert result.ok is True
    assert result.data.get("pass_skipped") is True
    assert not fake_gh.labels_added
    assert not fake_gh.labels_removed

    state = load_state(paths.state_file)
    assert state["prs"]["456"]["status"] == "janitor_blocked"
    assert state["issues"]["123"]["status"] == "escalated"
    assert state["prs"]["456"]["janitor_ok"] is True
    assert state["prs"]["456"]["janitor_failures"] == []

    events_before = len(state.get("events", []))
    app.review(456)
    state = load_state(paths.state_file)
    janitor_gate_events = [e for e in state.get("events", []) if e.get("kind") == "janitor_gate"]
    assert len(janitor_gate_events) == 1
    assert len(state.get("events", [])) == events_before


def test_review_started_fires_when_no_recorded_verdict(tmp_path: Path) -> None:
    config = OrchestratorConfig(review_dispatch=ReviewDispatchConfig(enabled=True))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True, exist_ok=True)
    (pr_dir / "pr.json").write_text(
        json.dumps(
            {
                "number": 456,
                "title": "PR for issue 123",
                "url": "https://example.test/pr/456",
                "headRefOid": "sha-abc123",
                "isCrossRepository": False,
                "headRefName": "agent/issue-123",
            }
        ),
        encoding="utf-8",
    )

    result = app.review(456)

    assert result.ok is True
    assert (123, "agent:pr-open") in fake_gh.labels_added
    assert (123, "agent:reviewing") in fake_gh.labels_added


def test_review_started_does_not_fire_when_review_dispatch_disabled(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True, exist_ok=True)
    (pr_dir / "pr.json").write_text(
        json.dumps(
            {
                "number": 456,
                "title": "PR for issue 123",
                "url": "https://example.test/pr/456",
                "headRefOid": "sha-abc123",
                "isCrossRepository": False,
                "headRefName": "agent/issue-123",
            }
        ),
        encoding="utf-8",
    )

    result = app.review(456)

    assert result.ok is True
    assert (123, "agent:reviewing") not in fake_gh.labels_added
    state = load_state(paths.state_file)
    assert state["prs"]["456"].get("status") != "reviewing"
    assert state["prs"]["456"]["prompt_path"] == result.data["prompt_path"]


def test_review_dispatch_noise_loop_aggregation_preserves_history(tmp_path: Path) -> None:
    state = empty_state()
    state = append_event(state, "diagnostic_event", {"note": "keep me"}, max_size=2000)

    prs = list(range(1, 6))
    passes = 250
    for _ in range(passes):
        sweep_events = [
            ("review_dispatch_stalled", {"pr_number": pr, "status": "dispatched"}) for pr in prs
        ] + [
            (
                "review_dispatch_lifecycle_reaped",
                {"pr_number": pr, "github_state": "merged"},
            )
            for pr in prs
        ]
        state = _append_sweep_events(
            state, sweep_events, max_size=2000, write_gate=_wg(tmp_path / "state.json")
        )

    diagnostic = [e for e in state["events"] if e.get("kind") == "diagnostic_event"]
    assert len(diagnostic) == 1
    assert len(state["events"]) == 1 + (passes * 2)
    stalled_sweeps = [
        e for e in state["events"] if e.get("kind") == "review_dispatch_stalled_sweep"
    ]
    assert len(stalled_sweeps) == passes
    assert all(e["payload"]["count"] == len(prs) for e in stalled_sweeps)


def test_review_dispatch_quota_failure_rolls_back_attempt_count(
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

    def fake_launch(*args: Any, **kwargs: Any) -> ClaudeWorkerRecord:
        return ClaudeWorkerRecord(
            issue_number=kwargs.get("issue_number") or args[0],
            branch=kwargs.get("branch") or args[1],
            worktree_path="/fake/worktree",
            prompt_path="/fake/prompt.md",
            command=("claude", "-p", "--permission-mode", "plan"),
            pid=None,
            started_at="2026-07-20T12:00:00Z",
            log_path="/fake/log.log",
            error="usage limit exceeded",
            process_start_time=1.0,
        )

    monkeypatch.setattr("charlie_work.workflow.launch_claude_worker", fake_launch)

    result = app.dispatch_reviews()
    state = load_state(app.paths.state_file)

    assert result.data["launched_count"] == 0
    assert result.data.get("quota_hit") is True
    assert state["prs"]["100"].get("review_dispatch_status") is None
    assert state["prs"]["100"].get("review_dispatch_attempt_count", 0) == 0

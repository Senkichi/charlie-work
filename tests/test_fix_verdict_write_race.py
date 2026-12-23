from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from charlie_work.config import OrchestratorConfig, TestAdequacyConfig
from charlie_work.paths import runtime_paths

from charlie_work.workflow import OrchestratorApp

from _fakes_github import FakeGitHub, FakeGitHubWithChecksAndAnnotations


class FakeGitHubHeadMovesOnSecondView(FakeGitHub):
    def __init__(self, *args: Any, first_head: str, second_head: str, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._first_head = first_head
        self._second_head = second_head
        self._pr_view_calls = 0

    def pr_view(self, number: int):  # type: ignore[override]
        self._pr_view_calls += 1
        pr = super().pr_view(number)
        pr["headRefOid"] = self._first_head if self._pr_view_calls == 1 else self._second_head
        return pr


def test_review_packet_discarded_when_head_moves_during_build(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubHeadMovesOnSecondView(first_head="sha-1", second_head="sha-2")
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_dir = paths.prs / "pr-456"
    pr_dir.mkdir(parents=True)
    decision_path = pr_dir / "review-decision.json"
    live_decision = {
        "pr_number": 456,
        "issue_number": 123,
        "decision": "approved",
        "summary": "looks good",
        "required_changes": [],
        "reviewed_head_sha": "sha-2",
    }
    decision_path.write_text(json.dumps(live_decision), encoding="utf-8")

    result = app.review(456)

    assert result.ok is False
    assert result.data["reason"] == "head_moved_during_build"
    assert result.data["snapshot_head_sha"] == "sha-1"
    assert result.data["live_head_sha"] == "sha-2"

    after = json.loads(decision_path.read_text(encoding="utf-8"))
    assert after == live_decision, "a verdict pinned to the live head must not be touched"

    state = json.loads(paths.state_file.read_text(encoding="utf-8"))
    discard_events = [
        e for e in state["events"] if e["kind"] == "review_packet_discarded_head_moved"
    ]
    assert len(discard_events) == 1
    assert discard_events[0]["payload"]["snapshot_head_sha"] == "sha-1"
    assert discard_events[0]["payload"]["live_head_sha"] == "sha-2"
    assert discard_events[0]["payload"]["pr_number"] == 456


def test_update_approval_head_refuses_to_clobber_concurrent_request_changes(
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

    stale_caller_copy = {
        "pr_number": pr_number,
        "issue_number": issue_number,
        "decision": "approved",
        "summary": "lgtm",
        "required_changes": [],
        "reviewed_head_sha": "old-head",
    }
    decision_path.write_text(json.dumps(stale_caller_copy), encoding="utf-8")

    concurrent_rejection = {
        "pr_number": pr_number,
        "issue_number": issue_number,
        "decision": "request_changes",
        "summary": "actually this breaks X",
        "required_changes": ["fix X"],
        "reviewed_head_sha": "old-head",
    }
    decision_path.write_text(json.dumps(concurrent_rejection), encoding="utf-8")

    applied = app._update_approval_head(
        pr_number,
        stale_caller_copy,
        "new-head",
        old_head="old-head",
        issue_number=issue_number,
        tier="verified-sync",
    )

    assert applied is False, "carry-forward must refuse when the on-disk verdict changed"

    on_disk = json.loads(decision_path.read_text(encoding="utf-8"))
    assert on_disk["decision"] == "request_changes"
    assert on_disk["reviewed_head_sha"] == "old-head"
    assert on_disk["required_changes"] == ["fix X"]

    state = json.loads(paths.state_file.read_text(encoding="utf-8"))
    skip_events = [
        e for e in state["events"] if e["kind"] == "verdict_carry_forward_skipped_stale"
    ]
    assert len(skip_events) == 1
    assert skip_events[0]["payload"]["on_disk_decision"] == "request_changes"
    assert skip_events[0]["payload"]["expected_decision"] == "approved"


def test_update_approval_head_still_applies_when_decision_unchanged(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_number = 456
    issue_number = 123
    pr_dir = paths.prs / f"pr-{pr_number}"
    pr_dir.mkdir(parents=True)
    decision_path = pr_dir / "review-decision.json"

    decision = {
        "pr_number": pr_number,
        "issue_number": issue_number,
        "decision": "approved",
        "summary": "lgtm",
        "required_changes": [],
        "reviewed_head_sha": "old-head",
    }
    decision_path.write_text(json.dumps(decision), encoding="utf-8")

    applied = app._update_approval_head(
        pr_number,
        decision,
        "new-head",
        old_head="old-head",
        issue_number=issue_number,
        tier="verified-sync",
    )

    assert applied is True
    on_disk = json.loads(decision_path.read_text(encoding="utf-8"))
    assert on_disk["decision"] == "approved"
    assert on_disk["reviewed_head_sha"] == "new-head"
    assert on_disk["carried_forward_from"] == ["old-head"]


class FakeGitHubHeadMovesWithChecks(FakeGitHubWithChecksAndAnnotations):
    def __init__(
        self,
        *args: Any,
        first_head: str,
        second_head: str,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._first_head = first_head
        self._second_head = second_head
        self._pr_view_calls = 0

    def pr_view(self, number: int):  # type: ignore[override]
        self._pr_view_calls += 1
        pr = super().pr_view(number)
        pr["headRefOid"] = self._first_head if self._pr_view_calls == 1 else self._second_head
        return pr


def test_record_review_rejects_stale_packet_head_without_allow_stale_head(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.diffs[456] = "diff --git a/file b/file\n+packet diff"
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    review_result = app.review(456)
    assert review_result.ok is True

    fake_gh.pr_head_shas[456] = "sha-new789"

    decision_path = paths.prs / "pr-456" / "review-decision.json"

    result = app.record_review(
        456,
        "approved",
        summary="lgtm",
        reviewed_head="sha-abc123",
        verdict_provenance="fresh_llm_review",
    )
    assert result.ok is False
    assert result.data["reason"] == "head_moved_during_build"
    assert result.data["packet_head_sha"] == "sha-abc123"
    assert result.data["live_head_sha"] == "sha-new789"
    assert json.loads(decision_path.read_text(encoding="utf-8")).get("decision") == "pending"


def test_record_review_allows_stale_packet_head_with_allow_stale_head(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.diffs[456] = "diff --git a/file b/file\n+packet diff"
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    review_result = app.review(456)
    assert review_result.ok is True

    fake_gh.pr_head_shas[456] = "sha-new789"

    result = app.record_review(
        456,
        "approved",
        summary="lgtm",
        reviewed_head="sha-abc123",
        allow_stale_head=True,
        verdict_provenance="fresh_llm_review",
    )
    assert result.ok is True
    decision = json.loads(
        (paths.prs / "pr-456" / "review-decision.json").read_text(encoding="utf-8")
    )
    assert decision["reviewed_head_sha"] == "sha-abc123"
    assert decision["reviewed_head_source"] == "packet"


def test_record_review_allows_live_head_when_packet_stale(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.diffs[456] = "diff --git a/file b/file\n+packet diff"
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    review_result = app.review(456)
    assert review_result.ok is True

    fake_gh.pr_head_shas[456] = "sha-new789"
    fake_gh.diffs[456] = "diff --git a/file b/file\n+unreviewed change"

    result = app.record_review(
        456,
        "approved",
        summary="lgtm",
        reviewed_head="sha-new789",
        verdict_provenance="fresh_llm_review",
    )
    assert result.ok is True
    decision = json.loads(
        (paths.prs / "pr-456" / "review-decision.json").read_text(encoding="utf-8")
    )
    assert decision["reviewed_head_sha"] == "sha-new789"
    assert decision["reviewed_head_source"] == "live"


def test_review_ci_failure_exit_rejects_verdict_when_head_moved(
    tmp_path: Path,
) -> None:
    from charlie_work.config import AutoMergeConfig

    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests passed", "Lint & Format", "Pre-commit"),
            enabled=True,
        )
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubHeadMovesWithChecks(
        checks=[
            {"name": "Tests passed", "state": "FAILURE", "databaseId": 9002},
            {"name": "Lint & Format", "bucket": "pass"},
            {"name": "Pre-commit", "state": "SUCCESS"},
        ],
        annotations_by_check_run_id={},
        first_head="sha-1",
        second_head="sha-2",
    )
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_dir = paths.prs / "pr-456"
    pr_dir.mkdir(parents=True, exist_ok=True)
    (pr_dir / "pr.json").write_text(
        json.dumps({"headRefOid": "sha-1", "number": 456}), encoding="utf-8"
    )

    result = app.review(456)

    assert result.ok is False
    assert result.data["reason"] == "head_moved_during_build"
    assert result.data["packet_head_sha"] == "sha-1"
    assert result.data["live_head_sha"] == "sha-2"

    decision_path = pr_dir / "review-decision.json"
    assert not decision_path.exists()


def test_review_test_adequacy_exit_rejects_verdict_when_head_moved(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from charlie_work.config import ReviewConfig
    from charlie_work.janitor import TestAdequacyFacts, TestAdequacyVerdict

    config = OrchestratorConfig(
        test_adequacy=TestAdequacyConfig(enabled=True, exempt_marker="Test-exempt:"),
        review=ReviewConfig(max_rework_cycles=2),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubHeadMovesOnSecondView(first_head="sha-1", second_head="sha-2")
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    hard_fail_verdict = TestAdequacyVerdict(
        ok=False,
        failures=("Product code changed (15 LOC added) but no test files changed.",),
        warnings=(),
        facts=TestAdequacyFacts(
            added_product_loc=15,
            added_test_loc=0,
            assertion_count=0,
            test_files_changed=0,
            untested_product_files=("src/foo.py",),
            exempt=False,
            exempt_reason="",
        ),
    )
    monkeypatch.setattr(
        "charlie_work.workflow.check_test_adequacy",
        lambda diff, pr, cfg, commit_messages=(): hard_fail_verdict,
    )

    result = app.review(456)

    assert result.ok is False
    assert result.data["reason"] == "head_moved_during_build"
    assert result.data["packet_head_sha"] == "sha-1"
    assert result.data["live_head_sha"] == "sha-2"

    pr_dir = paths.prs / "pr-456"
    assert (pr_dir / "pr.json").exists()
    decision_path = pr_dir / "review-decision.json"
    if decision_path.exists():
        assert json.loads(decision_path.read_text(encoding="utf-8")).get("decision") == "pending"

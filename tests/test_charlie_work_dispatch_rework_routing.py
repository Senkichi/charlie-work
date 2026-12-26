from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any
from _fakes_github import FakeGitHub
from _rework_dispatch_fixtures import (
    _dispatch_rework_config,
)
from _review_fixtures import _fake_claude_worker_record
from charlie_work.config import ReviewDispatchConfig
from charlie_work.instrumentation import query_events
from charlie_work.paths import runtime_paths
from charlie_work.state import (
    load_state,
    save_state,
    state_lock,
)
from charlie_work.workflow import OrchestratorApp


def test_dispatch_rework_routes_to_review_instead_of_relaunch_when_head_moved(
    tmp_path: Path,
) -> None:
    config = dataclasses.replace(
        _dispatch_rework_config(), review_dispatch=ReviewDispatchConfig(enabled=True)
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True, exist_ok=True)
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+first"
    )
    app.record_review(
        456, "request_changes", summary="fix A", verdict_provenance="fresh_llm_review"
    )

    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        assert state["issues"]["123"]["status"] == "rework_requested"
        assert state["prs"]["456"]["reviewed_head_sha"] == "sha-abc123"

    fake_gh.prs[0]["headRefOid"] = "sha-new-head"
    fake_gh.pr_head_shas[456] = "sha-new-head"
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+second"
    )

    rework_prompt = pr_dir / "rework-prompt.md"
    rework_prompt.write_text("Fix the issues", encoding="utf-8")

    fake_gh.labels_added.clear()
    fake_gh.labels_removed.clear()

    result = app.dispatch_rework()

    assert result.ok is True
    assert result.data["selected_count"] == 0
    assert result.data["routed_to_review"] == [123]
    assert result.data["skipped_head_indeterminate"] == []
    assert (123, "agent:in-progress") not in fake_gh.labels_added
    assert (123, "agent:needs-rework") in fake_gh.labels_removed
    assert (123, "agent:reviewing") in fake_gh.labels_added

    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "reviewing"
    assert any(e["kind"] == "rework_already_pushed" for e in state["events"])


def test_dispatch_rework_launches_for_conflicted_pr_with_unknown_mergeable_pr_view(
    tmp_path: Path,
) -> None:
    class PrViewConflictingGitHub(FakeGitHub):
        def pr_view(self, number: int):
            pr_copy = dict(super().pr_view(number))
            pr_copy["mergeable"] = "CONFLICTING"
            pr_copy["mergeStateStatus"] = "DIRTY"
            return pr_copy

    config = _dispatch_rework_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = PrViewConflictingGitHub()
    fake_gh.prs[0]["mergeable"] = "UNKNOWN"
    fake_gh.prs[0]["mergeStateStatus"] = "CLEAN"
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True, exist_ok=True)
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+first"
    )
    app.record_review(
        456, "request_changes", summary="fix A", verdict_provenance="fresh_llm_review"
    )

    fake_gh.prs[0]["headRefOid"] = "sha-new-head"
    fake_gh.pr_head_shas[456] = "sha-new-head"
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+second"
    )

    rework_prompt = pr_dir / "rework-prompt.md"
    rework_prompt.write_text("Fix the issues", encoding="utf-8")

    result = app.dispatch_rework()

    assert result.ok is True
    assert result.data["selected_count"] == 1
    assert result.data["routed_to_review"] == []
    assert result.data["sessions"][0]["issue_number"] == 123
    state = load_state(paths.state_file)
    assert not any(e["kind"] == "rework_already_pushed" for e in state["events"])


def test_dispatch_rework_launches_when_head_matches_reviewed_sha(tmp_path: Path) -> None:
    config = _dispatch_rework_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True, exist_ok=True)
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    )
    app.record_review(
        456, "request_changes", summary="fix A", verdict_provenance="fresh_llm_review"
    )

    rework_prompt = pr_dir / "rework-prompt.md"
    rework_prompt.write_text("Fix the issues", encoding="utf-8")

    result = app.dispatch_rework()

    assert result.ok is True
    assert result.data["selected_count"] == 1
    assert result.data["routed_to_review"] == []
    assert result.data["sessions"][0]["issue_number"] == 123
    assert (123, "agent:in-progress") in fake_gh.labels_added


def test_dispatch_rework_routes_to_review_when_only_pr_body_changed(tmp_path: Path) -> None:
    config = dataclasses.replace(
        _dispatch_rework_config(), review_dispatch=ReviewDispatchConfig(enabled=True)
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True, exist_ok=True)
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    )
    app.record_review(
        456, "request_changes", summary="fix A", verdict_provenance="fresh_llm_review"
    )

    fake_gh.prs[0]["body"] = "Closes #123\n\nTests: corrected description after rework."
    (pr_dir / "rework-prompt.md").write_text("Fix the issues", encoding="utf-8")
    fake_gh.labels_added.clear()
    fake_gh.labels_removed.clear()

    result = app.dispatch_rework()

    assert result.ok is True
    assert result.data["selected_count"] == 0
    assert result.data["routed_to_review"] == [123]
    assert (123, "agent:in-progress") not in fake_gh.labels_added
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "reviewing"
    assert any(e["kind"] == "rework_already_pushed" for e in state["events"])


def test_dispatch_rework_dry_run_reports_body_drift_review_route(tmp_path: Path) -> None:
    config = dataclasses.replace(
        _dispatch_rework_config(), review_dispatch=ReviewDispatchConfig(enabled=True)
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    setup_app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True, exist_ok=True)
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    )
    setup_app.record_review(
        456, "request_changes", summary="fix A", verdict_provenance="fresh_llm_review"
    )
    fake_gh.prs[0]["body"] = "Closes #123\n\nTests: corrected description after rework."
    (pr_dir / "rework-prompt.md").write_text("Fix the issues", encoding="utf-8")

    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=True)
    result = app.dispatch_rework()

    assert result.ok is True
    assert result.data["selected_count"] == 0
    assert result.data["routed_to_review"] == [123]
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"


def test_dispatch_rework_body_drift_does_not_skip_conflict_rework(tmp_path: Path) -> None:
    config = _dispatch_rework_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs[0]["mergeable"] = "CONFLICTING"
    fake_gh.prs[0]["mergeStateStatus"] = "DIRTY"
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True, exist_ok=True)
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    )
    app.record_review(
        456, "request_changes", summary="fix A", verdict_provenance="fresh_llm_review"
    )
    fake_gh.prs[0]["body"] = "Closes #123\n\nTests: corrected description after rework."
    (pr_dir / "rework-prompt.md").write_text("Fix the issues", encoding="utf-8")

    result = app.dispatch_rework()

    assert result.ok is True
    assert result.data["selected_count"] == 1
    assert result.data["routed_to_review"] == []
    assert result.data["sessions"][0]["issue_number"] == 123


def test_loop_description_only_rework_requeues_review_without_redundant_dispatch(
    tmp_path: Path, monkeypatch
) -> None:
    config = dataclasses.replace(
        _dispatch_rework_config(), review_dispatch=ReviewDispatchConfig(enabled=True)
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True, exist_ok=True)
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    )
    app.record_review(
        456, "request_changes", summary="fix A", verdict_provenance="fresh_llm_review"
    )
    fake_gh.prs[0]["body"] = "Closes #123\n\nTests: corrected description after rework."
    (pr_dir / "rework-prompt.md").write_text("Fix the issues", encoding="utf-8")
    fake_gh.labels_added.clear()
    fake_gh.labels_removed.clear()

    def fake_launch(*args: Any, **kwargs: Any):
        return _fake_claude_worker_record(
            kwargs.get("issue_number") or args[0],
            kwargs.get("branch") or args[1],
        )

    monkeypatch.setattr("charlie_work.workflow.launch_claude_worker", fake_launch)

    result = app.loop(limit=1)

    assert result.ok is True
    assert (123, "agent:in-progress") not in fake_gh.labels_added
    assert all(
        123 not in event["payload"].get("issue_numbers", [])
        for event in query_events(paths.state_file, kind="dispatch_rework")
    )
    assert query_events(paths.state_file, kind="stranded_request_changes_rework_requested") == []
    requeued = query_events(paths.state_file, kind="request_changes_body_changed_requeued")
    assert len(requeued) == 1
    assert requeued[0]["payload"]["pr_number"] == 456
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "reviewing"


def test_dispatch_rework_skips_without_stranding_when_head_indeterminate(
    tmp_path: Path,
) -> None:
    config = _dispatch_rework_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True, exist_ok=True)
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    )
    app.record_review(
        456, "request_changes", summary="fix A", verdict_provenance="fresh_llm_review"
    )

    fake_gh.prs[0]["headRefOid"] = "sha-new-head"
    fake_gh.pr_head_shas[456] = "sha-new-head"
    fake_gh.diffs[456] = ""

    rework_prompt = pr_dir / "rework-prompt.md"
    rework_prompt.write_text("Fix the issues", encoding="utf-8")

    fake_gh.labels_added.clear()
    fake_gh.labels_removed.clear()

    result = app.dispatch_rework()

    assert result.ok is True
    assert result.data["selected_count"] == 0
    assert result.data["routed_to_review"] == []
    assert result.data["skipped_head_indeterminate"] == [123]
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert (123, "agent:in-progress") not in fake_gh.labels_added
    assert (123, "agent:reviewing") not in fake_gh.labels_added


def test_dispatch_rework_launches_when_head_moved_by_sync_merge_only(tmp_path: Path) -> None:
    config = _dispatch_rework_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True, exist_ok=True)
    diff_text = "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    fake_gh.diffs[456] = diff_text
    app.record_review(
        456, "request_changes", summary="fix A", verdict_provenance="fresh_llm_review"
    )

    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        assert state["prs"]["456"]["reviewed_head_sha"] == "sha-abc123"
        assert state["prs"]["456"]["reviewed_patch_id"]

    fake_gh.pr_update_branch(456)
    new_head = fake_gh.prs[0]["headRefOid"]
    assert new_head != "sha-abc123"
    fake_gh.pr_head_shas[456] = new_head
    fake_gh.diffs[456] = diff_text

    rework_prompt = pr_dir / "rework-prompt.md"
    rework_prompt.write_text("Fix the issues", encoding="utf-8")

    fake_gh.labels_added.clear()

    result = app.dispatch_rework()

    assert result.ok is True
    assert result.data["selected_count"] == 1
    assert result.data["routed_to_review"] == []
    assert result.data["review_blocked_retry"] == []
    assert result.data["sessions"][0]["issue_number"] == 123
    assert (123, "agent:in-progress") in fake_gh.labels_added


def test_dispatch_rework_dispatches_conflicted_pr_with_advanced_head_no_deadlock(
    tmp_path: Path,
) -> None:
    config = _dispatch_rework_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True, exist_ok=True)
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+first"
    )
    app.record_review(
        456, "request_changes", summary="fix A", verdict_provenance="fresh_llm_review"
    )

    fake_gh.prs[0]["headRefOid"] = "sha-new-head"
    fake_gh.prs[0]["mergeable"] = "CONFLICTING"
    fake_gh.prs[0]["mergeStateStatus"] = "DIRTY"
    fake_gh.pr_head_shas[456] = "sha-new-head"
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+second"
    )

    rework_prompt = pr_dir / "rework-prompt.md"
    rework_prompt.write_text("Fix the issues", encoding="utf-8")

    fake_gh.labels_added.clear()
    fake_gh.labels_removed.clear()

    result = app.dispatch_rework()

    assert result.ok is True
    assert result.data["selected_count"] == 1
    assert result.data["routed_to_review"] == []
    assert result.data["review_blocked_retry"] == []
    assert result.data["sessions"][0]["issue_number"] == 123
    assert (123, "agent:in-progress") in fake_gh.labels_added

    state = load_state(paths.state_file)
    assert not any(e["kind"] == "rework_already_pushed" for e in state["events"])


def test_dispatch_rework_head_moved_but_review_blocked_by_janitor_does_not_flip_to_reviewing(
    tmp_path: Path,
) -> None:
    config = _dispatch_rework_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.pr_ready_ok = False
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True, exist_ok=True)
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+first"
    )
    app.record_review(
        456, "request_changes", summary="fix A", verdict_provenance="fresh_llm_review"
    )

    fake_gh.prs[0]["headRefOid"] = "sha-new-head"
    fake_gh.prs[0]["isDraft"] = True
    fake_gh.prs[0]["mergeable"] = "MERGEABLE"
    fake_gh.prs[0]["mergeStateStatus"] = "CLEAN"
    fake_gh.pr_head_shas[456] = "sha-new-head"
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+second"
    )

    rework_prompt = pr_dir / "rework-prompt.md"
    rework_prompt.write_text("Fix the issues", encoding="utf-8")

    fake_gh.labels_added.clear()
    fake_gh.labels_removed.clear()

    result = app.dispatch_rework()

    assert result.ok is True
    assert result.data["selected_count"] == 0
    assert result.data["routed_to_review"] == []
    assert result.data["review_blocked_retry"] == [123]

    assert (123, "agent:in-progress") not in fake_gh.labels_added
    assert (123, "agent:reviewing") not in fake_gh.labels_added
    assert (123, "agent:needs-rework") not in fake_gh.labels_removed

    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert state["prs"]["456"]["status"] == "janitor_blocked"
    assert any(
        e["kind"] == "rework_already_pushed" and e["payload"].get("routed") is False
        for e in state["events"]
    )


def test_dispatch_rework_skips_when_live_head_ref_oid_missing(tmp_path: Path) -> None:
    config = _dispatch_rework_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True, exist_ok=True)
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    )
    app.record_review(
        456, "request_changes", summary="fix A", verdict_provenance="fresh_llm_review"
    )

    fake_gh.prs[0]["headRefOid"] = None

    rework_prompt = pr_dir / "rework-prompt.md"
    rework_prompt.write_text("Fix the issues", encoding="utf-8")

    result = app.dispatch_rework()

    assert result.ok is True
    assert result.data["selected_count"] == 0
    assert result.data["skipped_head_indeterminate"] == [123]
    assert result.data["routed_to_review"] == []
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"


def test_dispatch_rework_skips_when_reviewed_patch_id_missing(tmp_path: Path) -> None:
    config = _dispatch_rework_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    paths.root.mkdir(parents=True, exist_ok=True)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "title": "Fix search",
            "url": "https://example.test/issues/123",
            "status": "rework_requested",
        }
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "decision": "request_changes",
            "reviewed_head_sha": "sha-abc123",
        }
        save_state(paths.state_file, state)

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True)
    rework_prompt = pr_dir / "rework-prompt.md"
    rework_prompt.write_text("Fix the issues", encoding="utf-8")

    fake_gh.prs[0]["headRefOid"] = "sha-new-head"

    result = app.dispatch_rework()

    assert result.ok is True
    assert result.data["selected_count"] == 0
    assert result.data["skipped_head_indeterminate"] == [123]
    assert result.data["routed_to_review"] == []
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any
import pytest
from _fakes_github import (
    FakeGitHub,
    FakeGitHubWithChecks,
)
from _review_fixtures import (
    _approved_automerge,
    _required_checks_config,
)
from charlie_work.config import (
    AutoMergeConfig,
    OrchestratorConfig,
    ReviewDispatchConfig,
)
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state
from charlie_work.workflow import OrchestratorApp
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401


def test_merge_ready_carries_forward_approved_verdict_on_tier2_line_content(
    tmp_path: Path,
) -> None:
    from charlie_work.janitor import _calculate_patch_id, _diff_content_signature

    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    reviewed_diff = (
        "diff --git a/file b/file\n"
        "index 123..456 78910\n"
        "--- a/file\n"
        "+++ b/file\n"
        "@@ -1,3 +1,4 @@\n"
        " alpha\n"
        " beta\n"
        "+gamma\n"
        " delta\n"
    )
    live_diff = (
        "diff --git a/file b/file\n"
        "index 123..789 78910\n"
        "--- a/file\n"
        "+++ b/file\n"
        "@@ -1,3 +1,4 @@\n"
        " alpha\n"
        " beta-updated\n"
        "+gamma\n"
        " delta\n"
    )
    reviewed_patch_id = _calculate_patch_id(reviewed_diff)
    live_patch_id = _calculate_patch_id(live_diff)
    assert reviewed_patch_id != live_patch_id, "test fixture must reproduce patch-id drift"
    reviewed_signature = _diff_content_signature(reviewed_diff)

    old_head = "sha-abc123"
    new_head = "sha-rebased123"

    decision_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    decision_dir.mkdir(parents=True)
    (decision_dir / "review-decision.json").write_text(
        json.dumps(
            {
                "decision": "approved",
                "reviewed_head_sha": old_head,
                "reviewed_patch_id": reviewed_patch_id,
                "reviewed_changed_lines": list(reviewed_signature.changed_lines),
                "reviewed_changed_files": sorted(reviewed_signature.changed_files),
                "summary": "lgtm",
            }
        ),
        encoding="utf-8",
    )

    fake_gh.pr_head_shas[456] = new_head
    fake_gh.diffs[456] = live_diff
    fake_gh.compare_overrides[("main", new_head)] = {
        "base_commit": {"sha": fake_gh.base_head_sha},
        "merge_base_commit": {"sha": fake_gh.base_head_sha},
    }
    fake_gh.commits[new_head] = {
        "parents": [{"sha": old_head}],
        "committer": {"login": "someone"},
        "commit": {"committer": {"name": "Not GitHub"}},
    }

    result = app.merge_ready(456, merge=True)

    assert result.ok is True
    assert result.data["can_merge"] is True
    assert result.data["merged"] is True
    assert result.data.get("head_moved") is not True
    assert fake_gh.merged == [(456, "squash")]

    decision = json.loads((decision_dir / "review-decision.json").read_text(encoding="utf-8"))
    assert decision["reviewed_head_sha"] == new_head
    assert decision["carry_forward_tier"] == "line-content"
    assert decision["reviewed_patch_id"] == live_patch_id
    assert decision["carried_forward_from"] == [old_head]

    state = load_state(paths.state_file)
    pr_state = state["prs"]["456"]
    assert pr_state["reviewed_head_sha"] == new_head
    assert pr_state["carry_forward_tier"] == "line-content"
    assert pr_state["carried_forward_from"] == [old_head]
    assert pr_state["status"] != "reviewing"

    carry_events = [
        e for e in state["events"] if e["kind"] == "verdict_carried_forward_line_content"
    ]
    assert len(carry_events) == 1
    payload = carry_events[0]["payload"]
    assert payload["pr_number"] == 456
    assert payload["old_reviewed_head_sha"] == old_head
    assert payload["new_head_sha"] == new_head
    assert payload["patch_id"] == live_patch_id
    assert payload["carry_forward_tier"] == "line-content"
    assert payload["carried_forward_from"] == [old_head]

    assert (123, "agent:reviewing") not in fake_gh.labels_added


def test_merge_ready_post_update_branch_records_verified_sync_event(
    tmp_path: Path,
) -> None:
    from charlie_work.config import AutoMergeConfig

    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests passed", "Lint & Format", "Pre-commit"),
            update_branch_strategy="broadcast",
        )
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    pr_number = 456
    issue_number = 123
    old_head = "sha-abc123"
    fake_gh.prs = [
        {
            "number": pr_number,
            "title": f"Fix #{issue_number}",
            "url": f"https://example.test/pull/{pr_number}",
            "headRefName": f"agent/issue-{issue_number}-fix",
            "baseRefName": "main",
            "headRefOid": old_head,
            "mergeStateStatus": "BEHIND",
            "mergeable": "MERGEABLE",
            "body": f"Closes #{issue_number}",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        }
    ]
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    app.record_review(pr_number, "approved", summary="lgtm", verdict_provenance="fresh_llm_review")

    post_merge_base = "main-merged-sha"
    fake_gh.base_head_sha = post_merge_base
    fake_gh.commits[post_merge_base] = {"parents": [{"sha": "base-sha"}, {"sha": old_head}]}

    result = app.merge_ready(pr_number, merge=False)
    assert result.ok is True

    state = load_state(paths.state_file)
    sync_events = [
        e for e in state["events"] if e["kind"] == "verdict_carried_forward_verified_sync"
    ]
    assert len(sync_events) == 1
    payload = sync_events[0]["payload"]
    assert payload["pr_number"] == pr_number
    assert payload["issue_number"] == issue_number
    assert payload["old_reviewed_head_sha"] == old_head
    assert payload["carry_forward_tier"] == "verified-sync"


def test_merge_ready_head_sync_verification_none_sets_sync_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work.config import AutoMergeConfig

    class FakeGitHubDegradedSecondFetch(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self._pr_view_calls = 0

        def pr_view(self, number: int):
            self._pr_view_calls += 1
            pr_copy = super().pr_view(number)
            if self._pr_view_calls > 2:
                pr_copy["headRefOid"] = None
            return pr_copy

    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests passed", "Lint & Format", "Pre-commit"),
            update_branch_strategy="broadcast",
        )
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubDegradedSecondFetch()
    pr_number = 456
    issue_number = 123
    old_head = "sha-abc123"
    new_head = "sha-v2-rebased"
    original_diff = (
        "diff --git a/file b/file\n"
        "--- a/file\n"
        "+++ b/file\n"
        "@@ -1,3 +1,4 @@\n"
        " line1\n"
        " line2\n"
        "+line3\n"
        " line4\n"
    )
    fake_gh.prs = [
        {
            "number": pr_number,
            "title": f"Fix #{issue_number}",
            "url": f"https://example.test/pull/{pr_number}",
            "headRefName": f"agent/issue-{issue_number}-fix",
            "baseRefName": "main",
            "headRefOid": old_head,
            "mergeStateStatus": "BEHIND",
            "mergeable": "MERGEABLE",
            "body": f"Closes #{issue_number}",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        }
    ]
    fake_gh.diffs[pr_number] = original_diff

    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    app.record_review(pr_number, "approved", summary="lgtm", verdict_provenance="fresh_llm_review")

    fake_gh.prs[0]["headRefOid"] = new_head

    monkeypatch.setattr(app, "_is_base_current", lambda pr: False)

    result = app.merge_ready(pr_number, merge=True)

    assert result.ok is True
    assert result.data["checks"]["passed"] == (
        "Tests passed",
        "Lint & Format",
        "Pre-commit",
    )
    assert result.data["checks"]["missing"] == ()
    assert result.data["review_decision"]["decision"] == "approved"
    assert result.data.get("stale_base") is not True
    assert result.data["can_merge"] is False
    assert result.data.get("merged") is not True
    assert fake_gh.merged == []


def test_merge_ready_event_persists_gate_inputs_distinguishing_false_causes(
    tmp_path: Path,
) -> None:
    def _last_merge_ready_payload(state_file: Path) -> dict[str, Any]:
        state = load_state(state_file)
        events = [e for e in state["events"] if e["kind"] == "merge_ready"]
        assert events, "no merge_ready event was recorded"
        return events[-1]["payload"]

    gate_keys = {"summary_ready", "approved", "require_approved_review", "sync_failed"}

    config_ci = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests passed",),
            require_approved_review=True,
            require_current_base=False,
        )
    )
    paths_ci = runtime_paths(tmp_path / "ci", config_ci.runtime.state_dir)
    fake_gh_ci = FakeGitHubWithChecks(checks=[{"name": "Tests passed", "state": "FAILURE"}])
    app_ci = OrchestratorApp(tmp_path / "ci", paths_ci, config_ci, fake_gh_ci)
    app_ci.record_review(456, "approved", summary="ok", verdict_provenance="fresh_llm_review")
    app_ci.merge_ready(456, merge=False)
    payload_ci = _last_merge_ready_payload(paths_ci.state_file)

    config_noappr = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=(),
            require_approved_review=True,
            require_current_base=False,
        )
    )
    paths_noappr = runtime_paths(tmp_path / "noappr", config_noappr.runtime.state_dir)
    fake_gh_noappr = FakeGitHub()
    app_noappr = OrchestratorApp(tmp_path / "noappr", paths_noappr, config_noappr, fake_gh_noappr)
    app_noappr.merge_ready(456, merge=False)
    payload_noappr = _last_merge_ready_payload(paths_noappr.state_file)

    config_sync = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests passed", "Lint & Format", "Pre-commit"),
            require_approved_review=True,
        )
    )
    paths_sync = runtime_paths(tmp_path / "sync", config_sync.runtime.state_dir)
    fake_gh_sync = FakeGitHub()
    fake_gh_sync.prs = [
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
    app_sync = OrchestratorApp(tmp_path / "sync", paths_sync, config_sync, fake_gh_sync)
    app_sync.record_review(456, "approved", summary="ok", verdict_provenance="fresh_llm_review")
    app_sync.merge_ready(456, merge=False)
    payload_sync = _last_merge_ready_payload(paths_sync.state_file)

    for payload in (payload_ci, payload_noappr, payload_sync):
        assert payload["can_merge"] is False
        assert gate_keys <= set(payload)
        assert "mergequeue_label_applied" in payload

    assert payload_ci["summary_ready"] is False
    assert payload_ci["approved"] is True
    assert payload_ci["require_approved_review"] is True
    assert payload_ci["sync_failed"] is False

    assert payload_noappr["summary_ready"] is True
    assert payload_noappr["approved"] is False
    assert payload_noappr["require_approved_review"] is True
    assert payload_noappr["sync_failed"] is False

    assert payload_sync["summary_ready"] is True
    assert payload_sync["approved"] is True
    assert payload_sync["require_approved_review"] is True
    assert payload_sync["sync_failed"] is True

    triples = {
        (p["summary_ready"], p["approved"], p["sync_failed"])
        for p in (payload_ci, payload_noappr, payload_sync)
    }
    assert len(triples) == 3


def test_merge_ready_head_moved_transition_failure_recorded(tmp_path: Path) -> None:
    from charlie_work.labels import TransitionOutcome

    config = OrchestratorConfig(review_dispatch=ReviewDispatchConfig(enabled=True))

    class LabelFailGitHub(FakeGitHub):
        def add_issue_label(self, number: int, label: str) -> bool:
            return False

    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = LabelFailGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.record_review(456, "approved", summary="lgtm", verdict_provenance="fresh_llm_review")

    fake_gh.pr_head_shas[456] = "sha-different"

    result = app.merge_ready(456)

    assert result.ok is False
    assert result.data["head_moved"] is True
    label_error = result.data["label_error"]
    assert label_error is not None
    assert label_error["edge"] == "review_started"
    assert label_error["outcome"] == TransitionOutcome.PARTIAL_FAILURE.value
    assert len(label_error["add_failures"]) > 0


def test_merge_ready_carries_forward_approved_verdict_on_clean_rebase(tmp_path: Path) -> None:
    from charlie_work.janitor import _calculate_patch_id

    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    original_diff = (
        "diff --git a/file b/file\n"
        "index 123..456 78910\n"
        "--- a/file\n"
        "+++ b/file\n"
        "@@ -1,3 +1,4 @@\n"
        " line1\n"
        " line2\n"
        "+line3\n"
        " line4\n"
    )
    patch_id = _calculate_patch_id(original_diff)
    old_head = "sha-abc123"
    new_head = "sha-rebased123"

    decision_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    decision_dir.mkdir(parents=True)
    (decision_dir / "review-decision.json").write_text(
        json.dumps(
            {
                "decision": "approved",
                "reviewed_head_sha": old_head,
                "reviewed_patch_id": patch_id,
                "summary": "lgtm",
            }
        ),
        encoding="utf-8",
    )

    fake_gh.pr_head_shas[456] = new_head
    fake_gh.diffs[456] = original_diff
    fake_gh.compare_overrides[("main", new_head)] = {
        "base_commit": {"sha": fake_gh.base_head_sha},
        "merge_base_commit": {"sha": fake_gh.base_head_sha},
    }
    fake_gh.commits[new_head] = {
        "parents": [{"sha": old_head}],
        "committer": {"login": "someone"},
        "commit": {"committer": {"name": "Not GitHub"}},
    }

    result = app.merge_ready(456, merge=True)

    assert result.ok is True
    assert result.data["can_merge"] is True
    assert result.data["merged"] is True
    assert result.data.get("head_moved") is not True
    assert fake_gh.merged == [(456, "squash")]

    decision = json.loads((decision_dir / "review-decision.json").read_text(encoding="utf-8"))
    assert decision["reviewed_head_sha"] == new_head
    assert decision["reviewed_patch_id"] == patch_id
    assert decision["carry_forward_tier"] == "patch-id"
    assert decision["carried_forward_from"] == [old_head]

    state = load_state(paths.state_file)
    pr_state = state["prs"]["456"]
    assert pr_state["reviewed_head_sha"] == new_head
    assert pr_state["carry_forward_tier"] == "patch-id"
    assert pr_state["carried_forward_from"] == [old_head]
    assert pr_state["status"] != "reviewing"

    carry_events = [
        e for e in state["events"] if e["kind"] == "verdict_carried_forward_clean_rebase"
    ]
    assert len(carry_events) == 1
    payload = carry_events[0]["payload"]
    assert payload["pr_number"] == 456
    assert payload["issue_number"] == 123
    assert payload["old_reviewed_head_sha"] == old_head
    assert payload["new_head_sha"] == new_head
    assert payload["patch_id"] == patch_id
    assert payload["carried_forward_from"] == [old_head]

    assert (123, "agent:reviewing") not in fake_gh.labels_added


def test_merge_ready_changed_patch_id_resets_to_pending(tmp_path: Path) -> None:
    from charlie_work.janitor import _calculate_patch_id

    config = dataclasses.replace(
        _required_checks_config(), review_dispatch=ReviewDispatchConfig(enabled=True)
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    original_diff = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+original\n"
    )
    changed_diff = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+changed\n"
    )
    patch_id = _calculate_patch_id(original_diff)
    old_head = "sha-abc123"
    new_head = "sha-new-head"

    decision_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    decision_dir.mkdir(parents=True)
    (decision_dir / "review-decision.json").write_text(
        json.dumps(
            {
                "decision": "approved",
                "reviewed_head_sha": old_head,
                "reviewed_patch_id": patch_id,
                "summary": "lgtm",
            }
        ),
        encoding="utf-8",
    )

    fake_gh.pr_head_shas[456] = new_head
    fake_gh.diffs[456] = changed_diff

    result = app.merge_ready(456)

    assert result.ok is False
    assert result.data["head_moved"] is True
    assert result.data["can_merge"] is False
    assert result.data["merged"] is False
    assert fake_gh.merged == []
    assert (123, "agent:reviewing") in fake_gh.labels_added

    state = load_state(paths.state_file)
    assert state["prs"]["456"]["status"] == "reviewing"
    assert not any(e["kind"] == "verdict_carried_forward_clean_rebase" for e in state["events"])


def test_merge_ready_missing_patch_id_falls_back_to_pending(tmp_path: Path) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    old_head = "sha-abc123"
    new_head = "sha-new-head"

    decision_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    decision_dir.mkdir(parents=True)
    (decision_dir / "review-decision.json").write_text(
        json.dumps(
            {
                "decision": "approved",
                "reviewed_head_sha": old_head,
                "summary": "lgtm",
            }
        ),
        encoding="utf-8",
    )

    fake_gh.pr_head_shas[456] = new_head
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new\n"
    )

    result = app.merge_ready(456)

    assert result.ok is False
    assert result.data["head_moved"] is True
    assert result.data["can_merge"] is False
    assert fake_gh.merged == []


def test_merge_ready_refuses_when_head_moved_after_approval(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        auto_merge=_approved_automerge(), review_dispatch=ReviewDispatchConfig(enabled=True)
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.record_review(456, "approved", summary="lgtm", verdict_provenance="fresh_llm_review")
    fake_gh.prs[0] = {**fake_gh.prs[0], "headRefOid": "sha-new-head"}
    fake_gh.pr_head_shas[456] = "sha-new-head"

    result = app.merge_ready(456, merge=True)

    assert result.ok is False
    assert "PR head moved since approval" in result.message
    assert result.data["merged"] is False
    assert result.data["can_merge"] is False
    assert result.data["head_moved"] is True
    assert fake_gh.merged == []
    assert (123, "agent:reviewing") in fake_gh.labels_added
    assert load_state(paths.state_file)["prs"]["456"]["status"] == "reviewing"
    assert fake_gh.merged_merge_flags == []


def test_merge_ready_head_moved_does_not_stamp_reviewing_when_dispatch_disabled(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(auto_merge=_approved_automerge())
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.record_review(456, "approved", summary="lgtm", verdict_provenance="fresh_llm_review")
    fake_gh.prs[0] = {**fake_gh.prs[0], "headRefOid": "sha-new-head"}
    fake_gh.pr_head_shas[456] = "sha-new-head"

    result = app.merge_ready(456, merge=True)

    assert result.ok is False
    assert result.data["merged"] is False
    assert result.data["can_merge"] is False
    assert result.data["head_moved"] is True
    assert fake_gh.merged == []
    assert (123, "agent:reviewing") not in fake_gh.labels_added
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["status"] != "reviewing"
    assert state["prs"]["456"]["head_moved"] is True


def test_merge_ready_merges_when_head_unchanged_after_approval(tmp_path: Path) -> None:
    config = OrchestratorConfig(auto_merge=_approved_automerge())
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.record_review(456, "approved", summary="lgtm", verdict_provenance="fresh_llm_review")

    result = app.merge_ready(456, merge=True)

    assert result.ok is True
    assert result.data["merged"] is True
    assert fake_gh.merged == [(456, "squash")]
    assert fake_gh.merged_admin_flags == [False]
    assert fake_gh.merged_merge_flags == [()]


def test_merge_ready_legacy_approved_decision_without_head_sha_is_refused(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(auto_merge=_approved_automerge())
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    pr_dir = paths.prs / "pr-456"
    pr_dir.mkdir(parents=True)
    (pr_dir / "review-decision.json").write_text(
        json.dumps({"decision": "approved"}), encoding="utf-8"
    )

    result = app.merge_ready(456, merge=True)

    assert result.ok is False
    assert "PR head moved since approval" in result.message
    assert result.data["head_moved"] is True
    assert result.data["merged"] is False
    assert fake_gh.merged == []

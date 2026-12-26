from __future__ import annotations

import json
from pathlib import Path
from _fakes_github import FakeGitHubWithChecks
from _helpers import (
    _STALE_CI_CONTAMINATED_REQUIRED_CHANGES,
    _STALE_CI_GREEN_CHECKS,
    _STALE_CI_RED_CHECKS,
    _STALE_CI_REQUIRED,
)
from _review_fixtures import _write_review_packet, _stale_ci_pr, _stale_ci_review_queue_app
from charlie_work.config import AutoMergeConfig, OrchestratorConfig
from charlie_work.instrumentation import query_events
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state
from charlie_work.workflow import OrchestratorApp
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401


def test_review_queue_same_head_stale_ci_requeues_as_stale(tmp_path: Path) -> None:
    pr_number = 456
    issue_number = 123
    head = "sha-live-head"

    app = _stale_ci_review_queue_app(
        tmp_path,
        prs=[_stale_ci_pr(pr_number, issue_number, head)],
        checks=_STALE_CI_GREEN_CHECKS,
        dry_run=False,
    )
    _write_review_packet(
        tmp_path,
        pr_number,
        head,
        {
            "decision": "request_changes",
            "escalated": False,
            "reviewed_head_sha": head,
            "required_changes": _STALE_CI_CONTAMINATED_REQUIRED_CHANGES,
        },
    )

    result = app.review_queue()

    assert result.ok is True
    assert result.data["queue"] == [
        {
            "pr": pr_number,
            "issue": issue_number,
            "packet_head_sha": head,
            "decision": "stale",
            "reviewed_head_sha": head,
            "mergeable": None,
            "mergeStateStatus": "CLEAN",
        }
    ]

    requeue_events = query_events(app.paths.state_file, kind="stale_ci_verdict_requeued")
    assert len(requeue_events) == 1
    assert requeue_events[0]["payload"]["pr_number"] == pr_number
    assert requeue_events[0]["payload"]["issue_number"] == issue_number
    assert requeue_events[0]["payload"]["reviewed_head_sha"] == head

    state = load_state(app.paths.state_file)
    assert state["issues"].get(str(issue_number), {}).get("status") != "rework_requested"


def test_review_queue_same_head_not_stale_when_checks_red(tmp_path: Path) -> None:
    pr_number = 456
    issue_number = 123
    head = "sha-live-head"

    app = _stale_ci_review_queue_app(
        tmp_path,
        prs=[_stale_ci_pr(pr_number, issue_number, head)],
        checks=_STALE_CI_RED_CHECKS,
        dry_run=False,
    )
    _write_review_packet(
        tmp_path,
        pr_number,
        head,
        {
            "decision": "request_changes",
            "escalated": False,
            "reviewed_head_sha": head,
            "required_changes": _STALE_CI_CONTAMINATED_REQUIRED_CHANGES,
        },
    )

    result = app.review_queue()

    assert result.ok is True
    assert result.data["queue"] == []

    requeue_events = query_events(app.paths.state_file, kind="stale_ci_verdict_requeued")
    assert requeue_events == []
    state = load_state(app.paths.state_file)
    assert state["issues"][str(issue_number)]["status"] == "rework_requested"


def test_review_queue_carry_forward_suppressed_when_stale_ci(tmp_path: Path) -> None:
    from charlie_work.janitor import _calculate_patch_id

    diff_text = (
        "diff --git a/file b/file\n"
        "index 123..456 100644\n"
        "--- a/file\n"
        "+++ b/file\n"
        "@@ -1,3 +1,4 @@\n"
        " line1\n"
        " line2\n"
        "+line3\n"
        " line4\n"
    )
    patch_id = _calculate_patch_id(diff_text)
    old_head = "sha-abc123"
    new_head = "sha-rebased123"
    pr_number = 456
    issue_number = 123

    app = _stale_ci_review_queue_app(
        tmp_path,
        prs=[_stale_ci_pr(pr_number, issue_number, new_head)],
        checks=_STALE_CI_GREEN_CHECKS,
        dry_run=False,
    )
    app.gh.diffs[pr_number] = diff_text

    _write_review_packet(
        tmp_path,
        pr_number,
        new_head,
        {
            "decision": "request_changes",
            "escalated": False,
            "reviewed_head_sha": old_head,
            "reviewed_patch_id": patch_id,
            "carried_forward_from": [],
            "required_changes": _STALE_CI_CONTAMINATED_REQUIRED_CHANGES,
        },
    )

    result = app.review_queue()

    assert result.ok is True
    assert result.data["queue"] == [
        {
            "pr": pr_number,
            "issue": issue_number,
            "packet_head_sha": new_head,
            "decision": "stale",
            "reviewed_head_sha": old_head,
            "mergeable": None,
            "mergeStateStatus": "CLEAN",
        }
    ]

    decision = json.loads(
        (app.paths.prs / f"pr-{pr_number}" / "review-decision.json").read_text(encoding="utf-8")
    )
    assert decision["reviewed_head_sha"] == old_head
    assert "carry_forward_tier" not in decision

    state = load_state(app.paths.state_file)
    assert "reviewed_head_sha" not in state["prs"].get(str(pr_number), {})
    carry_events = query_events(app.paths.state_file, kind="verdict_carried_forward_clean_rebase")
    assert carry_events == []
    requeue_events = query_events(app.paths.state_file, kind="stale_ci_verdict_requeued")
    assert len(requeue_events) == 1
    assert requeue_events[0]["payload"]["reviewed_head_sha"] == old_head


def test_review_queue_same_head_stale_ci_requeue_deduped_per_head(tmp_path: Path) -> None:
    pr_number = 456
    issue_number = 123
    head = "sha-live-head"

    app = _stale_ci_review_queue_app(
        tmp_path,
        prs=[_stale_ci_pr(pr_number, issue_number, head)],
        checks=_STALE_CI_GREEN_CHECKS,
        dry_run=False,
    )
    _write_review_packet(
        tmp_path,
        pr_number,
        head,
        {
            "decision": "request_changes",
            "escalated": False,
            "reviewed_head_sha": head,
            "required_changes": _STALE_CI_CONTAMINATED_REQUIRED_CHANGES,
        },
    )

    first = app.review_queue()
    second = app.review_queue()

    assert first.ok is True
    assert second.ok is True
    assert len(first.data["queue"]) == 1
    assert len(second.data["queue"]) == 1

    state = load_state(app.paths.state_file)
    assert state["prs"][str(pr_number)]["stale_ci_verdict_requeued_head"] == head
    requeue_events = query_events(app.paths.state_file, kind="stale_ci_verdict_requeued")
    assert len(requeue_events) == 1


def test_review_queue_carry_forward_stale_ci_requeue_deduped_per_head(tmp_path: Path) -> None:
    from charlie_work.janitor import _calculate_patch_id

    diff_text = (
        "diff --git a/file b/file\n"
        "index 123..456 100644\n"
        "--- a/file\n"
        "+++ b/file\n"
        "@@ -1,3 +1,4 @@\n"
        " line1\n"
        " line2\n"
        "+line3\n"
        " line4\n"
    )
    patch_id = _calculate_patch_id(diff_text)
    old_head = "sha-abc123"
    new_head = "sha-rebased123"
    pr_number = 456
    issue_number = 123

    app = _stale_ci_review_queue_app(
        tmp_path,
        prs=[_stale_ci_pr(pr_number, issue_number, new_head)],
        checks=_STALE_CI_GREEN_CHECKS,
        dry_run=False,
    )
    app.gh.diffs[pr_number] = diff_text

    _write_review_packet(
        tmp_path,
        pr_number,
        new_head,
        {
            "decision": "request_changes",
            "escalated": False,
            "reviewed_head_sha": old_head,
            "reviewed_patch_id": patch_id,
            "carried_forward_from": [],
            "required_changes": _STALE_CI_CONTAMINATED_REQUIRED_CHANGES,
        },
    )

    first = app.review_queue()
    second = app.review_queue()

    assert first.ok is True
    assert second.ok is True
    assert len(first.data["queue"]) == 1
    assert len(second.data["queue"]) == 1

    state = load_state(app.paths.state_file)
    assert state["prs"][str(pr_number)]["stale_ci_verdict_requeued_head"] == new_head
    requeue_events = query_events(app.paths.state_file, kind="stale_ci_verdict_requeued")
    assert len(requeue_events) == 1


def test_review_queue_stale_ci_requeue_re_emits_after_head_transition(tmp_path: Path) -> None:
    pr_number = 456
    issue_number = 123
    head_a = "sha-head-a"
    head_b = "sha-head-b"

    app = _stale_ci_review_queue_app(
        tmp_path,
        prs=[_stale_ci_pr(pr_number, issue_number, head_a)],
        checks=_STALE_CI_GREEN_CHECKS,
        dry_run=False,
    )
    _write_review_packet(
        tmp_path,
        pr_number,
        head_a,
        {
            "decision": "request_changes",
            "escalated": False,
            "reviewed_head_sha": head_a,
            "required_changes": _STALE_CI_CONTAMINATED_REQUIRED_CHANGES,
        },
    )

    first = app.review_queue()
    assert first.ok is True
    requeue_after_first = query_events(app.paths.state_file, kind="stale_ci_verdict_requeued")
    assert len(requeue_after_first) == 1

    app.gh.prs = [_stale_ci_pr(pr_number, issue_number, head_b)]
    _write_review_packet(
        tmp_path,
        pr_number,
        head_b,
        {
            "decision": "request_changes",
            "escalated": False,
            "reviewed_head_sha": head_b,
            "required_changes": _STALE_CI_CONTAMINATED_REQUIRED_CHANGES,
        },
    )

    second = app.review_queue()
    assert second.ok is True
    requeue_after_second = query_events(app.paths.state_file, kind="stale_ci_verdict_requeued")
    assert len(requeue_after_second) == 2
    state = load_state(app.paths.state_file)
    assert state["prs"][str(pr_number)]["stale_ci_verdict_requeued_head"] == head_b


def test_review_no_op_rework_suppressed_when_stale_ci_verdict(tmp_path: Path) -> None:
    config = OrchestratorConfig(auto_merge=AutoMergeConfig(required_checks=_STALE_CI_REQUIRED))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithChecks(checks=_STALE_CI_GREEN_CHECKS)
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    )
    app.record_review(
        456,
        "request_changes",
        summary="Tests passed: .github:18 — Process completed with exit code 1.",
        required_changes=_STALE_CI_CONTAMINATED_REQUIRED_CHANGES,
        verdict_provenance="ci_gate_auto_reject",
    )
    state = load_state(app.paths.state_file)
    record = {**state["issues"].get("123", {}), "number": 123, "status": "reviewing"}
    state["issues"]["123"] = record
    save_state(app.paths.state_file, state)

    result = app.review(456)

    assert result.data.get("routed_to_rework") is not True
    state = load_state(app.paths.state_file)
    assert state["prs"].get("456", {}).get("no_op_rework_attempts", 0) == 0
    assert state["issues"]["123"]["status"] != "rework_requested"


def test_review_stale_ci_skip_emits_gate_pass_event(tmp_path: Path) -> None:
    config = OrchestratorConfig(auto_merge=AutoMergeConfig(required_checks=_STALE_CI_REQUIRED))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithChecks(checks=_STALE_CI_GREEN_CHECKS)
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    )
    app.record_review(
        456,
        "request_changes",
        summary="Tests passed: .github:18 — Process completed with exit code 1.",
        required_changes=_STALE_CI_CONTAMINATED_REQUIRED_CHANGES,
        verdict_provenance="ci_gate_auto_reject",
    )
    state = load_state(app.paths.state_file)
    record = {**state["issues"].get("123", {}), "number": 123, "status": "reviewing"}
    state["issues"]["123"] = record
    save_state(app.paths.state_file, state)

    result = app.review(456)

    assert result.ok is True
    assert result.data.get("routed_to_rework") is not True
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["janitor_ok"] is True

    gate_pass_events = query_events(app.paths.state_file, kind="stale_ci_verdict_gate_pass")
    assert len(gate_pass_events) == 1
    assert gate_pass_events[0]["payload"]["pr_number"] == 456
    assert gate_pass_events[0]["payload"]["head_sha"] == "sha-abc123"


def test_review_stale_ci_skip_no_gate_pass_event_in_dry_run(tmp_path: Path) -> None:
    config = OrchestratorConfig(auto_merge=AutoMergeConfig(required_checks=_STALE_CI_REQUIRED))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithChecks(checks=_STALE_CI_GREEN_CHECKS)
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    )
    app.record_review(
        456,
        "request_changes",
        summary="Tests passed: .github:18 — Process completed with exit code 1.",
        required_changes=_STALE_CI_CONTAMINATED_REQUIRED_CHANGES,
        verdict_provenance="ci_gate_auto_reject",
    )
    state = load_state(app.paths.state_file)
    record = {**state["issues"].get("123", {}), "number": 123, "status": "reviewing"}
    state["issues"]["123"] = record
    save_state(app.paths.state_file, state)

    dry_app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=True)
    dry_app.review(456)

    assert query_events(app.paths.state_file, kind="stale_ci_verdict_gate_pass") == []


def test_review_stale_ci_gate_pass_event_deduped_per_head(tmp_path: Path) -> None:
    config = OrchestratorConfig(auto_merge=AutoMergeConfig(required_checks=_STALE_CI_REQUIRED))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithChecks(checks=_STALE_CI_GREEN_CHECKS)
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    )
    app.record_review(
        456,
        "request_changes",
        summary="Tests passed: .github:18 — Process completed with exit code 1.",
        required_changes=_STALE_CI_CONTAMINATED_REQUIRED_CHANGES,
        verdict_provenance="ci_gate_auto_reject",
    )
    state = load_state(app.paths.state_file)
    record = {**state["issues"].get("123", {}), "number": 123, "status": "reviewing"}
    state["issues"]["123"] = record
    save_state(app.paths.state_file, state)

    first = app.review(456)
    second = app.review(456)

    assert first.ok is True
    assert second.ok is True
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["stale_ci_gate_pass_head"] == "sha-abc123"
    gate_pass_events = query_events(app.paths.state_file, kind="stale_ci_verdict_gate_pass")
    assert len(gate_pass_events) == 1


def test_review_no_op_rework_routes_when_prose_finding(tmp_path: Path) -> None:
    config = OrchestratorConfig(auto_merge=AutoMergeConfig(required_checks=_STALE_CI_REQUIRED))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithChecks(checks=_STALE_CI_GREEN_CHECKS)
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    )
    app.record_review(
        456,
        "request_changes",
        summary="fix A",
        required_changes=["src/foo.py:42 — off-by-one error in the loop bound."],
        verdict_provenance="fresh_llm_review",
    )
    state = load_state(app.paths.state_file)
    record = {**state["issues"].get("123", {}), "number": 123, "status": "reviewing"}
    state["issues"]["123"] = record
    save_state(app.paths.state_file, state)

    result = app.review(456)

    assert result.ok is True
    assert result.data["routed_to_rework"] is True
    assert result.data["rework_reason"] == "no_op_rework"

    state = load_state(app.paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert state["prs"]["456"]["no_op_rework_attempts"] == 1

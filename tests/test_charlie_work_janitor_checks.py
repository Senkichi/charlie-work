from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest

from _dispatch_fixtures import _fail_if_launched
from _fakes_github import FakeGitHubWithChecks
from _review_fixtures import _fake_claude_worker_record, _required_checks_config
from charlie_work.claude_code import ClaudeWorkerRecord
from charlie_work.config import ReviewDispatchConfig
from charlie_work.instrumentation import query_events
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state
from charlie_work.workflow import OrchestratorApp
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401
from _fakes_github_rerun import FakeGitHubWithRerunCapture


def test_janitor_required_check_failure_routes_to_rework(tmp_path: Path) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithChecks(
        checks=[
            {"name": "Tests passed", "state": "FAILURE"},
            {"name": "Lint & Format", "bucket": "pass"},
            {"name": "Pre-commit", "state": "SUCCESS"},
        ]
    )
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is True
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert state["prs"]["456"]["decision"] == "request_changes"
    assert state["prs"]["456"]["status"] == "request_changes"
    assert state["prs"]["456"]["request_changes_count"] == 1
    assert (123, config.labels.needs_rework) in fake_gh.labels_added

    rework_prompt = paths.prs / "pr-456" / "rework-prompt.md"
    assert rework_prompt.exists()
    prompt_text = rework_prompt.read_text(encoding="utf-8")
    assert "CI failed on Tests passed; push a fix" in prompt_text

    decision_path = paths.prs / "pr-456" / "review-decision.json"
    decision = json.loads(decision_path.read_text(encoding="utf-8"))
    assert decision["summary"] == "CI failed on Tests passed; push a fix"


def test_janitor_required_check_failure_after_stale_packet_routes_to_rework(
    tmp_path: Path,
) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    passing_checks = [
        {"name": "Tests passed", "state": "SUCCESS"},
        {"name": "Lint & Format", "bucket": "pass"},
        {"name": "Pre-commit", "state": "SUCCESS"},
    ]
    failing_checks = [
        {"name": "Tests passed", "state": "FAILURE"},
        {"name": "Lint & Format", "bucket": "pass"},
        {"name": "Pre-commit", "state": "SUCCESS"},
    ]
    diff_a = "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    diff_b = "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+fix"
    fake_gh = FakeGitHubWithChecks(checks=passing_checks)
    fake_gh.diffs[456] = diff_a
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result1 = app.review(456)
    assert result1.ok is True
    packet = paths.prs / "pr-456" / "pr.json"
    assert packet.exists()
    assert json.loads(packet.read_text(encoding="utf-8"))["headRefOid"] == "sha-abc123"

    fake_gh.checks = failing_checks
    fake_gh.pr_head_shas[456] = "sha-new-head"
    fake_gh.diffs[456] = diff_b

    result2 = app.review(456)

    assert result2.ok is True, result2.message
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert state["prs"]["456"]["decision"] == "request_changes"
    assert state["prs"]["456"]["request_changes_count"] == 1
    assert state["prs"]["456"]["reviewed_head_sha"] == "sha-new-head"
    assert (123, config.labels.needs_rework) in fake_gh.labels_added

    rework_prompt = paths.prs / "pr-456" / "rework-prompt.md"
    assert rework_prompt.exists()
    assert "CI failed on Tests passed; push a fix" in rework_prompt.read_text(encoding="utf-8")

    decision = json.loads(
        (paths.prs / "pr-456" / "review-decision.json").read_text(encoding="utf-8")
    )
    assert decision["reviewed_head_sha"] == "sha-new-head"
    assert decision["reviewed_head_source"] == "live"


def test_janitor_required_check_failure_without_linked_issue_stays_blocked(
    tmp_path: Path,
) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithChecks(
        checks=[
            {"name": "Tests passed", "state": "FAILURE"},
            {"name": "Lint & Format", "bucket": "pass"},
            {"name": "Pre-commit", "state": "SUCCESS"},
        ]
    )
    fake_gh.prs[0]["headRefName"] = "misc/fix-search"
    fake_gh.prs[0]["title"] = "fix search"
    fake_gh.prs[0]["body"] = "No issue reference here."
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is False
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["status"] == "janitor_blocked"
    assert "123" not in state.get("issues", {})
    assert (123, config.labels.needs_rework) not in fake_gh.labels_added


def test_janitor_required_check_infra_failure_stays_blocked(tmp_path: Path) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithChecks(
        checks=[
            {"name": "Tests passed", "state": "CANCELLED"},
            {"name": "Lint & Format", "bucket": "pass"},
            {"name": "Pre-commit", "state": "SUCCESS"},
        ]
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is False
    assert result.data.get("infra_escalated") is True
    state = load_state(paths.state_file)
    assert (123, config.labels.needs_rework) not in fake_gh.labels_added
    assert state["prs"]["456"]["status"] == "escalated"
    assert state["issues"]["123"]["status"] == "escalated"
    assert (123, config.labels.operator_queue) in fake_gh.labels_added


def test_janitor_required_check_repeated_failure_escalates(tmp_path: Path) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    checks = [
        {"name": "Tests passed", "state": "FAILURE"},
        {"name": "Lint & Format", "bucket": "pass"},
        {"name": "Pre-commit", "state": "SUCCESS"},
    ]
    fake_gh = FakeGitHubWithChecks(checks=checks)
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result1 = app.review(456)
    assert result1.ok is True
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert state["prs"]["456"]["request_changes_count"] == 1

    fake_gh.pr_head_shas[456] = "sha-2"
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+fix1"
    )
    result2 = app.review(456)
    assert result2.ok is True
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert state["prs"]["456"]["request_changes_count"] == 2

    fake_gh.pr_head_shas[456] = "sha-3"
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+fix2"
    )
    result3 = app.review(456)
    assert result3.ok is True
    assert result3.data["escalated"] is True
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert state["prs"]["456"]["status"] == "escalated"
    assert state["prs"]["456"]["request_changes_count"] == 2
    assert (123, config.labels.operator_queue) in fake_gh.labels_added


def test_janitor_required_check_failure_noop_does_not_reroute(tmp_path: Path) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    checks = [
        {"name": "Tests passed", "state": "FAILURE"},
        {"name": "Lint & Format", "bucket": "pass"},
        {"name": "Pre-commit", "state": "SUCCESS"},
    ]
    fake_gh = FakeGitHubWithChecks(checks=checks)
    diff_text = "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    fake_gh.diffs[456] = diff_text
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result1 = app.review(456)
    assert result1.ok is True
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    request_count = state["prs"]["456"]["request_changes_count"]
    needs_rework_count = fake_gh.labels_added.count((123, config.labels.needs_rework))

    result2 = app.review(456)
    assert result2.ok is False
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["status"] == "janitor_blocked"
    assert state["prs"]["456"]["request_changes_count"] == request_count
    assert fake_gh.labels_added.count((123, config.labels.needs_rework)) == needs_rework_count
    assert any("unchanged" in f.lower() for f in result2.data["janitor_failures"])


def test_janitor_required_check_first_failure_triggers_rerun(tmp_path: Path) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    link = "https://github.com/owner/repo/actions/runs/12345/job/67890"
    fake_gh = FakeGitHubWithRerunCapture(
        checks=[
            {"name": "Tests passed", "state": "FAILURE", "link": link},
            {"name": "Lint & Format", "bucket": "pass"},
            {"name": "Pre-commit", "state": "SUCCESS"},
        ]
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is False
    assert result.data.get("rerun_run_ids") == [12345]
    assert len(fake_gh.rerun_calls) == 1
    assert fake_gh.rerun_calls[0][:3] == ["run", "rerun", "12345"]
    assert "--failed" in fake_gh.rerun_calls[0]
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["check_rerun_attempts"] == {"sha-abc123": {"Tests passed": [12345]}}
    assert (123, config.labels.needs_rework) not in fake_gh.labels_added
    assert "123" not in state.get("issues", {})


def test_janitor_required_check_second_failure_routes_to_rework(tmp_path: Path) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    link = "https://github.com/owner/repo/actions/runs/12345/job/67890"
    fake_gh = FakeGitHubWithRerunCapture(
        checks=[
            {"name": "Tests passed", "state": "FAILURE", "link": link},
            {"name": "Lint & Format", "bucket": "pass"},
            {"name": "Pre-commit", "state": "SUCCESS"},
        ]
    )
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result1 = app.review(456)
    assert result1.ok is False
    assert result1.data.get("rerun_run_ids") == [12345]
    assert len(fake_gh.rerun_calls) == 1
    assert query_events(paths.state_file, kind="review_dispatch_skipped_ci_red") == []

    result2 = app.review(456)
    assert result2.ok is True
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert state["prs"]["456"]["decision"] == "request_changes"
    assert state["prs"]["456"]["request_changes_count"] == 1
    assert (123, config.labels.needs_rework) in fake_gh.labels_added
    assert len(fake_gh.rerun_calls) == 1

    ci_red_events = query_events(paths.state_file, kind="review_dispatch_skipped_ci_red")
    assert len(ci_red_events) == 1
    payload = ci_red_events[0]["payload"]
    assert payload["pr_number"] == 456
    assert payload["issue_number"] == 123
    assert payload["failed_required_checks"] == ["Tests passed"]
    assert payload["co_occurring"] is False
    assert payload["co_occurring_failures"] == []


def test_janitor_required_check_failure_with_co_occurring_body_failure_routes_to_rework(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = dataclasses.replace(
        _required_checks_config(), review_dispatch=ReviewDispatchConfig(enabled=True)
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithChecks(
        checks=[
            {"name": "Tests passed", "state": "FAILURE"},
            {"name": "Lint & Format", "bucket": "pass"},
            {"name": "Pre-commit", "state": "SUCCESS"},
        ]
    )
    fake_gh.prs[0]["body"] = ""
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    launched = _fail_if_launched(monkeypatch)

    result = app.review(456)

    assert result.ok is True
    assert launched == []

    dispatch_result = app.dispatch_reviews()
    assert dispatch_result.ok is True
    assert dispatch_result.data["launched_count"] == 0
    assert dispatch_result.data["selected_count"] == 0
    assert launched == []

    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert state["prs"]["456"]["decision"] == "request_changes"
    assert state["prs"]["456"]["request_changes_count"] == 1
    assert (123, config.labels.needs_rework) in fake_gh.labels_added

    rework_prompt = paths.prs / "pr-456" / "rework-prompt.md"
    assert rework_prompt.exists()
    prompt_text = rework_prompt.read_text(encoding="utf-8")
    assert "CI failed on Tests passed" in prompt_text
    assert "PR body is empty" in prompt_text

    decision_path = paths.prs / "pr-456" / "review-decision.json"
    decision = json.loads(decision_path.read_text(encoding="utf-8"))
    assert "Tests passed" in decision["summary"]
    assert "PR body is empty" in decision["summary"]
    assert decision["required_changes"] == ["PR body is empty"]

    ci_red_events = query_events(paths.state_file, kind="review_dispatch_skipped_ci_red")
    assert len(ci_red_events) == 1
    payload = ci_red_events[0]["payload"]
    assert payload["pr_number"] == 456
    assert payload["issue_number"] == 123
    assert payload["failed_required_checks"] == ["Tests passed"]
    assert payload["co_occurring"] is True
    assert payload["co_occurring_failures"] == ["PR body is empty"]


def test_janitor_required_check_failure_with_co_occurring_infra_failure_stays_blocked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = dataclasses.replace(
        _required_checks_config(), review_dispatch=ReviewDispatchConfig(enabled=True)
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithChecks(
        checks=[
            {"name": "Tests passed", "state": "FAILURE"},
            {"name": "Lint & Format", "state": "CANCELLED"},
            {"name": "Pre-commit", "state": "SUCCESS"},
        ]
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    launched = _fail_if_launched(monkeypatch)

    result = app.review(456)

    assert result.ok is False
    assert launched == []

    dispatch_result = app.dispatch_reviews()
    assert dispatch_result.ok is True
    assert dispatch_result.data["launched_count"] == 0
    assert dispatch_result.data["selected_count"] == 0
    assert launched == []

    state = load_state(paths.state_file)
    assert state["prs"]["456"]["status"] == "janitor_blocked"
    assert state["prs"]["456"].get("decision") is None
    failures = state["prs"]["456"]["janitor_failures"]
    assert any("Tests passed" in f for f in failures)
    assert any("infrastructure" in f.lower() and "Lint & Format" in f for f in failures)

    rework_prompt = paths.prs / "pr-456" / "rework-prompt.md"
    assert not rework_prompt.exists()

    assert query_events(paths.state_file, kind="review_dispatch_skipped_ci_red") == []


def test_janitor_all_checks_green_dispatches_reviewer_ci_red_kind_absent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = dataclasses.replace(
        _required_checks_config(), review_dispatch=ReviewDispatchConfig(enabled=True)
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithChecks(
        checks=[
            {"name": "Tests passed", "state": "SUCCESS"},
            {"name": "Lint & Format", "bucket": "pass"},
            {"name": "Pre-commit", "state": "SUCCESS"},
        ]
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is True
    packet = paths.prs / "pr-456" / "review-prompt.md"
    assert packet.exists()
    assert query_events(paths.state_file, kind="review_dispatch_skipped_ci_red") == []
    assert not any(
        e["kind"] == "janitor_gate" for e in load_state(paths.state_file).get("events", [])
    )

    launched: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def fake_launch(*args: Any, **kwargs: Any) -> ClaudeWorkerRecord:
        launched.append((args, kwargs))
        return _fake_claude_worker_record(
            kwargs.get("issue_number") or args[0],
            kwargs.get("branch") or args[1],
        )

    monkeypatch.setattr("charlie_work.workflow.launch_claude_worker", fake_launch)

    dispatch_result = app.dispatch_reviews()

    assert dispatch_result.ok is True
    assert dispatch_result.data["launched_count"] == 1
    assert len(launched) == 1
    _launch_args, launch_kwargs = launched[0]
    assert launch_kwargs.get("review") is True
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["review_dispatch_status"] == "review_dispatch_dispatched"
    assert query_events(paths.state_file, kind="review_dispatch_claim") != []
    assert query_events(paths.state_file, kind="review_dispatch_skipped_ci_red") == []

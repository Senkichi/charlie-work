from __future__ import annotations

import json
from pathlib import Path
from _fakes_github import FakeGitHub, FakeGitHubWithChecks, FakeGitHubWithChecksAndAnnotations
from _review_fixtures import _required_checks_config
from charlie_work.config import OrchestratorConfig
from charlie_work.paths import runtime_paths
from charlie_work.workflow import OrchestratorApp
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401


def test_review_ci_status_section_reports_checks_unavailable(tmp_path: Path) -> None:
    config = OrchestratorConfig()

    class FakeGitHubWithChecksUnavailable(FakeGitHub):
        def pr_checks(self, number: int):
            return None

    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithChecksUnavailable()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is True
    packet = (paths.prs / "pr-456" / "review-prompt.md").read_text(encoding="utf-8")
    assert "## CI status" in packet
    assert "could not be fetched" in packet
    assert "checks.json" in packet
    assert "verified deterministically" not in packet


def test_review_ci_status_section_reports_no_required_checks_configured(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is True
    packet = (paths.prs / "pr-456" / "review-prompt.md").read_text(encoding="utf-8")
    assert "No required checks are configured" in packet
    assert "verified deterministically" not in packet


def test_review_ci_status_section_reports_all_required_passing(tmp_path: Path) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is True
    packet = (paths.prs / "pr-456" / "review-prompt.md").read_text(encoding="utf-8")
    assert "verified deterministically by the orchestrator before dispatch" in packet
    assert "Tests passed" in packet
    assert "do not spend turns re-inspecting" in packet.lower()


def test_review_ci_status_section_lists_failing_non_required_checks(tmp_path: Path) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithChecks(
        checks=[
            {"name": "Tests passed", "state": "SUCCESS"},
            {"name": "Lint & Format", "bucket": "pass"},
            {"name": "Pre-commit", "state": "SUCCESS"},
            {"name": "Codecov", "state": "FAILURE"},
        ]
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is True
    packet = (paths.prs / "pr-456" / "review-prompt.md").read_text(encoding="utf-8")
    assert "Non-required/informational check(s) currently failing" in packet
    assert "Codecov" in packet


def test_review_ci_status_section_skipped_non_required_check_not_listed_as_failing(
    tmp_path: Path,
) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithChecks(
        checks=[
            {"name": "Tests passed", "state": "SUCCESS"},
            {"name": "Lint & Format", "bucket": "pass"},
            {"name": "Pre-commit", "state": "SUCCESS"},
            {"name": "Optional Job", "state": "SKIPPED"},
        ]
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is True
    packet = (paths.prs / "pr-456" / "review-prompt.md").read_text(encoding="utf-8")
    assert "Non-required/informational check(s) currently failing" not in packet
    assert "Non-required/informational check(s) cancelled" not in packet
    assert "Optional Job" not in packet


def test_review_ci_status_section_neutral_non_required_check_not_listed_as_failing(
    tmp_path: Path,
) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithChecks(
        checks=[
            {"name": "Tests passed", "state": "SUCCESS"},
            {"name": "Lint & Format", "bucket": "pass"},
            {"name": "Pre-commit", "state": "SUCCESS"},
            {"name": "Advisory Job", "state": "NEUTRAL"},
        ]
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is True
    packet = (paths.prs / "pr-456" / "review-prompt.md").read_text(encoding="utf-8")
    assert "Non-required/informational check(s) currently failing" not in packet
    assert "Non-required/informational check(s) cancelled" not in packet
    assert "Advisory Job" not in packet


def test_review_ci_status_section_cancelled_non_required_check_worded_distinctly(
    tmp_path: Path,
) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithChecks(
        checks=[
            {"name": "Tests passed", "state": "SUCCESS"},
            {"name": "Lint & Format", "bucket": "pass"},
            {"name": "Pre-commit", "state": "SUCCESS"},
            {"name": "Flaky Job", "state": "CANCELLED"},
        ]
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is True
    packet = (paths.prs / "pr-456" / "review-prompt.md").read_text(encoding="utf-8")
    assert "Non-required/informational check(s) currently failing" not in packet
    assert "Non-required/informational check(s) cancelled" in packet
    assert "Flaky Job" in packet


def test_review_ci_failure_with_annotations_populates_required_changes(tmp_path: Path) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithChecksAndAnnotations(
        checks=[
            {"name": "Tests passed", "state": "FAILURE", "databaseId": 9001},
            {"name": "Lint & Format", "bucket": "pass"},
            {"name": "Pre-commit", "state": "SUCCESS"},
        ],
        annotations_by_check_run_id={
            9001: [
                {
                    "path": "src/charlie_work/workflow.py",
                    "start_line": 7296,
                    "message": "F821 undefined name 'checks'",
                    "annotation_level": "failure",
                },
            ],
        },
    )
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is True
    decision_path = paths.prs / "pr-456" / "review-decision.json"
    decision = json.loads(decision_path.read_text(encoding="utf-8"))
    assert decision["required_changes"] == [
        "Tests passed: src/charlie_work/workflow.py:7296 — F821 undefined name 'checks'",
    ]

    rework_prompt = paths.prs / "pr-456" / "rework-prompt.md"
    prompt_text = rework_prompt.read_text(encoding="utf-8")
    assert "## Required changes" in prompt_text
    assert "src/charlie_work/workflow.py:7296" in prompt_text
    assert "F821 undefined name 'checks'" in prompt_text
    assert "Tests passed" in prompt_text


def test_review_ci_failure_without_annotations_degrades_without_fabricating(
    tmp_path: Path,
) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithChecksAndAnnotations(
        checks=[
            {"name": "Tests passed", "state": "FAILURE", "databaseId": 9002},
            {"name": "Lint & Format", "bucket": "pass"},
            {"name": "Pre-commit", "state": "SUCCESS"},
        ],
        annotations_by_check_run_id={},
    )
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is True
    decision_path = paths.prs / "pr-456" / "review-decision.json"
    decision = json.loads(decision_path.read_text(encoding="utf-8"))
    assert decision["required_changes"] == ["CI failed on Tests passed; push a fix"]
    assert decision["findings_channel"] == "derived"
    assert decision["summary"] == "CI failed on Tests passed; push a fix"

    rework_prompt = paths.prs / "pr-456" / "rework-prompt.md"
    prompt_text = rework_prompt.read_text(encoding="utf-8")
    assert "CI failed on Tests passed; push a fix" in prompt_text
    assert "## Required changes" in prompt_text


def test_review_ci_failure_without_annotations_but_with_link_uses_link_fallback(
    tmp_path: Path,
) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithChecksAndAnnotations(
        checks=[
            {
                "name": "Tests passed",
                "state": "FAILURE",
                "databaseId": 9003,
                "link": "https://github.com/o/r/actions/runs/1/jobs/9003",
            },
            {"name": "Lint & Format", "bucket": "pass"},
            {"name": "Pre-commit", "state": "SUCCESS"},
        ],
        annotations_by_check_run_id={},
    )
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is True
    decision_path = paths.prs / "pr-456" / "review-decision.json"
    decision = json.loads(decision_path.read_text(encoding="utf-8"))
    assert decision["required_changes"] == [
        "Tests passed: no per-line annotations available from GitHub; "
        "inspect the failing run at https://github.com/o/r/actions/runs/1/jobs/9003",
    ]

    rework_prompt = paths.prs / "pr-456" / "rework-prompt.md"
    prompt_text = rework_prompt.read_text(encoding="utf-8")
    assert "## Required changes" in prompt_text
    assert "https://github.com/o/r/actions/runs/1/jobs/9003" in prompt_text

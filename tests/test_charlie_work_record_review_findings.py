from __future__ import annotations

import json
from pathlib import Path
from _fakes_github import FakeGitHub
from _review_fixtures import _load_external_fixture
from charlie_work.config import OrchestratorConfig
from charlie_work.rescue_review import LEGACY_VACUOUS_SUMMARY
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state
from charlie_work.verdict_parsing import (
    REVIEW_SESSION_FAILED_HEADING,
    REVIEW_SESSION_SUMMARY_HEADING,
)
from charlie_work.workflow import OrchestratorApp
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401


def test_record_review_request_changes_rejects_empty_summary(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.record_review(
        456, "request_changes", summary="", verdict_provenance="fresh_llm_review"
    )

    assert result.ok is False
    assert "--summary or --summary-file is required" in result.message
    assert load_state(paths.state_file).get("prs", {}).get("456") is None
    assert (123, "agent:needs-rework") not in fake_gh.labels_added
    rework_prompt = paths.prs / "pr-456" / "rework-prompt.md"
    assert not rework_prompt.exists()


def test_record_review_blocked_rejects_empty_summary(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.record_review(456, "blocked", summary="", verdict_provenance="fresh_llm_review")

    assert result.ok is False
    assert "--summary or --summary-file is required" in result.message
    assert load_state(paths.state_file).get("prs", {}).get("456") is None
    assert (123, "agent:blocked") not in fake_gh.labels_added


def test_record_review_request_changes_rejects_whitespace_only_summary(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.record_review(
        456, "request_changes", summary="   \n\t  ", verdict_provenance="fresh_llm_review"
    )

    assert result.ok is False
    assert "--summary or --summary-file is required" in result.message


def test_record_review_approved_allows_empty_summary(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.record_review(456, "approved", summary="", verdict_provenance="fresh_llm_review")

    assert result.ok is True
    assert result.message == "review recorded (head from live)"
    assert load_state(paths.state_file)["prs"]["456"]["status"] == "approved"


def test_record_review_decision_payload_includes_required_changes(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.record_review(456, "approved", summary="lgtm", verdict_provenance="fresh_llm_review")

    decision_path = paths.prs / "pr-456" / "review-decision.json"
    decision = json.loads(decision_path.read_text(encoding="utf-8"))
    assert "required_changes" in decision
    assert decision["required_changes"] == []
    assert "findings_channel" not in decision

    app.record_review(
        456, "request_changes", summary="fix A", verdict_provenance="fresh_llm_review"
    )

    decision = json.loads(decision_path.read_text(encoding="utf-8"))
    assert "required_changes" in decision
    assert decision["required_changes"] == ["fix A"]
    assert decision["findings_channel"] == "derived"


def test_record_review_derives_required_changes_from_summary(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    prose = "The null check in parse() is missing, causing a crash on empty input."
    result = app.record_review(
        456,
        "request_changes",
        summary=prose,
        required_changes=None,
        verdict_provenance="fresh_llm_review",
    )

    assert result.ok is True
    decision = json.loads(
        (paths.prs / "pr-456" / "review-decision.json").read_text(encoding="utf-8")
    )
    assert decision["required_changes"] == [prose]
    assert decision["findings_channel"] == "derived"
    assert decision["summary"] == prose


def test_record_review_persists_vacuous_marker_when_nothing_derivable(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.record_review(
        456,
        "request_changes",
        summary=LEGACY_VACUOUS_SUMMARY,
        required_changes=None,
        verdict_provenance="fresh_llm_review",
    )

    assert result.ok is True
    decision = json.loads(
        (paths.prs / "pr-456" / "review-decision.json").read_text(encoding="utf-8")
    )
    assert decision["required_changes"] == []
    assert decision["findings_channel"] == "vacuous"

    state = load_state(paths.state_file)
    kinds = [
        event["kind"] for event in state["events"] if event["payload"].get("pr_number") == 456
    ]
    assert "required_changes_vacuous" in kinds
    assert "record_review" in kinds


def test_record_review_positive_control_legacy_vacuous_summary(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.record_review(
        456,
        "request_changes",
        summary=LEGACY_VACUOUS_SUMMARY,
        required_changes=None,
        verdict_provenance="fresh_llm_review",
    )

    assert result.ok is True
    decision = json.loads(
        (paths.prs / "pr-456" / "review-decision.json").read_text(encoding="utf-8")
    )
    assert decision["findings_channel"] == "vacuous"
    assert decision["required_changes"] == []


def test_record_review_blocked_also_derives_required_changes(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.record_review(
        456,
        "blocked",
        summary="Security review flagged an unauthenticated endpoint.",
        verdict_provenance="fresh_llm_review",
    )

    assert result.ok is True
    decision = json.loads(
        (paths.prs / "pr-456" / "review-decision.json").read_text(encoding="utf-8")
    )
    assert decision["findings_channel"] == "derived"
    assert decision["required_changes"] == ["Security review flagged an unauthenticated endpoint."]


def test_record_review_folds_external_findings_into_required_changes(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.pr_external_issue_comments[456] = _load_external_fixture("issue_comments")
    fake_gh.pr_external_reviews[456] = _load_external_fixture("reviews")
    fake_gh.pr_external_review_comments[456] = _load_external_fixture("review_comments")
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.record_review(
        456,
        "request_changes",
        summary="The retry wrapper swallows the exception type (Fixes #649).",
        required_changes=["add a regression test"],
        verdict_provenance="fresh_llm_review",
    )

    assert result.ok is True
    decision = json.loads(
        (paths.prs / "pr-456" / "review-decision.json").read_text(encoding="utf-8")
    )
    assert "findings_channel" not in decision
    assert decision["summary"] == "The retry wrapper swallows the exception type (Fixes #649)."
    assert decision["required_changes"] == ["add a regression test"]
    external = decision["external_findings"]
    assert any("interactive PR list" in item for item in external)
    assert any("https://github.com/cli/cli/pull/14076" in item for item in external)
    assert any("whole test" in item for item in external)
    assert not any("v0.83.5" in item for item in external)
    assert not any("git.Client wrapper" in item for item in external)


def test_record_review_external_findings_override_vacuous_summary(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.pr_external_issue_comments[456] = _load_external_fixture("issue_comments")
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.record_review(
        456,
        "request_changes",
        summary=LEGACY_VACUOUS_SUMMARY,
        required_changes=None,
        verdict_provenance="fresh_llm_review",
    )

    assert result.ok is True
    decision = json.loads(
        (paths.prs / "pr-456" / "review-decision.json").read_text(encoding="utf-8")
    )
    assert decision["findings_channel"] == "external"
    expected_body = _load_external_fixture("issue_comments")[0]["body"].strip()
    assert decision["required_changes"] == [expected_body]


def test_record_review_external_findings_scoped_to_previous_round(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    pr_dir = paths.prs / "pr-456"
    pr_dir.mkdir(parents=True, exist_ok=True)

    fake_gh.pr_external_issue_comments[456] = [
        {
            "body": "The retry wrapper swallows the exception type.",
            "user": {"login": "a-real-human", "type": "User"},
            "created_at": "2026-01-01T00:00:00Z",
        }
    ]
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    result1 = app.record_review(
        456,
        "request_changes",
        summary="internal summary round 1",
        required_changes=["fix the internal thing"],
        verdict_provenance="fresh_llm_review",
    )
    assert result1.ok is True
    decision1 = json.loads((pr_dir / "review-decision.json").read_text(encoding="utf-8"))
    assert decision1["required_changes"] == ["fix the internal thing"]
    external1 = decision1["external_findings"]
    assert any("retry wrapper" in item for item in external1)
    reviewed_at_round1 = decision1["reviewed_at"]
    assert reviewed_at_round1

    fake_gh.pr_external_issue_comments[456] = [
        {
            "body": "The retry wrapper swallows the exception type.",
            "user": {"login": "a-real-human", "type": "User"},
            "created_at": "2026-01-01T00:00:00Z",
        },
        {
            "body": "Also missing: a regression test for the timeout path.",
            "user": {"login": "a-real-human", "type": "User"},
            "created_at": "2099-01-01T00:00:00Z",
        },
    ]
    result2 = app.record_review(
        456,
        "request_changes",
        summary="internal summary round 2",
        required_changes=["fix the internal thing, round 2"],
        verdict_provenance="fresh_llm_review",
    )
    assert result2.ok is True
    decision2 = json.loads((pr_dir / "review-decision.json").read_text(encoding="utf-8"))
    assert decision2["required_changes"] == ["fix the internal thing, round 2"]
    external2 = decision2["external_findings"]

    assert any("regression test for the timeout path" in item for item in external2)
    assert not any("retry wrapper" in item for item in external2)


def test_record_review_derived_with_external_findings_preserves_both(
    tmp_path: Path,
) -> None:
    from charlie_work.workflow import _render_required_changes_section

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    prose = (
        "The retry wrapper swallows the exception type. Callers cannot "
        "distinguish a transient failure from a permanent one, so every "
        "retry loop masks real bugs."
    )
    fake_gh.pr_external_issue_comments[456] = [
        {
            "body": "The migration needs a rollback path before this can land.",
            "user": {"login": "a-real-human", "type": "User"},
            "created_at": "2099-01-01T00:00:00Z",
        }
    ]
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.record_review(
        456,
        "request_changes",
        summary=prose,
        required_changes=None,
        verdict_provenance="fresh_llm_review",
    )

    assert result.ok is True
    decision = json.loads(
        (paths.prs / "pr-456" / "review-decision.json").read_text(encoding="utf-8")
    )
    assert decision["findings_channel"] == "derived"
    assert decision["required_changes"] == [prose]
    assert decision["external_findings"] == [
        "The migration needs a rollback path before this can land."
    ]

    section = _render_required_changes_section(decision)
    assert prose in section
    assert f"- {prose}" not in section
    assert "did not record a structured findings list" in section
    assert "## Findings posted on the PR itself" in section
    assert "- The migration needs a rollback path before this can land." in section


def test_record_review_does_not_ingest_an_unstamped_crash_summary(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    crash_body = (
        f"{REVIEW_SESSION_SUMMARY_HEADING}\n\n"
        "The automated reviewer ran for 4 turns (2 tool calls) but did not "
        "produce a structured verdict.\n"
    )
    fake_gh.pr_external_issue_comments[456] = [
        {
            "body": crash_body,
            "user": {"login": "operator", "type": "User"},
            "created_at": "2026-08-09T12:00:00Z",
        },
        {
            "body": "The migration script drops the index without a guard.",
            "user": {"login": "a-real-human", "type": "User"},
            "created_at": "2026-08-09T12:05:00Z",
        },
    ]
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.record_review(
        456,
        "request_changes",
        summary="internal summary",
        required_changes=["keep me"],
        verdict_provenance="fresh_llm_review",
    )

    assert result.ok is True
    decision = json.loads(
        (paths.prs / "pr-456" / "review-decision.json").read_text(encoding="utf-8")
    )
    external = decision.get("external_findings", [])
    assert not any(REVIEW_SESSION_SUMMARY_HEADING in item for item in external), (
        "the crash summary must not be ingested as an external finding"
    )
    assert any("migration script drops the index" in item for item in external), (
        "the genuine human finding must still be ingested"
    )


def test_record_review_does_not_ingest_a_synthetic_launch_failed_crash_summary(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    crash_body = (
        f"{REVIEW_SESSION_FAILED_HEADING}\n\n"
        "The automated reviewer exited before running a single turn, so no "
        "review was performed.\n"
    )
    fake_gh.pr_external_issue_comments[456] = [
        {
            "body": crash_body,
            "user": {"login": "operator", "type": "User"},
            "created_at": "2026-08-09T12:00:00Z",
        }
    ]
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.record_review(
        456,
        "request_changes",
        summary="internal summary",
        required_changes=["keep me"],
        verdict_provenance="fresh_llm_review",
    )

    assert result.ok is True
    decision = json.loads(
        (paths.prs / "pr-456" / "review-decision.json").read_text(encoding="utf-8")
    )
    assert decision.get("external_findings", []) == []


def test_record_review_dedups_identical_bodies_within_a_round(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    duplicated_body = "The migration script drops the index without a guard."
    fake_gh.pr_external_issue_comments[456] = [
        {
            "body": duplicated_body,
            "user": {"login": "a-real-human", "type": "User"},
            "created_at": "2026-08-09T12:00:00Z",
        }
    ]
    fake_gh.pr_external_reviews[456] = [
        {
            "body": duplicated_body,
            "user": {"login": "a-real-human", "type": "User"},
            "submitted_at": "2026-08-09T12:01:00Z",
        }
    ]
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.record_review(
        456,
        "request_changes",
        summary="internal summary",
        required_changes=["keep me"],
        verdict_provenance="fresh_llm_review",
    )

    assert result.ok is True
    decision = json.loads(
        (paths.prs / "pr-456" / "review-decision.json").read_text(encoding="utf-8")
    )
    external = decision.get("external_findings", [])
    assert external.count(duplicated_body) == 1, (
        f"expected the duplicated body collapsed to one entry, found: {external}"
    )


def test_record_review_dedup_does_not_over_merge_similar_but_distinct_findings(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    finding_a = "The retry wrapper swallows the exception type in the fetch path."
    finding_b = "The retry wrapper swallows the exception type in the push path."
    fake_gh.pr_external_issue_comments[456] = [
        {
            "body": finding_a,
            "user": {"login": "a-real-human", "type": "User"},
            "created_at": "2026-08-09T12:00:00Z",
        },
        {
            "body": finding_b,
            "user": {"login": "a-real-human", "type": "User"},
            "created_at": "2026-08-09T12:01:00Z",
        },
    ]
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.record_review(
        456,
        "request_changes",
        summary="internal summary",
        required_changes=["keep me"],
        verdict_provenance="fresh_llm_review",
    )

    assert result.ok is True
    decision = json.loads(
        (paths.prs / "pr-456" / "review-decision.json").read_text(encoding="utf-8")
    )
    external = decision.get("external_findings", [])
    assert finding_a in external
    assert finding_b in external
    assert len(external) == 2, f"two distinct findings must not be merged into one: {external}"


def test_record_review_never_rejects_for_empty_required_changes(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    vacuous_result = app.record_review(
        456,
        "request_changes",
        summary=LEGACY_VACUOUS_SUMMARY,
        required_changes=None,
        verdict_provenance="fresh_llm_review",
    )
    assert vacuous_result.ok is True

    fake_gh.pr_head_shas[456] = "sha-2"
    derivable_result = app.record_review(
        456,
        "request_changes",
        summary="Real finding here.",
        required_changes=None,
        verdict_provenance="fresh_llm_review",
    )
    assert derivable_result.ok is True

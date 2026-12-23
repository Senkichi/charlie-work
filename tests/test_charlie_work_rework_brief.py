from __future__ import annotations

import json
from pathlib import Path
from _fakes_github import FakeGitHub
from _rework_dispatch_fixtures import (
    _normalize_ws,
)
from charlie_work.config import OrchestratorConfig
from charlie_work.paths import runtime_paths
from charlie_work.workflow import OrchestratorApp


def test_rework_brief_contains_required_changes_from_verdict(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    findings = ["add null check in parse()", "update tests for edge case"]
    app.record_review(
        456,
        "request_changes",
        summary="fix A",
        required_changes=findings,
        verdict_provenance="fresh_llm_review",
    )

    brief = (paths.prs / "pr-456" / "rework-prompt.md").read_text(encoding="utf-8")
    for finding in findings:
        assert finding in brief, f"finding missing from brief: {finding!r}"
    assert "fix A" in brief
    assert "## Required changes" in brief


def test_rework_brief_states_orchestrator_closing_reference_once(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.record_review(
        456,
        "request_changes",
        summary="Add the missing issue link.",
        required_changes=["Update the pull request description to include Closes #123."],
        verdict_provenance="fresh_llm_review",
    )

    brief = (paths.prs / "pr-456" / "rework-prompt.md").read_text(encoding="utf-8")
    assert "## Required closing reference" in brief
    assert "\nCloses #123\n" in brief
    assert brief.count("Closes #123") == 1
    assert "include Closes issue 123" in brief


def test_rework_brief_and_verdict_comment_defang_other_issue_closing_keyword(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.record_review(
        456,
        "request_changes",
        summary="The text Fixes #999 is only a quoted example, not a linkage instruction.",
        required_changes=["Keep the quoted example Fixes #999 out of the pull request body."],
        verdict_provenance="fresh_llm_review",
    )

    brief = (paths.prs / "pr-456" / "rework-prompt.md").read_text(encoding="utf-8")
    assert "Fixes issue 999" in brief
    assert "Fixes #999" not in brief

    assert fake_gh.pr_comments_posted
    posted = "\n".join(body for _number, body in fake_gh.pr_comments_posted)
    assert "Fixes issue 999" in posted
    assert "Fixes #999" not in posted


def test_rework_brief_keeps_both_dispatch_note_and_findings(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_dir = paths.prs / "pr-456"
    pr_dir.mkdir(parents=True, exist_ok=True)
    (pr_dir / "review-decision.json").write_text(
        json.dumps(
            {
                "decision": "request_changes",
                "summary": "round-1 summary",
                "required_changes": ["fix the off-by-one", "add a regression test"],
            }
        ),
        encoding="utf-8",
    )
    pr = {
        "number": 456,
        "title": "Fix #123: search",
        "url": "https://example.test/pull/456",
        "headRefName": "agent/issue-123-fix-search",
    }
    operational_note = (
        "The previous rework cycle produced no actual content change. Push the real fix."
    )
    app._write_rework_prompt(pr, 123, operational_note)

    brief = (pr_dir / "rework-prompt.md").read_text(encoding="utf-8")
    assert "no actual content change" in brief
    assert "fix the off-by-one" in brief
    assert "add a regression test" in brief
    assert (pr_dir / "rework-dispatch-note.txt").read_text(encoding="utf-8") == operational_note


def test_rework_brief_omits_required_changes_for_approved_verdict(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_dir = paths.prs / "pr-456"
    pr_dir.mkdir(parents=True, exist_ok=True)
    (pr_dir / "review-decision.json").write_text(
        json.dumps(
            {
                "decision": "approved",
                "summary": "lgtm",
                "required_changes": ["add a docstring", "rename foo to bar"],
            }
        ),
        encoding="utf-8",
    )
    pr = {
        "number": 456,
        "title": "Fix #123: search",
        "url": "https://example.test/pull/456",
        "headRefName": "agent/issue-123-fix-search",
    }
    operational_note = (
        "The PR branch has a merge conflict. Merge the base branch and resolve. "
        "The code changes are already approved; do not re-litigate the review."
    )
    app._write_rework_prompt(pr, 123, operational_note)

    brief = (pr_dir / "rework-prompt.md").read_text(encoding="utf-8")
    assert "do not re-litigate" in brief
    assert "merge conflict" in brief
    assert "## Required changes" not in brief
    assert "before this PR can be approved" not in brief
    assert "add a docstring" not in brief
    assert "rename foo to bar" not in brief


def test_rework_brief_falls_back_to_summary_when_required_changes_empty(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    reviewer_summary = (
        "BLOCKER - does not fix #649. The pin is a no-op over uv's resolver; "
        "the underlying version conflict is still unresolved."
    )
    app.record_review(
        456,
        "request_changes",
        summary=reviewer_summary,
        required_changes=[],
        verdict_provenance="fresh_llm_review",
    )

    brief = (paths.prs / "pr-456" / "rework-prompt.md").read_text(encoding="utf-8")
    assert "## Required changes" in brief
    assert "does not fix issue 649" in brief, "reviewer summary missing from brief"
    assert "does not fix #649" not in brief, "live closing keyword leaked into brief"


def test_rework_brief_orders_findings_before_demoted_base_merge_bullet(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_dir = paths.prs / "pr-456"
    pr_dir.mkdir(parents=True, exist_ok=True)
    (pr_dir / "review-decision.json").write_text(
        json.dumps(
            {
                "decision": "request_changes",
                "summary": "round-1 summary",
                "required_changes": ["fix the off-by-one", "add a regression test"],
            }
        ),
        encoding="utf-8",
    )
    pr = {
        "number": 456,
        "title": "Fix #123: search",
        "url": "https://example.test/pull/456",
        "headRefName": "agent/issue-123-fix-search",
    }
    app._write_rework_prompt(pr, 123, "")

    brief = (pr_dir / "rework-prompt.md").read_text(encoding="utf-8")
    assert brief.index("fix the off-by-one") < brief.index("## Required behavior")

    behavior = brief.split("## Required behavior", 1)[1].split("\n## ", 1)[0]
    bullets = [_normalize_ws(b) for b in behavior.split("\n- ") if b.strip()]
    findings_bullet_idx = next(i for i, b in enumerate(bullets) if "the review above" in b)
    merge_bullet_idx = next(i for i, b in enumerate(bullets) if "merge the PR's base branch" in b)

    assert findings_bullet_idx == 0
    assert findings_bullet_idx < merge_bullet_idx

    norm_behavior = _normalize_ws(behavior)
    assert "If your branch is behind its base or the PR shows a merge conflict" in norm_behavior
    assert "First, merge the PR's base branch" not in norm_behavior


def test_rework_brief_omits_unconditional_address_findings_sentence_without_findings(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_dir = paths.prs / "pr-456"
    pr_dir.mkdir(parents=True, exist_ok=True)
    (pr_dir / "review-decision.json").write_text(
        json.dumps({"decision": "approved", "summary": "lgtm"}),
        encoding="utf-8",
    )
    pr = {
        "number": 456,
        "title": "Fix #123: search",
        "url": "https://example.test/pull/456",
        "headRefName": "agent/issue-123-fix-search",
    }
    operational_note = (
        "The PR branch has a merge conflict. Merge the base branch and resolve. "
        "The code changes are already approved; do not re-litigate the review."
    )
    app._write_rework_prompt(pr, 123, operational_note)

    brief = (pr_dir / "rework-prompt.md").read_text(encoding="utf-8")
    norm_brief = _normalize_ws(brief)
    assert "## Required changes" not in brief
    assert "Address every Critical and Important finding directly" not in norm_brief
    assert "If your branch is behind its base or the PR shows a merge conflict" in norm_brief

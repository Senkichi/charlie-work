"""Closing-reference rendering for rework briefs (issue #3442)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from charlie_work import rework_prompts
from charlie_work.config import OrchestratorConfig
from charlie_work.rework_closing_reference import append_required_closing_reference


def test_rework_prompts_consumes_domain_implementation() -> None:
    assert rework_prompts.append_required_closing_reference is append_required_closing_reference


def test_render_rework_prompt_delegates_closing_reference_rendering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []

    def fake_append(required_changes_section: str, issue_number: int | None, pr: object) -> str:
        calls.append((required_changes_section, issue_number, pr))
        return f"{required_changes_section}\n\nDELEGATED-CLOSING-REFERENCE\n"

    monkeypatch.setattr(rework_prompts, "append_required_closing_reference", fake_append)
    config = OrchestratorConfig()
    state_file = tmp_path / "state.json"
    pr_dir = tmp_path / "prs" / "pr-456"
    pr_dir.mkdir(parents=True)
    (pr_dir / "review-decision.json").write_text(
        json.dumps({"decision": "request_changes", "required_changes": ["fix the bug"]}),
        encoding="utf-8",
    )
    pr = {
        "number": 456,
        "title": "Fake PR title",
        "url": "https://example.test/pull/456",
        "headRefName": "agent/issue-123-fake",
    }

    rendered = rework_prompts._render_rework_prompt(
        state_file, pr, 123, "A dispatch note.", config
    )

    assert "DELEGATED-CLOSING-REFERENCE" in rendered
    assert len(calls) == 1
    section, issue_number, seen_pr = calls[0]
    assert "fix the bug" in section
    assert issue_number == 123
    assert seen_pr is pr


def test_append_required_closing_reference_appends_exact_reference_once() -> None:
    rendered = append_required_closing_reference(
        "## Required changes\n\n- Update the pull request body.\n",
        123,
        {},
    )

    assert rendered == (
        "## Required changes\n"
        "\n"
        "- Update the pull request body.\n"
        "\n"
        "## Required closing reference\n"
        "\n"
        "The pull request description must contain this exact "
        "GitHub-recognized closing reference line:\n"
        "\n"
        "```text\n"
        "Closes #123\n"
        "```\n"
    )
    assert rendered.count("Closes #123") == 1


@pytest.mark.parametrize(
    ("issue_number", "pr"),
    [(None, {}), (123, {"local": True})],
)
def test_append_required_closing_reference_is_omitted_without_github_pr_issue(
    issue_number: int | None, pr: dict[str, object]
) -> None:
    section = "## Required changes\n\n- Update the pull request body.\n"

    assert append_required_closing_reference(section, issue_number, pr) == section

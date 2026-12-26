from __future__ import annotations

from pathlib import Path

import pytest

from _prompt_render_contract_fixtures import REVIEW_MD_SUPPLIED_KEYS
from charlie_work.prompts import PromptTemplateError, render_prompt


def _write(directory: Path, name: str, text: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(text, encoding="utf-8")
    return path


def test_orphaned_placeholder_raises(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "review.md",
        "# Review PR #$pr_number\n\nRecord one decision:\n\n"
        "```powershell\n$decision_command\n```\n",
    )

    with pytest.raises(PromptTemplateError) as excinfo:
        render_prompt("review.md", {"pr_number": 42}, search_dirs=(tmp_path,))

    assert excinfo.value.missing == ("decision_command",)
    assert "review.md" in str(excinfo.value)


def test_every_orphaned_placeholder_is_reported(tmp_path: Path) -> None:
    _write(tmp_path, "review.md", "$pr_number $decision_command $checks_json_path\n")

    with pytest.raises(PromptTemplateError) as excinfo:
        render_prompt("review.md", {"pr_number": 42}, search_dirs=(tmp_path,))

    assert excinfo.value.missing == ("checks_json_path", "decision_command")


def test_dollar_sign_in_a_value_never_trips_the_guard(tmp_path: Path) -> None:
    _write(tmp_path, "worker.md", "# Issue #$issue_number\n\n$issue_body\n")

    rendered = render_prompt(
        "worker.md",
        {
            "issue_number": 7,
            "issue_body": "Set $decision_command and $PATH, then run `echo $HOME`.",
        },
        search_dirs=(tmp_path,),
    )

    assert "$decision_command" in rendered
    assert "$PATH" in rendered
    assert "$HOME" in rendered


def test_strict_false_preserves_legacy_lenient_rendering(tmp_path: Path) -> None:
    _write(tmp_path, "review.md", "PR #$pr_number\n$decision_command\n")

    rendered = render_prompt("review.md", {"pr_number": 42}, search_dirs=(tmp_path,), strict=False)

    assert "PR #42" in rendered
    assert "$decision_command" in rendered


def test_supplied_placeholders_render_normally(tmp_path: Path) -> None:
    _write(tmp_path, "review.md", "PR #$pr_number by $author\n")

    rendered = render_prompt(
        "review.md", {"pr_number": 42, "author": "octocat"}, search_dirs=(tmp_path,)
    )

    assert rendered.strip() == "PR #42 by octocat"


def test_stale_placeholder_inside_a_referenced_section_raises(tmp_path: Path) -> None:
    _write(tmp_path / "worker_sections", "scope_contract.md", "Scope for $branch_name.\n")
    _write(tmp_path, "worker.md", "# Work\n\n$section_scope_contract\n")

    with pytest.raises(PromptTemplateError) as excinfo:
        render_prompt("worker.md", {}, search_dirs=(tmp_path,))

    assert excinfo.value.missing == ("branch_name",)


def test_stale_placeholder_in_an_unreferenced_section_is_ignored(tmp_path: Path) -> None:
    _write(tmp_path / "worker_sections", "unused.md", "Needs $long_gone_variable.\n")
    _write(tmp_path, "worker.md", "# Work on #$issue_number\n")

    rendered = render_prompt("worker.md", {"issue_number": 7}, search_dirs=(tmp_path,))

    assert "# Work on #7" in rendered


def test_packaged_review_template_is_satisfied_by_its_call_site() -> None:
    values = {key: f"<{key}>" for key in REVIEW_MD_SUPPLIED_KEYS}
    values["pr_number"] = 1

    rendered = render_prompt("review.md", values)

    assert "PR #1" in rendered

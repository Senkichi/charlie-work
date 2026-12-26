from __future__ import annotations

import subprocess
from pathlib import Path

from charlie_work.cross_repo_gate import cross_repo_gate


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _init_git_repo_with_var_gitignore(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    (repo / ".gitignore").write_text(".var/\n", encoding="utf-8")


_1460_AUTHORITY_PATH = "llibrary/docs/plans/2026-08-24-god-object-mitigation-DECISION.md"
_1460_ARTIFACT_PATH = ".var/attachment-contracts/advisories.jsonl"


def _1460_shaped_body() -> str:
    return (
        "Part of #1458 (pilot tracking). Authority:\n"
        f"{_1460_AUTHORITY_PATH} section 4 rows 5-6.\n\n"
        "When the PreToolUse advisory fires mid-session (advisories are "
        f"logged to {_1460_ARTIFACT_PATH}), the worker should take the "
        "redirect rather than bumping the baseline.\n"
    )


def test_1460_shaped_body_abstains_with_both_candidates_neutral(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo_with_var_gitignore(repo)

    result = cross_repo_gate(_1460_shaped_body(), repo)

    assert result.passed is True
    assert result.referenced_paths == ()
    assert result.missing_paths == ()
    assert set(result.neutral_paths) == {_1460_AUTHORITY_PATH, _1460_ARTIFACT_PATH}
    assert "abstaining" in result.reason


def test_authority_citation_alone_still_abstains_with_narrowed_markers(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo_with_var_gitignore(repo)
    evidence_path = "docs/decisions/x.md"
    body = f"Authority: `{evidence_path}` section 2"

    result = cross_repo_gate(body, repo)

    assert result.passed is True
    assert result.referenced_paths == ()
    assert result.missing_paths == ()
    assert result.neutral_paths == (evidence_path,)
    assert "abstaining" in result.reason


def test_1452_original_shape_no_evidence_marker_still_escalates(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo_with_var_gitignore(repo)
    foreign_paths = (
        "job_finder/web/ats_prober.py",
        "job_finder/web/careers_crawler/_cohort_legitimacy.py",
        "job_finder/db/_assessment_writer.py",
        "job_finder/db/_jobs.py",
        "job_finder/web/scheduler/_jobs.py",
        "job_finder/web/scheduler/_runner.py",
    )
    body = (
        "None of the files are missing. All flagged paths exist under real directories:\n"
        + "\n".join(f"- `{p}`" for p in foreign_paths)
    )

    result = cross_repo_gate(body, repo)

    assert result.passed is True
    assert set(result.referenced_paths) == set(foreign_paths)
    assert set(result.missing_paths) == set(foreign_paths)
    assert result.neutral_paths == ()
    assert "abstaining" in result.reason


def test_plain_absent_path_body_still_escalates(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo_with_var_gitignore(repo)
    (repo / "src").mkdir()
    body = "The bug is in `src/foo.py` and the regression test is `tests/test_foo.py`."

    result = cross_repo_gate(body, repo)

    assert result.passed is True
    assert set(result.referenced_paths) == {"src/foo.py", "tests/test_foo.py"}
    assert result.neutral_paths == ()
    assert "abstaining" in result.reason


def test_see_and_line_pinpoint_citation_still_escalates(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo_with_var_gitignore(repo)
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    body = (
        "See `src/charlie_work/nonexistent_module.py` line 42 for the bug; "
        "also `tests/test_nonexistent.py` line 7"
    )

    result = cross_repo_gate(body, repo)

    assert result.passed is True
    assert set(result.referenced_paths) == {
        "src/charlie_work/nonexistent_module.py",
        "tests/test_nonexistent.py",
    }
    assert set(result.missing_paths) == {
        "src/charlie_work/nonexistent_module.py",
        "tests/test_nonexistent.py",
    }
    assert result.neutral_paths == ()
    assert "abstaining" in result.reason


def test_mixed_evidence_and_plain_absent_paths_still_escalates(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo_with_var_gitignore(repo)
    (repo / "src").mkdir()
    evidence_path = "llibrary/docs/plans/unrelated-design-note.md"
    plain_path = "src/foo.py"
    body = f"Authority: {evidence_path} section 2.\n\nThe actual bug is in `{plain_path}`.\n"

    result = cross_repo_gate(body, repo)

    assert result.passed is True
    assert result.referenced_paths == (plain_path,)
    assert result.missing_paths == (plain_path,)
    assert result.neutral_paths == (evidence_path,)
    assert "abstaining" in result.reason


def test_check_ignore_fallback_when_repo_root_is_not_a_git_repo(tmp_path: Path) -> None:
    repo = tmp_path / "no_git_repo"
    repo.mkdir()
    (repo / ".gitignore").write_text(".var/\n", encoding="utf-8")
    body = "The state file is `.var/charlie-work/state.json` and the code is in `src/charlie_work/nonexistent.py`."

    result = cross_repo_gate(body, repo)

    assert result.passed is True
    assert set(result.referenced_paths) == {
        ".var/charlie-work/state.json",
        "src/charlie_work/nonexistent.py",
    }
    assert result.neutral_paths == ()
    assert "abstaining" in result.reason


def test_check_ignore_inside_enclosing_repo_does_not_consult_foreign_rules(
    tmp_path: Path,
) -> None:
    enclosing = tmp_path / "enclosing"
    enclosing.mkdir()
    _git(enclosing, "init")
    (enclosing / ".gitignore").write_text("fixture/\n", encoding="utf-8")
    repo = enclosing / "fixture" / "repo"
    repo.mkdir(parents=True)
    body = "The bug is in `src/foo.py`."

    result = cross_repo_gate(body, repo)

    assert result.passed is True
    assert result.referenced_paths == ("src/foo.py",)
    assert result.missing_paths == ("src/foo.py",)
    assert result.neutral_paths == ()
    assert "abstaining" in result.reason


_1583_PROVENANCE_PATH = (
    "raw/analyses/2026-09-god-object-paydown/charlie-work-priority-candidates.json"
)
_1583_BUDGET_PATH = "charlie-work/.attachment-budgets.json"


def _1583_shaped_body() -> str:
    return (
        "## What happened\n\n"
        "The gate escalated because every referenced path was absent.\n\n"
        "## Provenance\n\n"
        f"- Numbers: {_1583_PROVENANCE_PATH} (live)\n"
        f"- Budgets: {_1583_BUDGET_PATH}\n"
    )


def test_1583_provenance_section_citations_abstain(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo_with_var_gitignore(repo)

    result = cross_repo_gate(_1583_shaped_body(), repo)

    assert result.passed is True
    assert result.referenced_paths == ()
    assert result.missing_paths == ()
    assert set(result.neutral_paths) == {_1583_PROVENANCE_PATH, _1583_BUDGET_PATH}
    assert "abstaining" in result.reason


def test_provenance_section_foreign_path_abstains(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo_with_var_gitignore(repo)
    foreign_path = "llibrary/raw/analyses/2026-09/some-analysis.json"
    body = (
        "## Context\n\n"
        "The decision is documented elsewhere.\n\n"
        "## Provenance\n\n"
        f"- Source: {foreign_path}\n"
    )

    result = cross_repo_gate(body, repo)

    assert result.passed is True
    assert result.referenced_paths == ()
    assert result.missing_paths == ()
    assert result.neutral_paths == (foreign_path,)
    assert "abstaining" in result.reason


def test_changes_section_missing_path_still_escalates(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo_with_var_gitignore(repo)
    (repo / "src").mkdir()
    body = "## Changes\n\nThe fix is in `src/charlie_work/nonexistent.py`.\n"

    result = cross_repo_gate(body, repo)

    assert result.passed is True
    assert result.referenced_paths == ("src/charlie_work/nonexistent.py",)
    assert result.missing_paths == ("src/charlie_work/nonexistent.py",)
    assert result.neutral_paths == ()
    assert "abstaining" in result.reason


def test_references_and_see_also_headings_also_neutral(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo_with_var_gitignore(repo)
    foreign_path = "other-repo/docs/analysis.json"
    for heading in ("References", "Sources", "See Also"):
        body = f"## {heading}\n\n- {foreign_path}\n"
        result = cross_repo_gate(body, repo)
        assert result.passed is True, f"heading {heading!r} should abstain"
        assert result.neutral_paths == (foreign_path,), (
            f"heading {heading!r} should neutralize the candidate"
        )
        assert result.referenced_paths == ()


def test_atx_heading_closing_run_still_counts_as_citation_heading(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo_with_var_gitignore(repo)
    foreign_path = "other-repo/docs/analysis.json"
    body = f"## References ##\n\n- {foreign_path}\n"

    result = cross_repo_gate(body, repo)

    assert result.passed is True
    assert result.neutral_paths == (foreign_path,)
    assert result.referenced_paths == ()


def test_provenance_marker_word_alone_neutralizes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo_with_var_gitignore(repo)
    evidence_path = "llibrary/docs/analyses/note.json"
    body = f"Provenance: {evidence_path}"

    result = cross_repo_gate(body, repo)

    assert result.passed is True
    assert result.referenced_paths == ()
    assert result.missing_paths == ()
    assert result.neutral_paths == (evidence_path,)
    assert "abstaining" in result.reason


def test_origin_git_remote_usage_does_not_neutralize_dispatch_target(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo_with_var_gitignore(repo)
    (repo / "src").mkdir()
    dispatch_target = "src/charlie_work/nonexistent.py"
    body = f"After merging origin/main the bug in `{dispatch_target}` still reproduces."

    result = cross_repo_gate(body, repo)

    assert result.passed is True
    assert result.referenced_paths == (dispatch_target,)
    assert result.missing_paths == (dispatch_target,)
    assert result.neutral_paths == ()
    assert "abstaining" in result.reason


def test_non_citation_heading_does_not_neutralize(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo_with_var_gitignore(repo)
    (repo / "src").mkdir()
    body = "## Details\n\nThe bug is in `src/charlie_work/nonexistent.py`.\n"

    result = cross_repo_gate(body, repo)

    assert result.passed is True
    assert result.referenced_paths == ("src/charlie_work/nonexistent.py",)
    assert result.neutral_paths == ()
    assert "abstaining" in result.reason


def test_heading_containing_citation_word_as_substring_does_not_neutralize(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo_with_var_gitignore(repo)
    (repo / "src").mkdir()
    dispatch_target = "src/charlie_work/nonexistent.py"
    body = (
        f"## Code References That Must Change\n\nThe primary fix target is `{dispatch_target}`.\n"
    )

    result = cross_repo_gate(body, repo)

    assert result.passed is True
    assert result.referenced_paths == (dispatch_target,)
    assert result.missing_paths == (dispatch_target,)
    assert result.neutral_paths == ()
    assert "abstaining" in result.reason


def test_fenced_code_block_citation_heading_does_not_neutralize(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo_with_var_gitignore(repo)
    (repo / "src").mkdir()
    dispatch_target = "src/charlie_work/nonexistent.py"
    body = (
        "## Changes\n\n"
        "Reproducer:\n\n"
        "```python\n"
        "# References\n"
        "import foo\n"
        "```\n\n"
        f"The fix is in `{dispatch_target}`.\n"
    )

    result = cross_repo_gate(body, repo)

    assert result.passed is True
    assert result.referenced_paths == (dispatch_target,)
    assert result.missing_paths == (dispatch_target,)
    assert result.neutral_paths == ()
    assert "abstaining" in result.reason


def test_indented_code_block_citation_heading_does_not_neutralize(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo_with_var_gitignore(repo)
    (repo / "src").mkdir()
    dispatch_target = "src/charlie_work/nonexistent.py"
    body = (
        "## Changes\n\n"
        "Reproducer:\n\n"
        "    # References\n"
        "    import foo\n\n"
        f"The fix is in `{dispatch_target}`.\n"
    )

    result = cross_repo_gate(body, repo)

    assert result.passed is True
    assert result.referenced_paths == (dispatch_target,)
    assert result.missing_paths == (dispatch_target,)
    assert result.neutral_paths == ()
    assert "abstaining" in result.reason


def test_tab_indented_citation_heading_does_not_neutralize(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo_with_var_gitignore(repo)
    (repo / "src").mkdir()
    dispatch_target = "src/charlie_work/nonexistent.py"
    body = (
        "## Changes\n\n"
        "Reproducer:\n\n"
        "\t# References\n"
        "\timport foo\n\n"
        f"The fix is in `{dispatch_target}`.\n"
    )

    result = cross_repo_gate(body, repo)

    assert result.passed is True
    assert result.referenced_paths == (dispatch_target,)
    assert result.missing_paths == (dispatch_target,)
    assert result.neutral_paths == ()
    assert "abstaining" in result.reason

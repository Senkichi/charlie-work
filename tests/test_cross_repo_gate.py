from __future__ import annotations

from pathlib import Path

from charlie_work.cross_repo_gate import (
    CrossRepoGateResult,
    cross_repo_gate,
    extract_referenced_paths,
)


def test_no_file_paths_referenced_passes(tmp_path: Path) -> None:
    result = cross_repo_gate("Fix the bug in the search function.", tmp_path)
    assert result.passed
    assert result.referenced_paths == ()
    assert result.missing_paths == ()


def test_referenced_path_exists_in_repo_passes(tmp_path: Path) -> None:
    (tmp_path / "src" / "charlie_work").mkdir(parents=True)
    (tmp_path / "src" / "charlie_work" / "foo.py").write_text("# foo", encoding="utf-8")

    result = cross_repo_gate(
        "The bug is in `src/charlie_work/foo.py` — fix the search function.",
        tmp_path,
    )
    assert result.passed
    assert "src/charlie_work/foo.py" in result.referenced_paths
    assert result.missing_paths == ()


def test_all_referenced_paths_missing_blocks(tmp_path: Path) -> None:
    body = (
        "`suite_coverage.py` is at "
        "`C:/Users/operator/repos/ci_runners/src/ci_fleet/suite_coverage.py`; "
        "there is no `src/charlie_work/suite_coverage.py`."
    )
    result = cross_repo_gate(body, tmp_path)
    assert result.passed
    assert len(result.referenced_paths) >= 1
    assert result.missing_paths == result.referenced_paths
    assert "abstaining" in result.reason


def test_missing_path_found_in_sibling_repo_blocks(tmp_path: Path) -> None:
    this_repo = tmp_path / "charlie-work"
    this_repo.mkdir()
    sibling_repo = tmp_path / "ci_runners"
    (sibling_repo / "src" / "ci_fleet").mkdir(parents=True)
    (sibling_repo / "src" / "ci_fleet" / "suite_coverage.py").write_text(
        "# suite_coverage", encoding="utf-8"
    )
    body = "`suite_coverage.py` is at `src/ci_fleet/suite_coverage.py`."

    result = cross_repo_gate(
        body,
        this_repo,
        {"charlie-work": this_repo, "ci_runners": sibling_repo},
        "charlie-work",
    )
    assert not result.passed
    assert result.found_in_repo == "ci_runners"
    assert "cross_repo_target" in result.reason


def test_mixed_paths_some_exist_passes(tmp_path: Path) -> None:
    (tmp_path / "src" / "charlie_work").mkdir(parents=True)
    (tmp_path / "src" / "charlie_work" / "foo.py").write_text("# foo", encoding="utf-8")

    body = (
        "Fix `src/charlie_work/foo.py` and also check "
        "`src/ci_fleet/suite_coverage.py` for context."
    )
    result = cross_repo_gate(body, tmp_path)
    assert result.passed
    assert "src/charlie_work/foo.py" in result.referenced_paths


def test_absolute_path_inside_repo_passes(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir(parents=True)
    (tmp_path / "src" / "app.py").write_text("# app", encoding="utf-8")

    abs_path = tmp_path / "src" / "app.py"
    body = f"Edit `{abs_path.as_posix()}` to fix the bug."
    result = cross_repo_gate(body, tmp_path)
    assert result.passed


def test_absolute_path_outside_repo_blocks(tmp_path: Path) -> None:
    this_repo = tmp_path / "charlie-work"
    this_repo.mkdir()
    sibling_root = tmp_path / "ci_runners"
    (sibling_root / "src" / "ci_fleet").mkdir(parents=True)
    sibling_file = sibling_root / "src" / "ci_fleet" / "suite_coverage.py"
    sibling_file.write_text("# suite_coverage", encoding="utf-8")

    body = f"The file is at `{sibling_file.as_posix()}`."
    result = cross_repo_gate(body, this_repo)
    assert not result.passed
    assert "positive evidence of a foreign checkout" in result.reason


def test_posix_style_absolute_path_outside_repo_blocks(tmp_path: Path) -> None:
    body = "The bug is in /home/operator/other-repo/foo.py."
    result = cross_repo_gate(body, tmp_path)
    assert result.passed
    assert "abstaining" in result.reason


def test_urls_are_not_treated_as_file_paths(tmp_path: Path) -> None:
    body = "See https://example.com/docs/api.py for reference."
    result = cross_repo_gate(body, tmp_path)
    assert result.passed
    assert result.referenced_paths == ()


def test_bare_filename_without_path_separator_not_extracted(tmp_path: Path) -> None:
    paths = extract_referenced_paths("Run main.py and check foo.py for output.")
    assert paths == []


def test_backtick_quoted_relative_path_extracted() -> None:
    paths = extract_referenced_paths("Edit `src/charlie_work/foo.py` now.")
    assert "src/charlie_work/foo.py" in paths


def test_backtick_quoted_absolute_path_extracted() -> None:
    paths = extract_referenced_paths(
        "The file is at `C:/Users/operator/repos/ci_runners/src/ci_fleet/suite_coverage.py`."
    )
    assert any("suite_coverage.py" in p for p in paths)


def test_paths_are_deduplicated() -> None:
    paths = extract_referenced_paths("Edit `src/foo.py` then check `src/foo.py` again.")
    assert paths.count("src/foo.py") == 1


def test_gate_result_is_frozen() -> None:
    result = CrossRepoGateResult(
        passed=True,
        referenced_paths=(),
        missing_paths=(),
        reason="test",
    )
    try:
        result.passed = False  # type: ignore[misc]
    except AttributeError:
        pass
    else:
        raise AssertionError("CrossRepoGateResult should be frozen")


def test_jc_1688_domain_shaped_table_cell_extracts_nothing_and_passes(
    tmp_path: Path,
) -> None:
    body = (
        "| Pulte Group | type textbox 'Search Jobs' @ pultegroupinc.com/.../default.aspx | **0** |"
    )
    result = cross_repo_gate(body, tmp_path)
    assert result.referenced_paths == ()
    assert result.passed


def test_cw_1062_single_non_repo_shaped_candidate_abstains(tmp_path: Path) -> None:
    body = (
        "Both hits are `self_deploy_failed` on `uv sync` failing to remove "
        "Scripts/charlie.exe (the known #854 condition)."
    )
    paths = extract_referenced_paths(body)
    assert paths == ["Scripts/charlie.exe"]

    result = cross_repo_gate(body, tmp_path)
    assert result.passed
    assert result.referenced_paths == ("Scripts/charlie.exe",)
    assert result.missing_paths == ("Scripts/charlie.exe",)


def test_domain_token_excluded_leaves_real_missing_path_to_escalate(
    tmp_path: Path,
) -> None:
    (tmp_path / "src" / "charlie_work").mkdir(parents=True)

    body = (
        "See pultegroupinc.com/careers/default.aspx for context; the actual "
        "bug is in `src/charlie_work/nonexistent.py`."
    )
    paths = extract_referenced_paths(body)
    assert paths == ["src/charlie_work/nonexistent.py"]

    result = cross_repo_gate(body, tmp_path)
    assert result.passed
    assert result.referenced_paths == ("src/charlie_work/nonexistent.py",)
    assert "abstaining" in result.reason


def test_single_repo_shaped_relative_candidate_still_escalates(tmp_path: Path) -> None:
    (tmp_path / "src" / "charlie_work").mkdir(parents=True)

    body = "The bug is in `src/charlie_work/nonexistent.py`."
    result = cross_repo_gate(body, tmp_path)
    assert result.passed
    assert result.referenced_paths == ("src/charlie_work/nonexistent.py",)
    assert "abstaining" in result.reason


def test_issue_953_scenario_blocks(tmp_path: Path) -> None:
    this_repo = tmp_path / "charlie-work"
    this_repo.mkdir()
    sibling_root = tmp_path / "ci_runners"
    (sibling_root / "src" / "ci_fleet").mkdir(parents=True)
    sibling_file = sibling_root / "src" / "ci_fleet" / "suite_coverage.py"
    sibling_file.write_text("# suite_coverage", encoding="utf-8")

    body = (
        "But **#953's code does not live in this repo.** `suite_coverage.py` is at "
        f"`{sibling_file.as_posix()}`; there is no "
        "`src/charlie_work/suite_coverage.py`. The worker, handed an isolated checkout "
        "of a repo that does not contain the file it was asked to change, went to "
        f"`{sibling_root.as_posix()}` — the **shared main checkout** — and worked there."
    )
    result = cross_repo_gate(body, this_repo)
    assert not result.passed
    assert "positive evidence of a foreign checkout" in result.reason


def test_domain_token_adjacent_to_real_path_does_not_swallow_it(
    tmp_path: Path,
) -> None:
    (tmp_path / "src" / "charlie_work").mkdir(parents=True)

    body = "| Pulte | pultegroupinc.com/careers/default.aspx|src/charlie_work/real.py |"
    result = cross_repo_gate(body, tmp_path)
    assert result.referenced_paths == ("src/charlie_work/real.py",)
    assert result.passed
    assert "abstaining" in result.reason


def test_issue_1343_placeholder_numbered_segment_dropped_at_extraction() -> None:
    paths = extract_referenced_paths(
        "The decision file is at `.var/charlie-work/prs/pr-N/review-decision.json`."
    )
    assert paths == []


def test_issue_1343_angle_bracket_placeholder_dropped_at_extraction() -> None:
    paths = extract_referenced_paths(
        "The decision file is at `<state-dir>/prs/pr-N/review-decision.json`."
    )
    assert paths == []


def test_issue_1343_issue_n_placeholder_dropped_at_extraction() -> None:
    paths = extract_referenced_paths(
        "See `.var/charlie-work/issues/issue-N/dispatch.json` for the shape."
    )
    assert paths == []


def test_issue_1340_templated_state_dir_path_does_not_escalate(tmp_path: Path) -> None:
    (tmp_path / ".var" / "charlie-work" / "prs").mkdir(parents=True)
    (tmp_path / ".gitignore").write_text(".var/\n", encoding="utf-8")

    body = (
        "The decision-file divergence is documented at "
        "`.var/charlie-work/prs/pr-N/review-decision.json`."
    )
    result = cross_repo_gate(body, tmp_path)
    assert result.passed
    assert result.referenced_paths == ()
    assert result.missing_paths == ()


def test_issue_1343_gitignored_top_level_dir_not_repo_shaped(tmp_path: Path) -> None:
    (tmp_path / ".var" / "charlie-work").mkdir(parents=True)
    (tmp_path / ".gitignore").write_text(".var/\n", encoding="utf-8")

    body = "State is mirrored in `.var/charlie-work/state.json`."
    paths = extract_referenced_paths(body)
    assert paths == [".var/charlie-work/state.json"]

    result = cross_repo_gate(body, tmp_path)
    assert result.passed
    assert result.referenced_paths == (".var/charlie-work/state.json",)
    assert result.missing_paths == (".var/charlie-work/state.json",)


def test_issue_1343_tracked_top_level_dir_still_repo_shaped_with_gitignore(
    tmp_path: Path,
) -> None:
    (tmp_path / "src" / "charlie_work").mkdir(parents=True)
    (tmp_path / ".gitignore").write_text(".var/\n.venv/\n", encoding="utf-8")

    body = "The bug is in `src/charlie_work/nonexistent.py`."
    result = cross_repo_gate(body, tmp_path)
    assert result.passed
    assert result.referenced_paths == ("src/charlie_work/nonexistent.py",)
    assert "abstaining" in result.reason


def test_issue_1343_no_gitignore_keeps_existing_repo_shape_behavior(
    tmp_path: Path,
) -> None:
    (tmp_path / "src" / "charlie_work").mkdir(parents=True)

    body = "The bug is in `src/charlie_work/nonexistent.py`."
    result = cross_repo_gate(body, tmp_path)
    assert result.passed
    assert "abstaining" in result.reason


def test_issue_1391_glob_metacharacter_candidate_dropped_at_extraction() -> None:
    paths = extract_referenced_paths("The bug is in `src/charlie_work/*.py`.")
    assert paths == []


def test_issue_1391_question_mark_glob_dropped_at_extraction() -> None:
    paths = extract_referenced_paths("Check `src/charlie_work/foo?.py`.")
    assert paths == []


def test_issue_1391_bracket_glob_dropped_at_extraction() -> None:
    paths = extract_referenced_paths("Check `src/charlie_work/foo[0-9].py`.")
    assert paths == []


def test_issue_1391_glob_only_body_passes_gate(tmp_path: Path) -> None:
    (tmp_path / "src" / "charlie_work").mkdir(parents=True)

    body = "The bug is in `src/charlie_work/*.py`."
    result = cross_repo_gate(body, tmp_path)
    assert result.passed
    assert result.referenced_paths == ()


def test_issue_1391_glob_alongside_real_path_keeps_real_path() -> None:
    paths = extract_referenced_paths(
        "Fix `src/charlie_work/*.py` and specifically `src/charlie_work/foo.py`."
    )
    assert "src/charlie_work/foo.py" in paths
    assert all("*" not in p for p in paths)


def test_issue_1391_devin_dir_candidate_dropped_at_extraction() -> None:
    paths = extract_referenced_paths(
        "The shim writes `.devin/hooks.v1.json` and `.devin/skills/worker.md`."
    )
    assert paths == []


def test_issue_1391_git_worktree_dir_candidate_dropped_at_extraction() -> None:
    paths = extract_referenced_paths("See `.git_worktree_dir/cache.json`.")
    assert paths == []


def test_issue_1391_devin_only_body_passes_gate(tmp_path: Path) -> None:
    body = (
        "Shim residue: `.devin/AGENTS.md`, `.devin/hooks.v1.json`, "
        "`.devin/skills/foo.py`, `.devin/worker.md`."
    )
    result = cross_repo_gate(body, tmp_path)
    assert result.passed
    assert result.referenced_paths == ()


def test_issue_1391_devin_alongside_real_missing_path_keeps_real_path(
    tmp_path: Path,
) -> None:
    (tmp_path / "src" / "charlie_work").mkdir(parents=True)

    body = (
        "Shim wrote `.devin/hooks.v1.json`; the real bug is in `src/charlie_work/nonexistent.py`."
    )
    paths = extract_referenced_paths(body)
    assert paths == ["src/charlie_work/nonexistent.py"]

    result = cross_repo_gate(body, tmp_path)
    assert result.passed
    assert "abstaining" in result.reason

from __future__ import annotations

from pathlib import Path

from charlie_work.cross_repo_gate import cross_repo_gate, extract_referenced_paths


def test_whitespace_joined_pair_extracted_as_two_candidates() -> None:
    paths = extract_referenced_paths("Run `tests/a.py tests/b.py` to reproduce.")
    assert paths == ["tests/a.py", "tests/b.py"]


def test_cw_1518_single_space_multi_path_span_never_extracted() -> None:
    paths = extract_referenced_paths("Run `tests/a.py tests/b.py` to reproduce.")
    assert "tests/a.py tests/b.py" not in paths
    assert paths == ["tests/a.py", "tests/b.py"]


def test_whitespace_joined_triple_extracted_as_three_candidates() -> None:
    paths = extract_referenced_paths("See `a/b.py c/d.py e/f.py`.")
    assert paths == ["a/b.py", "c/d.py", "e/f.py"]


def test_whitespace_joined_comma_separated_pieces_extracted() -> None:
    paths = extract_referenced_paths("See `a/b.py, c/d.py`.")
    assert paths == ["a/b.py", "c/d.py"]


def test_whitespace_joined_duplicate_pieces_deduplicated() -> None:
    paths = extract_referenced_paths("See `a/b.py a/b.py`.")
    assert paths == ["a/b.py"]


def test_single_path_shaped_piece_still_drops_whole_candidate() -> None:
    paths = extract_referenced_paths("See `tests/foo.py trailing.py`.")
    assert paths == []


def test_newline_wrapped_single_path_still_drops_whole_candidate() -> None:
    paths = extract_referenced_paths("See `src/charlie_work/\ncorrupted_path.py`.")
    assert paths == []


def test_split_pieces_run_through_placeholder_filter() -> None:
    paths = extract_referenced_paths("See `dir/pr-N/state.json dir/real.py`.")
    assert paths == ["dir/real.py"]


def test_split_pieces_run_through_launcher_owned_filter() -> None:
    paths = extract_referenced_paths("See `.devin/hooks.v1.json src/real.py`.")
    assert paths == ["src/real.py"]


def test_split_pieces_inherit_span_evidence_marker(tmp_path: Path) -> None:
    this_repo = tmp_path / "charlie-work"
    this_repo.mkdir()

    body = "Evidence: `docs/a.md docs/b.md` backs this report."

    result = cross_repo_gate(
        body,
        this_repo,
        {"charlie-work": this_repo},
        "charlie-work",
    )

    assert result.passed is True
    assert result.referenced_paths == ()
    assert result.neutral_paths == ("docs/a.md", "docs/b.md")


def test_split_pieces_inherit_span_evidence_suffix(tmp_path: Path) -> None:
    this_repo = tmp_path / "charlie-work"
    this_repo.mkdir()

    body = "The claim comes from `docs/a.md docs/b.md` section 4."

    result = cross_repo_gate(
        body,
        this_repo,
        {"charlie-work": this_repo},
        "charlie-work",
    )

    assert result.passed is True
    assert result.referenced_paths == ()
    assert result.neutral_paths == ("docs/a.md", "docs/b.md")


def test_split_pieces_inherit_span_citation_section(tmp_path: Path) -> None:
    this_repo = tmp_path / "charlie-work"
    this_repo.mkdir()

    body = "## References\n\n- `docs/a.md docs/b.md`\n\n## Bug\n\nDetails here."

    result = cross_repo_gate(
        body,
        this_repo,
        {"charlie-work": this_repo},
        "charlie-work",
    )

    assert result.passed is True
    assert result.referenced_paths == ()
    assert result.neutral_paths == ("docs/a.md", "docs/b.md")


def test_split_pieces_under_non_citation_heading_survive(tmp_path: Path) -> None:
    this_repo = tmp_path / "charlie-work"
    this_repo.mkdir()

    body = "## Code References That Must Change\n\n- `docs/a.md docs/b.md`\n"

    result = cross_repo_gate(
        body,
        this_repo,
        {"charlie-work": this_repo},
        "charlie-work",
    )

    assert result.passed is True
    assert result.referenced_paths == ("docs/a.md", "docs/b.md")
    assert result.missing_paths == ("docs/a.md", "docs/b.md")


def test_split_piece_found_in_sibling_escalates(tmp_path: Path) -> None:
    this_repo = tmp_path / "charlie-work"
    this_repo.mkdir()
    sibling_repo = tmp_path / "sibling_repo"
    (sibling_repo / "src" / "ci_fleet").mkdir(parents=True)
    (sibling_repo / "src" / "ci_fleet" / "runner_slots.py").write_text(
        "# runner_slots", encoding="utf-8"
    )

    body = "Run `tests/a.py ci_fleet/runner_slots.py` to reproduce."

    result = cross_repo_gate(
        body,
        this_repo,
        {"charlie-work": this_repo, "sibling_repo": sibling_repo},
        "charlie-work",
    )

    assert result.passed is False
    assert result.referenced_paths == ("tests/a.py", "ci_fleet/runner_slots.py")
    assert result.missing_paths == ("tests/a.py", "ci_fleet/runner_slots.py")
    assert result.found_in_repo == "sibling_repo"
    assert "cross_repo_target" in result.reason


def test_split_piece_existing_here_passes(tmp_path: Path) -> None:
    this_repo = tmp_path / "charlie-work"
    (this_repo / "tests").mkdir(parents=True)
    (this_repo / "tests" / "a.py").write_text("# a", encoding="utf-8")

    body = "Run `tests/a.py tests/missing.py` to reproduce."

    result = cross_repo_gate(
        body,
        this_repo,
        {"charlie-work": this_repo},
        "charlie-work",
    )

    assert result.passed is True
    assert result.referenced_paths == ("tests/a.py", "tests/missing.py")
    assert result.missing_paths == ("tests/missing.py",)
    assert result.reason == "at least one referenced path exists in the target repo"


def test_dotdot_shorthand_piece_inside_span_still_neutral(tmp_path: Path) -> None:
    this_repo = tmp_path / "charlie-work"
    this_repo.mkdir()

    body = "See `dir/a.json .../b.json` for the data."

    result = cross_repo_gate(
        body,
        this_repo,
        {"charlie-work": this_repo},
        "charlie-work",
    )

    assert result.passed is True
    assert result.referenced_paths == ("dir/a.json",)
    assert result.neutral_paths == (".../b.json",)

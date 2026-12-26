from __future__ import annotations

from pathlib import Path

from charlie_work.citation_check import (
    Citation,
    CitationStatus,
    drift_fingerprint,
    drifted_verdicts,
    parse_citations,
    verify_citations,
)


def _write(repo: Path, rel: str, lines: list[str]) -> Path:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return p


def test_parse_single_line_citation() -> None:
    cites = parse_citations("See workflow.py:4746 for the defect.")
    assert cites == [
        Citation(raw="workflow.py:4746", path="workflow.py", line=4746, end_line=4746)
    ]


def test_parse_range_citation() -> None:
    cites = parse_citations("workflow.py:3527-3535 is the loop.")
    assert cites == [
        Citation(raw="workflow.py:3527-3535", path="workflow.py", line=3527, end_line=3535)
    ]


def test_parse_path_with_directory_prefix() -> None:
    cites = parse_citations("src/charlie_work/workflow.py:9294 moved.")
    assert cites[0].path == "src/charlie_work/workflow.py"
    assert cites[0].line == 9294


def test_parse_deduplicates_repeated_citations() -> None:
    cites = parse_citations("workflow.py:10 and again workflow.py:10")
    assert len(cites) == 1


def test_parse_rejects_urls() -> None:
    cites = parse_citations("see https://example.com:8080/path for details")
    assert cites == []


def test_parse_rejects_timestamps_without_extension() -> None:
    cites = parse_citations("merged at 13:34Z today")
    assert cites == []


def test_parse_rejects_backward_range() -> None:
    cites = parse_citations("workflow.py:100-50 is invalid")
    assert cites == []


def test_parse_does_not_match_inside_a_longer_path() -> None:
    cites = parse_citations("src/charlie_work/workflow.py:4746")
    assert len(cites) == 1
    assert cites[0].path == "src/charlie_work/workflow.py"


def test_parse_multiple_distinct_citations() -> None:
    body = "checks.py:415 drifted; heartbeat_check.py:671 too; workflow.py:8856"
    cites = parse_citations(body)
    paths = [(c.path, c.line) for c in cites]
    assert paths == [("checks.py", 415), ("heartbeat_check.py", 671), ("workflow.py", 8856)]


def test_verify_ok_for_valid_line(tmp_path: Path) -> None:
    _write(tmp_path, "src/workflow.py", ["a", "def f():", "    pass"])
    verdicts = verify_citations("workflow.py:2 drifted", tmp_path)
    assert len(verdicts) == 1
    assert verdicts[0].status is CitationStatus.RESOLVED_BY_BASENAME
    assert "def f():" in (verdicts[0].current_line_text or "")
    assert verdicts[0].resolved_path is not None


def test_verify_out_of_range(tmp_path: Path) -> None:
    _write(tmp_path, "src/workflow.py", ["only one line"])
    verdicts = verify_citations("workflow.py:5000 is gone", tmp_path)
    assert verdicts[0].status is CitationStatus.OUT_OF_RANGE


def test_verify_file_missing(tmp_path: Path) -> None:
    verdicts = verify_citations("renamed.py:42 no longer exists", tmp_path)
    assert verdicts[0].status is CitationStatus.FILE_MISSING


def test_verify_empty_line_is_drift(tmp_path: Path) -> None:
    _write(tmp_path, "src/workflow.py", ["code()", "", "more()"])
    verdicts = verify_citations("workflow.py:2 was the call", tmp_path)
    assert verdicts[0].status is CitationStatus.EMPTY_LINE


def test_verify_range_ok(tmp_path: Path) -> None:
    _write(tmp_path, "src/workflow.py", [f"line{i}" for i in range(10)])
    verdicts = verify_citations("workflow.py:3-5 is the block", tmp_path)
    assert verdicts[0].status is CitationStatus.RESOLVED_BY_BASENAME


def test_verify_range_out_of_range_when_end_exceeds(tmp_path: Path) -> None:
    _write(tmp_path, "src/workflow.py", ["a", "b", "c"])
    verdicts = verify_citations("workflow.py:2-99", tmp_path)
    assert verdicts[0].status is CitationStatus.OUT_OF_RANGE


def test_verify_resolves_full_repo_path(tmp_path: Path) -> None:
    _write(tmp_path, "src/charlie_work/workflow.py", ["x", "y", "z"])
    verdicts = verify_citations("src/charlie_work/workflow.py:2", tmp_path)
    assert verdicts[0].status is CitationStatus.OK


def test_verify_resolves_bare_basename_two_levels_deep(tmp_path: Path) -> None:
    checks_lines = [f"line{i}" for i in range(416)]
    checks_lines[414] = "TARGET_CHECKS_LINE"
    _write(tmp_path, "src/charlie_work/checks.py", checks_lines)
    workflow_lines = [f"line{i}" for i in range(8857)]
    workflow_lines[8855] = "TARGET_WORKFLOW_LINE"
    _write(tmp_path, "src/charlie_work/workflow.py", workflow_lines)

    verdicts = verify_citations("checks.py:415 and workflow.py:8856 drifted", tmp_path)

    assert len(verdicts) == 2
    assert verdicts[0].citation.path == "checks.py"
    assert verdicts[0].status is CitationStatus.RESOLVED_BY_BASENAME
    assert "TARGET_CHECKS_LINE" in (verdicts[0].current_line_text or "")
    assert verdicts[1].citation.path == "workflow.py"
    assert verdicts[1].status is CitationStatus.RESOLVED_BY_BASENAME
    assert "TARGET_WORKFLOW_LINE" in (verdicts[1].current_line_text or "")


def test_verify_stale_directory_prefix_resolves_via_recursive_index(
    tmp_path: Path,
) -> None:
    lines = [f"line{i}" for i in range(11)]
    lines[9] = "TARGET_MOVED_LINE"
    _write(tmp_path, "src/charlie_work/workflow.py", lines)

    verdicts = verify_citations("old_dir/workflow.py:10 drifted", tmp_path)

    assert len(verdicts) == 1
    assert verdicts[0].citation.path == "old_dir/workflow.py"
    assert verdicts[0].status is CitationStatus.STALE_PREFIX
    assert verdicts[0].resolved_path is not None
    assert verdicts[0].resolved_path.replace("\\", "/").endswith("src/charlie_work/workflow.py")


def test_verify_bare_basename_missing_still_file_missing_two_level_tree(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "src/charlie_work/workflow.py", ["x", "y", "z"])
    verdicts = verify_citations("nonexistent.py:10 drifted", tmp_path)
    assert verdicts[0].status is CitationStatus.FILE_MISSING


def test_verify_does_not_raise_on_unreadable_file(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir(parents=True)
    (tmp_path / "src" / "workflow.py").mkdir()
    verdicts = verify_citations("workflow.py:1", tmp_path)
    assert verdicts[0].status is CitationStatus.FILE_MISSING


def test_verify_content_drift_when_stamped_content_differs(tmp_path: Path) -> None:
    _write(tmp_path, "src/workflow.py", ["new code here"])
    original = ["old code here"]

    def fetch(path: str, sha: str) -> list[str] | None:
        assert sha == "deadbeef"
        return original

    verdicts = verify_citations(
        "workflow.py:1 changed", tmp_path, commit_sha="deadbeef", fetch_file_lines_at_commit=fetch
    )
    assert verdicts[0].status is CitationStatus.CONTENT_DRIFT
    assert verdicts[0].original_line_text == "old code here"
    assert verdicts[0].current_line_text == "new code here"


def test_verify_content_ok_when_stamped_content_matches(tmp_path: Path) -> None:
    _write(tmp_path, "src/workflow.py", ["stable line"])

    def fetch(path: str, sha: str) -> list[str] | None:
        return ["stable line"]

    verdicts = verify_citations(
        "workflow.py:1", tmp_path, commit_sha="abc1234", fetch_file_lines_at_commit=fetch
    )
    assert verdicts[0].status is CitationStatus.RESOLVED_BY_BASENAME


def test_verify_content_drift_skipped_when_fetch_returns_none(tmp_path: Path) -> None:
    _write(tmp_path, "src/workflow.py", ["line"])

    def fetch(path: str, sha: str) -> list[str] | None:
        return None

    verdicts = verify_citations(
        "workflow.py:1", tmp_path, commit_sha="abc1234", fetch_file_lines_at_commit=fetch
    )
    assert verdicts[0].status is CitationStatus.RESOLVED_BY_BASENAME


def test_verify_content_drift_not_run_for_out_of_range(tmp_path: Path) -> None:
    _write(tmp_path, "src/workflow.py", ["only"])
    calls = []

    def fetch(path: str, sha: str) -> list[str] | None:
        calls.append(path)
        return ["only"]

    verdicts = verify_citations(
        "workflow.py:99", tmp_path, commit_sha="abc1234", fetch_file_lines_at_commit=fetch
    )
    assert verdicts[0].status is CitationStatus.OUT_OF_RANGE
    assert calls == []


def test_drifted_verdicts_filters_ok() -> None:
    v = verify_citations("workflow.py:1", Path("/nonexistent"))
    assert len(drifted_verdicts(v)) == 1


def test_fingerprint_empty_when_no_drift() -> None:
    assert drift_fingerprint([]) == ""


def test_fingerprint_stable_for_same_drift(tmp_path: Path) -> None:
    _write(tmp_path, "src/workflow.py", ["a"])
    v1 = verify_citations("workflow.py:99", tmp_path)
    v2 = verify_citations("workflow.py:99", tmp_path)
    assert drift_fingerprint(v1) == drift_fingerprint(v2)
    assert drift_fingerprint(v1) != ""


def test_fingerprint_differs_for_different_drift(tmp_path: Path) -> None:
    _write(tmp_path, "src/workflow.py", ["a"])
    a = verify_citations("workflow.py:99", tmp_path)
    b = verify_citations("workflow.py:1", tmp_path)
    assert drift_fingerprint(a) != drift_fingerprint(b)
    assert drift_fingerprint(b) == ""


def test_fingerprint_differs_for_different_status_same_line(tmp_path: Path) -> None:
    c = Citation(raw="x.py:1", path="x.py", line=1, end_line=1)
    from charlie_work.citation_check import CitationVerdict

    fp_oor = drift_fingerprint([CitationVerdict(c, CitationStatus.OUT_OF_RANGE)])
    fp_empty = drift_fingerprint([CitationVerdict(c, CitationStatus.EMPTY_LINE)])
    assert fp_oor != fp_empty


def test_verify_resolved_by_basename_for_unique_match_outside_source_roots(
    tmp_path: Path,
) -> None:
    lines = [f"line{i}" for i in range(11)]
    lines[9] = "TARGET_ATS_PROBER_LINE"
    _write(tmp_path, "job_finder/web/ats_prober.py", lines)

    verdicts = verify_citations("ats_prober.py:10 is the defect", tmp_path)

    assert len(verdicts) == 1
    assert verdicts[0].status is CitationStatus.RESOLVED_BY_BASENAME
    assert "TARGET_ATS_PROBER_LINE" in (verdicts[0].current_line_text or "")
    assert verdicts[0].resolved_path is not None
    assert verdicts[0].resolved_path.replace("\\", "/").endswith("job_finder/web/ats_prober.py")


def test_verify_ambiguous_basename_surfaces_candidates(tmp_path: Path) -> None:
    _write(tmp_path, "job_finder/db/_jobs.py", ["db jobs"])
    _write(tmp_path, "job_finder/web/scheduler/_jobs.py", ["web jobs"])

    verdicts = verify_citations("_jobs.py:1 is the defect", tmp_path)

    assert len(verdicts) == 1
    assert verdicts[0].status is CitationStatus.AMBIGUOUS_BASENAME
    candidates = verdicts[0].candidates
    assert candidates is not None
    assert len(candidates) == 2
    assert "job_finder/db/_jobs.py" in candidates
    assert "job_finder/web/scheduler/_jobs.py" in candidates


def test_verify_ambiguous_basename_is_drift(tmp_path: Path) -> None:
    _write(tmp_path, "job_finder/db/_jobs.py", ["db jobs"])
    _write(tmp_path, "job_finder/web/scheduler/_jobs.py", ["web jobs"])

    verdicts = verify_citations("_jobs.py:1 is the defect", tmp_path)

    assert len(drifted_verdicts(verdicts)) == 1
    assert drift_fingerprint(verdicts) != ""


def test_verify_resolved_by_basename_is_not_drift(tmp_path: Path) -> None:
    _write(tmp_path, "job_finder/web/ats_prober.py", ["x", "y", "z"])

    verdicts = verify_citations("ats_prober.py:2 is the defect", tmp_path)

    assert verdicts[0].status is CitationStatus.RESOLVED_BY_BASENAME
    assert drifted_verdicts(verdicts) == []
    assert drift_fingerprint(verdicts) == ""


def test_verify_truly_absent_file_still_file_missing(tmp_path: Path) -> None:
    _write(tmp_path, "src/real.py", ["x", "y", "z"])

    verdicts = verify_citations("nonexistent.py:10 is the defect", tmp_path)

    assert len(verdicts) == 1
    assert verdicts[0].status is CitationStatus.FILE_MISSING
    assert len(drifted_verdicts(verdicts)) == 1


def test_verify_line_range_validates_against_resolved_path(tmp_path: Path) -> None:
    _write(tmp_path, "job_finder/web/ats_prober.py", ["only one line"])

    verdicts = verify_citations("ats_prober.py:5000 is the defect", tmp_path)

    assert len(verdicts) == 1
    assert verdicts[0].status is CitationStatus.OUT_OF_RANGE
    assert len(drifted_verdicts(verdicts)) == 1


def test_verify_resolved_by_basename_then_empty_line_is_empty_line(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "job_finder/web/ats_prober.py", ["code()", "", "more()"])

    verdicts = verify_citations("ats_prober.py:2 is the defect", tmp_path)

    assert len(verdicts) == 1
    assert verdicts[0].status is CitationStatus.EMPTY_LINE


def test_verify_literal_path_still_ok_when_it_exists(tmp_path: Path) -> None:
    _write(tmp_path, "src/charlie_work/workflow.py", ["x", "def f():", "    pass"])

    verdicts = verify_citations("src/charlie_work/workflow.py:2 drifted", tmp_path)

    assert len(verdicts) == 1
    assert verdicts[0].status is CitationStatus.OK
    assert verdicts[0].resolved_path is None

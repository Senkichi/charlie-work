from __future__ import annotations

from pathlib import Path

import pytest

from charlie_work.citation_check import (
    CitationStatus,
    drift_fingerprint,
    drifted_verdicts,
    verify_citations,
)


def _write(repo: Path, rel: str, lines: list[str]) -> Path:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return p


def _posix(resolved_path: str | None) -> str:
    assert resolved_path is not None
    return resolved_path.replace("\\", "/")


def test_verify_sibling_citation_disambiguates_ambiguous_basename(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "jobcannon/host/config.py", ["a", "def f():", "    pass"])
    _write(tmp_path, "dashboard/config.py", ["b", "OTHER"])

    verdicts = verify_citations(
        "resolves config.py:2 from the sibling jobcannon/host/config.py:1-3",
        tmp_path,
    )

    assert len(verdicts) == 2
    sibling_verdict = verdicts[0]
    assert sibling_verdict.status is CitationStatus.RESOLVED_BY_SIBLING
    assert _posix(sibling_verdict.resolved_path).endswith("jobcannon/host/config.py")
    assert sibling_verdict.candidates is None
    assert verdicts[1].status is CitationStatus.OK
    assert drifted_verdicts(verdicts) == []
    assert drift_fingerprint(verdicts) == ""


def test_verify_sibling_evidence_requires_exactly_one_candidate(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "a/config.py", ["x"])
    _write(tmp_path, "b/config.py", ["y"])

    verdicts = verify_citations("config.py:2 with siblings a/config.py:1 b/config.py:1", tmp_path)

    assert len(verdicts) == 3
    ambiguous = [v for v in verdicts if v.status is CitationStatus.AMBIGUOUS_BASENAME]
    assert len(ambiguous) == 1
    candidates = ambiguous[0].candidates
    assert candidates is not None
    assert sorted(candidates) == ["a/config.py", "b/config.py"]
    assert len(drifted_verdicts(verdicts)) == 1


def test_verify_ambiguous_basenames_do_not_disambiguate_each_other(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "a/config.py", ["x"])
    _write(tmp_path, "b/config.py", ["y"])

    verdicts = verify_citations("config.py:1 and config.py:2 drift", tmp_path)

    assert len(verdicts) == 2
    assert all(v.status is CitationStatus.AMBIGUOUS_BASENAME for v in verdicts)


def test_verify_prefixed_ambiguous_sibling_resolves_to_stale_prefix(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "jobcannon/host/config.py", ["a", "b"])
    _write(tmp_path, "dashboard/config.py", ["c", "d"])

    verdicts = verify_citations(
        "wrong_dir/config.py:2 is stale; jobcannon/host/config.py:1 is right",
        tmp_path,
    )

    assert len(verdicts) == 2
    stale = verdicts[0]
    assert stale.status is CitationStatus.STALE_PREFIX
    assert _posix(stale.resolved_path).endswith("jobcannon/host/config.py")


def test_verify_sibling_resolved_line_range_still_validates(tmp_path: Path) -> None:
    _write(tmp_path, "jobcannon/host/config.py", ["a", "b"])
    _write(tmp_path, "dashboard/config.py", ["c", "d"])

    verdicts = verify_citations(
        "config.py:99 out of range; jobcannon/host/config.py:1 qualified",
        tmp_path,
    )

    assert len(verdicts) == 2
    assert verdicts[0].status is CitationStatus.OUT_OF_RANGE
    assert len(drifted_verdicts(verdicts)) == 1


def test_verify_same_directory_sibling_disambiguates_bare_basename(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "jobcannon/host/config.py", ["a", "def f():", "    pass"])
    _write(tmp_path, "jobcannon/host/runner.py", ["r"])
    _write(tmp_path, "dashboard/config.py", ["b", "OTHER"])

    verdicts = verify_citations(
        "see config.py:2 -- same dir as jobcannon/host/runner.py:1",
        tmp_path,
    )

    assert len(verdicts) == 2
    bare = verdicts[0]
    assert bare.status is CitationStatus.RESOLVED_BY_SIBLING
    assert _posix(bare.resolved_path).endswith("jobcannon/host/config.py")
    assert bare.candidates is None
    assert verdicts[1].status is CitationStatus.OK
    assert drifted_verdicts(verdicts) == []
    assert drift_fingerprint(verdicts) == ""


def test_verify_exact_path_sibling_wins_over_other_candidates_directory(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "a/config.py", ["x", "y"])
    _write(tmp_path, "b/config.py", ["p", "q"])
    _write(tmp_path, "b/other.py", ["o"])

    verdicts = verify_citations(
        "config.py:2 with a/config.py:1 and b/other.py:1",
        tmp_path,
    )

    assert len(verdicts) == 3
    bare = verdicts[0]
    assert bare.status is CitationStatus.RESOLVED_BY_SIBLING
    assert _posix(bare.resolved_path).endswith("a/config.py")
    assert drifted_verdicts(verdicts) == []


def test_verify_same_directory_evidence_matching_two_candidates_stays_ambiguous(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "a/config.py", ["x"])
    _write(tmp_path, "b/config.py", ["y"])
    _write(tmp_path, "a/x.py", ["1"])
    _write(tmp_path, "b/y.py", ["2"])

    verdicts = verify_citations("config.py:1 with a/x.py:1 and b/y.py:1", tmp_path)

    assert len(verdicts) == 3
    assert verdicts[0].status is CitationStatus.AMBIGUOUS_BASENAME
    assert verdicts[0].candidates is not None
    assert sorted(verdicts[0].candidates) == ["a/config.py", "b/config.py"]


@pytest.mark.parametrize(
    ("candidate", "sibling"),
    [
        ("a/config.py", "a/sub/x.py"),
        ("a/sub/config.py", "a/x.py"),
    ],
)
def test_verify_same_directory_requires_the_same_directory_not_a_subdirectory(
    tmp_path: Path, candidate: str, sibling: str
) -> None:
    _write(tmp_path, candidate, ["x"])
    _write(tmp_path, "b/config.py", ["y"])
    _write(tmp_path, sibling, ["1"])

    verdicts = verify_citations(f"config.py:1 with {sibling}:1", tmp_path)

    assert verdicts[0].status is CitationStatus.AMBIGUOUS_BASENAME
    assert verdicts[0].candidates is not None
    assert sorted(verdicts[0].candidates) == sorted([candidate, "b/config.py"])


def test_verify_repo_root_sibling_is_not_directory_evidence(tmp_path: Path) -> None:
    _write(tmp_path, "config.py", ["root"])
    _write(tmp_path, "pkg/config.py", ["pkg"])
    _write(tmp_path, "setup.py", ["s"])

    verdicts = verify_citations("wrong/config.py:1 with setup.py:1", tmp_path)

    assert verdicts[0].status is CitationStatus.AMBIGUOUS_BASENAME
    assert verdicts[0].candidates is not None
    assert sorted(verdicts[0].candidates) == ["config.py", "pkg/config.py"]

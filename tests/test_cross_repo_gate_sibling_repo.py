from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

import charlie_work.cross_repo_gate as cross_repo_gate_module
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


def test_found_in_single_sibling_repo_escalates(tmp_path: Path) -> None:
    this_repo = tmp_path / "charlie-work"
    this_repo.mkdir()
    sibling_repo = tmp_path / "ci_runners"
    (sibling_repo / "src" / "ci_fleet").mkdir(parents=True)
    (sibling_repo / "src" / "ci_fleet" / "runner_slots.py").write_text(
        "# runner_slots", encoding="utf-8"
    )
    body = "The bug is in `src/ci_fleet/runner_slots.py`."

    result = cross_repo_gate(
        body,
        this_repo,
        {"charlie-work": this_repo, "ci_runners": sibling_repo},
        "charlie-work",
    )

    assert result.passed is False
    assert result.referenced_paths == ("src/ci_fleet/runner_slots.py",)
    assert result.missing_paths == ("src/ci_fleet/runner_slots.py",)
    assert result.found_in_repo == "ci_runners"
    assert "cross_repo_target" in result.reason


def test_1758_new_file_found_nowhere_abstains(tmp_path: Path) -> None:
    this_repo = tmp_path / "charlie-work"
    this_repo.mkdir()
    sibling_repo = tmp_path / "ci_runners"
    sibling_repo.mkdir()

    body = "Add a new module `src/charlie_work/brand_new_feature.py` implementing the feature."

    result = cross_repo_gate(
        body,
        this_repo,
        {"charlie-work": this_repo, "ci_runners": sibling_repo},
        "charlie-work",
    )

    assert result.passed is True
    assert result.missing_paths == ("src/charlie_work/brand_new_feature.py",)
    assert result.found_in_repo is None
    assert "abstaining" in result.reason


def test_1756_newline_corrupted_candidate_never_extracted(tmp_path: Path) -> None:
    this_repo = tmp_path / "charlie-work"
    this_repo.mkdir()
    sibling_repo = tmp_path / "ci_runners"
    sibling_repo.mkdir()

    body = "See `src/charlie_work/\ncorrupted_path.py` for context."

    result = cross_repo_gate(
        body,
        this_repo,
        {"charlie-work": this_repo, "ci_runners": sibling_repo},
        "charlie-work",
    )

    assert result.passed is True
    assert result.referenced_paths == ()
    assert result.reason == "no file paths referenced in issue body"


def test_cw_1518_single_space_multi_path_span_split_into_two_candidates(
    tmp_path: Path,
) -> None:
    this_repo = tmp_path / "charlie-work"
    this_repo.mkdir()
    sibling_repo = tmp_path / "ci_runners"
    sibling_repo.mkdir()

    body = "Run `tests/a.py tests/b.py` to reproduce."

    result = cross_repo_gate(
        body,
        this_repo,
        {"charlie-work": this_repo, "ci_runners": sibling_repo},
        "charlie-work",
    )

    assert result.passed is True
    assert result.referenced_paths == ("tests/a.py", "tests/b.py")
    assert result.missing_paths == ("tests/a.py", "tests/b.py")
    assert "abstaining" in result.reason


def test_module_relative_suffix_path_present_in_dispatching_repo_resolves(
    tmp_path: Path,
) -> None:
    this_repo = tmp_path / "charlie-work"
    (this_repo / "server" / "src" / "swole" / "schemas").mkdir(parents=True)
    (this_repo / "server" / "src" / "swole" / "schemas" / "coach.py").write_text(
        "# coach", encoding="utf-8"
    )

    body = "The bug is in `schemas/coach.py`."

    result = cross_repo_gate(
        body,
        this_repo,
        {"charlie-work": this_repo},
        "charlie-work",
    )

    assert result.passed is True
    assert result.referenced_paths == ("schemas/coach.py",)
    assert result.missing_paths == ()
    assert result.found_in_repo is None
    assert result.reason == "at least one referenced path exists in the target repo"


def test_found_in_two_sibling_repos_abstains_ambiguous(tmp_path: Path) -> None:
    this_repo = tmp_path / "charlie-work"
    this_repo.mkdir()
    sibling_a = tmp_path / "ci_runners"
    (sibling_a / "shared").mkdir(parents=True)
    (sibling_a / "shared" / "utils.py").write_text("# a", encoding="utf-8")
    sibling_b = tmp_path / "job_finder"
    (sibling_b / "shared").mkdir(parents=True)
    (sibling_b / "shared" / "utils.py").write_text("# b", encoding="utf-8")

    body = "The helper lives in `shared/utils.py`."

    result = cross_repo_gate(
        body,
        this_repo,
        {"charlie-work": this_repo, "ci_runners": sibling_a, "job_finder": sibling_b},
        "charlie-work",
    )

    assert result.passed is True
    assert result.missing_paths == ("shared/utils.py",)
    assert result.found_in_repo is None
    assert "abstaining" in result.reason


def test_traversal_candidate_escaping_sibling_root_never_treated_as_found(
    tmp_path: Path,
) -> None:
    this_repo = tmp_path / "charlie-work"
    this_repo.mkdir()
    sibling_repo = tmp_path / "deep" / "ci_runners"
    sibling_repo.mkdir(parents=True)
    outside_dir = tmp_path / "deep" / "outside"
    outside_dir.mkdir()
    (outside_dir / "secret.py").write_text("# secret", encoding="utf-8")

    body = "See `../outside/secret.py` for the fix."

    result = cross_repo_gate(
        body,
        this_repo,
        {"charlie-work": this_repo, "ci_runners": sibling_repo},
        "charlie-work",
    )

    assert result.passed is True
    assert result.missing_paths == ("../outside/secret.py",)
    assert result.found_in_repo is None
    assert "abstaining" in result.reason


def test_traversal_candidate_escaping_dispatching_root_is_missing(tmp_path: Path) -> None:
    this_repo = tmp_path / "charlie-work"
    this_repo.mkdir()
    _git(this_repo, "init", "-q")
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    (outside_dir / "secret.py").write_text("# secret", encoding="utf-8")

    body = "See `../outside/secret.py` for the fix."

    result = cross_repo_gate(body, this_repo)

    assert result.passed is True
    assert result.missing_paths == ("../outside/secret.py",)
    assert "abstaining" in result.reason


def test_path_exists_in_repo_containment_checks_relative_candidates(
    tmp_path: Path,
) -> None:
    this_repo = tmp_path / "charlie-work"
    (this_repo / "src").mkdir(parents=True)
    (this_repo / "src" / "real.py").write_text("# real", encoding="utf-8")
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    (outside_dir / "secret.py").write_text("# secret", encoding="utf-8")

    assert cross_repo_gate_module._path_exists_in_repo("../outside/secret.py", this_repo) is False
    assert cross_repo_gate_module._path_exists_in_repo("src/real.py", this_repo) is True


def test_path_exists_in_repo_containment_checks_posix_absolute_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    this_repo = tmp_path / "charlie-work"
    this_repo.mkdir()

    consulted: list[Path] = []

    def _always_exists(self: Path, *args: object, **kwargs: object) -> bool:
        consulted.append(self)
        return True

    monkeypatch.setattr(Path, "exists", _always_exists)

    assert cross_repo_gate_module._path_exists_in_repo("/outside/secret.py", this_repo) is False
    assert consulted == []


def test_segment_boundary_match_ignores_untracked_worktree_copies(tmp_path: Path) -> None:
    this_repo = tmp_path / "charlie-work"
    this_repo.mkdir()
    sibling_repo = tmp_path / "ci_runners"
    (sibling_repo / "src" / "ci_fleet").mkdir(parents=True)
    (sibling_repo / "src" / "ci_fleet" / "runner_slots.py").write_text(
        "# tracked", encoding="utf-8"
    )
    _git(sibling_repo, "init", "-q")
    _git(sibling_repo, "add", "src/ci_fleet/runner_slots.py")
    _git(
        sibling_repo,
        "-c",
        "user.email=test@example.com",
        "-c",
        "user.name=test",
        "commit",
        "-q",
        "-m",
        "init",
    )
    (sibling_repo / ".venv" / "site-packages" / "ci_fleet").mkdir(parents=True)
    (sibling_repo / ".venv" / "site-packages" / "ci_fleet" / "runner_slots.py").write_text(
        "# vendored copy, untracked", encoding="utf-8"
    )

    body = "The bug is in `ci_fleet/runner_slots.py`."

    result = cross_repo_gate(
        body,
        this_repo,
        {"charlie-work": this_repo, "ci_runners": sibling_repo},
        "charlie-work",
    )

    assert result.passed is False
    assert result.found_in_repo == "ci_runners"
    assert "cross_repo_target" in result.reason


def test_ls_files_inside_enclosing_repo_does_not_consult_foreign_index(
    tmp_path: Path,
) -> None:
    this_repo = tmp_path / "charlie-work"
    this_repo.mkdir()
    enclosing = tmp_path / "enclosing"
    enclosing.mkdir()
    _git(enclosing, "init", "-q")
    nested = enclosing / "nested" / "not-a-repo"
    tracked = nested / "pkg" / "claimed.py"
    tracked.parent.mkdir(parents=True)
    tracked.write_text("# claimed", encoding="utf-8")
    _git(enclosing, "add", "nested/not-a-repo/pkg/claimed.py")
    tracked.unlink()

    body = "The bug is in `pkg/claimed.py`."

    result = cross_repo_gate(
        body,
        this_repo,
        {"charlie-work": this_repo, "ci_runners": nested},
        "charlie-work",
    )

    assert result.passed is True
    assert result.missing_paths == ("pkg/claimed.py",)
    assert result.found_in_repo is None
    assert "abstaining" in result.reason


def test_sibling_file_listing_computed_once_per_root_per_gate_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    this_repo = tmp_path / "charlie-work"
    this_repo.mkdir()
    sibling_repo = tmp_path / "ci_runners"
    (sibling_repo / "src" / "ci_fleet").mkdir(parents=True)
    (sibling_repo / "src" / "ci_fleet" / "runner_slots.py").write_text(
        "# runner_slots", encoding="utf-8"
    )

    call_roots: list[Path] = []
    real_repo_tracked_files = cross_repo_gate_module._repo_tracked_files

    def _counting_repo_tracked_files(
        repo_root: Path, toplevel_cache: dict[Path, bool] | None = None
    ) -> list[str]:
        call_roots.append(repo_root)
        return real_repo_tracked_files(repo_root, toplevel_cache)

    monkeypatch.setattr(
        cross_repo_gate_module, "_repo_tracked_files", _counting_repo_tracked_files
    )

    body = (
        "See `ci_fleet/decoy_missing_file.py` for background; "
        "the actual bug is in `ci_fleet/runner_slots.py`."
    )

    result = cross_repo_gate(
        body,
        this_repo,
        {"charlie-work": this_repo, "ci_runners": sibling_repo},
        "charlie-work",
    )

    assert result.passed is False
    assert result.found_in_repo == "ci_runners"
    assert call_roots.count(sibling_repo) == 1
    assert call_roots.count(this_repo) == 1
    assert len(call_roots) == 2


def test_dispatching_repo_excluded_by_root_when_name_mismatches(tmp_path: Path) -> None:
    fleet_root = tmp_path / "fleet"
    this_repo = fleet_root / "charlie-work"
    this_repo.mkdir(parents=True)
    (fleet_root / "shared").mkdir()
    (fleet_root / "shared" / "tools.py").write_text("# tools", encoding="utf-8")

    body = "The bug is in `shared/tools.py`."

    result = cross_repo_gate(
        body,
        this_repo,
        {"charlie-work": fleet_root},
        "charlie-work-daemon",
    )

    assert result.passed is True
    assert result.missing_paths == ("shared/tools.py",)
    assert result.found_in_repo is None
    assert "abstaining" in result.reason


def test_issue_1791_driveless_absolute_path_classified_as_absolute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    this_repo = tmp_path / "charlie-work"
    this_repo.mkdir()
    sibling_root = tmp_path / "sibling_checkout"
    (sibling_root / "src" / "ci_fleet").mkdir(parents=True)
    sibling_file = sibling_root / "src" / "ci_fleet" / "suite_coverage.py"
    sibling_file.write_text("# suite_coverage", encoding="utf-8")

    driveless = "/" + sibling_file.relative_to(sibling_file.anchor).as_posix()

    assert cross_repo_gate_module._is_absolute_path(driveless) is True
    assert cross_repo_gate_module._resolve_within_root(this_repo, driveless) is None
    assert cross_repo_gate_module._path_exists_in_repo(driveless, this_repo) is False


def test_issue_1791_driveless_absolute_path_existing_outside_repo_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    this_repo = tmp_path / "charlie-work"
    this_repo.mkdir()
    sibling_root = tmp_path / "sibling_checkout"
    (sibling_root / "src" / "ci_fleet").mkdir(parents=True)
    sibling_file = sibling_root / "src" / "ci_fleet" / "suite_coverage.py"
    sibling_file.write_text("# suite_coverage", encoding="utf-8")

    driveless = "/" + sibling_file.relative_to(sibling_file.anchor).as_posix()

    body = f"The file is at `{driveless}`."
    result = cross_repo_gate(body, this_repo)

    assert result.passed is False
    assert result.referenced_paths == (driveless,)
    assert result.missing_paths == (driveless,)
    assert "positive evidence of a foreign checkout" in result.reason

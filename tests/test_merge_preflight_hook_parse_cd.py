from __future__ import annotations

from pathlib import Path

from charlie_work import merge_preflight_hook as hook


def test_parse_cd_absolute_path_sets_cd_cwd(tmp_path: Path) -> None:
    target_dir = tmp_path / "job-cannon"
    target_dir.mkdir()
    targets = hook._parse_gh_merge_targets(
        f"cd {target_dir.as_posix()} && gh pr merge 1679", tmp_path
    )
    assert len(targets) == 1
    assert targets[0]["pr"] == 1679
    assert targets[0]["cd_cwd"] == target_dir.resolve()


def test_parse_cd_relative_path_resolved_against_cwd(tmp_path: Path) -> None:
    (tmp_path / "sub" / "repo").mkdir(parents=True)
    targets = hook._parse_gh_merge_targets("cd sub/repo && gh pr merge 5", tmp_path)
    assert len(targets) == 1
    assert targets[0]["cd_cwd"] == (tmp_path / "sub" / "repo").resolve()


def test_parse_no_cd_yields_cd_cwd_none(tmp_path: Path) -> None:
    targets = hook._parse_gh_merge_targets("gh pr merge 5", tmp_path)
    assert targets == [{"pr": 5, "repo": None, "cd_cwd": None}]


def test_parse_cd_in_subshell_does_not_leak(tmp_path: Path) -> None:
    target_dir = tmp_path / "inner"
    target_dir.mkdir()
    targets = hook._parse_gh_merge_targets(
        f"(cd {target_dir.as_posix()} && ls); gh pr merge 5", tmp_path
    )
    assert len(targets) == 1
    assert targets[0]["cd_cwd"] is None


def test_parse_cd_in_subshell_applies_inside(tmp_path: Path) -> None:
    target_dir = tmp_path / "inner"
    target_dir.mkdir()
    targets = hook._parse_gh_merge_targets(
        f"(cd {target_dir.as_posix()} && gh pr merge 5)", tmp_path
    )
    assert len(targets) == 1
    assert targets[0]["cd_cwd"] == target_dir.resolve()


def test_parse_cd_not_in_command_position_ignored(tmp_path: Path) -> None:
    targets = hook._parse_gh_merge_targets(
        f"echo cd {tmp_path.as_posix()} && gh pr merge 5", tmp_path
    )
    assert len(targets) == 1
    assert targets[0]["cd_cwd"] is None


def test_parse_multiple_cds_track_effective_cwd(tmp_path: Path) -> None:
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    dir_a.mkdir()
    dir_b.mkdir()
    targets = hook._parse_gh_merge_targets(
        f"cd {dir_a.as_posix()} && gh pr merge 1; cd {dir_b.as_posix()} && gh pr merge 2",
        tmp_path,
    )
    assert len(targets) == 2
    assert targets[0]["cd_cwd"] == dir_a.resolve()
    assert targets[1]["cd_cwd"] == dir_b.resolve()


def test_parse_cd_piped_does_not_persist_cd_cwd(tmp_path: Path) -> None:
    target_dir = tmp_path / "job-cannon"
    target_dir.mkdir()
    targets = hook._parse_gh_merge_targets(
        f"echo x | cd {target_dir.as_posix()} && gh pr merge 5", tmp_path
    )
    assert len(targets) == 1
    assert targets[0]["cd_cwd"] is None


def test_parse_cd_backgrounded_does_not_persist_cd_cwd(tmp_path: Path) -> None:
    target_dir = tmp_path / "job-cannon"
    target_dir.mkdir()
    targets = hook._parse_gh_merge_targets(f"cd {target_dir.as_posix()} & gh pr merge 5", tmp_path)
    assert len(targets) == 1
    assert targets[0]["cd_cwd"] is None


def test_parse_cd_left_side_of_pipe_does_not_persist(tmp_path: Path) -> None:
    target_dir = tmp_path / "job-cannon"
    target_dir.mkdir()
    targets = hook._parse_gh_merge_targets(
        f"cd {target_dir.as_posix()} | cat; gh pr merge 5", tmp_path
    )
    assert len(targets) == 1
    assert targets[0]["cd_cwd"] is None


def test_parse_cd_in_multi_pipe_does_not_persist(tmp_path: Path) -> None:
    target_dir = tmp_path / "job-cannon"
    target_dir.mkdir()
    targets = hook._parse_gh_merge_targets(
        f"echo a | echo b | cd {target_dir.as_posix()} && gh pr merge 5", tmp_path
    )
    assert len(targets) == 1
    assert targets[0]["cd_cwd"] is None


def test_parse_cd_before_pipeline_persists_after_pipeline(tmp_path: Path) -> None:
    target_dir = tmp_path / "job-cannon"
    target_dir.mkdir()
    targets = hook._parse_gh_merge_targets(
        f"cd {target_dir.as_posix()} && echo x | cat && gh pr merge 5", tmp_path
    )
    assert len(targets) == 1
    assert targets[0]["cd_cwd"] == target_dir.resolve()


def test_parse_cd_piped_with_semicolon_does_not_persist(tmp_path: Path) -> None:
    target_dir = tmp_path / "job-cannon"
    target_dir.mkdir()
    targets = hook._parse_gh_merge_targets(
        f"echo x | cd {target_dir.as_posix()}; gh pr merge 5", tmp_path
    )
    assert len(targets) == 1
    assert targets[0]["cd_cwd"] is None


def test_parse_cd_in_subshell_with_pipe_does_not_leak(tmp_path: Path) -> None:
    target_dir = tmp_path / "job-cannon"
    target_dir.mkdir()
    targets = hook._parse_gh_merge_targets(
        f"(echo x | cd {target_dir.as_posix()}) && gh pr merge 5", tmp_path
    )
    assert len(targets) == 1
    assert targets[0]["cd_cwd"] is None

from __future__ import annotations

from pathlib import Path

from _worktree_fixtures import _init_repo
from charlie_work.worktree import create_worktree, list_worktrees, remove_worktree


def test_list_worktrees_parses_porcelain_output(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    info = create_worktree(repo_root, "agent/issue-7-list", base_ref="HEAD")

    worktrees = list_worktrees(repo_root)

    assert len(worktrees) == 2
    paths = [entry["worktree"] for entry in worktrees]
    assert repo_root.resolve() in [p.resolve() for p in paths]
    assert info.path.resolve() in [p.resolve() for p in paths]
    branches = [entry.get("branch") for entry in worktrees]
    assert any(branch and branch.endswith("agent/issue-7-list") for branch in branches)


def test_list_worktrees_returns_empty_list_for_non_git_dir(tmp_path: Path) -> None:
    not_a_repo = tmp_path / "not-a-repo"
    not_a_repo.mkdir()

    assert list_worktrees(not_a_repo) == []


def test_list_worktrees_porcelain_parser_handles_flag_lines(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    info = create_worktree(repo_root, "agent/issue-131-flags", base_ref="HEAD")

    worktrees = list_worktrees(repo_root)

    assert len(worktrees) >= 2

    for wt in worktrees:
        assert "worktree" in wt
        assert isinstance(wt["worktree"], Path)

    for wt in worktrees:
        if "bare" in wt:
            assert wt["bare"] is True
        if "detached" in wt:
            assert wt["detached"] is True

    remove_worktree(repo_root, info.path)


def test_list_worktrees_porcelain_parser_handles_malformed_worktree_line(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    import charlie_work.worktree

    original_run_captured = charlie_work.worktree.run_captured

    def mock_run_captured(*args: object, **kwargs: object) -> object:
        if isinstance(args[0], list) and "worktree" in args[0] and "list" in args[0]:
            from charlie_work.subprocess_runner import RunResult

            malformed_output = """worktree
bare
HEAD abc123
branch refs/heads/main

worktree /path/to/valid
HEAD def456
branch refs/heads/feature
"""
            return RunResult(
                returncode=0,
                stdout=malformed_output,
                stderr="",
                error=None,
            )
        return original_run_captured(*args, **kwargs)

    charlie_work.worktree.run_captured = mock_run_captured

    try:
        worktrees = list_worktrees(repo_root)

        assert len(worktrees) == 1
        assert worktrees[0]["worktree"] == Path("/path/to/valid")
        assert worktrees[0]["branch"] == "refs/heads/feature"
    finally:
        charlie_work.worktree.run_captured = original_run_captured


def test_list_worktrees_porcelain_parser_drops_unknown_flag_keys(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    import charlie_work.worktree

    original_run_captured = charlie_work.worktree.run_captured

    def mock_run_captured(*args: object, **kwargs: object) -> object:
        if isinstance(args[0], list) and "worktree" in args[0] and "list" in args[0]:
            from charlie_work.subprocess_runner import RunResult

            malformed_output = """worktree /path/to/valid1
HEAD abc123
branch refs/heads/feature1
bare

worktree /path/to/valid2
HEAD def456
branch refs/heads/feature2
garbage

worktree /path/to/valid3
HEAD ghi789
branch refs/heads/feature3
prunable some reason

worktree /path/to/valid4
HEAD jkl012
branch refs/heads/feature4
locked another reason
"""
            return RunResult(
                returncode=0,
                stdout=malformed_output,
                stderr="",
                error=None,
            )
        return original_run_captured(*args, **kwargs)

    charlie_work.worktree.run_captured = mock_run_captured

    try:
        worktrees = list_worktrees(repo_root)

        assert len(worktrees) == 3
        assert worktrees[0]["worktree"] == Path("/path/to/valid1")
        assert worktrees[0]["bare"] is True
        assert worktrees[1]["worktree"] == Path("/path/to/valid3")
        assert worktrees[1]["prunable"] == "some reason"
        assert worktrees[2]["worktree"] == Path("/path/to/valid4")
        assert worktrees[2]["locked"] == "another reason"
    finally:
        charlie_work.worktree.run_captured = original_run_captured


def test_list_worktrees_consumer_path_safe_with_malformed_entries(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    branch_name = "agent/issue-131-consumer"
    info1 = create_worktree(repo_root, branch_name, base_ref="HEAD")

    import charlie_work.worktree

    original_run_captured = charlie_work.worktree.run_captured

    def mock_run_captured(*args: object, **kwargs: object) -> object:
        if isinstance(args[0], list) and "worktree" in args[0] and "list" in args[0]:
            from charlie_work.subprocess_runner import RunResult

            malformed_output = f"""worktree
bare
HEAD abc123
branch refs/heads/malformed

worktree {info1.path}
HEAD def456
branch refs/heads/{branch_name}
"""
            return RunResult(
                returncode=0,
                stdout=malformed_output,
                stderr="",
                error=None,
            )
        return original_run_captured(*args, **kwargs)

    charlie_work.worktree.run_captured = mock_run_captured

    try:
        info2 = create_worktree(repo_root, branch_name, base_ref="HEAD")

        assert info2 is not None
        assert info2.path == info1.path
        assert info2.path.exists()
    finally:
        charlie_work.worktree.run_captured = original_run_captured
        remove_worktree(repo_root, info1.path)

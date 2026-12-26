from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from charlie_work import repo_toplevel
from charlie_work.repo_toplevel import _repo_is_toplevel
from charlie_work.subprocess_runner import RunResult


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


def test_repo_is_toplevel_true_for_real_git_root(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")

    assert _repo_is_toplevel(repo) is True


def test_repo_is_toplevel_false_for_plain_dir_inside_enclosing_repo(
    tmp_path: Path,
) -> None:
    enclosing = tmp_path / "enclosing"
    enclosing.mkdir()
    _git(enclosing, "init", "-q")
    nested = enclosing / "fixture" / "repo"
    nested.mkdir(parents=True)

    assert _repo_is_toplevel(nested) is False
    assert _repo_is_toplevel(enclosing) is True


def test_repo_is_toplevel_true_for_linked_worktree_root(tmp_path: Path) -> None:
    main_repo = tmp_path / "main"
    main_repo.mkdir()
    _git(main_repo, "init", "-q")
    (main_repo / "f.py").write_text("# seed\n", encoding="utf-8")
    _git(main_repo, "add", "f.py")
    _git(
        main_repo,
        "-c",
        "user.email=test@example.com",
        "-c",
        "user.name=test",
        "commit",
        "-q",
        "-m",
        "init",
    )
    linked = tmp_path / "linked"
    _git(main_repo, "worktree", "add", "--detach", str(linked))

    assert _repo_is_toplevel(linked) is True


def test_repo_is_toplevel_false_for_non_repo_dir(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()

    assert _repo_is_toplevel(plain) is False


def _counting_run_captured(monkeypatch: pytest.MonkeyPatch) -> list[list[str] | str]:
    probes: list[list[str] | str] = []
    real_run_captured = repo_toplevel.run_captured

    def _wrapper(command: list[str] | str, **kwargs: Any) -> RunResult:
        probes.append(command)
        return real_run_captured(command, **kwargs)

    monkeypatch.setattr(repo_toplevel, "run_captured", _wrapper)
    return probes


def test_repo_is_toplevel_probes_once_per_root_with_shared_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    probes = _counting_run_captured(monkeypatch)

    cache: dict[Path, bool] = {}
    assert _repo_is_toplevel(repo, cache) is True
    assert _repo_is_toplevel(repo, cache) is True

    assert len(probes) == 1
    assert cache == {repo: True}


def test_repo_is_toplevel_serves_cached_false_without_second_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    probes = _counting_run_captured(monkeypatch)

    cache: dict[Path, bool] = {}
    assert _repo_is_toplevel(plain, cache) is False
    assert len(probes) == 1
    assert _repo_is_toplevel(plain, cache) is False

    assert len(probes) == 1
    assert cache == {plain: False}


def test_repo_is_toplevel_without_cache_probes_each_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    probes = _counting_run_captured(monkeypatch)

    assert _repo_is_toplevel(repo) is True
    assert _repo_is_toplevel(repo) is True

    assert len(probes) == 2

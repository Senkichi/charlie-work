"""Direct unit tests for :func:`charlie_work.repo_toplevel._repo_is_toplevel`.

Issue #1854: the predicate backs ``cross_repo_gate``'s refusal to trust git
answers (``check-ignore``, ``ls-files``) obtained for a ``repo_root`` that
is not itself a git toplevel — git resolves the repository by walking up
from the cwd, so a plain nested dir would answer with the enclosing repo's
data. The gate-level wiring is covered by
``test_cross_repo_gate_neutral_candidates.py`` and
``test_cross_repo_gate_sibling_repo.py``; these tests pin the predicate's
own truth table on real repositories.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from charlie_work import repo_toplevel
from charlie_work.repo_toplevel import _repo_is_toplevel
from charlie_work.subprocess_runner import RunResult


def _git(repo: Path, *args: str) -> None:
    """Run a git command in *repo*, raising on failure."""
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
    """A ``git init``-ed directory is its own toplevel."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")

    assert _repo_is_toplevel(repo) is True


def test_repo_is_toplevel_false_for_plain_dir_inside_enclosing_repo(
    tmp_path: Path,
) -> None:
    """The discriminator case (issue #1854): a plain directory nested
    inside an enclosing checkout is NOT a toplevel — ``rev-parse
    --show-toplevel`` resolves to the enclosing repo's root, not the
    nested dir, even though ``ls-files``/``check-ignore`` run there would
    happily answer with that foreign repo's data."""
    enclosing = tmp_path / "enclosing"
    enclosing.mkdir()
    _git(enclosing, "init", "-q")
    nested = enclosing / "fixture" / "repo"
    nested.mkdir(parents=True)  # plain dir — deliberately not git-init'ed.

    assert _repo_is_toplevel(nested) is False
    # Positive control on the same tree: the enclosing root still is one.
    assert _repo_is_toplevel(enclosing) is True


def test_repo_is_toplevel_true_for_linked_worktree_root(tmp_path: Path) -> None:
    """A linked worktree's root is its own toplevel even though its git
    dir lives under the main checkout's ``.git/worktrees/`` — the reason
    the check compares ``rev-parse --show-toplevel`` rather than probing
    for a ``.git`` directory (a linked root has a ``.git`` *file*)."""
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
    """A plain directory outside any repository is not a toplevel —
    ``rev-parse`` fails outright and the predicate fails closed rather
    than trusting whatever an enclosing checkout might have answered."""
    plain = tmp_path / "plain"
    plain.mkdir()

    assert _repo_is_toplevel(plain) is False


def _counting_run_captured(monkeypatch: pytest.MonkeyPatch) -> list[list[str] | str]:
    """Wrap ``repo_toplevel.run_captured`` around the real implementation
    and return the list it appends each probed command to — the list's
    length is the number of ``git rev-parse`` subprocess executions, not
    of ``_repo_is_toplevel`` invocations."""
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
    """Issue #3373: ``cache`` memoizes the verdict for the caller's
    lifetime — two calls sharing one dict pay one ``git rev-parse
    --show-toplevel`` spawn, not two. The probe itself runs for real
    (the wrapper delegates to ``run_captured``), so the verdict stored
    in the cache is the production code path's answer, not a stub's."""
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
    """Issue #3373: a ``False`` verdict is cached too — the lookup must
    distinguish "cached False" from "no entry" (a truthiness check would
    fall through and re-probe), so a second call on a non-toplevel root
    is served from the cache without spawning ``git rev-parse`` again."""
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
    """``cache=None`` (the default) is the standalone-call path: a fresh
    probe per call, so a caller that needs the verdict re-checked is not
    silently served a memoized one."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    probes = _counting_run_captured(monkeypatch)

    assert _repo_is_toplevel(repo) is True
    assert _repo_is_toplevel(repo) is True

    assert len(probes) == 2

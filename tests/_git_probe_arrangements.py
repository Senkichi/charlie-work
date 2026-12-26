from __future__ import annotations

from pathlib import Path

from _worktree_fixtures import _clone_repo, _git, _init_repo, _seed_diverged_branch


_ANCESTRY_ARRANGEMENTS = [
    "base_then_tip",
    "tip_then_base",
    "unknown_object",
    "non_repository",
    "timeout",
]


def _clone_with_diverged_tip(root: Path) -> tuple[Path, str, str]:
    remote = root / "remote.git"
    _init_repo(remote, bare=True)
    repo = root / "repo"
    _clone_repo(remote, repo)
    base = _git(repo, "rev-parse", "main").stdout.strip()
    tip = _seed_diverged_branch(repo, "agent/x")
    return repo, base, tip


def _ancestry_arrangement(
    arrangement: str, repo: Path, base: str, tip: str, empty: Path
) -> tuple[Path, str, str]:
    if arrangement == "base_then_tip":
        return repo, base, tip
    if arrangement == "tip_then_base":
        return repo, tip, base
    if arrangement == "unknown_object":
        return repo, "0" * 40, tip
    if arrangement == "non_repository":
        return empty, base, tip
    return repo, base, tip


def _clone_with_landed_and_unlanded_branches(root: Path) -> Path:
    remote = root / "remote.git"
    _init_repo(remote, bare=True)
    repo = root / "repo"
    _clone_repo(remote, repo)
    base = _git(repo, "rev-parse", "main").stdout.strip()
    _git(repo, "branch", "agent/landed", base)
    _seed_diverged_branch(repo, "agent/x")
    return repo


def _detached_checkout_with_branch(scratch: Path) -> tuple[Path, str, str]:
    repo = scratch / "local-repo"
    _init_repo(repo)
    base = _git(repo, "rev-parse", "main").stdout.strip()
    tip = _seed_diverged_branch(repo, "agent/y")
    _git(repo, "checkout", "--detach")
    return repo, base, tip

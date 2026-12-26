from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

from _worktree_fixtures import _clone_repo, _init_bare_remote_and_clone


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
    return done.stdout.strip()


@dataclass(frozen=True)
class SyncRepos:
    origin: Path
    upstream: Path
    clone: Path

    def push_commit(self, relpath: str, content: str, message: str | None = None) -> str:
        target = self.upstream / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        git(self.upstream, "add", relpath)
        git(self.upstream, "commit", "-q", "-m", message or f"edit {relpath}")
        git(self.upstream, "push", "-q", "origin", "HEAD:main")
        return git(self.upstream, "rev-parse", "HEAD")

    def head(self, path: Path | None = None) -> str:
        return git(path or self.clone, "rev-parse", "HEAD")

    def fetch(self) -> None:
        git(self.clone, "fetch", "-q", "origin")

    def graft_origin_tip(self) -> str:
        self.push_commit("graft-a.txt", "a\n")
        tip = self.push_commit("graft-b.txt", "b\n")
        git(self.clone, "fetch", "-q", "--depth", "1", f"file://{self.origin.as_posix()}", "main")
        git(self.clone, "update-ref", "refs/remotes/origin/main", tip)
        return tip


def make_sync_repos(tmp_path: Path) -> SyncRepos:
    pair_root = tmp_path / "upstream-pair"
    origin, upstream = _init_bare_remote_and_clone(pair_root)
    clone = tmp_path / "clone"
    _clone_repo(origin, clone)
    return SyncRepos(origin=origin, upstream=upstream, clone=clone)

from __future__ import annotations

import re
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

from ..subprocess_runner import no_console_window_kwargs

_IDENTITY = ("-c", "user.name=charlie-work", "-c", "user.email=charlie-work@localhost")

GIT_TIMEOUT_SECONDS = 300


_PUSH_REJECTED = re.compile(r"\[(?:remote )?rejected\]")


class AuxBranchError(RuntimeError):
    def __init__(self, message: str, *, rejected: bool = False) -> None:
        super().__init__(message)
        self.rejected = rejected


def _git(
    repo: Path, *args: str, stdin: str | None = None, env: Mapping[str, str] | None = None
) -> str:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=repo,
            env=None if env is None else dict(env),
            input=None if stdin is None else stdin.encode("utf-8"),
            capture_output=True,
            check=False,
            timeout=GIT_TIMEOUT_SECONDS,
            **no_console_window_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AuxBranchError(f"git {' '.join(args[:2])} could not run: {exc}") from exc
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip()
        raise AuxBranchError(
            f"git {' '.join(args[:2])} failed: {detail}",
            rejected=_PUSH_REJECTED.search(detail) is not None,
        )
    return proc.stdout.decode("utf-8", "replace").strip()


def push_file_branch(
    repo: Path,
    branch: str,
    filename: str,
    content: str,
    *,
    force: bool = False,
    env: Mapping[str, str] | None = None,
) -> str:
    blob = _git(repo, "hash-object", "-w", "--stdin", stdin=content, env=env)
    tree = _git(repo, "mktree", stdin=f"100644 blob {blob}\t{filename}\n", env=env)
    commit = _git(repo, *_IDENTITY, "commit-tree", tree, "-m", f"{filename} for {branch}", env=env)
    refspec = f"{'+' if force else ''}{commit}:refs/heads/{branch}"
    _git(repo, "push", "--quiet", "origin", refspec, env=env)
    return commit


def push_head(repo: Path, branch: str, *, env: Mapping[str, str] | None = None) -> None:
    _git(repo, "push", "--quiet", "origin", f"HEAD:refs/heads/{branch}", env=env)


def fast_forward(repo: Path, branch: str, *, env: Mapping[str, str] | None = None) -> str:
    _git(repo, "fetch", "--quiet", "origin", f"refs/heads/{branch}", env=env)
    _git(repo, "merge", "--quiet", "--ff-only", "FETCH_HEAD", env=env)
    return _git(repo, "rev-parse", "HEAD", env=env)


def remote_heads(
    repo: Path, branches: Sequence[str], *, env: Mapping[str, str] | None = None
) -> dict[str, str]:
    refs = [f"refs/heads/{branch}" for branch in branches]
    heads: dict[str, str] = {}
    for line in _git(repo, "ls-remote", "origin", *refs, env=env).splitlines():
        sha, _, ref = line.partition("\t")
        heads[ref.removeprefix("refs/heads/")] = sha
    return heads


def read_file_branch(
    repo: Path, branch: str, filename: str, *, env: Mapping[str, str] | None = None
) -> str | None:
    try:
        _git(repo, "fetch", "--quiet", "origin", f"refs/heads/{branch}", env=env)
        return _git(repo, "show", f"FETCH_HEAD:{filename}", env=env)
    except AuxBranchError:
        return None


def delete_branch(repo: Path, branch: str, *, env: Mapping[str, str] | None = None) -> bool:
    try:
        _git(repo, "push", "--quiet", "origin", f":refs/heads/{branch}", env=env)
    except AuxBranchError:
        return False
    return True

"""Single-file branches: the channel between the daemon and a cloud session.

A cloud session cannot read the orchestrator host's files and the host cannot
read the session's. Both can push and fetch branches of the repo, so a prompt
or an outcome travels as a branch holding one file in one parentless commit.

Every function takes the environment its git processes run in. ``None`` is this
process's own; the watcher passes one that holds no secret (see ``watch``).
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

from ..subprocess_runner import no_console_window_kwargs

_IDENTITY = ("-c", "user.name=charlie-work", "-c", "user.email=charlie-work@localhost")

# A stalled push or fetch must surface as an error rather than block its caller.
GIT_TIMEOUT_SECONDS = 300


# What git prints for a ref the remote refused (a non-fast-forward, a protected
# branch, a hook that declines on the remote, which prints ``[remote rejected]``).
# An unreachable remote prints neither, and neither does a local pre-push hook that
# fails: that push is tagged CLOUD_UNAVAILABLE.
_PUSH_REJECTED = re.compile(r"\[(?:remote )?rejected\]")


class AuxBranchError(RuntimeError):
    """A git step of an aux-branch operation failed.

    ``rejected`` is true when the remote refused a push, as opposed to a step
    that could not run, timed out, or could not reach the remote.
    """

    def __init__(self, message: str, *, rejected: bool = False) -> None:
        super().__init__(message)
        self.rejected = rejected


def _git(
    repo: Path, *args: str, stdin: str | None = None, env: Mapping[str, str] | None = None
) -> str:
    # Bytes, not text mode: text mode rewrites every newline written to git's
    # stdin as CRLF on Windows, which corrupts blob content and mktree paths.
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
    # A file the cloud session wrote may not be UTF-8; let the caller reject it.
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
    """Push ``content`` as ``filename`` in a parentless commit on ``branch``; return the commit.

    The commit is parentless, so it can only replace an existing ``branch``
    with ``force``; without it the push is rejected as a non-fast-forward.
    """
    blob = _git(repo, "hash-object", "-w", "--stdin", stdin=content, env=env)
    tree = _git(repo, "mktree", stdin=f"100644 blob {blob}\t{filename}\n", env=env)
    commit = _git(repo, *_IDENTITY, "commit-tree", tree, "-m", f"{filename} for {branch}", env=env)
    refspec = f"{'+' if force else ''}{commit}:refs/heads/{branch}"
    _git(repo, "push", "--quiet", "origin", refspec, env=env)
    return commit


def push_head(repo: Path, branch: str, *, env: Mapping[str, str] | None = None) -> None:
    """Push the checkout's HEAD to origin's ``branch``. A non-fast-forward raises."""
    _git(repo, "push", "--quiet", "origin", f"HEAD:refs/heads/{branch}", env=env)


def fast_forward(repo: Path, branch: str, *, env: Mapping[str, str] | None = None) -> str:
    """Fast-forward the checkout to origin's ``branch``; return the new HEAD commit."""
    _git(repo, "fetch", "--quiet", "origin", f"refs/heads/{branch}", env=env)
    _git(repo, "merge", "--quiet", "--ff-only", "FETCH_HEAD", env=env)
    return _git(repo, "rev-parse", "HEAD", env=env)


def remote_heads(
    repo: Path, branches: Sequence[str], *, env: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Map each of ``branches`` that exists on origin to its head commit (one network call)."""
    refs = [f"refs/heads/{branch}" for branch in branches]
    heads: dict[str, str] = {}
    for line in _git(repo, "ls-remote", "origin", *refs, env=env).splitlines():
        sha, _, ref = line.partition("\t")
        heads[ref.removeprefix("refs/heads/")] = sha
    return heads


def read_file_branch(
    repo: Path, branch: str, filename: str, *, env: Mapping[str, str] | None = None
) -> str | None:
    """Return ``filename`` from origin's ``branch``, or None when either is absent."""
    try:
        _git(repo, "fetch", "--quiet", "origin", f"refs/heads/{branch}", env=env)
        return _git(repo, "show", f"FETCH_HEAD:{filename}", env=env)
    except AuxBranchError:
        return None


def delete_branch(repo: Path, branch: str, *, env: Mapping[str, str] | None = None) -> bool:
    """Delete ``branch`` on origin. False only when the push failed; already gone is True."""
    try:
        _git(repo, "push", "--quiet", "origin", f":refs/heads/{branch}", env=env)
    except AuxBranchError:
        return False
    return True

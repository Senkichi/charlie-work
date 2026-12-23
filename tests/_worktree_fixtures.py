from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

import _git_templates
from _git_leak_guard import assert_repo_scoped_config
from charlie_work.github import GitHubRunResult
from charlie_work.worktree import WorktreeCleanGH, create_worktree


@pytest.fixture(name="wt_scratch")
def _wt_scratch() -> Iterator[Path]:
    roots = []
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        roots.append(Path(local_appdata) / "Temp")
    roots.append(Path(tempfile.gettempdir()))
    root = min(roots, key=lambda p: len(str(p))) / "charlie-wt-scratch"
    root.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix="wt-", dir=root)).resolve()
    try:
        yield scratch
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    assert_repo_scoped_config(cwd, args)
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def _seed_staged_addition_bubble(repo_root: Path) -> None:
    subprocess.run(
        ["git", "fast-import", "--quiet"],
        cwd=repo_root,
        input=b"""\
commit refs/heads/feature
mark :1
committer Test User <test@example.test> 0 +0000
data <<MSG
add ancestor file
MSG
from refs/heads/main
M 100644 inline tracked.txt
data <<EOT
ancestor v0
EOT
commit refs/heads/main
mark :2
committer Test User <test@example.test> 0 +0000
data <<MSG
base changes tracked file
MSG
from :1
M 100644 inline tracked.txt
data <<EOT
main committed v1
EOT
commit refs/heads/main
mark :3
committer Test User <test@example.test> 0 +0000
data <<MSG
base adds new file
MSG
from :2
M 100644 inline new_file.txt
data <<EOT
base version
EOT
""",
        check=True,
        capture_output=True,
    )
    _git(repo_root, "checkout", "-f", "feature")


_TRACKED_VENV_BRANCH = "tracked-venv"


def _seed_tracked_venv_branch(repo_root: Path) -> str:
    subprocess.run(
        ["git", "fast-import", "--quiet"],
        cwd=repo_root,
        input=f"""\
commit refs/heads/{_TRACKED_VENV_BRANCH}
committer Test User <test@example.test> 0 +0000
data <<MSG
track a venv directory
MSG
from refs/heads/main
M 100644 inline .venv/pyvenv.cfg
data <<EOT
home = somewhere
EOT
""".encode(),
        check=True,
        capture_output=True,
    )
    return _TRACKED_VENV_BRANCH


def _seed_diverged_branch(
    repo_root: Path, branch: str, filename: str = "work.txt", content: str = "local work"
) -> str:
    subprocess.run(
        ["git", "fast-import", "--quiet"],
        cwd=repo_root,
        input=f"""\
commit refs/heads/{branch}
committer Test User <test@example.test> {int(time.time())} +0000
data <<MSG
worker commit on agent branch
MSG
from refs/heads/main
M 100644 inline {filename}
data <<EOT
{content}
EOT
""".encode(),
        check=True,
        capture_output=True,
    )
    return _git(repo_root, "rev-parse", f"refs/heads/{branch}").stdout.strip()


def _clone_repo(remote_repo: Path, repo_root: Path, *, fresh: bool = False) -> None:
    if not fresh and _git_templates.clone_repo(remote_repo, repo_root, build=_clone_repo_fresh):
        return
    _clone_repo_fresh(remote_repo, repo_root)


def _clone_repo_fresh(remote_repo: Path, repo_root: Path) -> None:
    subprocess.run(
        ["git", "clone", str(remote_repo), str(repo_root)],
        check=True,
        capture_output=True,
        text=True,
    )
    _git(repo_root, "config", "user.email", "test@example.test")
    _git(repo_root, "config", "user.name", "Test User")


def _init_repo(repo_root: Path, bare: bool = False, *, fresh: bool = False) -> None:
    if not fresh and _git_templates.init_repo(repo_root, bare=bare, build=_init_repo_fresh):
        return
    _init_repo_fresh(repo_root, bare)


def _init_repo_fresh(repo_root: Path, bare: bool = False) -> None:
    repo_root.mkdir(parents=True, exist_ok=True)
    run = lambda args: subprocess.run(  # noqa: E731
        args, cwd=repo_root, check=True, capture_output=True, text=True
    )
    if bare:
        temp_repo = repo_root.parent / f"{repo_root.name}-temp"
        temp_repo.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "init", "--initial-branch=main"],
            cwd=temp_repo,
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            ["git", "config", "user.email", "test@example.test"],
            cwd=temp_repo,
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "Test User"],
            cwd=temp_repo,
            check=True,
            capture_output=True,
            text=True,
        )
        (temp_repo / "README.md").write_text("hello\n", encoding="utf-8")
        subprocess.run(
            ["git", "add", "README.md"],
            cwd=temp_repo,
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            ["git", "commit", "-m", "initial commit"],
            cwd=temp_repo,
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            ["git", "clone", "--bare", str(temp_repo), str(repo_root)],
            check=True,
            capture_output=True,
            text=True,
        )
        import shutil

        shutil.rmtree(temp_repo, ignore_errors=True)
    else:
        run(["git", "init", "--initial-branch=main"])
        run(["git", "config", "user.email", "test@example.test"])
        run(["git", "config", "user.name", "Test User"])
        (repo_root / "README.md").write_text("hello\n", encoding="utf-8")
        run(["git", "add", "README.md"])
        run(["git", "commit", "-m", "initial commit"])


def _init_repo_with_origin(repo_root: Path, remote_url: str, *, fresh: bool = False) -> None:
    if not fresh and _git_templates.init_repo_with_origin(
        repo_root, remote_url, build=_init_repo_fresh
    ):
        return
    _init_repo_fresh(repo_root)
    _git(repo_root, "remote", "add", "origin", remote_url)


def _init_bare_remote_and_clone(tmp_path: Path, *, fresh: bool = False) -> tuple[Path, Path]:
    if not fresh:
        pair = _git_templates.bare_remote_and_clone(
            tmp_path, build=_init_bare_remote_and_clone_fresh
        )
        if pair is not None:
            return pair
    return _init_bare_remote_and_clone_fresh(tmp_path)


def _init_bare_remote_and_clone_fresh(tmp_path: Path) -> tuple[Path, Path]:
    remote = tmp_path / "remote"
    remote.mkdir(parents=True, exist_ok=True)
    _git(remote, "init", "--bare", "--initial-branch=main")
    clone = tmp_path / "clone"
    clone.mkdir(parents=True, exist_ok=True)
    _git(clone, "init", "--initial-branch=main")
    _git(clone, "config", "user.email", "test@example.test")
    _git(clone, "config", "user.name", "Test User")
    _git(clone, "config", "commit.gpgSign", "false")
    _git(clone, "remote", "add", "origin", str(remote))
    (clone / "README.md").write_text("hello\n", encoding="utf-8")
    _git(clone, "add", "README.md")
    _git(clone, "commit", "-m", "initial commit")
    _git(clone, "push", "-u", "origin", "main")
    return remote, clone


def _clone_with_pushed_branch(tmp_path: Path, branch: str) -> tuple[Path, Path]:
    remote = tmp_path / "remote.git"
    _init_repo(remote, bare=True)
    repo_root = tmp_path / "repo"
    _clone_repo(remote, repo_root)
    _git(repo_root, "branch", branch)
    _git(repo_root, "push", "origin", branch)
    return remote, repo_root


def _push_sibling_commit(remote: Path, tmp_path: Path, branch: str, filename: str) -> str:
    other = tmp_path / "other-clone"
    if not other.exists():
        _clone_repo(remote, other)
        _git(other, "checkout", "-b", branch, f"origin/{branch}")
    else:
        _git(other, "fetch", "origin", branch)
        _git(other, "reset", "--hard", f"origin/{branch}")
    (other / filename).write_text(f"{filename}\n", encoding="utf-8")
    _git(other, "add", filename)
    _git(other, "commit", "-m", f"remote advance {filename}")
    pushed_sha = _git(other, "rev-parse", "HEAD").stdout.strip()
    _git(other, "push", "origin", branch)
    return pushed_sha


REJECTED_PUSH_MESSAGE = "push refused by test pre-receive hook"


def _reject_pushes(remote: Path) -> None:
    hooks = (remote / _git(remote, "rev-parse", "--git-path", "hooks").stdout.strip()).resolve()
    hooks.mkdir(parents=True, exist_ok=True)
    hook = hooks / "pre-receive"
    hook.write_bytes(f"#!/bin/sh\necho '{REJECTED_PUSH_MESSAGE}' >&2\nexit 1\n".encode())
    hook.chmod(0o755)


def _setup_completed_worktree(
    repo_root: Path, issue_number: int, dirty: bool = False
) -> tuple[Path, str]:
    branch = f"agent/issue-{issue_number}"
    info = create_worktree(repo_root, branch, base_ref="origin/main")
    (info.path / "feature.txt").write_text("feature\n", encoding="utf-8")
    _git(info.path, "add", "feature.txt")
    _git(info.path, "commit", "-m", "feature commit")
    if dirty:
        (info.path / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")
    return info.path, branch


class _FakeGH(WorktreeCleanGH):
    def __init__(
        self,
        pr_state: str = "MERGED",
        merged_at: str | None = "2026-07-13T01:33:43Z",
        head_sha: str | None = None,
        *,
        available: bool = True,
        error: str = "gh: could not resolve to a PullRequest",
        head_branch_prs: dict[str, list[int]] | None = None,
        issue_states: dict[int, str] | None = None,
    ) -> None:
        self.pr_state = pr_state
        self.merged_at = merged_at
        self.head_sha = head_sha
        self.available = available
        self.error = error
        self.head_branch_prs = head_branch_prs or {}
        self.issue_states = issue_states or {}
        self.calls: list[list[str]] = []

    def run(
        self, args: list[str], *, json_output: bool = False, allow_failure: bool = False
    ) -> GitHubRunResult:
        self.calls.append(list(args))
        if args[:2] == ["pr", "list"] and "--head" in args and json_output and allow_failure:
            if not self.available:
                return GitHubRunResult(
                    ok=False,
                    returncode=1,
                    stdout="",
                    stderr=self.error,
                    value=None,
                    error=self.error,
                )
            head = args[args.index("--head") + 1]
            return GitHubRunResult(
                ok=True,
                returncode=0,
                stdout="",
                stderr="",
                value=[{"number": number} for number in self.head_branch_prs.get(head, [])],
                error=None,
            )
        if args[:2] == ["pr", "view"] and json_output and allow_failure:
            if not self.available:
                return GitHubRunResult(
                    ok=False,
                    returncode=1,
                    stdout="",
                    stderr=self.error,
                    value=None,
                    error=self.error,
                )
            return GitHubRunResult(
                ok=True,
                returncode=0,
                stdout="",
                stderr="",
                value={
                    "state": self.pr_state,
                    "mergedAt": self.merged_at,
                    "headRefOid": self.head_sha,
                },
                error=None,
            )
        if args[:2] == ["issue", "view"] and json_output and allow_failure:
            if not self.available:
                return GitHubRunResult(
                    ok=False,
                    returncode=1,
                    stdout="",
                    stderr=self.error,
                    value=None,
                    error=self.error,
                )
            try:
                issue_number = int(args[2])
            except (IndexError, ValueError):
                issue_number = -1
            return GitHubRunResult(
                ok=True,
                returncode=0,
                stdout="",
                stderr="",
                value={"state": self.issue_states.get(issue_number, "OPEN")},
                error=None,
            )
        return GitHubRunResult(
            ok=False,
            returncode=1,
            stdout="",
            stderr="",
            value=None,
            error="unexpected fake gh command",
        )

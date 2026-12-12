"""LocalFileGitHub's answers for operations that need a GitHub remote.

Later units add one null mixin per new sub-protocol here, each mirroring
exactly one sub-protocol and holding only null answers, never logic. The
sanctioned pattern is the "compose into the class (delegation or mixin)"
redirect in ``src/charlie_work/attachment_contracts/redirect.py``.
"""

from __future__ import annotations

from typing import NoReturn

from ci_fleet.github import GitHubError

from charlie_work.github_capabilities._base import GitHubRunResult

NO_REMOTE = "local-file issue source: this repo has no GitHub remote"


def no_remote_result() -> GitHubRunResult:
    return GitHubRunResult(ok=False, returncode=1, stdout="", stderr="", error=NO_REMOTE)


def refuse_no_remote(op: str) -> NoReturn:
    raise GitHubError(f"{NO_REMOTE} ({op})")

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from charlie_work import github as github_module


class _FakeGitHub:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.pr_comment_calls: list[tuple[int, str]] = []

    def name_with_owner(self) -> str:
        return "owner/repo"

    def pr_view(self, number: int) -> dict[str, Any]:
        return {
            "number": number,
            "title": "Fix search",
            "url": "https://example.test/pull/1",
            "headRefName": "agent/issue-1-fix-search",
            "baseRefName": "main",
            "headRefOid": "sha-abc",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #1\n\nTests: regression coverage added.",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        }

    def pr_diff(self, number: int) -> str:
        return "diff content"

    def pr_comment(self, number: int, body_file: Path) -> None:
        self.pr_comment_calls.append((number, body_file.read_text(encoding="utf-8")))

    def pr_discussion(
        self, pr_number: int, surface: str = "issue_comments"
    ) -> list[dict[str, Any]] | None:
        return []

    def add_issue_label(self, number: int, label: str) -> bool:
        return True

    def remove_issue_label(self, number: int, label: str) -> bool:
        return True

    def commit(self, sha: str) -> github_module.GitHubRunResult:
        return github_module.GitHubRunResult(
            ok=False,
            returncode=1,
            stdout="",
            stderr="",
            value=None,
            error=f"commit {sha} not modeled by _FakeGitHub",
        )


def _make_repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    state_dir = tmp_path / ".var" / "charlie-work"
    state_dir.mkdir(parents=True)
    (state_dir / "state.json").write_text(
        json.dumps({"version": 1, "issues": {}, "prs": {}, "events": []}),
        encoding="utf-8",
    )
    return tmp_path

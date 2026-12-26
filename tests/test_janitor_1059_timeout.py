from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from _run_captured_fakes import monkeypatch_run_captured

from charlie_work.config import TestAdequacyConfig
from charlie_work.cross_pr_revert import (
    CrossPrRevertStatus,
    detect_cross_pr_revert,
)
from charlie_work.janitor import (
    _get_unpushed_commit_info,
    check_operator_containment,
)


def _init_repo(repo_root: Path) -> None:
    repo_root.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "--initial-branch=main"], cwd=repo_root, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )


def _green_pr(**overrides) -> dict:
    base = {
        "number": 456,
        "title": "fix: search is broken",
        "url": "https://example.test/pull/456",
        "headRefName": "agent/issue-123-fix-search",
        "headRefOid": "abc123",
        "baseRefName": "main",
        "body": "Closes #123.\n\nTests: added unit tests for the search path.",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "additions": 10,
        "deletions": 5,
        "isCrossRepository": False,
    }
    base.update(overrides)
    return base


def _timeout_subprocess_run(*_args: object, **_kwargs: object):
    raise subprocess.TimeoutExpired(["git"], 60)


def test_check_no_op_rework_timeout_returns_false_not_hang(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work import janitor as janitor_module

    repo = tmp_path / "repo"
    _init_repo(repo)

    pr = _green_pr(
        headRefOid="def456",
        headRefName="agent/issue-123-fix",
        baseRefName="main",
    )
    pr_state = {
        "decision": "request_changes",
        "reviewed_head_sha": "abc123",
    }

    monkeypatch.setattr("subprocess.run", _timeout_subprocess_run)
    monkeypatch_run_captured(monkeypatch, _timeout_subprocess_run)

    failures: list[str] = []
    warnings: list[str] = []
    result = janitor_module._check_no_op_rework(
        pr,
        pr_state,
        failures,
        warnings,
        repo,
        pr_diff=None,
        review_decision={"decision": "request_changes"},
        test_adequacy=TestAdequacyConfig(),
    )

    assert result is False
    assert any("Could not verify whether PR head advance" in w for w in warnings)


def test_detect_cross_pr_revert_timeout_returns_undetermined_not_hang(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()

    pr = _green_pr(headRefName="agent/issue-1-fix", baseRefName="main")

    monkeypatch.setattr("subprocess.run", _timeout_subprocess_run)
    monkeypatch_run_captured(monkeypatch, _timeout_subprocess_run)

    result = detect_cross_pr_revert(pr, repo)
    assert result.status is CrossPrRevertStatus.UNDETERMINED
    assert result.blocks_merge is True


def test_check_operator_containment_timeout_returns_empty_not_hang(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)

    monkeypatch.setattr("subprocess.run", _timeout_subprocess_run)
    monkeypatch_run_captured(monkeypatch, _timeout_subprocess_run)

    result = check_operator_containment(repo, "diff --git a/f b/f\n", 999)
    assert result == ()


def test_get_unpushed_commit_info_timeout_returns_none_not_hang(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)

    monkeypatch.setattr("subprocess.run", _timeout_subprocess_run)
    monkeypatch_run_captured(monkeypatch, _timeout_subprocess_run)

    result = _get_unpushed_commit_info("agent/issue-1-fix", repo)
    assert result is None

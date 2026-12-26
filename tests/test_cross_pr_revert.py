from __future__ import annotations

import logging
from pathlib import Path

import pytest

from charlie_work.cross_pr_revert import (
    CrossPrRevertStatus,
    detect_cross_pr_revert,
)
from charlie_work.subprocess_runner import RunResult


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


def _ok(stdout: str = "") -> RunResult:
    return RunResult(returncode=0, stdout=stdout, stderr="", error=None)


def _fail(returncode: int = 1) -> RunResult:
    return RunResult(
        returncode=returncode,
        stdout="",
        stderr="err",
        error=f"command exited {returncode}",
    )


def _make_repo_root(tmp_path: Path) -> Path:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    (repo_root / ".git").mkdir()
    return repo_root


def test_detect_cross_pr_revert_skips_invalid_head_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work import cross_pr_revert as cross_pr_revert_module

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    (repo_root / ".git").mkdir()

    pr = _green_pr(headRefName="--upload-pack=evil")

    def _fail_if_called(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("run_captured should not be called with invalid refs")

    monkeypatch.setattr(cross_pr_revert_module, "run_captured", _fail_if_called)

    result = detect_cross_pr_revert(pr, repo_root)
    assert result.status is CrossPrRevertStatus.UNDETERMINED
    assert result.blocks_merge is True


def test_detect_cross_pr_revert_skips_invalid_base_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work import cross_pr_revert as cross_pr_revert_module

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    (repo_root / ".git").mkdir()

    pr = _green_pr(headRefName="agent/issue-1-fix", baseRefName="--upload-pack=evil")

    def _fail_if_called(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("run_captured should not be called with invalid refs")

    monkeypatch.setattr(cross_pr_revert_module, "run_captured", _fail_if_called)

    result = detect_cross_pr_revert(pr, repo_root)
    assert result.status is CrossPrRevertStatus.UNDETERMINED
    assert result.blocks_merge is True


def test_detect_cross_pr_revert_warns_on_invalid_ref(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    (repo_root / ".git").mkdir()

    pr = _green_pr(headRefName="--upload-pack=evil")

    with caplog.at_level(logging.WARNING, logger="charlie_work.cross_pr_revert"):
        result = detect_cross_pr_revert(pr, repo_root)

    assert result.status is CrossPrRevertStatus.UNDETERMINED
    assert result.blocks_merge is True
    assert result.reason is not None
    assert "ref validation failed" in result.reason
    assert any(
        "detect_cross_pr_revert" in record.message and "not a valid git ref name" in record.message
        for record in caplog.records
    )


def test_detect_cross_pr_revert_fetch_failure_is_undetermined(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work import cross_pr_revert as cross_pr_revert_module

    repo_root = _make_repo_root(tmp_path)
    pr = _green_pr()

    def _fake_run_captured(argv: list[str], **_kwargs: object) -> RunResult:
        if argv[1] == "fetch":
            return _fail(returncode=1)
        raise AssertionError(f"unexpected git call after fetch failure: {argv}")

    monkeypatch.setattr(cross_pr_revert_module, "run_captured", _fake_run_captured)

    result = detect_cross_pr_revert(pr, repo_root)
    assert result.status is CrossPrRevertStatus.UNDETERMINED
    assert result.blocks_merge is True
    assert result.reason is not None
    assert "git fetch" in result.reason


def test_detect_cross_pr_revert_rev_list_failure_is_undetermined(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work import cross_pr_revert as cross_pr_revert_module

    repo_root = _make_repo_root(tmp_path)
    pr = _green_pr()

    def _fake_run_captured(argv: list[str], **_kwargs: object) -> RunResult:
        if argv[1] == "fetch":
            return _ok()
        if argv[1] == "rev-list":
            return _fail(returncode=1)
        raise AssertionError(f"unexpected git call: {argv}")

    monkeypatch.setattr(cross_pr_revert_module, "run_captured", _fake_run_captured)

    result = detect_cross_pr_revert(pr, repo_root)
    assert result.status is CrossPrRevertStatus.UNDETERMINED
    assert result.blocks_merge is True
    assert result.reason is not None
    assert "rev-list" in result.reason


def test_detect_cross_pr_revert_per_commit_log_failure_is_undetermined(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work import cross_pr_revert as cross_pr_revert_module

    repo_root = _make_repo_root(tmp_path)
    pr = _green_pr()

    def _fake_run_captured(argv: list[str], **_kwargs: object) -> RunResult:
        if argv[1] == "fetch":
            return _ok()
        if argv[1] == "rev-list":
            return _ok(stdout="deadbeef\n")
        if argv[1] == "log" and argv[2] == "-1":
            return _fail(returncode=1)
        raise AssertionError(f"unexpected git call: {argv}")

    monkeypatch.setattr(cross_pr_revert_module, "run_captured", _fake_run_captured)

    result = detect_cross_pr_revert(pr, repo_root)
    assert result.status is CrossPrRevertStatus.UNDETERMINED
    assert result.blocks_merge is True
    assert result.reason is not None
    assert "could not inspect" in result.reason


def test_detect_cross_pr_revert_oserror_is_undetermined_and_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from charlie_work import cross_pr_revert as cross_pr_revert_module

    repo_root = _make_repo_root(tmp_path)
    pr = _green_pr()

    def _raise_oserror(*_args: object, **_kwargs: object) -> RunResult:
        raise OSError("disk hiccup")

    monkeypatch.setattr(cross_pr_revert_module, "run_captured", _raise_oserror)

    with caplog.at_level(logging.WARNING, logger="charlie_work.cross_pr_revert"):
        result = detect_cross_pr_revert(pr, repo_root)

    assert result.status is CrossPrRevertStatus.UNDETERMINED
    assert result.blocks_merge is True
    assert result.reason is not None
    assert "OS error" in result.reason
    assert any(
        "detect_cross_pr_revert" in record.message and "OS error" in record.message
        for record in caplog.records
    )


def test_detect_cross_pr_revert_no_repo_root_is_clean(tmp_path: Path) -> None:
    pr = _green_pr()
    result = detect_cross_pr_revert(pr, None)
    assert result.status is CrossPrRevertStatus.CLEAN
    assert result.blocks_merge is False


def test_detect_cross_pr_revert_not_a_git_repo_is_clean(tmp_path: Path) -> None:
    not_a_repo = tmp_path / "not-a-repo"
    not_a_repo.mkdir()
    pr = _green_pr()
    result = detect_cross_pr_revert(pr, not_a_repo)
    assert result.status is CrossPrRevertStatus.CLEAN
    assert result.blocks_merge is False


def test_detect_cross_pr_revert_missing_refs_is_clean(tmp_path: Path) -> None:
    repo_root = _make_repo_root(tmp_path)
    pr = _green_pr(headRefName=None, baseRefName=None)
    result = detect_cross_pr_revert(pr, repo_root)
    assert result.status is CrossPrRevertStatus.CLEAN
    assert result.blocks_merge is False


def test_detect_cross_pr_revert_clean_when_no_branch_commits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work import cross_pr_revert as cross_pr_revert_module

    repo_root = _make_repo_root(tmp_path)
    pr = _green_pr()

    def _fake_run_captured(argv: list[str], **_kwargs: object) -> RunResult:
        if argv[1] == "fetch":
            return _ok()
        if argv[1] == "rev-list":
            return _ok(stdout="")
        raise AssertionError(f"unexpected git call: {argv}")

    monkeypatch.setattr(cross_pr_revert_module, "run_captured", _fake_run_captured)

    result = detect_cross_pr_revert(pr, repo_root)
    assert result.status is CrossPrRevertStatus.CLEAN
    assert result.blocks_merge is False
    assert result.reason is None


def test_detect_cross_pr_revert_clean_on_explicit_marker(tmp_path: Path) -> None:
    repo_root = _make_repo_root(tmp_path)
    pr = _green_pr(body="Closes #123\n\nallow-revert: intentional revert of feature C")
    result = detect_cross_pr_revert(pr, repo_root)
    assert result.status is CrossPrRevertStatus.CLEAN
    assert result.blocks_merge is False
    assert result.reason is None


def test_detect_cross_pr_revert_detected_returns_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work import cross_pr_revert as cross_pr_revert_module

    repo_root = _make_repo_root(tmp_path)
    pr = _green_pr()
    revert_sha = "cafebabe1234567890"
    base_sha = "feedface1234567890"

    def _fake_run_captured(argv: list[str], **_kwargs: object) -> RunResult:
        if argv[1] == "fetch":
            return _ok()
        if argv[1] == "rev-list":
            return _ok(stdout=f"{revert_sha}\n")
        if (
            argv[1] == "log"
            and argv[2] == "-1"
            and argv[3] == "--format=%s"
            and argv[4] == revert_sha
        ):
            return _ok(stdout='Revert "feature C"')
        if argv[1] == "log" and argv[3] == "--format=%H":
            return _ok(stdout=f"{base_sha}\n")
        if argv[1] == "log" and argv[2] == "-1" and argv[4] == base_sha:
            return _ok(stdout="feature C")
        raise AssertionError(f"unexpected git call: {argv}")

    monkeypatch.setattr(cross_pr_revert_module, "run_captured", _fake_run_captured)

    result = detect_cross_pr_revert(pr, repo_root)
    assert result.status is CrossPrRevertStatus.REVERT_DETECTED
    assert result.blocks_merge is True
    assert result.reason is not None
    assert "feature C" in result.reason
    assert "allow-revert" in result.reason

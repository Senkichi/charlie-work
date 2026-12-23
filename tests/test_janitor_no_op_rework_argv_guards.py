from __future__ import annotations

from pathlib import Path

import pytest
from _janitor_fixtures import _config, _green_checks, _green_pr

from charlie_work.janitor import JanitorVerdict, _calculate_patch_id, run_janitor


def test_no_op_rework_warns_on_flag_like_reviewed_head_sha() -> None:
    pr = _green_pr(headRefOid="abc123")
    pr_state = {
        "decision": "request_changes",
        "reviewed_head_sha": "--exec=foo",
    }

    verdict = run_janitor(
        pr,
        _green_checks(),
        _config(),
        pr_state=pr_state,
        repo_root=Path.cwd(),
        review_decision=pr_state,
    )

    assert isinstance(verdict, JanitorVerdict)
    assert not verdict.is_no_op_rework
    assert any("_check_no_op_rework reviewed_head_sha" in w for w in verdict.warnings)


def test_no_op_rework_warns_on_non_hex_reviewed_head_sha() -> None:
    pr = _green_pr(headRefOid="abc123")
    pr_state = {
        "decision": "request_changes",
        "reviewed_head_sha": "not-a-sha!",
    }

    verdict = run_janitor(
        pr,
        _green_checks(),
        _config(),
        pr_state=pr_state,
        repo_root=Path.cwd(),
        review_decision=pr_state,
    )

    assert isinstance(verdict, JanitorVerdict)
    assert not verdict.is_no_op_rework
    assert any("_check_no_op_rework reviewed_head_sha" in w for w in verdict.warnings)


def test_no_op_rework_warns_on_flag_like_current_head_sha() -> None:
    pr = _green_pr(headRefOid="--upload-pack=evil")
    pr_state = {
        "decision": "request_changes",
        "reviewed_head_sha": "abc123",
    }

    verdict = run_janitor(
        pr,
        _green_checks(),
        _config(),
        pr_state=pr_state,
        repo_root=Path.cwd(),
        review_decision=pr_state,
    )

    assert isinstance(verdict, JanitorVerdict)
    assert not verdict.is_no_op_rework
    assert any("_check_no_op_rework current_head_sha" in w for w in verdict.warnings)


def test_no_op_rework_warns_on_flag_like_head_ref() -> None:
    pr = _green_pr(headRefOid="def456", headRefName="--exec=foo")
    pr_state = {
        "decision": "request_changes",
        "reviewed_head_sha": "abc123",
    }

    verdict = run_janitor(
        pr,
        _green_checks(),
        _config(),
        pr_state=pr_state,
        repo_root=Path.cwd(),
        review_decision=pr_state,
    )

    assert isinstance(verdict, JanitorVerdict)
    assert not verdict.is_no_op_rework
    assert any("_check_no_op_rework head_ref (merge-only)" in w for w in verdict.warnings)


def test_no_op_rework_warns_on_flag_like_base_ref() -> None:
    pr = _green_pr(headRefOid="def456", headRefName="agent/issue-1-fix", baseRefName="--exec=bar")
    pr_state = {
        "decision": "request_changes",
        "reviewed_head_sha": "abc123",
    }

    verdict = run_janitor(
        pr,
        _green_checks(),
        _config(),
        pr_state=pr_state,
        repo_root=Path.cwd(),
        review_decision=pr_state,
    )

    assert isinstance(verdict, JanitorVerdict)
    assert not verdict.is_no_op_rework
    assert any("_check_no_op_rework base_ref (merge-only)" in w for w in verdict.warnings)


def test_no_op_rework_accepts_valid_sha_and_ref_values(tmp_path: Path) -> None:
    pr = _green_pr(headRefOid="def456", headRefName="agent/issue-1-fix", baseRefName="main")
    pr_state = {
        "decision": "request_changes",
        "reviewed_head_sha": "abc123",
    }

    verdict = run_janitor(
        pr,
        _green_checks(),
        _config(),
        pr_state=pr_state,
        repo_root=tmp_path,
        review_decision=pr_state,
    )

    assert isinstance(verdict, JanitorVerdict)
    assert not verdict.is_no_op_rework
    assert any("git fetch/rev-list failed" in w for w in verdict.warnings)


def test_no_op_rework_warns_on_flag_like_head_ref_patch_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from charlie_work import janitor as janitor_module

    diff = """diff --git a/test.txt b/test.txt
index 1234567..abcdef0 100644
--- a/test.txt
+++ b/test.txt
@@ -1,2 +1,2 @@
 line 1
-line 2
+line 2 modified
"""
    current_patch_id = _calculate_patch_id(diff)
    pr = _green_pr(headRefName="--upload-pack=evil")
    pr_state = {
        "decision": "request_changes",
        "reviewed_patch_id": current_patch_id,
    }

    def _fail_if_called(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("_get_unpushed_commit_info should not be called with an invalid ref")

    monkeypatch.setattr(janitor_module, "_get_unpushed_commit_info", _fail_if_called)

    verdict = run_janitor(
        pr,
        _green_checks(),
        _config(),
        pr_state=pr_state,
        repo_root=Path.cwd(),
        pr_diff=diff,
        review_decision=pr_state,
    )

    assert verdict.ok is False
    assert any("_check_no_op_rework head_ref (patch-id)" in w for w in verdict.warnings)


def test_no_op_rework_warns_on_flag_like_base_ref_patch_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from charlie_work import janitor as janitor_module

    diff = """diff --git a/test.txt b/test.txt
index 1234567..abcdef0 100644
--- a/test.txt
+++ b/test.txt
@@ -1,2 +1,2 @@
 line 1
-line 2
+line 2 modified
"""
    current_patch_id = _calculate_patch_id(diff)
    pr = _green_pr(headRefName="agent/issue-1-fix", baseRefName="--upload-pack=evil")
    pr_state = {
        "decision": "request_changes",
        "reviewed_patch_id": current_patch_id,
    }

    def _fail_if_called(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("_get_unpushed_commit_info should not be called with an invalid ref")

    monkeypatch.setattr(janitor_module, "_get_unpushed_commit_info", _fail_if_called)

    verdict = run_janitor(
        pr,
        _green_checks(),
        _config(),
        pr_state=pr_state,
        repo_root=Path.cwd(),
        pr_diff=diff,
        review_decision=pr_state,
    )

    assert verdict.ok is False
    assert any("_check_no_op_rework base_ref (patch-id)" in w for w in verdict.warnings)


def test_no_op_rework_warns_on_flag_like_head_ref_sha_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from charlie_work import janitor as janitor_module

    pr = _green_pr(headRefOid="abc123", headRefName="--upload-pack=evil")
    pr_state = {
        "decision": "request_changes",
        "reviewed_head_sha": "abc123",
    }

    def _fail_if_called(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("_get_unpushed_commit_info should not be called with an invalid ref")

    monkeypatch.setattr(janitor_module, "_get_unpushed_commit_info", _fail_if_called)

    verdict = run_janitor(
        pr,
        _green_checks(),
        _config(),
        pr_state=pr_state,
        repo_root=Path.cwd(),
        review_decision=pr_state,
    )

    assert verdict.ok is False
    assert any("_check_no_op_rework head_ref (sha-match)" in w for w in verdict.warnings)


def test_no_op_rework_warns_on_flag_like_base_ref_sha_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from charlie_work import janitor as janitor_module

    pr = _green_pr(
        headRefOid="abc123", headRefName="agent/issue-1-fix", baseRefName="--upload-pack=evil"
    )
    pr_state = {
        "decision": "request_changes",
        "reviewed_head_sha": "abc123",
    }

    def _fail_if_called(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("_get_unpushed_commit_info should not be called with an invalid ref")

    monkeypatch.setattr(janitor_module, "_get_unpushed_commit_info", _fail_if_called)

    verdict = run_janitor(
        pr,
        _green_checks(),
        _config(),
        pr_state=pr_state,
        repo_root=Path.cwd(),
        review_decision=pr_state,
    )

    assert verdict.ok is False
    assert any("_check_no_op_rework base_ref (sha-match)" in w for w in verdict.warnings)

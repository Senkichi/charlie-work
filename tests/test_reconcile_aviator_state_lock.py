"""The stale-blocked requeue-cap check must not re-take the state lock that
``_reconcile_locked`` already holds."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from _reconcile_fixtures import (
    FakeGitHub,
    _AVIATOR_FAILURE_OUTPUT,
    _aviator_check_run,
    _passing_check_run,
    _pr,
    _write_review_decision,
)
from charlie_work import state as state_module
from charlie_work.config import OrchestratorConfig
from charlie_work.paths import runtime_paths
from charlie_work.reconcile import detect_aviator_stale_blocked
from charlie_work.state import load_state, save_state
from charlie_work.workflow import OrchestratorApp


def _config() -> OrchestratorConfig:
    config = OrchestratorConfig()
    return replace(config, auto_merge=replace(config.auto_merge, mergequeue_label="mergequeue"))


def _stale_blocked_gh() -> FakeGitHub:
    pr = {**_pr(1408, "OPEN"), "headRefOid": "sha-1408", "labels": [{"name": "blocked"}]}
    gh = FakeGitHub(prs=[pr], issues=[])
    gh.check_runs_by_sha["sha-1408"] = [
        _aviator_check_run("failure", _AVIATOR_FAILURE_OUTPUT, run_id=1),
        _passing_check_run("Tests passed", run_id=2),
    ]
    return gh


@pytest.mark.parametrize("fix", [False, True])
def test_reconcile_stale_blocked_approved_pr_is_not_deferred_by_own_state_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fix: bool
) -> None:
    # Keep the test fast: the self-deadlock otherwise waits out the full
    # 30 s lock budget before StateLockBusy.
    monkeypatch.setattr(state_module, "_LOCK_TIMEOUT_SECONDS", 1)
    config = _config()
    assert config.auto_merge.mergequeue_requeue_cap > 0
    gh = _stale_blocked_gh()
    _write_review_decision(
        tmp_path, config, 1408, {"decision": "approved", "reviewed_head_sha": "sha-1408"}
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, gh)

    result = app.reconcile(fix=fix)

    assert "state lock held" not in result.message, result.message
    kinds = [item["kind"] for item in result.data["drift"]]
    assert "aviator_stale_blocked" in kinds
    if fix:
        assert (1408, "blocked") in gh.pr_labels_removed
        assert (1408, "mergequeue") in gh.pr_labels_added


def test_reconcile_stale_blocked_at_requeue_cap_still_suppresses_readd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(state_module, "_LOCK_TIMEOUT_SECONDS", 1)
    config = _config()
    gh = _stale_blocked_gh()
    _write_review_decision(
        tmp_path, config, 1408, {"decision": "approved", "reviewed_head_sha": "sha-1408"}
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.state_file.parent.mkdir(parents=True, exist_ok=True)
    state = load_state(paths.state_file)
    state["prs"]["1408"] = {
        "number": 1408,
        "status": "mergequeue",
        "consecutive_mergequeue_requeues": config.auto_merge.mergequeue_requeue_cap,
        "mergequeue_requeues_head_sha": "sha-1408",
    }
    save_state(paths.state_file, state)
    app = OrchestratorApp(tmp_path, paths, config, gh)

    result = app.reconcile(fix=True)

    assert "state lock held" not in result.message, result.message
    assert (1408, "blocked") in gh.pr_labels_removed
    assert (1408, "mergequeue") not in gh.pr_labels_added


def test_detect_aviator_stale_blocked_reads_cap_from_passed_state(tmp_path: Path) -> None:
    config = _config()
    gh = _stale_blocked_gh()
    _write_review_decision(
        tmp_path, config, 1408, {"decision": "approved", "reviewed_head_sha": "sha-1408"}
    )
    in_hand = {
        "prs": {
            "1408": {
                "number": 1408,
                "status": "mergequeue",
                "consecutive_mergequeue_requeues": config.auto_merge.mergequeue_requeue_cap,
                "mergequeue_requeues_head_sha": "sha-1408",
            }
        }
    }

    drift = detect_aviator_stale_blocked(gh, config, repo_root=tmp_path, state=in_hand)

    assert len(drift) == 1
    assert drift[0].remove_labels == ("blocked",)
    assert drift[0].add_labels == ()

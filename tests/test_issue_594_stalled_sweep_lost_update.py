from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import charlie_work.state as cw_state
import charlie_work.stalled_review_reap as cw_stalled_review_reap
from charlie_work.config import OrchestratorConfig, ReviewDispatchConfig, RuntimeConfig
from charlie_work.state import PASSIVE_OPEN_STATUS, load_state, save_state, state_lock
from charlie_work.workflow import _detect_and_handle_stalled_reviews
from charlie_work.write_gate import WriteGate

_THROTTLE_LINE = "You've hit your session limit · resets 4:40pm (America/Los_Angeles)\n"


@pytest.fixture(autouse=True)
def remove_review_checkout_double(
    monkeypatch: pytest.MonkeyPatch, autospec: Callable[..., Any]
) -> Any:
    return autospec(
        monkeypatch, cw_stalled_review_reap, "remove_review_checkout", return_value=True
    )


def _wg(state_file: Path, *, dry_run: bool = False) -> WriteGate:
    return WriteGate(dry_run=dry_run, state_path=state_file, repo="charlie-work")


def _write_throttled_reviewer(reviews_dir: Path, pr_number: int, tmp_path: Path) -> Path:
    log_path = reviews_dir / f"issue-{pr_number}-review.claude.log"
    log_path.write_text(_THROTTLE_LINE, encoding="utf-8")
    started = (datetime.now(UTC) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    sidecar = {
        "issue_number": pr_number,
        "branch": f"agent/issue-{pr_number}-fix",
        "worktree_path": str(tmp_path / "worktrees" / f"issue-{pr_number}"),
        "prompt_path": str(tmp_path / "prompt.md"),
        "command": ["claude", "-p"],
        "pid": 999999999,
        "started_at": started,
        "log_path": str(log_path),
        "error": None,
        "process_start_time": 1.0,
    }
    sidecar_path = reviews_dir / f"issue-{pr_number}.claude.json"
    sidecar_path.write_text(json.dumps(sidecar), encoding="utf-8")
    return sidecar_path


def _seed(tmp_path: Path) -> tuple[Path, Path, OrchestratorConfig, Path]:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    reviews_dir = tmp_path / "reviews"
    reviews_dir.mkdir(parents=True, exist_ok=True)
    config = OrchestratorConfig(review_dispatch=ReviewDispatchConfig(enabled=True))
    state_file = tmp_path / "state.json"
    state_file.write_text(
        json.dumps({"version": 1, "issues": {}, "prs": {}, "events": []}), encoding="utf-8"
    )
    started = (datetime.now(UTC) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    with state_lock(state_file):
        state = load_state(state_file)
        state["prs"]["100"] = {
            "number": 100,
            "review_dispatch_status": "review_dispatch_dispatched",
            "review_dispatched_at": started,
            "reviewer_pid": 999999999,
            "reviewer_process_start_time": 1.0,
        }
        state["prs"]["200"] = {
            "number": 200,
            "status": "escalated",
            "review_dispatch_attempt_count": 3,
            "review_dispatch_status": "review_dispatch_failed",
            "review_dispatch_failed_at": "2026-07-24T14:21:39Z",
        }
        save_state(state_file, state)
    return repo_root, reviews_dir, config, state_file


def test_stalled_sweep_does_not_clobber_concurrent_unescalate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, remove_review_checkout_double: Any
) -> None:
    repo_root, reviews_dir, config, state_file = _seed(tmp_path)
    _write_throttled_reviewer(reviews_dir, 100, tmp_path)

    real_iter_workers = cw_stalled_review_reap.iter_workers
    injected = {"done": False}

    def _injecting_iter_workers(reviews_dir_arg: Path):
        if not injected["done"]:
            injected["done"] = True
            with state_lock(state_file):
                fresh = load_state(state_file)
                fresh_pr = dict(fresh["prs"]["200"])
                fresh_pr["status"] = PASSIVE_OPEN_STATUS
                fresh_pr["review_dispatch_attempt_count"] = 0
                fresh_pr.pop("review_dispatch_failed_at", None)
                fresh["prs"]["200"] = fresh_pr
                save_state(state_file, fresh)
        return real_iter_workers(reviews_dir_arg)

    monkeypatch.setattr(cw_stalled_review_reap, "iter_workers", _injecting_iter_workers)

    _detect_and_handle_stalled_reviews(
        reviews_dir, state_file, config, repo_root, write_gate=_wg(state_file)
    )

    state = load_state(state_file)

    assert state["prs"]["100"].get("review_dispatch_status") is None
    assert state.get("reviewer_quota", {}).get("consecutive_probe_failures") == 1
    remove_review_checkout_double.assert_any_call(repo_root, 100, reviews_dir=reviews_dir)

    pr200 = state["prs"]["200"]
    assert pr200.get("status") == PASSIVE_OPEN_STATUS, (
        f"concurrent unescalate clobbered: pr.status={pr200.get('status')!r} "
        f"(expected {PASSIVE_OPEN_STATUS!r})"
    )
    assert pr200.get("review_dispatch_attempt_count") == 0, (
        f"concurrent unescalate clobbered: review_dispatch_attempt_count="
        f"{pr200.get('review_dispatch_attempt_count')!r} (expected 0)"
    )
    assert "review_dispatch_failed_at" not in pr200, (
        f"concurrent unescalate clobbered: stale review_dispatch_failed_at="
        f"{pr200.get('review_dispatch_failed_at')!r} restored"
    )


def test_stalled_sweep_events_survive_merge_when_ring_is_at_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, remove_review_checkout_double: Any
) -> None:
    repo_root, reviews_dir, config, state_file = _seed(tmp_path)
    _write_throttled_reviewer(reviews_dir, 100, tmp_path)

    ring_cap = 3
    config = OrchestratorConfig(
        review_dispatch=config.review_dispatch,
        runtime=RuntimeConfig(event_ring_size=ring_cap),
    )
    monkeypatch.setattr(cw_state, "EVENT_RING_SIZE", ring_cap)
    with state_lock(state_file):
        state = load_state(state_file)
        state["events"] = [
            {"at": f"2026-01-01T00:00:0{i}Z", "kind": "pre_existing", "payload": {}}
            for i in range(ring_cap)
        ]
        save_state(state_file, state)

    _detect_and_handle_stalled_reviews(
        reviews_dir, state_file, config, repo_root, write_gate=_wg(state_file)
    )

    state = load_state(state_file)

    assert state["prs"]["100"].get("review_dispatch_status") is None
    remove_review_checkout_double.assert_any_call(repo_root, 100, reviews_dir=reviews_dir)
    kinds = [e.get("kind") for e in state.get("events", [])]
    assert "review_dispatch_stalled" in kinds, (
        f"sweep's own event missing from merged ring at cap: kinds={kinds!r}"
    )
    assert len(state.get("events", [])) <= ring_cap


def test_orphaned_reap_sweep_does_not_clobber_concurrent_unescalate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, remove_review_checkout_double: Any
) -> None:
    from _fakes_github import FakeGitHub

    repo_root, reviews_dir, config, state_file = _seed(tmp_path)

    fake_gh = FakeGitHub()
    fake_gh.prs = [
        {
            "number": 100,
            "title": "Fix #1",
            "url": "https://example.test/pull/100",
            "headRefName": "agent/issue-1-fix",
            "baseRefName": "main",
            "headRefOid": "sha-100",
            "body": "Closes #1",
            "labels": [],
            "isCrossRepository": False,
            "state": "MERGED",
        }
    ]

    real_pr_view = fake_gh.pr_view
    injected = {"done": False}

    def _injecting_pr_view(number: int):
        if not injected["done"]:
            injected["done"] = True
            with state_lock(state_file):
                fresh = load_state(state_file)
                fresh_pr = dict(fresh["prs"]["200"])
                fresh_pr["status"] = PASSIVE_OPEN_STATUS
                fresh_pr["review_dispatch_attempt_count"] = 0
                fresh_pr.pop("review_dispatch_failed_at", None)
                fresh["prs"]["200"] = fresh_pr
                save_state(state_file, fresh)
        return real_pr_view(number)

    monkeypatch.setattr(fake_gh, "pr_view", _injecting_pr_view)

    from charlie_work.workflow import _reap_orphaned_review_checkouts

    reaped = _reap_orphaned_review_checkouts(
        fake_gh, repo_root, reviews_dir, state_file, config, write_gate=_wg(state_file)
    )

    assert reaped == [100]

    state = load_state(state_file)

    pr100 = state["prs"]["100"]
    assert pr100.get("status") == "merged"
    assert pr100.get("review_dispatch_status") is None
    remove_review_checkout_double.assert_any_call(repo_root, 100, reviews_dir=reviews_dir)

    kinds = [e.get("kind") for e in state.get("events", [])]
    assert "review_dispatch_lifecycle_reaped" in kinds, (
        f"sweep's own event missing from merged ring: kinds={kinds!r}"
    )

    pr200 = state["prs"]["200"]
    assert pr200.get("status") == PASSIVE_OPEN_STATUS, (
        f"concurrent unescalate clobbered: pr.status={pr200.get('status')!r} "
        f"(expected {PASSIVE_OPEN_STATUS!r})"
    )
    assert pr200.get("review_dispatch_attempt_count") == 0, (
        f"concurrent unescalate clobbered: review_dispatch_attempt_count="
        f"{pr200.get('review_dispatch_attempt_count')!r} (expected 0)"
    )
    assert "review_dispatch_failed_at" not in pr200, (
        f"concurrent unescalate clobbered: stale review_dispatch_failed_at="
        f"{pr200.get('review_dispatch_failed_at')!r} restored"
    )

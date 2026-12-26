from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from charlie_work.config import OrchestratorConfig, ReviewDispatchConfig
from charlie_work.state import load_state, save_state, state_lock
from charlie_work.workflow import _detect_and_handle_stalled_reviews
from charlie_work.write_gate import WriteGate

from _helpers import _init_git_repo


def _wg(state_file: Path, *, dry_run: bool = False) -> WriteGate:
    return WriteGate(dry_run=dry_run, state_path=state_file, repo="charlie-work")


def _seed(tmp_path: Path, pr_number: int = 100, attempt_count: int = 1):
    repo_root = tmp_path / "repo"
    _init_git_repo(repo_root)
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
        state["prs"][str(pr_number)] = {
            "number": pr_number,
            "review_dispatch_status": "review_dispatch_dispatched",
            "review_dispatched_at": started,
            "reviewer_pid": 999999999,
            "reviewer_process_start_time": 1.0,
            "review_dispatch_attempt_count": attempt_count,
        }
        save_state(state_file, state)
    return repo_root, reviews_dir, config, state_file


def _write_sidecar(reviews_dir: Path, pr_number: int, tmp_path: Path, log_path: Path) -> Path:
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


def test_unreadable_log_rolls_back_without_backoff(tmp_path: Path) -> None:
    repo_root, reviews_dir, config, state_file = _seed(tmp_path, attempt_count=1)
    log_path = reviews_dir / "issue-100-review.claude.log"
    sidecar_path = _write_sidecar(reviews_dir, 100, tmp_path, log_path)
    assert not log_path.exists()

    stalled = _detect_and_handle_stalled_reviews(
        reviews_dir, state_file, config, repo_root, write_gate=_wg(state_file)
    )

    assert any(
        entry.get("pr") == 100 and entry.get("reason") == "review_log_unreadable"
        for entry in stalled
    )

    state = load_state(state_file)
    pr_state = state["prs"]["100"]
    assert pr_state.get("review_dispatch_status") is None
    assert pr_state.get("reviewer_pid") is None
    assert pr_state.get("review_dispatch_attempt_count") == 0

    quota = state.get("reviewer_quota", {})
    assert not quota.get("throttled_until")
    assert not quota.get("probe_after")

    assert not sidecar_path.exists()

    unreadable_events = [
        e
        for e in state.get("events", [])
        if e.get("kind") == "review_dispatch_stalled"
        and e.get("payload", {}).get("reason") == "review_log_unreadable"
    ]
    assert len(unreadable_events) == 1


def test_empty_log_rolls_back_without_backoff(tmp_path: Path) -> None:
    repo_root, reviews_dir, config, state_file = _seed(tmp_path, attempt_count=1)
    log_path = reviews_dir / "issue-100-review.claude.log"
    log_path.write_text("", encoding="utf-8")
    sidecar_path = _write_sidecar(reviews_dir, 100, tmp_path, log_path)

    stalled = _detect_and_handle_stalled_reviews(
        reviews_dir, state_file, config, repo_root, write_gate=_wg(state_file)
    )

    assert any(
        entry.get("pr") == 100 and entry.get("reason") == "review_log_unreadable"
        for entry in stalled
    )

    state = load_state(state_file)
    pr_state = state["prs"]["100"]
    assert pr_state.get("review_dispatch_status") is None
    assert pr_state.get("review_dispatch_attempt_count") == 0

    quota = state.get("reviewer_quota", {})
    assert not quota.get("throttled_until")
    assert not quota.get("probe_after")

    assert not sidecar_path.exists()


def test_readable_log_without_marker_still_fails(tmp_path: Path) -> None:
    repo_root, reviews_dir, config, state_file = _seed(tmp_path, attempt_count=1)
    log_path = reviews_dir / "issue-100-review.claude.log"
    log_path.write_text("some ordinary crash output, no throttle marker here\n", encoding="utf-8")
    _write_sidecar(reviews_dir, 100, tmp_path, log_path)

    _detect_and_handle_stalled_reviews(
        reviews_dir, state_file, config, repo_root, write_gate=_wg(state_file)
    )

    state = load_state(state_file)
    pr_state = state["prs"]["100"]
    assert pr_state.get("review_dispatch_status") == "review_dispatch_failed"
    assert pr_state.get("review_dispatch_attempt_count") == 1

    quota = state.get("reviewer_quota", {})
    assert not quota.get("throttled_until")


def test_undetermined_does_not_block_throttle_backoff_in_same_wave(tmp_path: Path) -> None:
    repo_root, reviews_dir, config, state_file = _seed(tmp_path, pr_number=100, attempt_count=1)

    started = (datetime.now(UTC) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    with state_lock(state_file):
        state = load_state(state_file)
        state["prs"]["200"] = {
            "number": 200,
            "review_dispatch_status": "review_dispatch_dispatched",
            "review_dispatched_at": started,
            "reviewer_pid": 999999999,
            "reviewer_process_start_time": 1.0,
            "review_dispatch_attempt_count": 1,
        }
        save_state(state_file, state)

    log_100 = reviews_dir / "issue-100-review.claude.log"
    _write_sidecar(reviews_dir, 100, tmp_path, log_100)

    log_200 = reviews_dir / "issue-200-review.claude.log"
    log_200.write_text(
        "You've hit your session limit · resets 4:40pm (America/Los_Angeles)\n",
        encoding="utf-8",
    )
    _write_sidecar(reviews_dir, 200, tmp_path, log_200)

    stalled = _detect_and_handle_stalled_reviews(
        reviews_dir, state_file, config, repo_root, write_gate=_wg(state_file)
    )

    reasons = {entry.get("pr"): entry.get("reason") for entry in stalled}
    assert reasons.get(100) == "review_log_unreadable"
    assert reasons.get(200) == "provider_throttled"

    state = load_state(state_file)
    assert state["prs"]["100"].get("review_dispatch_status") is None
    assert state["prs"]["100"].get("review_dispatch_attempt_count") == 0
    assert state["prs"]["200"].get("review_dispatch_status") is None
    assert state["prs"]["200"].get("review_dispatch_attempt_count") == 0

    quota = state.get("reviewer_quota", {})
    assert quota.get("throttled_until")
    assert quota.get("probe_after")
    assert quota.get("consecutive_probe_failures") == 1


def test_persistent_unreadable_log_terminates_via_streak_bound(tmp_path: Path) -> None:
    max_streak = 2
    max_attempts = 3
    config = OrchestratorConfig(
        review_dispatch=ReviewDispatchConfig(
            enabled=True,
            max_consecutive_review_log_unreadable=max_streak,
            max_review_dispatch_attempts=max_attempts,
        )
    )
    repo_root = tmp_path / "repo"
    _init_git_repo(repo_root)
    reviews_dir = tmp_path / "reviews"
    reviews_dir.mkdir(parents=True, exist_ok=True)
    state_file = tmp_path / "state.json"
    state_file.write_text(
        json.dumps({"version": 1, "issues": {}, "prs": {}, "events": []}),
        encoding="utf-8",
    )

    started = (datetime.now(UTC) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    pr_number = 100

    def _redispatch(attempt_count: int) -> None:
        with state_lock(state_file):
            st = load_state(state_file)
            st["prs"][str(pr_number)] = {
                **st["prs"].get(str(pr_number), {}),
                "number": pr_number,
                "review_dispatch_status": "review_dispatch_dispatched",
                "review_dispatched_at": started,
                "review_dispatch_pending_at": None,
                "review_dispatch_failed_at": None,
                "reviewer_pid": 999999999,
                "reviewer_process_start_time": 1.0,
                "review_dispatch_attempt_count": attempt_count,
            }
            save_state(state_file, st)

    _redispatch(attempt_count=1)

    log_path = reviews_dir / "issue-100-review.claude.log"

    max_sweeps = 20
    reached_terminal = False
    transient_rollback_count = 0
    persistent_failure_count = 0

    for sweep in range(max_sweeps):
        _write_sidecar(reviews_dir, pr_number, tmp_path, log_path)
        assert not log_path.exists()

        _detect_and_handle_stalled_reviews(
            reviews_dir, state_file, config, repo_root, write_gate=_wg(state_file)
        )

        state = load_state(state_file)
        pr_state = state["prs"][str(pr_number)]
        status = pr_state.get("review_dispatch_status")
        attempt_count = int(pr_state.get("review_dispatch_attempt_count", 0))
        streak = int(pr_state.get("review_log_unreadable_streak", 0))

        if streak <= max_streak:
            assert status is None, (
                f"sweep {sweep}: streak {streak} <= {max_streak} should roll back, "
                f"got status={status!r}"
            )
            transient_rollback_count += 1
        else:
            assert status == "review_dispatch_failed", (
                f"sweep {sweep}: streak {streak} > {max_streak} should fail, got status={status!r}"
            )
            persistent_failure_count += 1

        if attempt_count >= max_attempts and status == "review_dispatch_failed":
            reached_terminal = True
            break

        _redispatch(attempt_count=attempt_count + 1)

    assert reached_terminal, (
        f"PR did not reach a terminal state after {max_sweeps} sweeps — "
        f"unbounded loop (the streak bound failed to terminate)."
    )

    assert transient_rollback_count == max_streak, (
        f"expected {max_streak} transient rollbacks, got {transient_rollback_count}"
    )
    assert persistent_failure_count >= 1, "expected at least one persistent counted failure"

    state = load_state(state_file)
    pr_state = state["prs"][str(pr_number)]
    assert pr_state.get("review_dispatch_status") == "review_dispatch_failed"
    assert int(pr_state.get("review_dispatch_attempt_count", 0)) >= max_attempts

    quota = state.get("reviewer_quota", {})
    assert not quota.get("throttled_until")
    assert not quota.get("probe_after")


def test_streak_resets_on_definitive_not_throttled_outcome(tmp_path: Path) -> None:
    repo_root, reviews_dir, config, state_file = _seed(tmp_path, attempt_count=1)

    with state_lock(state_file):
        st = load_state(state_file)
        st["prs"]["100"]["review_log_unreadable_streak"] = 2
        save_state(state_file, st)

    log_path = reviews_dir / "issue-100-review.claude.log"
    log_path.write_text("ordinary crash output, no throttle marker\n", encoding="utf-8")
    _write_sidecar(reviews_dir, 100, tmp_path, log_path)

    _detect_and_handle_stalled_reviews(
        reviews_dir, state_file, config, repo_root, write_gate=_wg(state_file)
    )

    state = load_state(state_file)
    pr_state = state["prs"]["100"]
    assert pr_state.get("review_dispatch_status") == "review_dispatch_failed"
    assert pr_state.get("review_log_unreadable_streak") == 0

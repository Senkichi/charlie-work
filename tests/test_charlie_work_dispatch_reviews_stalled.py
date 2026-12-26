from __future__ import annotations

import json
import os
from datetime import (
    UTC,
    datetime,
    timedelta,
)
from pathlib import Path
from typing import Any

import pytest

from _dispatch_fixtures import _fail_if_launched
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401
from _helpers import _init_git_repo
from _review_fixtures import (
    _dispatch_reviews_app,
    _fake_claude_worker_record,
    _write_review_packet,
)
from _rework_dispatch_fixtures import _wg
from charlie_work.claude_code import ClaudeWorkerRecord
from charlie_work.instrumentation import query_events
from charlie_work.state import (
    load_state,
    save_state,
    state_lock,
)
from charlie_work.workflow import _detect_and_handle_stalled_reviews


def test_dispatch_reviews_reaps_stalled_claim_when_disabled(monkeypatch, tmp_path: Path) -> None:
    from datetime import timedelta

    prs = [
        {
            "number": 100,
            "title": "Fix #10",
            "url": "https://example.test/pull/100",
            "headRefName": "agent/issue-10-fix",
            "baseRefName": "main",
            "headRefOid": "sha-100",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #10",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        }
    ]
    app = _dispatch_reviews_app(tmp_path, prs=prs, enabled=False)
    _write_review_packet(tmp_path, 100, "sha-100")

    reviews_dir = app._layout.reviews_dir
    reviews_dir.mkdir(parents=True, exist_ok=True)
    old_started = (datetime.now(UTC) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    sidecar = {
        "issue_number": 100,
        "branch": "agent/issue-10-fix",
        "worktree_path": str(tmp_path / "worktrees" / "issue-100"),
        "prompt_path": str(tmp_path / "prompt.md"),
        "command": ["claude", "-p"],
        "pid": 99999,
        "started_at": old_started,
        "log_path": str(tmp_path / "log.log"),
        "error": None,
        "process_start_time": 1.0,
    }
    (reviews_dir / "issue-100.claude.json").write_text(json.dumps(sidecar), encoding="utf-8")
    Path(sidecar["log_path"]).write_text("ordinary crash output\n", encoding="utf-8")
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["100"] = {
            "number": 100,
            "issue_number": 10,
            "review_dispatch_status": "review_dispatch_dispatched",
            "review_dispatched_at": old_started,
            "reviewer_pid": 99999,
            "reviewer_process_start_time": 1.0,
        }
        save_state(app.paths.state_file, state)

    launched: list[int] = []

    def fake_launch(*args: Any, **kwargs: Any) -> ClaudeWorkerRecord:
        launched.append(kwargs.get("issue_number") or args[0])
        return _fake_claude_worker_record(100, "agent/issue-10-fix")

    def fake_is_alive(pid: int | None, start: float | None) -> bool:
        return False

    monkeypatch.setattr("charlie_work.workflow.launch_claude_worker", fake_launch)
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", fake_is_alive)

    result = app.dispatch_reviews()

    assert result.ok is True
    assert result.data.get("disabled") is True
    assert result.data["launched_count"] == 0
    assert launched == []
    state = load_state(app.paths.state_file)
    assert state["prs"]["100"]["review_dispatch_status"] == "review_dispatch_failed"


def test_dispatch_reviews_redispatches_stalled_reviews(monkeypatch, tmp_path: Path) -> None:
    from datetime import timedelta

    prs = [
        {
            "number": 100,
            "title": "Fix #10",
            "url": "https://example.test/pull/100",
            "headRefName": "agent/issue-10-fix",
            "baseRefName": "main",
            "headRefOid": "sha-100",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #10",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        }
    ]
    app = _dispatch_reviews_app(tmp_path, prs=prs)
    _write_review_packet(tmp_path, 100, "sha-100")

    reviews_dir = app._layout.reviews_dir
    reviews_dir.mkdir(parents=True, exist_ok=True)
    old_started = (datetime.now(UTC) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    old_dispatched = old_started
    sidecar = {
        "issue_number": 100,
        "branch": "agent/issue-10-fix",
        "worktree_path": str(tmp_path / "worktrees" / "issue-100"),
        "prompt_path": str(tmp_path / "prompt.md"),
        "command": ["claude", "-p"],
        "pid": 99999,
        "started_at": old_started,
        "log_path": str(tmp_path / "log.log"),
        "error": None,
        "process_start_time": 1.0,
    }
    (reviews_dir / "issue-100.claude.json").write_text(json.dumps(sidecar), encoding="utf-8")
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["100"] = {
            "number": 100,
            "issue_number": 10,
            "review_dispatch_status": "review_dispatch_dispatched",
            "review_dispatched_at": old_dispatched,
            "reviewer_pid": 99999,
            "reviewer_process_start_time": 1.0,
        }
        save_state(app.paths.state_file, state)

    launched: list[int] = []

    def fake_launch(*args: Any, **kwargs: Any) -> ClaudeWorkerRecord:
        launched.append(kwargs.get("issue_number") or args[0])
        return _fake_claude_worker_record(100, "agent/issue-10-fix")

    def fake_is_alive(pid: int | None, start: float | None) -> bool:
        return False

    monkeypatch.setattr("charlie_work.workflow.launch_claude_worker", fake_launch)
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", fake_is_alive)

    result = app.dispatch_reviews()

    assert result.ok is True
    assert result.data["launched_count"] == 1
    assert launched == [100]
    state = load_state(app.paths.state_file)
    assert state["prs"]["100"]["review_dispatch_status"] == "review_dispatch_dispatched"
    assert state["prs"]["100"]["reviewer_pid"] == 12345


def test_dispatch_reviews_recorded_verdict_suppresses_later_stalled_throttle(
    monkeypatch, tmp_path: Path
) -> None:
    from charlie_work.state import is_reviewer_quota_exhausted

    prs = [
        {
            "number": 100,
            "title": "Fix #10",
            "url": "https://example.test/pull/100",
            "headRefName": "agent/issue-10-fix",
            "baseRefName": "main",
            "headRefOid": "sha-100",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #10",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        }
    ]
    app = _dispatch_reviews_app(tmp_path, prs=prs)
    _write_review_packet(tmp_path, 100, "sha-100")
    future_throttle = (datetime.now(UTC) + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    past_probe = (datetime.now(UTC) - timedelta(minutes=1)).isoformat().replace("+00:00", "Z")
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["reviewer_quota"] = {
            "throttled_until": future_throttle,
            "probe_after": past_probe,
        }
        state["prs"]["100"] = {
            **state["prs"].get("100", {}),
            "number": 100,
            "issue_number": 10,
            "review_dispatch_status": "review_dispatch_dispatched",
            "review_dispatched_at": (datetime.now(UTC) - timedelta(minutes=10))
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z"),
            "reviewer_pid": 0,
            "reviewer_process_start_time": None,
        }
        save_state(app.paths.state_file, state)

    reviews_dir = app._layout.reviews_dir
    reviews_dir.mkdir(parents=True, exist_ok=True)
    log_path = reviews_dir / "issue-100-review.claude.log"
    log_path.write_text(
        'Review complete.\n```json\n{"decision": "approved", "summary": "LGTM"}\n```',
        encoding="utf-8",
    )
    sidecar_path = reviews_dir / "issue-100.claude.json"
    sidecar_path.write_text(
        json.dumps(
            {
                "issue_number": 100,
                "branch": "agent/issue-10-fix",
                "worktree_path": str(tmp_path / "wt"),
                "prompt_path": str(tmp_path / "prompt"),
                "command": ["claude"],
                "pid": 0,
                "started_at": (datetime.now(UTC) - timedelta(minutes=10))
                .replace(microsecond=0)
                .isoformat()
                .replace("+00:00", "Z"),
                "log_path": str(log_path),
                "adapter_kind": "claude-code",
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: False)
    monkeypatch.setattr(
        "charlie_work.workflow.launch_claude_worker",
        lambda *args, **kwargs: _fake_claude_worker_record(
            kwargs.get("issue_number") or args[0],
            kwargs.get("branch") or args[1],
        ),
    )

    app.dispatch_reviews()
    state = load_state(app.paths.state_file)
    assert not is_reviewer_quota_exhausted(state)
    marker = state["reviewer_quota"]["last_probe_cleared_at"]
    assert marker

    marker_dt = datetime.fromisoformat(marker.replace("Z", "+00:00"))
    death_dt = marker_dt - timedelta(seconds=1)
    repo_root = tmp_path / "repo"
    _init_git_repo(repo_root)

    log_path_200 = reviews_dir / "issue-200-review.claude.log"
    log_path_200.write_text(
        "You've hit your session limit · resets 4:40pm (America/Los_Angeles)\n",
        encoding="utf-8",
    )
    os.utime(log_path_200, (death_dt.timestamp(), death_dt.timestamp()))

    old_started = (datetime.now(UTC) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    (reviews_dir / "issue-200.claude.json").write_text(
        json.dumps(
            {
                "issue_number": 200,
                "branch": "agent/issue-20-fix",
                "worktree_path": str(tmp_path / "wt200"),
                "prompt_path": str(tmp_path / "prompt200"),
                "command": ["claude", "-p"],
                "pid": 999999999,
                "started_at": old_started,
                "log_path": str(log_path_200),
                "error": None,
                "process_start_time": 1.0,
            }
        ),
        encoding="utf-8",
    )

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["200"] = {
            "number": 200,
            "issue_number": 20,
            "review_dispatch_status": "review_dispatch_dispatched",
            "review_dispatched_at": old_started,
            "reviewer_pid": 999999999,
            "reviewer_process_start_time": 1.0,
        }
        save_state(app.paths.state_file, state)

    _detect_and_handle_stalled_reviews(
        reviews_dir,
        app.paths.state_file,
        app.config,
        repo_root,
        write_gate=_wg(app.paths.state_file),
    )

    state = load_state(app.paths.state_file)
    assert not is_reviewer_quota_exhausted(state)
    assert state["prs"]["200"].get("review_dispatch_status") is None
    assert any(
        event.get("kind") == "review_dispatch_stalled"
        and event.get("payload", {}).get("pr_number") == 200
        and event.get("payload", {}).get("reason") == "provider_throttled"
        and event.get("payload", {}).get("backoff_suppressed") is True
        for event in state.get("events", [])
    )


def test_dispatch_reviews_skips_empty_diff_pr(monkeypatch, tmp_path: Path) -> None:
    prs = [
        {
            "number": 100,
            "title": "Fix #10",
            "url": "https://example.test/pull/100",
            "headRefName": "agent/issue-10-fix",
            "baseRefName": "main",
            "headRefOid": "sha-100",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #10",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        },
    ]
    app = _dispatch_reviews_app(tmp_path, prs=prs)
    _write_review_packet(tmp_path, 100, "sha-100")
    pr_dir = app.paths.prs / "pr-100"
    (pr_dir / "diff.patch").write_text("", encoding="utf-8")

    launched: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def fake_launch(*args: Any, **kwargs: Any) -> ClaudeWorkerRecord:
        launched.append((args, kwargs))
        return _fake_claude_worker_record(
            kwargs.get("issue_number") or args[0],
            kwargs.get("branch") or args[1],
        )

    monkeypatch.setattr("charlie_work.workflow.launch_claude_worker", fake_launch)

    result = app.dispatch_reviews()

    assert result.ok is True
    assert len(launched) == 0
    assert result.data["launched_count"] == 0
    assert 100 in result.data["skipped_empty_diff"]
    assert result.data["empty_diff_operator_queued"] == [100]
    escalated = query_events(app.paths.state_file, kind="review_dispatch_escalated")
    assert len(escalated) == 1
    payload = escalated[0]["payload"]
    assert payload["pr_number"] == 100
    assert payload["issue_number"] == 10
    assert payload["reason"] == "empty_diff_zero_file"
    assert payload["attempt_count"] == 0
    assert payload["packet_head_sha"] == "sha-100"
    assert query_events(app.paths.state_file, kind="review_dispatch_skipped_empty_diff") == []
    assert app.gh.labels_added.count((10, app.config.labels.operator_queue)) == 1
    assert (10, app.config.labels.human_needed) not in app.gh.labels_added
    state = load_state(app.paths.state_file)
    pr_state = state["prs"].get("100", {})
    assert int(pr_state.get("review_dispatch_attempt_count", 0)) == 0
    issue_state = state["issues"].get("10", {})
    assert issue_state.get("status") == "escalated"
    assert issue_state.get("escalation_reason") == "empty_diff_zero_file"
    assert issue_state.get("reason_class") == "mechanical"
    assert pr_state.get("status") == "escalated"
    assert pr_state.get("escalation_reason") == "empty_diff_zero_file"
    assert pr_state.get("empty_diff_operator_queued_head_sha") == "sha-100"
    assert pr_state.get("review_dispatch_status") != "review_dispatch_pending"


def test_dispatch_reviews_empty_diff_mixed_with_nonempty(monkeypatch, tmp_path: Path) -> None:
    prs = [
        {
            "number": 100,
            "title": "Fix #10",
            "url": "https://example.test/pull/100",
            "headRefName": "agent/issue-10-fix",
            "baseRefName": "main",
            "headRefOid": "sha-100",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #10",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        },
        {
            "number": 200,
            "title": "Fix #20",
            "url": "https://example.test/pull/200",
            "headRefName": "agent/issue-20-fix",
            "baseRefName": "main",
            "headRefOid": "sha-200",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #20",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        },
    ]
    app = _dispatch_reviews_app(tmp_path, prs=prs)
    _write_review_packet(tmp_path, 100, "sha-100")
    _write_review_packet(tmp_path, 200, "sha-200")
    (app.paths.prs / "pr-100" / "diff.patch").write_text("", encoding="utf-8")
    (app.paths.prs / "pr-200" / "diff.patch").write_text(
        "diff --git a/bar.py b/bar.py\n+pass\n", encoding="utf-8"
    )

    launched: list[int] = []

    def fake_launch(*args: Any, **kwargs: Any) -> ClaudeWorkerRecord:
        launched.append(kwargs.get("issue_number") or args[0])
        return _fake_claude_worker_record(
            kwargs.get("issue_number") or args[0],
            kwargs.get("branch") or args[1],
        )

    monkeypatch.setattr("charlie_work.workflow.launch_claude_worker", fake_launch)

    result = app.dispatch_reviews()

    assert result.ok is True
    assert launched == [200]
    assert result.data["launched_count"] == 1
    assert 100 in result.data["skipped_empty_diff"]
    assert 200 not in result.data["skipped_empty_diff"]
    state = load_state(app.paths.state_file)
    assert int(state["prs"].get("100", {}).get("review_dispatch_attempt_count", 0)) == 0
    assert int(state["prs"]["200"].get("review_dispatch_attempt_count", 0)) == 1


def test_dispatch_reviews_empty_diff_skip_is_registered_and_never_launches(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from charlie_work.instrumentation import _LEVEL_BY_KIND

    assert "review_dispatch_escalated" in _LEVEL_BY_KIND

    prs = [
        {
            "number": 100,
            "title": "Fix #10",
            "url": "https://example.test/pull/100",
            "headRefName": "agent/issue-10-fix",
            "baseRefName": "main",
            "headRefOid": "sha-100",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #10",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        },
    ]
    app = _dispatch_reviews_app(tmp_path, prs=prs)
    _write_review_packet(tmp_path, 100, "sha-100")
    (app.paths.prs / "pr-100" / "diff.patch").write_text("", encoding="utf-8")

    launched = _fail_if_launched(monkeypatch)

    result = app.dispatch_reviews()

    assert result.ok is True
    assert launched == []
    assert result.data["launched_count"] == 0
    escalated = query_events(app.paths.state_file, kind="review_dispatch_escalated")
    assert len(escalated) == 1
    assert escalated[0]["payload"]["pr_number"] == 100
    assert escalated[0]["payload"]["reason"] == "empty_diff_zero_file"


def test_dispatch_reviews_dry_run_empty_diff_preview_is_read_only(
    monkeypatch, tmp_path: Path
) -> None:
    prs = [
        {
            "number": 100,
            "title": "Fix #10",
            "url": "https://example.test/pull/100",
            "headRefName": "agent/issue-10-fix",
            "baseRefName": "main",
            "headRefOid": "sha-100",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #10",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        },
        {
            "number": 200,
            "title": "Fix #20",
            "url": "https://example.test/pull/200",
            "headRefName": "agent/issue-20-fix",
            "baseRefName": "main",
            "headRefOid": "sha-200",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #20",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        },
    ]
    app = _dispatch_reviews_app(tmp_path, prs=prs, dry_run=True)
    _write_review_packet(tmp_path, 100, "sha-100")
    _write_review_packet(tmp_path, 200, "sha-200")
    (app.paths.prs / "pr-100" / "diff.patch").write_text("", encoding="utf-8")
    (app.paths.prs / "pr-200" / "diff.patch").write_text(
        "diff --git a/bar.py b/bar.py\n+pass\n", encoding="utf-8"
    )

    def fake_launch(*args: Any, **kwargs: Any) -> ClaudeWorkerRecord:
        raise AssertionError("dry-run dispatch_reviews must not launch a worker")

    monkeypatch.setattr("charlie_work.workflow.launch_claude_worker", fake_launch)

    state_path = app.paths.state_file
    state_before = state_path.read_bytes()

    result = app.dispatch_reviews()

    assert result.ok is True
    assert result.data["selected_count"] == 1
    assert result.data["attempted_count"] == 1
    assert result.data["launched_count"] == 0
    assert result.data["deferred_count"] == 1
    assert result.data["skipped_empty_diff"] == [100]
    skip_events = query_events(app.paths.state_file, kind="review_dispatch_skipped_empty_diff")
    assert skip_events == []
    assert state_path.read_bytes() == state_before
    state = load_state(state_path)
    assert "100" not in state["prs"]
    assert "200" not in state["prs"]


def test_dispatch_reviews_proceeds_with_nonempty_diff(monkeypatch, tmp_path: Path) -> None:
    prs = [
        {
            "number": 100,
            "title": "Fix #10",
            "url": "https://example.test/pull/100",
            "headRefName": "agent/issue-10-fix",
            "baseRefName": "main",
            "headRefOid": "sha-100",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #10",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        },
    ]
    app = _dispatch_reviews_app(tmp_path, prs=prs)
    _write_review_packet(tmp_path, 100, "sha-100")
    pr_dir = app.paths.prs / "pr-100"
    (pr_dir / "diff.patch").write_text(
        "diff --git a/foo.py b/foo.py\n+print('hello')\n", encoding="utf-8"
    )

    launched: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def fake_launch(*args: Any, **kwargs: Any) -> ClaudeWorkerRecord:
        launched.append((args, kwargs))
        return _fake_claude_worker_record(
            kwargs.get("issue_number") or args[0],
            kwargs.get("branch") or args[1],
        )

    monkeypatch.setattr("charlie_work.workflow.launch_claude_worker", fake_launch)

    result = app.dispatch_reviews()

    assert result.ok is True
    assert len(launched) == 1
    assert result.data["launched_count"] == 1
    assert result.data["skipped_empty_diff"] == []
    skip_events = query_events(app.paths.state_file, kind="review_dispatch_skipped_empty_diff")
    assert len(skip_events) == 0
    state = load_state(app.paths.state_file)
    assert state["prs"]["100"]["review_dispatch_status"] == "review_dispatch_dispatched"

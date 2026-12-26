from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from _review_fixtures import (
    _dispatch_reviews_app,
    _fake_claude_worker_record,
    _make_dead_review_sidecar,
    _write_review_packet,
)
from charlie_work import cli, layout
from charlie_work.claude_code import ClaudeWorkerRecord
from charlie_work.host.fakes import FakeProcessProbe
from charlie_work.instrumentation import query_events
from charlie_work.state import load_state, save_state, state_lock
from charlie_work.supervise import try_acquire_supervisor_lock


def _stale_dispatched_claim(
    app: Any,
    pr_number: int,
    *,
    age: timedelta = timedelta(hours=1),
    pid: int = 999999999,
) -> None:
    old = (datetime.now(UTC) - age).isoformat().replace("+00:00", "Z")
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"][str(pr_number)] = {
            "number": pr_number,
            "issue_number": 10,
            "status": "reviewing",
            "review_dispatch_status": "review_dispatch_dispatched",
            "review_dispatched_at": old,
            "reviewer_pid": pid,
            "reviewer_process_start_time": 1.0,
        }
        save_state(app.paths.state_file, state)


def _open_pr(pr_number: int, issue_number: int = 10) -> dict[str, Any]:
    return {
        "number": pr_number,
        "title": f"Fix #{issue_number}",
        "url": f"https://example.test/pull/{pr_number}",
        "headRefName": f"agent/issue-{issue_number}-fix",
        "baseRefName": "main",
        "headRefOid": "sha-100",
        "mergeStateStatus": "CLEAN",
        "body": f"Closes #{issue_number}",
        "labels": [],
        "isCrossRepository": False,
        "state": "OPEN",
    }


def test_reap_reviews_frees_dead_claim_while_supervisor_lock_held(tmp_path: Path) -> None:
    app = _dispatch_reviews_app(tmp_path, prs=[_open_pr(100)])
    reviews_dir = app._layout.reviews_dir
    _stale_dispatched_claim(app, 100)
    sidecar = _make_dead_review_sidecar(reviews_dir, 100, "ordinary crash output\n")

    lock = try_acquire_supervisor_lock(layout.supervisor_lock_path(app.paths.root))
    assert lock is not None, "test must hold the supervisor lock to simulate the wedge"
    try:
        result = app.reap_reviews()
    finally:
        lock.release()

    assert result.ok is True
    assert result.data["mode"] == "reap_only"
    assert result.data["dispatch_skipped"] == "supervisor_lock_held"
    assert any(entry.get("pr") == 100 for entry in result.data["stalled"])

    state = load_state(app.paths.state_file)
    pr_state = state["prs"]["100"]
    assert pr_state["review_dispatch_status"] == "review_dispatch_failed"
    assert pr_state["reviewer_pid"] is None
    assert any(
        event.get("kind") == "review_dispatch_stalled"
        and event.get("payload", {}).get("pr_number") == 100
        for event in state.get("events", [])
    )
    invoked = query_events(app.paths.state_file, kind="review_reap_invoked")
    assert len(invoked) == 1
    assert invoked[0]["payload"]["mode"] == "reap_only"
    assert invoked[0]["payload"]["reaped_prs"] == [100]
    assert not sidecar.exists()


def test_reap_reviews_dispatches_freed_claim_when_lock_free(monkeypatch, tmp_path: Path) -> None:
    app = _dispatch_reviews_app(tmp_path, prs=[_open_pr(100)])
    reviews_dir = app._layout.reviews_dir
    _write_review_packet(tmp_path, 100, "sha-100")
    _stale_dispatched_claim(app, 100)
    _make_dead_review_sidecar(reviews_dir, 100, "ordinary crash output\n")

    launched: list[int] = []

    def fake_launch(*args: Any, **kwargs: Any) -> ClaudeWorkerRecord:
        launched.append(kwargs.get("issue_number") or args[0])
        return _fake_claude_worker_record(100, "agent/issue-10-fix")

    monkeypatch.setattr("charlie_work.workflow.launch_claude_worker", fake_launch)

    result = app.reap_reviews()

    assert result.ok is True
    assert result.data["mode"] == "reap_and_dispatch"
    assert launched == [100]
    state = load_state(app.paths.state_file)
    assert state["prs"]["100"]["review_dispatch_status"] == "review_dispatch_dispatched"
    assert any(
        event.get("kind") == "review_dispatch_stalled"
        and event.get("payload", {}).get("pr_number") == 100
        for event in state.get("events", [])
    )
    invoked = query_events(app.paths.state_file, kind="review_reap_invoked")
    assert len(invoked) == 1
    assert invoked[0]["payload"]["mode"] == "reap_and_dispatch"


def test_reap_reviews_dry_run_reports_without_mutating(tmp_path: Path) -> None:
    app = _dispatch_reviews_app(tmp_path, prs=[_open_pr(100)], dry_run=True)
    reviews_dir = app._layout.reviews_dir
    _stale_dispatched_claim(app, 100)
    sidecar = _make_dead_review_sidecar(reviews_dir, 100, "ordinary crash output\n")

    result = app.reap_reviews()

    assert result.ok is True
    assert result.data["dry_run"] is True
    assert result.data["reapable"] == [100]
    claims = {c["pr"]: c for c in result.data["claims"]}
    assert claims[100]["status"] == "dispatched"
    assert claims[100]["pid_alive"] is False
    assert claims[100]["stale"] is True
    assert claims[100]["would_reap"] is True

    state = load_state(app.paths.state_file)
    assert state["prs"]["100"]["review_dispatch_status"] == "review_dispatch_dispatched"
    assert sidecar.exists()
    assert not any(
        event.get("kind") == "review_dispatch_stalled" for event in state.get("events", [])
    )


def test_reap_reviews_skips_fresh_dead_claim(tmp_path: Path) -> None:
    app = _dispatch_reviews_app(tmp_path, prs=[_open_pr(100)])
    reviews_dir = app._layout.reviews_dir
    _stale_dispatched_claim(app, 100, age=timedelta(seconds=30))
    sidecar = _make_dead_review_sidecar(
        reviews_dir,
        100,
        "ordinary crash output\n",
        started_at=(datetime.now(UTC) - timedelta(seconds=30)).isoformat().replace("+00:00", "Z"),
    )

    lock = try_acquire_supervisor_lock(layout.supervisor_lock_path(app.paths.root))
    assert lock is not None
    try:
        result = app.reap_reviews()
    finally:
        lock.release()

    assert result.ok is True
    assert result.data["mode"] == "reap_only"
    assert result.data["stalled"] == []
    state = load_state(app.paths.state_file)
    assert state["prs"]["100"]["review_dispatch_status"] == "review_dispatch_dispatched"
    assert sidecar.exists()


def test_reap_reviews_skips_live_reviewer(monkeypatch, tmp_path: Path, fake_host) -> None:
    app = _dispatch_reviews_app(tmp_path, prs=[_open_pr(100)])
    reviews_dir = app._layout.reviews_dir
    _stale_dispatched_claim(app, 100)
    sidecar = _make_dead_review_sidecar(reviews_dir, 100, "ordinary crash output\n")

    monkeypatch.setattr("charlie_work.worker.WorkerView.is_alive", lambda self: True)
    fake_host(probe=FakeProcessProbe({999999999: 1.0}))

    lock = try_acquire_supervisor_lock(layout.supervisor_lock_path(app.paths.root))
    assert lock is not None
    try:
        result = app.reap_reviews()
    finally:
        lock.release()

    assert result.ok is True
    assert result.data["stalled"] == []
    state = load_state(app.paths.state_file)
    assert state["prs"]["100"]["review_dispatch_status"] == "review_dispatch_dispatched"
    assert sidecar.exists()


def test_reap_reviews_reaps_when_dispatch_disabled(tmp_path: Path) -> None:
    app = _dispatch_reviews_app(tmp_path, prs=[_open_pr(100)], enabled=False)
    reviews_dir = app._layout.reviews_dir
    _stale_dispatched_claim(app, 100)
    _make_dead_review_sidecar(reviews_dir, 100, "ordinary crash output\n")

    result = app.reap_reviews()

    assert result.ok is True
    assert result.data["mode"] == "reap_and_dispatch"
    assert result.data["disabled"] is True
    state = load_state(app.paths.state_file)
    assert state["prs"]["100"]["review_dispatch_status"] == "review_dispatch_failed"


def test_reap_reviews_no_open_claims_is_clean_noop(tmp_path: Path) -> None:
    app = _dispatch_reviews_app(tmp_path, prs=[])

    lock = try_acquire_supervisor_lock(layout.supervisor_lock_path(app.paths.root))
    assert lock is not None
    try:
        result = app.reap_reviews()
    finally:
        lock.release()

    assert result.ok is True
    assert result.data["mode"] == "reap_only"
    assert result.data["stalled"] == []


def test_reap_reviews_subparser_parses_flags() -> None:
    parser = cli.build_parser()

    args = parser.parse_args(["reap-reviews"])
    assert args.command == "reap-reviews"
    assert args.limit is None
    assert args.dry_run is False

    args = parser.parse_args(["reap-reviews", "--limit", "3", "--dry-run"])
    assert args.limit == 3
    assert args.dry_run is True

    args = parser.parse_args(["--dry-run", "reap-reviews"])
    assert args.dry_run is True


def test_reap_reviews_is_state_affecting_for_sibling_clone_guard() -> None:
    assert "reap-reviews" in cli._STATE_AFFECTING_COMMANDS

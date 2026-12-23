from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from charlie_work.claude_code import ClaudeWorkerRecord
from charlie_work.config import OrchestratorConfig
from charlie_work.host.fakes import FakeProcessProbe
from charlie_work.instrumentation import event_counts_by_kind
from charlie_work.state import empty_state, load_state, save_state
from charlie_work.stalled_review_reap import (
    _detect_and_handle_stalled_reviews,
    _merge_on_write_save,
    _reap_orphaned_review_checkouts,
    _remove_review_checkout_with_warning,
)
from charlie_work.write_gate import WriteGate

from _fakes_github import FakeGitHub
from _review_fixtures import _dispatch_reviews_app, _write_review_packet


def _wg(state_file: Path, *, dry_run: bool = False) -> WriteGate:
    return WriteGate(dry_run=dry_run, state_path=state_file, repo="charlie-work")


def test_remove_review_checkout_with_warning_dry_run_true_appends_no_event(
    monkeypatch, tmp_path: Path
) -> None:
    repo_root = tmp_path / "repo"
    reviews_dir = tmp_path / "reviews"
    reviews_dir.mkdir()
    state = empty_state()

    monkeypatch.setattr(
        "charlie_work.stalled_review_reap.remove_review_checkout", lambda *a, **k: False
    )
    calls: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(
        "charlie_work.write_gate.append_event",
        lambda *a, **k: calls.append((a, k)) or {"BUG": "raw append_event was called"},
    )

    new_state, removed = _remove_review_checkout_with_warning(
        state,
        repo_root,
        reviews_dir,
        100,
        write_gate=_wg(tmp_path / "state.json", dry_run=True),
    )

    assert removed is False
    assert calls == []
    assert new_state["prs"]["100"]["review_checkout_removal_warned"] is True
    assert not any(
        e.get("kind") == "review_checkout_removal_failed" for e in new_state.get("events", [])
    )


def test_merge_on_write_save_dry_run_true_writes_nothing_to_disk(
    monkeypatch, tmp_path: Path
) -> None:
    state_file = tmp_path / "state.json"
    initial = empty_state()
    initial["prs"]["100"] = {"number": 100, "status": "open"}
    save_state(state_file, initial)
    before_bytes = state_file.read_bytes()

    snapshot_prs = {"100": {"number": 100, "status": "open"}}
    changed_state = {**initial, "prs": {"100": {"number": 100, "status": "merged"}}}

    calls: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(
        "charlie_work.write_gate.save_state",
        lambda *a, **k: calls.append((a, k)) or {"BUG": "raw save_state was called"},
    )

    _merge_on_write_save(
        state_file,
        changed_state,
        write_gate=_wg(state_file, dry_run=True),
        snapshot_prs=snapshot_prs,
        snapshot_reviewer_quota=initial.get("reviewer_quota"),
        snapshot_events=initial.get("events", []),
        event_ring_cap=2000,
    )

    assert calls == []
    assert state_file.read_bytes() == before_bytes


def test_detect_and_handle_stalled_reviews_dry_run_true_gates_direct_writes_but_not_log_events(
    monkeypatch, tmp_path: Path
) -> None:
    repo_root = tmp_path / "repo"
    reviews_dir = tmp_path / "reviews"
    reviews_dir.mkdir()
    state_file = tmp_path / "state.json"

    prompt_path = tmp_path / "issue-300-review-prompt.md"
    prompt_path.write_text("review prompt", encoding="utf-8")

    state = empty_state()
    state["prs"]["300"] = {
        "number": 300,
        "status": "reviewing",
        "prompt_path": str(prompt_path),
    }
    state["prs"]["200"] = {"number": 200, "status": "reviewing"}
    save_state(state_file, state)
    before_bytes = state_file.read_bytes()

    now = datetime.now(UTC).replace(microsecond=0) + timedelta(hours=1)

    control_dir = tmp_path / "control"
    control_dir.mkdir()
    (control_dir / "reviews").mkdir()
    control_prompt_path = control_dir / "issue-300-review-prompt.md"
    control_prompt_path.write_text("review prompt", encoding="utf-8")
    control_state_file = control_dir / "state.json"
    control_state = empty_state()
    control_state["prs"]["300"] = {
        "number": 300,
        "status": "reviewing",
        "prompt_path": str(control_prompt_path),
    }
    save_state(control_state_file, control_state)
    _detect_and_handle_stalled_reviews(
        control_dir / "reviews",
        control_state_file,
        OrchestratorConfig(),
        control_dir / "repo",
        write_gate=_wg(control_state_file, dry_run=False),
        now=now,
    )
    control_counts = event_counts_by_kind(control_state_file)
    assert control_counts.get("review_dispatch_stalled", 0) >= 1, (
        "positive control: the same detection with dry_run=False must produce "
        "a real review_dispatch_stalled row, proving the query itself works"
    )

    append_calls: list[tuple[tuple, dict]] = []
    save_calls: list[tuple[tuple, dict]] = []
    log_calls: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(
        "charlie_work.write_gate.append_event",
        lambda *a, **k: append_calls.append((a, k)) or {"BUG": "raw append_event was called"},
    )
    monkeypatch.setattr(
        "charlie_work.write_gate.save_state",
        lambda *a, **k: save_calls.append((a, k)) or {"BUG": "raw save_state was called"},
    )
    monkeypatch.setattr(
        "charlie_work.stalled_review_reap.log_event",
        lambda *a, **k: log_calls.append((a, k)),
    )

    _detect_and_handle_stalled_reviews(
        reviews_dir,
        state_file,
        OrchestratorConfig(),
        repo_root,
        write_gate=_wg(state_file, dry_run=True),
        now=now,
    )

    assert append_calls == [], "PR 300's direct write_gate.append_event site must be gated"
    assert save_calls == [], "the merge-on-write save must be gated"
    assert state_file.read_bytes() == before_bytes

    assert log_calls, "PR 200's raw log_event site must still fire under dry_run=True (R4)"
    assert any(
        call_args[1] == "review_stale_claim_recovery_skipped" for call_args, _kwargs in log_calls
    )
    assert any(
        kwargs.get("level") == "warning" or "warning" in call_args
        for call_args, kwargs in log_calls
    )

    dry_run_counts = event_counts_by_kind(state_file)
    assert dry_run_counts.get("review_dispatch_stalled", 0) == 0, (
        "PR 300's direct write site must not reach events.db under dry_run=True"
    )


def test_detect_and_handle_stalled_reviews_dry_run_true_now_gates_the_sweep_events_path(
    monkeypatch, tmp_path: Path, fake_host
) -> None:
    repo_root = tmp_path / "repo"
    reviews_dir = tmp_path / "reviews"
    reviews_dir.mkdir()
    state_file = tmp_path / "state.json"

    def _seed(dead_pid_state_file: Path) -> None:
        seed_state = empty_state()
        seed_state["prs"]["100"] = {
            "number": 100,
            "review_dispatch_status": "review_dispatch_dispatched",
            "review_dispatched_at": "2026-08-01T00:00:00Z",
            "reviewer_pid": 99999,
            "reviewer_process_start_time": 1.0,
        }
        save_state(dead_pid_state_file, seed_state)

    _seed(state_file)
    before_bytes = state_file.read_bytes()

    now = datetime(2026, 8, 1, 0, 30, tzinfo=UTC)

    fake_host(probe=FakeProcessProbe())
    monkeypatch.setattr(
        "charlie_work.stalled_review_reap.remove_review_checkout", lambda *a, **k: True
    )

    control_dir = tmp_path / "control"
    control_dir.mkdir()
    (control_dir / "reviews").mkdir()
    control_state_file = control_dir / "state.json"
    _seed(control_state_file)
    _detect_and_handle_stalled_reviews(
        control_dir / "reviews",
        control_state_file,
        OrchestratorConfig(),
        control_dir / "repo",
        write_gate=_wg(control_state_file, dry_run=False),
        now=now,
    )
    control_counts = event_counts_by_kind(control_state_file)
    assert control_counts.get("review_dispatch_stalled", 0) >= 1, (
        "positive control: the same sweep with dry_run=False must produce a "
        "real review_dispatch_stalled row, proving the query itself works"
    )

    append_calls: list[tuple[tuple, dict]] = []
    save_calls: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(
        "charlie_work.write_gate.append_event",
        lambda *a, **k: append_calls.append((a, k)) or {"BUG": "raw append_event was called"},
    )
    monkeypatch.setattr(
        "charlie_work.write_gate.save_state",
        lambda *a, **k: save_calls.append((a, k)) or {"BUG": "raw save_state was called"},
    )

    _detect_and_handle_stalled_reviews(
        reviews_dir,
        state_file,
        OrchestratorConfig(),
        repo_root,
        write_gate=_wg(state_file, dry_run=True),
        now=now,
    )

    assert append_calls == [], (
        "the _append_sweep_events path must now be gated under dry_run=True "
        "-- issue #1264 W6 PR3 closes the R5 boundary PR2 left open"
    )
    assert save_calls == []
    assert state_file.read_bytes() == before_bytes

    dry_run_counts = event_counts_by_kind(state_file)
    assert dry_run_counts.get("review_dispatch_stalled", 0) == 0, (
        "the sweep's direct write site must not reach events.db under dry_run=True"
    )


def test_reap_orphaned_review_checkouts_dry_run_true_writes_nothing(
    monkeypatch, tmp_path: Path
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    reviews_dir = tmp_path / "reviews"
    reviews_dir.mkdir()
    checkout_dir = reviews_dir / "pr-100"
    checkout_dir.mkdir()
    state_file = tmp_path / "state.json"

    config = OrchestratorConfig()
    state = empty_state()
    state["prs"]["100"] = {
        "number": 100,
        "review_dispatch_status": "review_dispatch_dispatched",
        "review_dispatched_at": "2026-07-20T00:00:00Z",
        "reviewer_pid": 12345,
        "review_process_start_time": 1.0,
    }
    save_state(state_file, state)
    before_bytes = state_file.read_bytes()

    fake_gh = FakeGitHub()
    fake_gh.prs = [
        {
            "number": 100,
            "title": "Fix #1",
            "url": "https://example.test/pull/100",
            "headRefName": "agent/issue-100-fix",
            "baseRefName": "main",
            "headRefOid": "sha-100",
            "body": "Closes #1",
            "labels": [],
            "isCrossRepository": False,
            "state": "MERGED",
        }
    ]

    monkeypatch.setattr(
        "charlie_work.stalled_review_reap.remove_review_checkout", lambda *a, **k: False
    )
    monkeypatch.setattr("charlie_work.worker.WorkerView.is_alive", lambda self: False)

    append_calls: list[tuple[tuple, dict]] = []
    save_calls: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(
        "charlie_work.write_gate.append_event",
        lambda *a, **k: append_calls.append((a, k)) or {"BUG": "raw append_event was called"},
    )
    monkeypatch.setattr(
        "charlie_work.write_gate.save_state",
        lambda *a, **k: save_calls.append((a, k)) or {"BUG": "raw save_state was called"},
    )

    _reap_orphaned_review_checkouts(
        fake_gh,
        repo_root,
        reviews_dir,
        state_file,
        config,
        write_gate=_wg(state_file, dry_run=True),
    )

    assert append_calls == []
    assert save_calls == []
    assert state_file.read_bytes() == before_bytes


def test_dispatch_reviews_write_gate_dry_run_true_prevents_writes_even_past_the_dry_run_short_circuit(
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
        }
    ]
    app = _dispatch_reviews_app(tmp_path, prs=prs, dry_run=False)
    _write_review_packet(tmp_path, 100, "sha-100")

    def fake_launch(*args: object, **kwargs: object) -> ClaudeWorkerRecord:
        return ClaudeWorkerRecord(
            issue_number=kwargs.get("issue_number") or args[0],
            branch=kwargs.get("branch") or args[1],
            worktree_path="/fake/worktree",
            prompt_path="/fake/prompt.md",
            command=("claude", "-p", "--permission-mode", "plan"),
            pid=None,
            started_at="2026-07-20T12:00:00Z",
            log_path="/fake/log.log",
            error="usage limit exceeded",
            process_start_time=1.0,
        )

    monkeypatch.setattr("charlie_work.workflow.launch_claude_worker", fake_launch)

    append_calls: list[tuple[tuple, dict]] = []
    save_calls: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(
        "charlie_work.write_gate.append_event",
        lambda *a, **k: append_calls.append((a, k)) or {"BUG": "raw append_event was called"},
    )
    monkeypatch.setattr(
        "charlie_work.write_gate.save_state",
        lambda *a, **k: save_calls.append((a, k)) or {"BUG": "raw save_state was called"},
    )

    app.write_gate = WriteGate(
        dry_run=True, state_path=app.paths.state_file, repo=app.repo_root.name
    )

    result = app.dispatch_reviews()

    assert result.data.get("quota_hit") is True, (
        "fixture must actually drive dispatch_reviews into the R7 block"
    )
    assert append_calls == []
    assert save_calls == []

    final_state = load_state(app.paths.state_file)
    assert "100" not in final_state["prs"], (
        "the pre-launch claim must not reach disk under write_gate.dry_run=True "
        "now that it is write_gate-threaded (issue #1329)"
    )

    counts = event_counts_by_kind(app.paths.state_file)
    assert counts.get("review_dispatch_claim", 0) == 0
    assert counts.get("review_quota_exhausted", 0) == 0
    assert counts.get("review_dispatch", 0) == 0

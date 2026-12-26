from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401
from _orphan_sweep_fixtures import (
    _dead_worker_rework_bed,
    _run_orphan_sweep,
    _write_outcome,
)
from charlie_work import rework_outcome
from charlie_work.state import (
    load_state,
)


def _iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def test_orphaned_worker_fresh_outcome_without_terminal_record_is_not_a_death(
    tmp_path: Path, monkeypatch
) -> None:
    from unittest.mock import patch

    config, paths, fake_gh, _dispatched_at = _dead_worker_rework_bed(tmp_path)
    _write_outcome(
        paths,
        tmp_path,
        {
            "push_succeeded": True,
            "pr_created": False,
            "head_sha": "abc123",
            "pr_body": "Closes #207\n\nCorrected PR body per review.",
        },
    )

    with patch.object(rework_outcome, "remote_branch_head_sha", lambda *_a: "abc123"):
        _run_orphan_sweep(tmp_path, paths, config, fake_gh, monkeypatch=monkeypatch)

    state = load_state(paths.state_file)
    entry = state["issues"]["207"]
    assert entry.get("status") == "dispatched"
    assert entry.get("worker_death_at") is None
    events = state.get("events", [])
    assert [e for e in events if e.get("kind") == "orphaned_worker_recovered"] == []
    drift_events = [e for e in events if e.get("kind") == "orphaned_worker_drift"]
    assert len(drift_events) == 1
    payload = drift_events[0]["payload"]
    assert payload["reason"] == "dead_worker_completed_outcome"
    assert payload["exit_code"] is None
    assert payload["worker_outcome_head_sha"] == "abc123"

    assert len(fake_gh.pr_edits) == 1
    assert fake_gh.pr_edits[0][0] == 100
    assert "Corrected PR body per review" in fake_gh.pr_edits[0][1]
    applied = [e for e in events if e.get("kind") == "rework_outcome_applied"]
    assert len(applied) == 1
    assert state.get("rework_outcome_applied_heads", {}).get("207") == "abc123"


def test_orphaned_worker_fresh_outcome_approved_rework_is_not_a_death(
    tmp_path: Path, monkeypatch
) -> None:
    from unittest.mock import patch

    config, paths, fake_gh, _dispatched_at = _dead_worker_rework_bed(
        tmp_path, decision="approved", pr_state_status="rework_requested"
    )
    _write_outcome(
        paths,
        tmp_path,
        {
            "push_succeeded": True,
            "pr_created": False,
            "head_sha": "abc123",
            "pr_body": "Closes #207\n\nCorrected PR body per review.",
        },
    )

    with patch.object(rework_outcome, "remote_branch_head_sha", lambda *_a: "abc123"):
        _run_orphan_sweep(tmp_path, paths, config, fake_gh, monkeypatch=monkeypatch)

    state = load_state(paths.state_file)
    entry = state["issues"]["207"]
    assert entry.get("status") == "dispatched"
    assert entry.get("worker_death_at") is None
    events = state.get("events", [])
    assert [e for e in events if e.get("kind") == "orphaned_worker_recovered"] == []
    drift_events = [e for e in events if e.get("kind") == "orphaned_worker_drift"]
    assert len(drift_events) == 1
    payload = drift_events[0]["payload"]
    assert payload["reason"] == "dead_worker_completed_outcome"
    assert payload["decision"] == "approved"
    assert payload["pr_state_status"] == "rework_requested"
    assert payload["exit_code"] is None
    assert payload["worker_outcome_head_sha"] == "abc123"
    assert len(fake_gh.pr_edits) == 1
    applied = [e for e in events if e.get("kind") == "rework_outcome_applied"]
    assert len(applied) == 1


def test_orphaned_worker_stale_outcome_without_terminal_record_is_a_death(
    tmp_path: Path, monkeypatch
) -> None:
    config, paths, fake_gh, dispatched_at = _dead_worker_rework_bed(tmp_path)
    stale_mtime = datetime.fromisoformat(dispatched_at.replace("Z", "+00:00")) - timedelta(
        minutes=5
    )
    _write_outcome(
        paths,
        tmp_path,
        {
            "push_succeeded": True,
            "pr_created": False,
            "head_sha": "abc123",
            "pr_body": "stale leftover",
        },
        mtime=stale_mtime,
    )

    _run_orphan_sweep(tmp_path, paths, config, fake_gh, monkeypatch=monkeypatch)

    state = load_state(paths.state_file)
    entry = state["issues"]["207"]
    assert entry.get("status") == "rework_requested"
    assert isinstance(entry.get("worker_death_at"), list)
    events = state.get("events", [])
    recovered = [e for e in events if e.get("kind") == "orphaned_worker_recovered"]
    assert len(recovered) == 1
    assert recovered[0]["payload"]["reason"] == "dead_worker_with_request_changes"
    assert fake_gh.pr_edits == []


def test_orphaned_worker_outcome_at_other_head_is_a_death(tmp_path: Path, monkeypatch) -> None:
    config, paths, fake_gh, _dispatched_at = _dead_worker_rework_bed(tmp_path)
    _write_outcome(
        paths,
        tmp_path,
        {
            "push_succeeded": True,
            "pr_created": False,
            "head_sha": "other-head-sha",
            "pr_body": "different head",
        },
    )

    _run_orphan_sweep(tmp_path, paths, config, fake_gh, monkeypatch=monkeypatch)

    state = load_state(paths.state_file)
    entry = state["issues"]["207"]
    assert entry.get("status") == "rework_requested"
    assert isinstance(entry.get("worker_death_at"), list)
    events = state.get("events", [])
    recovered = [e for e in events if e.get("kind") == "orphaned_worker_recovered"]
    assert len(recovered) == 1
    assert fake_gh.pr_edits == []


def test_orphaned_worker_recorded_crash_with_fresh_outcome_is_a_death(
    tmp_path: Path, monkeypatch
) -> None:
    config, paths, fake_gh, _dispatched_at = _dead_worker_rework_bed(tmp_path)
    _write_outcome(
        paths,
        tmp_path,
        {
            "push_succeeded": True,
            "pr_created": False,
            "head_sha": "abc123",
            "pr_body": "finished then crashed",
        },
    )
    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    (sessions_dir / "issue-207.devin.terminal.json").write_text(
        json.dumps(
            {
                "pid": 99999,
                "exit_code": 1,
                "started_at": _iso(datetime.now(UTC) - timedelta(minutes=10)),
                "ended_at": _iso(datetime.now(UTC) - timedelta(minutes=5)),
                "duration_seconds": 300.0,
            }
        ),
        encoding="utf-8",
    )

    _run_orphan_sweep(tmp_path, paths, config, fake_gh, monkeypatch=monkeypatch)

    state = load_state(paths.state_file)
    entry = state["issues"]["207"]
    assert entry.get("status") == "dispatched"
    assert entry.get("worker_death_at") is None
    events = state.get("events", [])
    assert [e for e in events if e.get("kind") == "orphaned_worker_recovered"] == []
    drift_events = [e for e in events if e.get("kind") == "orphaned_worker_drift"]
    assert len(drift_events) == 1
    payload = drift_events[0]["payload"]
    assert payload["reason"] == "dead_worker_completed_outcome"
    assert payload["exit_code"] == 1
    assert payload["worker_outcome_head_sha"] == "abc123"
    assert any(
        e.get("kind") == "rework_outcome_skipped"
        and e["payload"].get("reason") == "remote_head_unavailable"
        for e in events
    )
    assert fake_gh.pr_edits == []


def test_orphaned_worker_completed_outcome_routes_to_review(tmp_path: Path, monkeypatch) -> None:
    from unittest.mock import patch

    from charlie_work.command_result import CommandResult

    config, paths, fake_gh, _dispatched_at = _dead_worker_rework_bed(tmp_path)
    _write_outcome(
        paths,
        tmp_path,
        {
            "push_succeeded": True,
            "pr_created": False,
            "head_sha": "abc123",
            "pr_body": "Closes #207\n\nCorrected PR body per review.",
        },
    )

    review_calls: list[int] = []

    def fake_review(pr_number: int) -> Any:
        review_calls.append(pr_number)
        return CommandResult(True, "review packet generated", {"pr_number": pr_number})

    with patch.object(rework_outcome, "remote_branch_head_sha", lambda *_a: "abc123"):
        _run_orphan_sweep(
            tmp_path, paths, config, fake_gh, review_callback=fake_review, monkeypatch=monkeypatch
        )

    state = load_state(paths.state_file)
    entry = state["issues"]["207"]
    assert len(fake_gh.pr_edits) == 1
    assert entry.get("status") == "reviewing"
    assert entry.get("worker_death_at") is None
    assert review_calls == [100]
    events = state.get("events", [])
    applied = [e for e in events if e.get("kind") == "rework_outcome_applied"]
    assert len(applied) == 1
    routed = [e for e in events if e.get("kind") == "orphaned_worker_routed_to_review"]
    assert len(routed) == 1
    payload = routed[0]["payload"]
    assert payload["issue_number"] == 207
    assert payload["pr_number"] == 100
    assert payload["reason"] == "dead_worker_completed_outcome"
    assert payload["routed"] is True

    _run_orphan_sweep(
        tmp_path, paths, config, fake_gh, review_callback=fake_review, monkeypatch=monkeypatch
    )
    state = load_state(paths.state_file)
    assert state["issues"]["207"]["status"] == "reviewing"
    assert review_calls == [100]
    routed = [
        e for e in state.get("events", []) if e.get("kind") == "orphaned_worker_routed_to_review"
    ]
    assert len(routed) == 1


def test_orphaned_worker_completed_outcome_blocked_review_returns_to_rework(
    tmp_path: Path, monkeypatch
) -> None:
    from unittest.mock import patch

    from charlie_work.command_result import CommandResult

    config, paths, fake_gh, _dispatched_at = _dead_worker_rework_bed(tmp_path)
    _write_outcome(
        paths,
        tmp_path,
        {
            "push_succeeded": True,
            "pr_created": False,
            "head_sha": "abc123",
            "pr_body": "Closes #207\n\nCorrected PR body per review.",
        },
    )

    def fake_review(pr_number: int) -> Any:
        return CommandResult(False, "janitor gate blocked review", {"pr_number": pr_number})

    with patch.object(rework_outcome, "remote_branch_head_sha", lambda *_a: "abc123"):
        _run_orphan_sweep(
            tmp_path, paths, config, fake_gh, review_callback=fake_review, monkeypatch=monkeypatch
        )

    state = load_state(paths.state_file)
    entry = state["issues"]["207"]
    assert len(fake_gh.pr_edits) == 1
    assert entry.get("status") == "rework_requested"
    assert entry.get("dispatched_at") is None
    assert entry.get("worker_death_at") is None
    assert (207, config.labels.needs_rework) in fake_gh.labels_added
    events = state.get("events", [])
    applied = [e for e in events if e.get("kind") == "rework_outcome_applied"]
    assert len(applied) == 1
    recovered = [e for e in events if e.get("kind") == "orphaned_worker_recovered"]
    assert len(recovered) == 1
    payload = recovered[0]["payload"]
    assert payload["issue_number"] == 207
    assert payload["reason"] == "dead_worker_completed_outcome"
    assert payload["previous_status"] == "dispatched"
    assert payload["new_status"] == "rework_requested"


def test_orphaned_worker_completed_outcome_defers_review_until_applied(
    tmp_path: Path, monkeypatch
) -> None:
    from unittest.mock import patch

    from charlie_work.command_result import CommandResult

    config, paths, fake_gh, _dispatched_at = _dead_worker_rework_bed(tmp_path)
    _write_outcome(
        paths,
        tmp_path,
        {
            "push_succeeded": True,
            "pr_created": False,
            "head_sha": "abc123",
            "pr_body": "Closes #207\n\nCorrected PR body per review.",
        },
    )

    review_calls: list[int] = []

    def fake_review(pr_number: int) -> Any:
        review_calls.append(pr_number)
        return CommandResult(True, "review packet generated", {"pr_number": pr_number})

    with patch.object(rework_outcome, "remote_branch_head_sha", lambda *_a: "other-head"):
        _run_orphan_sweep(
            tmp_path, paths, config, fake_gh, review_callback=fake_review, monkeypatch=monkeypatch
        )

    state = load_state(paths.state_file)
    entry = state["issues"]["207"]
    assert review_calls == []
    assert entry.get("status") == "dispatched"
    assert fake_gh.pr_edits == []
    assert entry.get("orphan_drift_fingerprint") is None

    with patch.object(rework_outcome, "remote_branch_head_sha", lambda *_a: "abc123"):
        _run_orphan_sweep(
            tmp_path, paths, config, fake_gh, review_callback=fake_review, monkeypatch=monkeypatch
        )

    state = load_state(paths.state_file)
    entry = state["issues"]["207"]
    assert review_calls == [100]
    assert len(fake_gh.pr_edits) == 1
    assert entry.get("status") == "reviewing"


def test_with_pr_stale_outcome_emits_worker_evidence_stale_once(
    tmp_path: Path, monkeypatch
) -> None:
    from datetime import UTC
    from unittest.mock import patch

    from charlie_work.instrumentation import query_events

    config, paths, fake_gh, dispatched_at = _dead_worker_rework_bed(tmp_path)
    parsed_dispatch = datetime.fromisoformat(dispatched_at.replace("Z", "+00:00"))
    _write_outcome(
        paths,
        tmp_path,
        {"push_succeeded": True, "pr_created": False, "head_sha": "abc123"},
        mtime=(parsed_dispatch - timedelta(hours=1)).astimezone(UTC),
    )

    with patch.object(rework_outcome, "remote_branch_head_sha", lambda *_a: "abc123"):
        _run_orphan_sweep(tmp_path, paths, config, fake_gh, monkeypatch=monkeypatch)
        _run_orphan_sweep(tmp_path, paths, config, fake_gh, monkeypatch=monkeypatch)

    stale = query_events(paths.state_file, kind="worker_evidence_stale")
    assert len(stale) == 1
    assert stale[0]["level"] == "warning"
    raw = stale[0]["payload"]
    payload = json.loads(raw) if isinstance(raw, str) else raw
    assert payload["issue_number"] == 207
    assert payload["reason"] == "older_than_dispatch"
    assert (
        datetime.fromisoformat(payload["dispatched_at"].replace("Z", "+00:00")) == parsed_dispatch
    )
    assert load_state(paths.state_file)["issues"]["207"]["stale_evidence_reported"]


def test_with_pr_fresh_outcome_with_mismatching_head_emits_head_mismatch_stale(
    tmp_path: Path, monkeypatch
) -> None:
    from charlie_work.instrumentation import query_events

    config, paths, fake_gh, _dispatched_at = _dead_worker_rework_bed(tmp_path)
    _write_outcome(
        paths,
        tmp_path,
        {"push_succeeded": True, "pr_created": False, "head_sha": "def456"},
    )

    _run_orphan_sweep(tmp_path, paths, config, fake_gh, monkeypatch=monkeypatch)
    _run_orphan_sweep(tmp_path, paths, config, fake_gh, monkeypatch=monkeypatch)

    stale = query_events(paths.state_file, kind="worker_evidence_stale")
    assert len(stale) == 1
    raw = stale[0]["payload"]
    payload = json.loads(raw) if isinstance(raw, str) else raw
    assert payload["issue_number"] == 207
    assert payload["reason"] == "head_mismatch"
    assert payload["evidence_head"] == "def456"
    assert payload["live_head"] == "abc123"

from __future__ import annotations

from pathlib import Path

import pytest

from _superseded_worker_reap_fixtures import (
    PRIOR_PID,
    PRIOR_START,
    _gate,
    _patch_reap_internals,
    _worker_view,
)
from charlie_work.adapters import SessionRequest
from charlie_work.superseded_worker_reap import (
    _reap_superseded_workers,
    _reap_superseded_workers_for_launch,
)


def test_reap_superseded_workers_kills_live_sidecar_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alive = {PRIOR_PID: True}
    kill_calls: list[tuple[int, float | None]] = []
    events: list[tuple[str, dict]] = []
    _patch_reap_internals(
        monkeypatch,
        workers=[_worker_view(123, PRIOR_PID, worktree_path="C:/wt/agent-123")],
        alive=alive,
        kill_calls=kill_calls,
        events=events,
    )

    survivors = _reap_superseded_workers(
        123, {}, tmp_path / "sessions", write_gate=_gate(tmp_path)
    )

    assert survivors == []
    assert kill_calls == [(PRIOR_PID, PRIOR_START)]
    assert [kind for kind, _payload in events] == ["superseded_worker_reaped"]
    assert events[0][1]["issue_number"] == 123
    assert events[0][1]["pid"] == PRIOR_PID


def test_reap_superseded_workers_dead_pid_no_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kill_calls: list[tuple[int, float | None]] = []
    events: list[tuple[str, dict]] = []
    _patch_reap_internals(
        monkeypatch,
        workers=[_worker_view(123, PRIOR_PID)],
        alive={},
        kill_calls=kill_calls,
        events=events,
    )

    survivors = _reap_superseded_workers(
        123, {}, tmp_path / "sessions", write_gate=_gate(tmp_path)
    )

    assert survivors == []
    assert kill_calls == []
    assert events == []


def test_reap_superseded_workers_state_pid_without_sidecar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alive = {PRIOR_PID: True}
    kill_calls: list[tuple[int, float | None]] = []
    events: list[tuple[str, dict]] = []
    _patch_reap_internals(
        monkeypatch,
        workers=[],
        alive=alive,
        kill_calls=kill_calls,
        events=events,
    )

    survivors = _reap_superseded_workers(
        123,
        {"worker_pid": PRIOR_PID, "worker_process_start_time": PRIOR_START},
        tmp_path / "sessions",
        write_gate=_gate(tmp_path),
    )

    assert survivors == []
    assert kill_calls == [(PRIOR_PID, PRIOR_START)]
    assert events[0][0] == "superseded_worker_reaped"
    assert events[0][1]["source"] == "state"


def test_reap_superseded_workers_last_known_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alive = {PRIOR_PID: True}
    kill_calls: list[tuple[int, float | None]] = []
    events: list[tuple[str, dict]] = []
    _patch_reap_internals(
        monkeypatch,
        workers=[],
        alive=alive,
        kill_calls=kill_calls,
        events=events,
    )

    survivors = _reap_superseded_workers(
        123,
        {
            "last_known_worker_pid": PRIOR_PID,
            "last_known_worker_process_start_time": PRIOR_START,
        },
        tmp_path / "sessions",
        write_gate=_gate(tmp_path),
    )

    assert survivors == []
    assert kill_calls == [(PRIOR_PID, PRIOR_START)]


def test_reap_superseded_workers_live_unfingerprinted_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alive = {PRIOR_PID: True}
    kill_calls: list[tuple[int, float | None]] = []
    events: list[tuple[str, dict]] = []
    _patch_reap_internals(
        monkeypatch,
        workers=[_worker_view(123, PRIOR_PID, process_start_time=None)],
        alive=alive,
        kill_calls=kill_calls,
        events=events,
    )

    survivors = _reap_superseded_workers(
        123, {}, tmp_path / "sessions", write_gate=_gate(tmp_path)
    )

    assert survivors == [PRIOR_PID]
    assert kill_calls == []
    assert [kind for kind, _p in events] == ["superseded_worker_reap_failed"]
    assert "no process_start_time" in events[0][1]["reason"]


def test_reap_superseded_workers_merges_state_fingerprint_onto_sidecar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alive = {PRIOR_PID: True}
    kill_calls: list[tuple[int, float | None]] = []
    events: list[tuple[str, dict]] = []
    _patch_reap_internals(
        monkeypatch,
        workers=[_worker_view(123, PRIOR_PID, process_start_time=None)],
        alive=alive,
        kill_calls=kill_calls,
        events=events,
    )

    survivors = _reap_superseded_workers(
        123,
        {"worker_pid": PRIOR_PID, "worker_process_start_time": PRIOR_START},
        tmp_path / "sessions",
        write_gate=_gate(tmp_path),
    )

    assert survivors == []
    assert kill_calls == [(PRIOR_PID, PRIOR_START)]
    assert [kind for kind, _p in events] == ["superseded_worker_reaped"]


def test_reap_superseded_workers_surviving_kill_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alive = {PRIOR_PID: True}
    kill_calls: list[tuple[int, float | None]] = []
    events: list[tuple[str, dict]] = []
    _patch_reap_internals(
        monkeypatch,
        workers=[_worker_view(123, PRIOR_PID)],
        alive=alive,
        kill_calls=kill_calls,
        events=events,
    )
    monkeypatch.setattr(
        "charlie_work.write_gate.kill_process_tree",
        lambda pid, st=None: kill_calls.append((pid, st)) or [],
    )

    survivors = _reap_superseded_workers(
        123, {}, tmp_path / "sessions", write_gate=_gate(tmp_path)
    )

    assert survivors == [PRIOR_PID]
    assert kill_calls == [(PRIOR_PID, PRIOR_START)]
    assert [kind for kind, _p in events] == ["superseded_worker_reap_failed"]


def test_reap_superseded_workers_skips_other_issues_and_errored_sidecars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alive = {PRIOR_PID: True, 999: True, 777: True}
    kill_calls: list[tuple[int, float | None]] = []
    events: list[tuple[str, dict]] = []
    _patch_reap_internals(
        monkeypatch,
        workers=[
            _worker_view(456, 999),
            _worker_view(123, 777, error="launch failed"),
        ],
        alive=alive,
        kill_calls=kill_calls,
        events=events,
    )

    survivors = _reap_superseded_workers(
        123,
        {"worker_pid": PRIOR_PID, "worker_process_start_time": PRIOR_START},
        tmp_path / "sessions",
        write_gate=_gate(tmp_path),
    )

    assert survivors == []
    assert kill_calls == [(PRIOR_PID, PRIOR_START)]


def test_reap_superseded_workers_dry_run_never_kills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kill_calls: list[tuple[int, float | None]] = []
    events: list[tuple[str, dict]] = []
    _patch_reap_internals(
        monkeypatch,
        workers=[_worker_view(123, PRIOR_PID)],
        alive={PRIOR_PID: True},
        kill_calls=kill_calls,
        events=events,
    )

    survivors = _reap_superseded_workers(
        123, {}, tmp_path / "sessions", write_gate=_gate(tmp_path, dry_run=True)
    )

    assert survivors == [PRIOR_PID]
    assert kill_calls == []
    assert events == []


def test_reap_superseded_workers_sweeps_orphans_after_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orphan_kills: list[int] = []
    kill_calls: list[tuple[int, float | None]] = []
    events: list[tuple[str, dict]] = []
    _patch_reap_internals(
        monkeypatch,
        workers=[_worker_view(123, PRIOR_PID, worktree_path="C:/wt/agent-123")],
        alive={PRIOR_PID: True},
        kill_calls=kill_calls,
        events=events,
        orphans=[{"pid": 555, "name": "python.exe", "command_line": "x"}],
        orphan_kill_calls=orphan_kills,
    )

    survivors = _reap_superseded_workers(
        123, {}, tmp_path / "sessions", write_gate=_gate(tmp_path)
    )

    assert survivors == []
    assert orphan_kills == [555]
    assert events[0][1]["orphan_pids"] == [555]


def test_reap_superseded_workers_requires_gate(tmp_path: Path) -> None:
    with pytest.raises(TypeError):
        _reap_superseded_workers(123, {}, tmp_path / "sessions", write_gate=None)  # type: ignore[arg-type]


def test_reap_superseded_workers_for_launch_mixed_batch_partitions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alive = {PRIOR_PID: True}
    kill_calls: list[tuple[int, float | None]] = []
    events: list[tuple[str, dict]] = []
    _patch_reap_internals(
        monkeypatch,
        workers=[_worker_view(123, PRIOR_PID, process_start_time=None)],
        alive=alive,
        kill_calls=kill_calls,
        events=events,
    )

    blocked_request = SessionRequest(
        issue_number=123,
        issue_title="Blocked rework",
        prompt_path=tmp_path / "rework-123.md",
        branch_name="agent/issue-123-blocked",
        rework=True,
    )
    clean_request = SessionRequest(
        issue_number=7,
        issue_title="Clean rework",
        prompt_path=tmp_path / "rework-7.md",
        branch_name="agent/issue-7-clean",
        rework=True,
    )

    rescue_issue_numbers = {123}
    launchable, blocked = _reap_superseded_workers_for_launch(
        [blocked_request, clean_request],
        {},
        tmp_path / "sessions",
        repo_root=tmp_path,
        worktrees_dir=tmp_path / "worktrees",
        adapter_label=lambda request: (
            "claude-code" if request.issue_number in rescue_issue_numbers else "command"
        ),
        write_gate=_gate(tmp_path),
    )

    assert launchable == [clean_request]
    assert len(blocked) == 1
    result = blocked[0]
    assert result.issue_number == 123
    assert result.ok is False
    assert result.failure_kind == "prior_worker_still_alive"
    assert result.pid == PRIOR_PID
    assert result.adapter == "claude-code"

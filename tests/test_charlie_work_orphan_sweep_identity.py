from __future__ import annotations

from datetime import (
    UTC,
    datetime,
    timedelta,
)
from pathlib import Path
from _fakes_github import FakeGitHub
from _rework_dispatch_fixtures import (
    _wg,
)
from _host_fixtures import host_probe
from charlie_work.config import (
    DevinConfig,
    OrchestratorConfig,
    WatchdogConfig,
    WorkerRoleConfig,
)
from charlie_work.paths import runtime_paths
from charlie_work.state import (
    load_state,
    save_state,
)


def test_orphan_sweep_redispatch_cap_first_observation_with_long_history(
    tmp_path: Path, monkeypatch
) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20, max_auto_redispatch=3),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    base_time = datetime.now(UTC)
    state = load_state(paths.state_file)
    state["issues"]["1243"] = {
        "status": "dispatched",
        "worker_pid": 99999,
        "worker_process_start_time": 1234567890.0,
        "dispatched_at": base_time.isoformat().replace("+00:00", "Z"),
        "adapter_history": [
            {
                "ts": (base_time - timedelta(minutes=60 + i * 10))
                .isoformat()
                .replace("+00:00", "Z"),
                "kind": "claude-code",
                "provider": "",
                "reason": "policy:default",
            }
            for i in range(5)
        ],
    }
    save_state(paths.state_file, state)

    class FakeGitHubNoPR(FakeGitHub):
        def pr_list(self):
            return []

    fake_gh = FakeGitHubNoPR()
    fake_gh.issues = [
        {
            "number": 1243,
            "title": "test issue",
            "url": "https://example.test/issues/1243",
            "body": "",
            "labels": [{"name": config.labels.in_progress}],
            "state": "OPEN",
        }
    ]
    fake_gh.prs = []

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    from charlie_work.workflow import _detect_and_handle_orphaned_workers

    with host_probe(monkeypatch, alive=False):
        _detect_and_handle_orphaned_workers(
            sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
        )

    st = load_state(paths.state_file)
    entry = st["issues"]["1243"]

    assert entry.get("status") == "dispatched"
    assert entry.get("escalation_reason") is None

    assert entry.get("orphan_redispatch_head_sha") == "none:none"
    assert len(entry.get("orphan_redispatch_at", [])) == 1

    escalated_events = [
        e for e in st.get("events", []) if e.get("kind") == "orphan_sweep_redispatch_escalated"
    ]
    assert len(escalated_events) == 0


def test_orphan_sweep_redispatch_cap_fires_with_api_worker_disabled(
    tmp_path: Path, monkeypatch
) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20, max_auto_redispatch=3),
    )
    assert config.api_worker.enabled is False, "api_worker must be disabled by default"

    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    state = load_state(paths.state_file)
    state["issues"]["1243"] = {
        "status": "dispatched",
        "worker_pid": 99999,
        "worker_process_start_time": 1234567890.0,
        "dispatched_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    }
    save_state(paths.state_file, state)

    class FakeGitHubNoPR(FakeGitHub):
        def pr_list(self):
            return []

    fake_gh = FakeGitHubNoPR()
    fake_gh.issues = [
        {
            "number": 1243,
            "title": "test issue",
            "url": "https://example.test/issues/1243",
            "body": "",
            "labels": [{"name": config.labels.in_progress}],
            "state": "OPEN",
        }
    ]
    fake_gh.prs = []

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    from charlie_work.workflow import _detect_and_handle_orphaned_workers

    def _run_sweep(monkeypatch) -> None:
        with host_probe(monkeypatch, alive=False):
            _detect_and_handle_orphaned_workers(
                sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
            )

    def _simulate_dispatch(dispatch_index: int) -> None:
        st = load_state(paths.state_file)
        entry = st["issues"]["1243"]
        entry.pop("orphan_flagged_at", None)
        entry.pop("orphan_drift_fingerprint", None)
        entry.pop("orphan_drift_at", None)
        entry["dispatched_at"] = f"2026-08-14T00:0{dispatch_index}:00Z"
        fake_gh.issues[0]["labels"] = [{"name": config.labels.in_progress}]
        fake_gh.labels_added = []
        fake_gh.labels_removed = []
        save_state(paths.state_file, st)

    max_attempts = config.watchdog.max_auto_redispatch

    for attempt in range(1, max_attempts + 1):
        _run_sweep(monkeypatch=monkeypatch)
        st = load_state(paths.state_file)
        entry = st["issues"]["1243"]
        assert entry.get("adapter_history", []) == [], (
            f"adapter_history must stay empty with api_worker disabled (attempt {attempt})"
        )
        assert len(entry.get("orphan_redispatch_at", [])) == attempt, (
            f"orphan_redispatch_at must have {attempt} entries after attempt {attempt}"
        )
        assert entry.get("status") == "dispatched"
        fake_gh.issues[0]["labels"] = [{"name": config.labels.ready}]
        _simulate_dispatch(attempt + 1)

    _run_sweep(monkeypatch=monkeypatch)
    st = load_state(paths.state_file)
    entry = st["issues"]["1243"]

    assert entry.get("adapter_history", []) == []

    assert entry.get("status") == "escalated"
    assert entry.get("escalation_reason") == "orphan_sweep_redispatch_cap_exceeded"
    assert entry.get("reason_class") == "mechanical"

    escalated_events = [
        e for e in st.get("events", []) if e.get("kind") == "orphan_sweep_redispatch_escalated"
    ]
    assert len(escalated_events) == 1
    assert escalated_events[0]["payload"]["redispatch_count"] == max_attempts + 1
    assert escalated_events[0]["payload"]["reason"] == "orphan_sweep_redispatch_cap_exceeded"


def test_orphan_sweep_redispatch_cap_counts_distinct_identities_and_escalates(
    tmp_path: Path, monkeypatch
) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20, max_auto_redispatch=3),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    state = load_state(paths.state_file)
    state["issues"]["1243"] = {
        "status": "dispatched",
        "worker_pid": 90001,
        "worker_process_start_time": 1234567890.0,
        "dispatched_at": "2026-08-14T00:00:01Z",
    }
    save_state(paths.state_file, state)

    class FakeGitHubNoPR(FakeGitHub):
        def pr_list(self):
            return []

    fake_gh = FakeGitHubNoPR()
    fake_gh.issues = [
        {
            "number": 1243,
            "title": "test issue",
            "url": "https://example.test/issues/1243",
            "body": "",
            "labels": [{"name": config.labels.in_progress}],
            "state": "OPEN",
        }
    ]
    fake_gh.prs = []

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    from charlie_work.workflow import _detect_and_handle_orphaned_workers

    def _run_sweep(monkeypatch) -> None:
        with host_probe(monkeypatch, alive=False):
            _detect_and_handle_orphaned_workers(
                sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
            )

    def _simulate_redispatch(worker_pid: int) -> None:
        st = load_state(paths.state_file)
        entry = st["issues"]["1243"]
        entry.pop("orphan_flagged_at", None)
        entry.pop("orphan_drift_fingerprint", None)
        entry.pop("orphan_drift_at", None)
        entry["worker_pid"] = worker_pid
        fake_gh.issues[0]["labels"] = [{"name": config.labels.in_progress}]
        fake_gh.labels_added = []
        fake_gh.labels_removed = []
        save_state(paths.state_file, st)

    max_attempts = config.watchdog.max_auto_redispatch

    for attempt in range(1, max_attempts + 1):
        _run_sweep(monkeypatch=monkeypatch)
        st = load_state(paths.state_file)
        entry = st["issues"]["1243"]
        assert entry.get("status") == "dispatched"
        assert len(entry.get("orphan_redispatch_at", [])) == attempt, (
            f"orphan_redispatch_at must have {attempt} entries after attempt {attempt}"
        )
        fake_gh.issues[0]["labels"] = [{"name": config.labels.ready}]
        _simulate_redispatch(90001 + attempt)

    _run_sweep(monkeypatch=monkeypatch)
    st = load_state(paths.state_file)
    entry = st["issues"]["1243"]

    assert entry.get("status") == "escalated"
    assert entry.get("escalation_reason") == "orphan_sweep_redispatch_cap_exceeded"
    assert entry.get("reason_class") == "mechanical"

    escalated_events = [
        e for e in st.get("events", []) if e.get("kind") == "orphan_sweep_redispatch_escalated"
    ]
    assert len(escalated_events) == 1
    assert escalated_events[0]["payload"]["issue_number"] == 1243
    assert escalated_events[0]["payload"]["redispatch_count"] == max_attempts + 1
    assert escalated_events[0]["payload"]["reason"] == "orphan_sweep_redispatch_cap_exceeded"

from __future__ import annotations

from datetime import (
    UTC,
    datetime,
    timedelta,
)
from pathlib import Path
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401
from _fakes_github import FakeGitHub
from _rework_dispatch_fixtures import _wg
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


def test_orphaned_worker_no_open_pr_mention_flag_reaped_after_grace(
    tmp_path: Path, monkeypatch
) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20, dead_dispatched_reap_minutes=60),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    state = load_state(paths.state_file)
    state["issues"]["1421"] = {
        "status": "dispatched",
        "worker_pid": 45292,
        "worker_process_start_time": 1234567890.0,
        "dispatched_at": "2026-08-09T07:33:24Z",
        "merged_pr_mention_flagged_at": "2026-08-10T12:00:00Z",
    }
    save_state(paths.state_file, state)

    class FakeGitHubForOrphan(FakeGitHub):
        def pr_list(self):
            return []

    fake_gh = FakeGitHubForOrphan()
    fake_gh.issues = [
        {
            "number": 1421,
            "title": "call_model cascade timeout",
            "url": "https://example.test/issues/1421",
            "body": "",
            "labels": [{"name": config.labels.human_needed}],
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

    _run_sweep(monkeypatch=monkeypatch)
    st = load_state(paths.state_file)
    entry = st["issues"]["1421"]
    assert entry.get("orphan_flagged_at") is not None
    assert entry.get("orphan_drift_at") is not None, (
        "no-open-PR drift branch must set orphan_drift_at so the "
        "dead_dispatched_reap_minutes backstop can converge the wedge"
    )
    assert entry.get("status") == "dispatched"

    old_drift_at = (datetime.now(UTC) - timedelta(minutes=120)).isoformat().replace("+00:00", "Z")
    st["issues"]["1421"]["orphan_drift_at"] = old_drift_at
    save_state(paths.state_file, st)

    _run_sweep(monkeypatch=monkeypatch)
    st = load_state(paths.state_file)
    entry = st["issues"]["1421"]
    assert entry.get("status") == "escalated"
    assert entry.get("escalation_reason") == "dead_dispatched_worker_reap"
    assert entry.get("reason_class") == "mechanical"

    reaped_events = [
        e for e in st.get("events", []) if e.get("kind") == "dead_dispatched_worker_reaped"
    ]
    assert len(reaped_events) == 1
    payload = reaped_events[0]["payload"]
    assert payload["issue_number"] == 1421
    assert payload["previous_status"] == "dispatched"
    assert payload["reason"] == "dead_dispatched_worker_reap"
    assert payload["reap_minutes"] == 60


def test_orphaned_worker_no_open_pr_already_flagged_backstop_backfills(
    tmp_path: Path, monkeypatch
) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20, dead_dispatched_reap_minutes=60),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    flagged_at = (datetime.now(UTC) - timedelta(minutes=120)).isoformat().replace("+00:00", "Z")
    state = load_state(paths.state_file)
    state["issues"]["1421"] = {
        "status": "dispatched",
        "worker_pid": 45292,
        "worker_process_start_time": 1234567890.0,
        "dispatched_at": (datetime.now(UTC) - timedelta(days=4))
        .isoformat()
        .replace("+00:00", "Z"),
        "merged_pr_mention_flagged_at": (datetime.now(UTC) - timedelta(days=3))
        .isoformat()
        .replace("+00:00", "Z"),
        "orphan_flagged_at": flagged_at,
    }
    save_state(paths.state_file, state)

    class FakeGitHubForOrphan(FakeGitHub):
        def pr_list(self):
            return []

    fake_gh = FakeGitHubForOrphan()
    fake_gh.issues = [
        {
            "number": 1421,
            "title": "call_model cascade timeout",
            "url": "https://example.test/issues/1421",
            "body": "",
            "labels": [{"name": config.labels.human_needed}],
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

    _run_sweep(monkeypatch=monkeypatch)
    st = load_state(paths.state_file)
    entry = st["issues"]["1421"]
    assert entry.get("orphan_drift_at") is not None, (
        "already-flagged entry must have orphan_drift_at backfilled from "
        "orphan_flagged_at so the backstop can arm on the next sweep pass"
    )
    assert entry.get("orphan_drift_at") == flagged_at
    drift_events = [
        e
        for e in st.get("events", [])
        if e.get("kind") == "orphaned_worker_drift"
        and e.get("payload", {}).get("issue_number") == 1421
    ]
    assert len(drift_events) == 0
    assert entry.get("status") == "dispatched"

    _run_sweep(monkeypatch=monkeypatch)
    st = load_state(paths.state_file)
    entry = st["issues"]["1421"]
    assert entry.get("status") == "escalated"
    assert entry.get("escalation_reason") == "dead_dispatched_worker_reap"
    assert entry.get("reason_class") == "mechanical"

    reaped_events = [
        e for e in st.get("events", []) if e.get("kind") == "dead_dispatched_worker_reaped"
    ]
    assert len(reaped_events) == 1
    payload = reaped_events[0]["payload"]
    assert payload["issue_number"] == 1421
    assert payload["previous_status"] == "dispatched"
    assert payload["reason"] == "dead_dispatched_worker_reap"
    assert payload["reap_minutes"] == 60


def test_orphaned_worker_no_open_pr_completes_interrupted_reclaim(
    tmp_path: Path, monkeypatch
) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    state = load_state(paths.state_file)
    state["issues"]["1172"] = {
        "status": "dispatched",
        "dispatched_at": "2026-07-14T16:14:40Z",
        "redispatch_at": ["2026-07-14T16:17:20.606175Z"],
        "worker_pid": 40680,
        "worker_process_start_time": 1784045680.2843266,
    }
    save_state(paths.state_file, state)

    fake_gh = FakeGitHub()
    fake_gh.issues = [
        {
            "number": 1172,
            "title": "some bug",
            "url": "https://example.test/issues/1172",
            "body": "",
            "labels": [
                {"name": config.labels.in_progress},
                {"name": config.labels.ready},
            ],
            "state": "OPEN",
        }
    ]
    fake_gh.prs = []

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    with host_probe(monkeypatch, alive=False):
        from charlie_work.workflow import _detect_and_handle_orphaned_workers

        _detect_and_handle_orphaned_workers(
            sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
        )

    assert (1172, config.labels.in_progress) in fake_gh.labels_removed
    assert (1172, config.labels.ready) not in fake_gh.labels_added

    state = load_state(paths.state_file)
    entry = state["issues"]["1172"]
    assert entry["redispatch_at"] == ["2026-07-14T16:17:20.606175Z"]
    assert entry["worker_pid"] == 40680

    events = [e for e in state["events"] if e["kind"] == "session_failed_relabeled"]
    assert len(events) == 1
    assert events[0]["payload"]["issue_number"] == 1172
    assert events[0]["payload"]["label_write_ok"] is True
    assert events[0]["payload"]["removed_labels"] == [config.labels.in_progress]

    drift_events = [e for e in state["events"] if e["kind"] == "orphaned_worker_drift"]
    assert drift_events == []

    fake_gh.issues[0]["labels"] = [{"name": config.labels.ready}]
    fake_gh.labels_added = []
    fake_gh.labels_removed = []
    with host_probe(monkeypatch, alive=False):
        _detect_and_handle_orphaned_workers(
            sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
        )

    assert fake_gh.labels_added == []
    assert fake_gh.labels_removed == []
    state = load_state(paths.state_file)
    assert len([e for e in state["events"] if e["kind"] == "session_failed_relabeled"]) == 1
    assert [e for e in state["events"] if e["kind"] == "orphaned_worker_drift"] == []


def test_orphaned_worker_no_open_pr_reclaim_survives_label_api_failure(
    tmp_path: Path, monkeypatch
) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    state = load_state(paths.state_file)
    state["issues"]["1176"] = {
        "status": "dispatched",
        "dispatched_at": "2026-07-14T17:24:55Z",
        "redispatch_at": ["2026-07-14T17:29:56.087825Z"],
        "worker_pid": 29236,
        "worker_process_start_time": 1784049895.281971,
    }
    save_state(paths.state_file, state)

    class FlakyLabelGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.fail_remove = True

        def remove_issue_label(self, number: int, label: str) -> bool:
            self.labels_removed.append((number, label))
            return not self.fail_remove

    fake_gh = FlakyLabelGitHub()
    fake_gh.issues = [
        {
            "number": 1176,
            "title": "some other bug",
            "url": "https://example.test/issues/1176",
            "body": "",
            "labels": [{"name": config.labels.in_progress}],
            "state": "OPEN",
        }
    ]
    fake_gh.prs = []

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    with host_probe(monkeypatch, alive=False):
        from charlie_work.workflow import _detect_and_handle_orphaned_workers

        _detect_and_handle_orphaned_workers(
            sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
        )

    state = load_state(paths.state_file)
    entry = state["issues"]["1176"]
    assert entry["redispatch_at"] == ["2026-07-14T17:29:56.087825Z"]
    assert entry["worker_pid"] == 29236

    events = [e for e in state["events"] if e["kind"] == "session_failed_relabeled"]
    assert len(events) == 1
    assert events[0]["payload"]["label_write_ok"] is False
    assert (1176, config.labels.in_progress) in fake_gh.labels_removed

    fake_gh.fail_remove = False
    fake_gh.labels_removed = []

    with host_probe(monkeypatch, alive=False):
        from charlie_work.workflow import _detect_and_handle_orphaned_workers

        _detect_and_handle_orphaned_workers(
            sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
        )

    assert (1176, config.labels.in_progress) in fake_gh.labels_removed
    assert (1176, config.labels.ready) in fake_gh.labels_added

    state = load_state(paths.state_file)
    events = [e for e in state["events"] if e["kind"] == "session_failed_relabeled"]
    assert len(events) == 2
    assert events[1]["payload"]["label_write_ok"] is True
    assert state["issues"]["1176"]["redispatch_at"] == ["2026-07-14T17:29:56.087825Z"]


def test_orphaned_worker_no_open_pr_terminal_label_only_is_left_alone(
    tmp_path: Path, monkeypatch
) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    state = load_state(paths.state_file)
    state["issues"]["500"] = {
        "status": "dispatched",
        "dispatched_at": "2026-07-01T00:00:00Z",
        "worker_pid": 12345,
        "worker_process_start_time": 1700000000.0,
    }
    save_state(paths.state_file, state)

    fake_gh = FakeGitHub()
    fake_gh.issues = [
        {
            "number": 500,
            "title": "needs a human",
            "url": "https://example.test/issues/500",
            "body": "",
            "labels": [{"name": config.labels.human_needed}],
            "state": "OPEN",
        }
    ]
    fake_gh.prs = []

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    with host_probe(monkeypatch, alive=False):
        from charlie_work.workflow import _detect_and_handle_orphaned_workers

        _detect_and_handle_orphaned_workers(
            sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
        )

    assert fake_gh.labels_added == []
    assert fake_gh.labels_removed == []

    state = load_state(paths.state_file)
    assert [e for e in state["events"] if e["kind"] == "session_failed_relabeled"] == []
    entry = state["issues"]["500"]
    assert entry.get("worker_pid") == 12345
    assert "redispatch_at" not in entry


def test_orphaned_worker_reclaim_carries_required_reason(tmp_path: Path, monkeypatch) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    state = load_state(paths.state_file)
    state["issues"]["1978"] = {
        "status": "dispatched",
        "dispatched_at": "2026-08-01T00:00:00Z",
        "redispatch_at": ["2026-08-01T00:05:00Z"],
        "worker_pid": 55555,
        "worker_process_start_time": 1784000000.0,
    }
    save_state(paths.state_file, state)

    fake_gh = FakeGitHub()
    fake_gh.issues = [
        {
            "number": 1978,
            "title": "orphan reclaim",
            "url": "https://example.test/issues/1978",
            "body": "",
            "labels": [
                {"name": config.labels.in_progress},
                {"name": config.labels.ready},
            ],
            "state": "OPEN",
        }
    ]
    fake_gh.prs = []

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    with host_probe(monkeypatch, alive=False):
        from charlie_work.workflow import _detect_and_handle_orphaned_workers

        _detect_and_handle_orphaned_workers(
            sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
        )

    state = load_state(paths.state_file)
    events = [e for e in state["events"] if e["kind"] == "session_failed_relabeled"]
    assert len(events) == 1
    assert events[0]["payload"]["reason"] == "dead_worker_no_open_pr_orphan_sweep"

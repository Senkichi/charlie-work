"""Regression tests for issue #3838's parked dependency-root operator alert."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from _fakes_github import FakeGitHub
from _reconcile_fixtures import _issue
from charlie_work.config import (
    DeescalationConfig,
    DispatchConfig,
    NotifyConfig,
    OrchestratorConfig,
    PostMortemConfig,
)
from charlie_work.instrumentation import query_events
from charlie_work.notify import _DESKTOP_SEVERITIES
from charlie_work.operator_queue_impact import compute_operator_queue_impact
from charlie_work.parked_root_stall import parked_root_stall_baseline
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state, state_lock
from charlie_work.workflow import OrchestratorApp
from charlie_work.write_gate import WriteGate


def _app(
    tmp_path: Path,
    *,
    gh: FakeGitHub,
    deescalation: DeescalationConfig | None = None,
    notify: NotifyConfig | None = None,
    dispatch: DispatchConfig | None = None,
) -> OrchestratorApp:
    config = OrchestratorConfig(
        post_mortem=PostMortemConfig(db_path=str(tmp_path / "missing-sessions.db")),
        deescalation=deescalation or DeescalationConfig(enabled=False),
        notify=notify
        or NotifyConfig(enabled=True, sink="file", file_path=str(tmp_path / "digest.jsonl")),
        dispatch=dispatch or DispatchConfig(),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.ensure()
    return OrchestratorApp(tmp_path, paths, config, gh)


def _blocked_issue(number: int, ready_label: str, blocker: int) -> dict[str, Any]:
    issue = _issue(number, [ready_label])
    issue["body"] = f"Blocked by #{blocker}"
    return issue


def _graph(config: OrchestratorConfig, root: int, dependents: list[int]) -> FakeGitHub:
    gh = FakeGitHub()
    gh.issues = [_issue(root, [])] + [
        _blocked_issue(number, config.labels.ready, root) for number in dependents
    ]
    gh.prs = []
    return gh


def _seed_root(
    app: OrchestratorApp,
    root: int,
    *,
    parked_hours: float = 30.0,
    pr_number: int | None = 55,
    reason: str = "Needs human decision\nsecond line",
) -> None:
    terminal_since = (
        (datetime.now(UTC) - timedelta(hours=parked_hours))
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state.setdefault("issues", {})[str(root)] = {
            "number": root,
            "status": "escalated",
            "reason_class": "judgment",
            "terminal_since": terminal_since,
            "escalation_reason": reason,
        }
        if pr_number is not None:
            state.setdefault("prs", {})[str(pr_number)] = {
                "number": pr_number,
                "issue_number": root,
                "status": "escalated",
            }
        save_state(app.paths.state_file, state)


def _pass_data(
    *,
    dispatchable: int = 0,
    available_slots: int | None = None,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "dispatch": {
            "backlog_reachability": {
                "observed": True,
                "dispatchable": dispatchable,
            }
        }
    }
    if available_slots is not None:
        data["available_slots"] = available_slots
    return data


def _digest_records(tmp_path: Path) -> list[dict[str, Any]]:
    path = tmp_path / "digest.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _parked_records(tmp_path: Path) -> list[dict[str, Any]]:
    return [
        record
        for record in _digest_records(tmp_path)
        if any(t["health"] == "PARKED_ROOT_STALL" for t in record["transitions"])
    ]


def test_compute_impact_carries_per_root_blocked_ready_sets() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub()
    gh.issues = [
        _issue(10, []),
        _issue(20, []),
        _blocked_issue(11, config.labels.ready, 10),
        _blocked_issue(12, config.labels.ready, 10),
        _blocked_issue(21, config.labels.ready, 20),
    ]

    impact = compute_operator_queue_impact(gh, config, {10, 20})

    assert {
        root.root_issue_number: root.blocked_ready_issue_numbers for root in impact.root_impacts
    } == {10: (11, 12), 20: (21,)}
    assert impact.blocked_ready_issue_numbers == (11, 12, 21)


def test_first_qualifying_pass_emits_one_entry_with_required_root_details(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    gh = _graph(config, 10, [11, 12, 13])
    app = _app(tmp_path, gh=gh)
    _seed_root(app, 10, pr_number=55)

    app._maybe_emit_parked_root_stall(_pass_data())

    records = _parked_records(tmp_path)
    assert len(records) == 1
    assert len(records[0]["transitions"]) == 1
    entry = records[0]["transitions"][0]
    assert entry["issue_number"] == 0
    assert entry["adapter_kind"] == "operator_queue"
    line = entry["last_log_line"]
    assert "root=#10" in line
    assert "pr=#55" in line
    assert "parked_days=1.25" in line
    assert "blocked_ready=3" in line
    assert "reason=Needs human decision" in line
    assert "second line" not in line

    events = query_events(app.paths.state_file, kind="parked_root_stall")
    assert len(events) == 1
    root_payload = events[0]["payload"]["roots"][0]
    assert root_payload["issue_number"] == 10
    assert root_payload["pr_number"] == 55
    assert root_payload["blocked_ready_count"] == 3
    assert root_payload["blocked_ready_issue_numbers"] == [11, 12, 13]
    assert root_payload["parking_reason_first_line"] == "Needs human decision"


def test_unchanged_root_set_does_not_repeat_then_reminder_fires_once(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    gh = _graph(config, 10, [11, 12, 13])
    app = _app(tmp_path, gh=gh)
    _seed_root(app, 10)

    app._maybe_emit_parked_root_stall(_pass_data())
    app._maybe_emit_parked_root_stall(_pass_data())
    assert len(_parked_records(tmp_path)) == 1

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        marker = state["deescalation_pass"]["parked_root_stall_signature"]
        marker["alerted_at"] = (
            (datetime.now(UTC) - timedelta(hours=25))
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )
        save_state(app.paths.state_file, state)

    app._maybe_emit_parked_root_stall(_pass_data())
    assert len(_parked_records(tmp_path)) == 2
    assert len(query_events(app.paths.state_file, kind="parked_root_stall")) == 2


def test_changed_qualifying_root_set_fires_immediately(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    gh = _graph(config, 10, [11])
    app = _app(tmp_path, gh=gh)
    _seed_root(app, 10, pr_number=55)
    app._maybe_emit_parked_root_stall(_pass_data())
    assert len(_parked_records(tmp_path)) == 1

    gh.issues.extend([_issue(20, []), _blocked_issue(21, config.labels.ready, 20)])
    _seed_root(app, 20, pr_number=56)
    app._maybe_emit_parked_root_stall(_pass_data())

    records = _parked_records(tmp_path)
    assert len(records) == 2
    line = records[-1]["transitions"][0]["last_log_line"]
    assert "root=#10" in line
    assert "root=#20" in line


def test_no_entry_when_pass_result_lacks_dispatch_observation(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    gh = _graph(config, 10, [11, 12, 13])
    app = _app(tmp_path, gh=gh)
    _seed_root(app, 10)

    app._maybe_emit_parked_root_stall({})

    assert _parked_records(tmp_path) == []
    assert query_events(app.paths.state_file, kind="parked_root_stall") == []


def test_no_entry_while_any_ready_issue_is_dispatchable(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    gh = _graph(config, 10, [11, 12, 13])
    app = _app(tmp_path, gh=gh)
    _seed_root(app, 10)

    app._maybe_emit_parked_root_stall(_pass_data(dispatchable=1))

    assert _parked_records(tmp_path) == []
    assert query_events(app.paths.state_file, kind="parked_root_stall") == []
    with state_lock(app.paths.state_file):
        assert parked_root_stall_baseline(load_state(app.paths.state_file)) is None


def test_no_entry_when_every_worker_slot_is_occupied(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    gh = _graph(config, 10, [11, 12, 13])
    app = _app(
        tmp_path,
        gh=gh,
        dispatch=DispatchConfig(max_concurrent_sessions=1),
    )
    _seed_root(app, 10)

    app._maybe_emit_parked_root_stall(_pass_data(available_slots=0))

    assert _parked_records(tmp_path) == []
    assert query_events(app.paths.state_file, kind="parked_root_stall") == []
    with state_lock(app.paths.state_file):
        assert parked_root_stall_baseline(load_state(app.paths.state_file)) is None


def test_no_entry_for_root_blocking_no_ready_issue(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    gh = _graph(config, 10, [])
    gh.issues.append(_issue(11, [config.labels.ready]))
    app = _app(tmp_path, gh=gh)
    _seed_root(app, 10)

    app._maybe_emit_parked_root_stall(_pass_data())

    assert _parked_records(tmp_path) == []
    with state_lock(app.paths.state_file):
        assert parked_root_stall_baseline(load_state(app.paths.state_file)) is None


def test_no_entry_for_root_parked_less_than_threshold(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    gh = _graph(config, 10, [11, 12, 13])
    app = _app(tmp_path, gh=gh)
    _seed_root(app, 10, parked_hours=2.0)

    app._maybe_emit_parked_root_stall(_pass_data())

    assert _parked_records(tmp_path) == []
    with state_lock(app.paths.state_file):
        assert parked_root_stall_baseline(load_state(app.paths.state_file)) is None


def test_root_release_clears_durable_marker_without_another_entry(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    gh = _graph(config, 10, [11, 12, 13])
    app = _app(tmp_path, gh=gh)
    _seed_root(app, 10)
    app._maybe_emit_parked_root_stall(_pass_data())
    assert len(_parked_records(tmp_path)) == 1

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["issues"]["10"]["status"] = "open_passive"
        save_state(app.paths.state_file, state)

    app._maybe_emit_parked_root_stall(_pass_data())

    assert len(_parked_records(tmp_path)) == 1
    with state_lock(app.paths.state_file):
        assert parked_root_stall_baseline(load_state(app.paths.state_file)) is None


def test_sink_error_records_failure_and_leaves_marker_unwritten(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    gh = _graph(config, 10, [11, 12, 13])
    app = _app(
        tmp_path,
        gh=gh,
        notify=NotifyConfig(enabled=True, sink="unknown"),
    )
    _seed_root(app, 10)

    app._maybe_emit_parked_root_stall(_pass_data())

    failures = query_events(app.paths.state_file, kind="parked_root_stall_notify_failed")
    assert len(failures) == 1
    assert "unknown sink" in failures[0]["payload"]["error"]
    assert query_events(app.paths.state_file, kind="parked_root_stall") == []
    with state_lock(app.paths.state_file):
        assert parked_root_stall_baseline(load_state(app.paths.state_file)) is None


def test_sink_exception_is_contained_and_recorded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import charlie_work.workflow as _wf

    config = OrchestratorConfig()
    gh = _graph(config, 10, [11, 12, 13])
    app = _app(tmp_path, gh=gh)
    _seed_root(app, 10)

    def _raise(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("sink exploded")

    monkeypatch.setattr(_wf, "emit_digest", _raise)
    app._maybe_emit_parked_root_stall(_pass_data())

    failures = query_events(app.paths.state_file, kind="parked_root_stall_notify_failed")
    assert len(failures) == 1
    assert "sink exploded" in failures[0]["payload"]["error"]
    with state_lock(app.paths.state_file):
        assert parked_root_stall_baseline(load_state(app.paths.state_file)) is None


@pytest.mark.parametrize("failure_mode", ["rejected", "raised"])
def test_sink_failure_event_is_written_through_write_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
) -> None:
    config = OrchestratorConfig()
    gh = _graph(config, 10, [11, 12, 13])
    app = _app(
        tmp_path,
        gh=gh,
        notify=NotifyConfig(enabled=True, sink="unknown") if failure_mode == "rejected" else None,
    )
    _seed_root(app, 10)
    calls: list[tuple[str, str | None]] = []
    real_log_event = WriteGate.log_event

    def _spy(
        self: WriteGate,
        kind: str,
        payload: dict[str, Any],
        *,
        correlation_id: str | None = None,
        level: str | None = None,
    ) -> None:
        calls.append((kind, level))
        real_log_event(self, kind, payload, correlation_id=correlation_id, level=level)

    if failure_mode == "raised":
        import charlie_work.workflow as _wf

        def _raise(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("sink exploded")

        monkeypatch.setattr(_wf, "emit_digest", _raise)
    monkeypatch.setattr(WriteGate, "log_event", _spy)
    app._maybe_emit_parked_root_stall(_pass_data())

    assert calls == [("parked_root_stall_notify_failed", "warning")]


def test_threshold_zero_disables_feature(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    gh = _graph(config, 10, [11, 12, 13])
    app = _app(
        tmp_path,
        gh=gh,
        deescalation=DeescalationConfig(enabled=False, parked_root_stall_threshold_hours=0),
    )
    _seed_root(app, 10)

    app._maybe_emit_parked_root_stall(_pass_data())

    assert _parked_records(tmp_path) == []
    assert query_events(app.paths.state_file, kind="parked_root_stall") == []


def test_parked_root_stall_is_desktop_attention_severity() -> None:
    assert "PARKED_ROOT_STALL" in _DESKTOP_SEVERITIES


def test_loop_pass_result_survives_notification_sink_failure(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        post_mortem=PostMortemConfig(db_path=str(tmp_path / "missing-sessions.db")),
        deescalation=DeescalationConfig(enabled=False),
        notify=NotifyConfig(enabled=True, sink="unknown"),
    )
    gh = _graph(config, 10, [11, 12, 13])
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.ensure()
    app = OrchestratorApp(tmp_path, paths, config, gh)
    _seed_root(app, 10, pr_number=None)

    result = app.loop(limit=1, merge=False)

    assert result.ok is True
    assert result.data["errors"] == []
    failures = query_events(app.paths.state_file, kind="parked_root_stall_notify_failed")
    assert len(failures) == 1
    assert query_events(app.paths.state_file, kind="parked_root_stall") == []
    with state_lock(app.paths.state_file):
        assert parked_root_stall_baseline(load_state(app.paths.state_file)) is None


def test_loop_pass_wires_dispatch_observation_into_parked_root_digest(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(
        post_mortem=PostMortemConfig(db_path=str(tmp_path / "missing-sessions.db")),
        deescalation=DeescalationConfig(enabled=False),
        notify=NotifyConfig(enabled=True, sink="file", file_path=str(tmp_path / "digest.jsonl")),
    )
    gh = _graph(config, 10, [11, 12, 13])
    gh.prs = [
        {
            "number": 55,
            "title": "Fix #10: root",
            "url": "https://example.test/pull/55",
            "headRefName": "agent/issue-10-root",
            "baseRefName": "main",
            "headRefOid": "sha-55",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #10",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        }
    ]
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.ensure()
    app = OrchestratorApp(tmp_path, paths, config, gh)
    _seed_root(app, 10, pr_number=55)

    result = app.loop(limit=1, merge=False)

    assert result.ok is True
    assert result.data["dispatch"]["backlog_reachability"]["dispatchable"] == 0
    records = _parked_records(tmp_path)
    assert len(records) == 1
    line = records[0]["transitions"][0]["last_log_line"]
    assert "root=#10" in line
    assert "pr=#55" in line
    assert "blocked_ready=3" in line

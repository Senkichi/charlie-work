from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401
from _fakes_github import FakeGitHub
from charlie_work.backlog_reachability import classify_backlog_reachability
from charlie_work.ci_findings import check_dispatch_staleness
from charlie_work.github_capabilities.cross_repo_blockers import CrossRepoBlocker
from charlie_work.config import ConfigError, DispatchConfig, OrchestratorConfig, load_config
from charlie_work.instrumentation import query_events
from charlie_work.paths import runtime_paths
from charlie_work.state import arm_dispatch_stale_alert, load_state, save_state
from charlie_work.workflow import OrchestratorApp


def _iso(ts: datetime) -> str:
    return ts.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _issue(
    number: int,
    names: set[str],
    *,
    body: str = "",
    updated_at: str | None = None,
) -> dict[str, Any]:
    return {
        "number": number,
        "title": f"Issue {number}",
        "url": f"https://example.test/issues/{number}",
        "labels": [{"name": n} for n in names],
        "body": body,
        "state": "OPEN",
        "updatedAt": updated_at,
    }


def _blocked_backlog(
    roots: list[dict[str, Any]] | None,
    *,
    open_total: int = 4,
    blocked: int = 3,
) -> dict[str, Any]:
    backlog: dict[str, Any] = {
        "observed": True,
        "open_total": open_total,
        "dispatchable": 0,
        "blocked_by_open_dependency": blocked,
    }
    if roots is not None:
        backlog["dependency_root_blockers"] = roots
    return backlog


def test_classifier_emits_dependency_root_blockers() -> None:
    config = OrchestratorConfig()
    labels = config.labels
    root_updated = _iso(datetime.now(UTC) - timedelta(days=11))
    gh = FakeGitHub()
    gh.issues = [
        _issue(1538, {labels.ready, labels.pr_open}, updated_at=root_updated),
        _issue(1542, {labels.ready}, body="Blocked by #1538"),
        _issue(1543, {labels.ready}, body="Blocked by #1538"),
        _issue(1544, {labels.ready}, body="Blocked by #1538"),
        _issue(1600, {labels.ready}),
    ]

    result = classify_backlog_reachability(gh, config)

    assert result["blocked_by_open_dependency"] == 3
    assert result["dependency_root_blockers"] == [{"number": 1538, "updated_at": root_updated}]


def test_classifier_root_excludes_blocker_that_is_itself_blocked() -> None:
    config = OrchestratorConfig()
    labels = config.labels
    gh = FakeGitHub()
    gh.issues = [
        _issue(1538, {labels.ready, labels.pr_open}),
        _issue(1542, {labels.ready}, body="Blocked by #1543"),
        _issue(1543, {labels.ready}, body="Blocked by #1538"),
    ]

    result = classify_backlog_reachability(gh, config)

    assert result["blocked_by_open_dependency"] == 2
    assert [r["number"] for r in result["dependency_root_blockers"]] == [1538]


def test_classifier_emits_empty_roots_when_nothing_is_blocked() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub()
    gh.issues = [_issue(1, {config.labels.ready})]

    result = classify_backlog_reachability(gh, config)

    assert result["dependency_root_blockers"] == []


def test_classifier_emits_no_roots_when_unobserved() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub()
    gh.issues = []

    result = classify_backlog_reachability(gh, config)

    assert result["observed"] is False
    assert result["dependency_root_blockers"] == []


def _idle_state(old: str) -> dict[str, Any]:
    return {
        "issues": {
            "1538": {
                "number": 1538,
                "status": "pr_open",
                "dispatched_at": old,
            }
        },
        "prs": {
            "1595": {
                "number": 1595,
                "issue_number": 1538,
                "status": "janitor_blocked",
                "is_missing_checks_only_block": True,
                "reviewed_at": old,
            }
        },
    }


def test_idle_root_blocker_fires_dependency_root_blocker_idle() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    config = DispatchConfig(dispatch_staleness_minutes=240, dependency_stall_minutes=60)
    old = _iso(now - timedelta(minutes=180))
    state = _idle_state(old)
    backlog = _blocked_backlog([{"number": 1538, "updated_at": old}])

    result = check_dispatch_staleness(state, config, backlog, now=now)

    assert result["stale"] is True
    assert result["reason"] == "dependency_root_blocker_idle"
    assert result["should_emit"] is True
    roots = result["dependency_root_blockers"]
    assert [r["issue"] for r in roots] == [1538]
    assert roots[0]["last_change_at"] == old
    assert roots[0]["idle_seconds"] == 180 * 60
    assert roots[0]["blocking_prs"] == [
        {"number": 1595, "status": "janitor_blocked", "last_change_at": old}
    ]


def test_classifier_emits_foreign_root_repo_qualified(monkeypatch: pytest.MonkeyPatch) -> None:
    config = OrchestratorConfig()
    labels = config.labels
    gh = FakeGitHub()
    gh.issues = [
        _issue(60, {labels.ready}, updated_at=_iso(datetime.now(UTC))),
        _issue(70, {labels.ready}),
    ]
    foreign = CrossRepoBlocker(60, "Other/Repo")
    monkeypatch.setattr(
        "charlie_work.backlog_reachability._get_open_blockers_for_issue",
        lambda _gh, issue: ([], [foreign] if issue["number"] == 70 else []),
    )

    result = classify_backlog_reachability(gh, config)

    assert result["dependency_root_blockers"] == [{"number": "other/repo#60", "updated_at": None}]


def test_all_foreign_roots_do_not_fire_dependency_root_blocker_idle() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    config = DispatchConfig(dispatch_staleness_minutes=240, dependency_stall_minutes=60)
    backlog = _blocked_backlog([{"number": "other/repo#60", "updated_at": None}])

    result = check_dispatch_staleness({"issues": {}, "prs": {}}, config, backlog, now=now)

    assert result["stale"] is False
    assert result["reason"] == "all_ready_blocked_by_dependencies"


def test_idle_local_root_plus_foreign_root_stays_quiet() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    config = DispatchConfig(dispatch_staleness_minutes=240, dependency_stall_minutes=60)
    old = _iso(now - timedelta(minutes=180))
    backlog = _blocked_backlog(
        [{"number": 1538, "updated_at": old}, {"number": "other/repo#60", "updated_at": None}]
    )

    result = check_dispatch_staleness(_idle_state(old), config, backlog, now=now)

    assert result["stale"] is False
    assert result["reason"] == "all_ready_blocked_by_dependencies"


def test_progressing_root_blocker_stays_quiet() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    config = DispatchConfig(dispatch_staleness_minutes=240, dependency_stall_minutes=60)
    old = _iso(now - timedelta(days=11))
    recent = _iso(now - timedelta(minutes=30))
    state = _idle_state(old)
    backlog = _blocked_backlog([{"number": 1538, "updated_at": recent}])

    result = check_dispatch_staleness(state, config, backlog, now=now)

    assert result["stale"] is False
    assert result["reason"] == "all_ready_blocked_by_dependencies"


def test_pr_side_progress_keeps_the_backlog_quiet() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    config = DispatchConfig(dispatch_staleness_minutes=240, dependency_stall_minutes=60)
    old = _iso(now - timedelta(days=11))
    recent = _iso(now - timedelta(minutes=10))
    state = _idle_state(old)
    state["prs"]["1595"]["review_dispatched_at"] = recent
    backlog = _blocked_backlog([{"number": 1538, "updated_at": old}])

    result = check_dispatch_staleness(state, config, backlog, now=now)

    assert result["stale"] is False
    assert result["reason"] == "all_ready_blocked_by_dependencies"


def test_one_progressing_root_among_idle_roots_stays_quiet() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    config = DispatchConfig(dispatch_staleness_minutes=240, dependency_stall_minutes=60)
    old = _iso(now - timedelta(days=11))
    recent = _iso(now - timedelta(minutes=10))
    state = _idle_state(old)
    backlog = _blocked_backlog(
        [
            {"number": 1538, "updated_at": old},
            {"number": 1700, "updated_at": recent},
        ],
        open_total=5,
        blocked=3,
    )

    result = check_dispatch_staleness(state, config, backlog, now=now)

    assert result["stale"] is False
    assert result["reason"] == "all_ready_blocked_by_dependencies"
    assert [r["issue"] for r in result["dependency_root_blockers"]] == [1538, 1700]


def test_root_with_no_progress_evidence_counts_as_idle() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    config = DispatchConfig(dispatch_staleness_minutes=240, dependency_stall_minutes=60)
    backlog = _blocked_backlog([{"number": 1538, "updated_at": None}])

    result = check_dispatch_staleness({}, config, backlog, now=now)

    assert result["stale"] is True
    assert result["reason"] == "dependency_root_blocker_idle"
    roots = result["dependency_root_blockers"]
    assert roots[0]["issue"] == 1538
    assert roots[0]["last_change_at"] is None
    assert roots[0]["idle_seconds"] is None
    assert roots[0]["blocking_prs"] == []


def test_zero_dependency_stall_minutes_restores_unconditional_exemption() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    config = DispatchConfig(dispatch_staleness_minutes=240, dependency_stall_minutes=0)
    old = _iso(now - timedelta(days=30))
    state = _idle_state(old)
    backlog = _blocked_backlog([{"number": 1538, "updated_at": old}])

    result = check_dispatch_staleness(state, config, backlog, now=now)

    assert result["stale"] is False
    assert result["reason"] == "all_ready_blocked_by_dependencies"


def test_missing_roots_field_stays_quiet() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    config = DispatchConfig(dispatch_staleness_minutes=240, dependency_stall_minutes=60)
    backlog = _blocked_backlog(None)

    result = check_dispatch_staleness({}, config, backlog, now=now)

    assert result["stale"] is False
    assert result["reason"] == "all_ready_blocked_by_dependencies"


def test_dependency_root_blocker_idle_obeys_reminder_cadence() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    config = DispatchConfig(dispatch_staleness_minutes=240, dependency_stall_minutes=60)
    old = _iso(now - timedelta(minutes=180))
    state = _idle_state(old)
    state = arm_dispatch_stale_alert(state, _iso(now - timedelta(minutes=30)))
    backlog = _blocked_backlog([{"number": 1538, "updated_at": old}])

    result = check_dispatch_staleness(state, config, backlog, now=now)

    assert result["stale"] is True
    assert result["reason"] == "dependency_root_blocker_idle"
    assert result["should_emit"] is False


def test_future_dated_schedule_marker_does_not_count_as_progress() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    config = DispatchConfig(dispatch_staleness_minutes=240, dependency_stall_minutes=60)
    old = _iso(now - timedelta(days=11))
    state = _idle_state(old)
    state["issues"]["1538"]["next_probe_at"] = _iso(now + timedelta(hours=1))
    backlog = _blocked_backlog([{"number": 1538, "updated_at": old}])

    result = check_dispatch_staleness(state, config, backlog, now=now)

    assert result["stale"] is True
    assert result["reason"] == "dependency_root_blocker_idle"


def test_dependency_stall_minutes_defaults_and_loads(tmp_path: Path) -> None:
    assert DispatchConfig().dependency_stall_minutes == 1440

    config_file = tmp_path / "orchestrator.config.yaml"
    config_file.write_text("dispatch:\n  dependency_stall_minutes: 720\n")
    assert load_config(config_file).dispatch.dependency_stall_minutes == 720


def test_dependency_stall_minutes_rejects_non_int(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    config_file.write_text("dispatch:\n  dependency_stall_minutes: soon\n")
    with pytest.raises(
        ConfigError,
        match=r"^dispatch\.dependency_stall_minutes: expected int, got 'soon' \(str\)$",
    ):
        load_config(config_file)


def test_dependency_stall_minutes_rejects_negative(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    config_file.write_text("dispatch:\n  dependency_stall_minutes: -5\n")
    with pytest.raises(
        ConfigError, match=r"^dispatch\.dependency_stall_minutes: expected >= 0, got -5$"
    ):
        load_config(config_file)


def test_dispatch_pass_emits_dispatch_stale_for_idle_root_blocker(tmp_path: Path) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    old = _iso(now - timedelta(minutes=180))
    config = OrchestratorConfig(
        dispatch=DispatchConfig(dispatch_staleness_minutes=240, dependency_stall_minutes=60)
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeGitHub()
    gh.issues = [
        _issue(1538, {config.labels.ready, config.labels.pr_open}, updated_at=old),
        *[
            _issue(n, {config.labels.ready}, body="Blocked by #1538", updated_at=old)
            for n in (1542, 1543, 1544)
        ],
    ]
    gh.prs = [
        {
            "number": 1595,
            "title": "fix: root blocker work",
            "url": "https://example.test/pull/1595",
            "headRefName": "agent/issue-1538-root-blocker-work",
            "baseRefName": "main",
            "headRefOid": "sha-1595",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #1538",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
            "updatedAt": old,
        }
    ]
    app = OrchestratorApp(tmp_path, paths, config, gh)

    state = load_state(paths.state_file)
    state.update(_idle_state(old))
    save_state(paths.state_file, state)

    result = app.dispatch(limit=3)

    assert result.ok is True
    assert result.data["selected_count"] == 0
    stale_events = query_events(paths.state_file, kind="dispatch_stale")
    assert len(stale_events) == 1, stale_events
    payload = stale_events[0]["payload"]
    assert payload["reason"] == "dependency_root_blocker_idle"
    roots = payload["dependency_root_blockers"]
    assert [r["issue"] for r in roots] == [1538]
    assert roots[0]["blocking_prs"] == [
        {"number": 1595, "status": "janitor_blocked", "last_change_at": old}
    ]


def test_dispatch_pass_stays_quiet_when_root_blocker_progressed(tmp_path: Path) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    old = _iso(now - timedelta(minutes=180))
    recent = _iso(now - timedelta(minutes=10))
    config = OrchestratorConfig(
        dispatch=DispatchConfig(dispatch_staleness_minutes=240, dependency_stall_minutes=60)
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeGitHub()
    gh.issues = [
        _issue(1538, {config.labels.ready, config.labels.pr_open}, updated_at=recent),
        *[
            _issue(n, {config.labels.ready}, body="Blocked by #1538", updated_at=old)
            for n in (1542, 1543, 1544)
        ],
    ]
    gh.prs = [
        {
            "number": 1595,
            "title": "fix: root blocker work",
            "url": "https://example.test/pull/1595",
            "headRefName": "agent/issue-1538-root-blocker-work",
            "baseRefName": "main",
            "headRefOid": "sha-1595",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #1538",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
            "updatedAt": recent,
        }
    ]
    app = OrchestratorApp(tmp_path, paths, config, gh)

    state = load_state(paths.state_file)
    state.update(_idle_state(old))
    save_state(paths.state_file, state)

    result = app.dispatch(limit=3)

    assert result.ok is True
    assert result.data["selected_count"] == 0
    assert query_events(paths.state_file, kind="dispatch_stale") == []

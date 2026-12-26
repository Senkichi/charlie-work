from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from _fakes_github import FakeGitHub
from _reconcile_fixtures import FakeGitHub as ReconcileFakeGitHub
from _reconcile_fixtures import _issue
from charlie_work.config import (
    DeescalationConfig,
    NotifyConfig,
    OrchestratorConfig,
    PostMortemConfig,
)
from charlie_work.event_kinds import EXPECTED_OPERATIONAL_KINDS
from charlie_work.github import GitHubError
from charlie_work.instrumentation import _LEVEL_BY_KIND, query_events
from charlie_work.notify import _DESKTOP_SEVERITIES
from charlie_work.operator_queue_impact import (
    OperatorQueueImpact,
    age_bucket_label,
    compute_operator_queue_impact,
    operator_queue_impact_signature,
    should_fire_operator_queue_impact,
)
from charlie_work.paths import runtime_paths
from charlie_work.reconcile import detect_drift
from charlie_work.state import (
    arm_operator_queue_review,
    empty_state,
    is_operator_queue_review_due,
    load_state,
    operator_queue_impact_baseline,
    save_state,
    state_lock,
)
from charlie_work.workflow import OrchestratorApp, is_operator_queue_issue, operator_queue_depth

from charlie_work.orchestration.state_maintenance import _BLOCKED_READY_ISSUE_NUMBERS_LIMIT  # noqa: E402


def _app(
    tmp_path: Path,
    *,
    deescalation: DeescalationConfig | None = None,
    notify: NotifyConfig | None = None,
    dry_run: bool = False,
    gh: Any = None,
) -> OrchestratorApp:
    config = OrchestratorConfig(
        post_mortem=PostMortemConfig(db_path=str(tmp_path / "missing-sessions.db")),
        deescalation=deescalation or DeescalationConfig(),
        notify=notify or NotifyConfig(),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = gh if gh is not None else FakeGitHub()
    return OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=dry_run)


def _seed_operator_queue_issue(
    app: OrchestratorApp,
    issue_number: int,
    *,
    terminal_since: str | None = None,
    reason_class: str = "mechanical",
    status: str = "escalated",
) -> None:
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        entry: dict[str, Any] = {
            "number": issue_number,
            "status": status,
            "reason_class": reason_class,
            "escalation_reason": "test escalation",
        }
        if terminal_since is not None:
            entry["terminal_since"] = terminal_since
        state.setdefault("issues", {})[str(issue_number)] = entry
        save_state(app.paths.state_file, state)


def _blocked_issue(
    number: int, labels: list[str], *, blocked_by: int | None = None, state: str = "OPEN"
) -> dict[str, Any]:
    issue = _issue(number, labels, state)
    if blocked_by is not None:
        issue["body"] = f"Blocked by #{blocked_by}"
    return issue


def test_escalation_parked_labels_covers_all_reason_classes(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    gh = ReconcileFakeGitHub(
        prs=[],
        issues=[_issue(894, [config.labels.operator_queue])],
    )
    state = empty_state()
    now = datetime(2026, 1, 10, tzinfo=UTC)
    state["issues"]["894"] = {
        "number": 894,
        "status": "escalated",
        "reason_class": "mechanical",
        "terminal_since": "2026-01-05T00:00:00Z",
    }

    drift = detect_drift(gh, state, config, now=now)

    matches = [item for item in drift if item.kind == "terminal_state_stale"]
    assert len(matches) == 1
    assert matches[0].issue_number == 894
    assert config.labels.operator_queue in matches[0].detail


def test_escalation_parked_labels_includes_human_needed(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    gh = ReconcileFakeGitHub(
        prs=[],
        issues=[_issue(895, [config.labels.human_needed])],
    )
    state = empty_state()
    now = datetime(2026, 1, 10, tzinfo=UTC)
    state["issues"]["895"] = {
        "number": 895,
        "status": "escalated",
        "reason_class": "judgment",
        "terminal_since": "2026-01-05T00:00:00Z",
    }

    drift = detect_drift(gh, state, config, now=now)

    matches = [item for item in drift if item.kind == "terminal_state_stale"]
    assert len(matches) == 1
    assert matches[0].issue_number == 895
    assert config.labels.human_needed in matches[0].detail


def test_operator_queue_impact_registered_as_warning() -> None:
    assert "operator_queue_impact" in _LEVEL_BY_KIND
    assert _LEVEL_BY_KIND["operator_queue_impact"] == "warning"


def test_operator_queue_impact_not_in_expected_operational_kinds() -> None:
    assert "operator_queue_impact" not in EXPECTED_OPERATIONAL_KINDS


def test_operator_queue_depth_kind_fully_retired() -> None:
    assert "operator_queue_depth" not in _LEVEL_BY_KIND
    assert "operator_queue_depth" not in EXPECTED_OPERATIONAL_KINDS


def test_operator_queue_impact_desktop_severity_registered() -> None:
    assert "OPERATOR_QUEUE_IMPACT" in _DESKTOP_SEVERITIES


def test_operator_queue_depth_counts_mechanical_escalated(tmp_path: Path) -> None:
    app = _app(tmp_path)
    _seed_operator_queue_issue(app, 101, terminal_since="2026-01-01T00:00:00Z")
    _seed_operator_queue_issue(app, 102, terminal_since="2026-01-02T00:00:00Z")
    _seed_operator_queue_issue(app, 103, reason_class="judgment")
    _seed_operator_queue_issue(app, 104, status="blocked")

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)

    depth = operator_queue_depth(state)
    assert depth == {101, 102}


def test_is_operator_queue_issue_predicate() -> None:
    assert is_operator_queue_issue({"status": "escalated", "reason_class": "mechanical"}) is True
    assert is_operator_queue_issue({"status": "escalated", "reason_class": "judgment"}) is False
    assert is_operator_queue_issue({"status": "blocked", "reason_class": "mechanical"}) is False
    assert is_operator_queue_issue({}) is False


def test_operator_queue_depth_empty_state(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
    assert operator_queue_depth(state) == set()


def test_depth_gauge_no_emit_when_threshold_disabled(tmp_path: Path) -> None:
    app = _app(
        tmp_path,
        deescalation=DeescalationConfig(
            enabled=False,
            operator_queue_depth_threshold=0,
        ),
    )
    _seed_operator_queue_issue(app, 401, terminal_since="2026-01-01T00:00:00Z")
    _seed_operator_queue_issue(app, 402, terminal_since="2026-01-02T00:00:00Z")

    app._maybe_emit_operator_queue_impact()

    events = query_events(app.paths.state_file, kind="operator_queue_impact")
    assert events == []


def test_depth_gauge_respects_review_cadence(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    gh = _fresh_eyes_gh(12, config.labels.ready, range(13, 29))
    app = _app(
        tmp_path,
        gh=gh,
        deescalation=DeescalationConfig(
            enabled=False,
            operator_queue_depth_threshold=5,
            operator_queue_review_interval_minutes=30,
        ),
    )
    _seed_operator_queue_issue(
        app, 12, terminal_since="2026-01-01T00:00:00Z", reason_class="judgment"
    )

    future = (datetime.now(UTC) + timedelta(minutes=30)).isoformat().replace("+00:00", "Z")
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state = arm_operator_queue_review(state, future)
        save_state(app.paths.state_file, state)

    app._maybe_emit_operator_queue_impact()

    assert query_events(app.paths.state_file, kind="operator_queue_impact") == []


def test_depth_gauge_emits_when_review_cadence_due(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    gh = _fresh_eyes_gh(12, config.labels.ready, range(13, 29))
    app = _app(
        tmp_path,
        gh=gh,
        deescalation=DeescalationConfig(
            enabled=False,
            operator_queue_depth_threshold=5,
            operator_queue_review_interval_minutes=30,
        ),
    )
    _seed_operator_queue_issue(
        app, 12, terminal_since="2026-01-01T00:00:00Z", reason_class="judgment"
    )

    past = (datetime.now(UTC) - timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state = arm_operator_queue_review(state, past)
        save_state(app.paths.state_file, state)

    app._maybe_emit_operator_queue_impact()

    events = query_events(app.paths.state_file, kind="operator_queue_impact")
    assert len(events) == 1
    assert events[0]["payload"]["blocked_ready_count"] == 16


def test_depth_gauge_silent_under_dry_run_with_deep_queue(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    gh = _fresh_eyes_gh(12, config.labels.ready, range(13, 29))
    app = _app(
        tmp_path,
        gh=gh,
        dry_run=True,
        deescalation=DeescalationConfig(enabled=False, operator_queue_depth_threshold=5),
    )
    _seed_operator_queue_issue(
        app, 12, terminal_since="2026-01-01T00:00:00Z", reason_class="judgment"
    )

    before_bytes = app.paths.state_file.read_bytes()

    app._maybe_emit_operator_queue_impact()

    events = query_events(app.paths.state_file, kind="operator_queue_impact")
    assert events == [], (
        "dry_run=True must not emit operator_queue_impact even for a deep, "
        "first-occurrence fresh-eyes-shaped queue"
    )
    assert app.paths.state_file.read_bytes() == before_bytes, (
        "dry_run=True must not mutate state.json"
    )


def test_depth_gauge_emits_when_threshold_exceeded(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    ready = config.labels.ready
    gh = FakeGitHub()
    gh.issues = [
        _issue(201, []),
        _blocked_issue(301, [ready], blocked_by=201),
        _issue(202, []),
        _blocked_issue(302, [ready], blocked_by=202),
        _issue(203, []),
        _blocked_issue(303, [ready], blocked_by=203),
    ]
    app = _app(
        tmp_path,
        gh=gh,
        deescalation=DeescalationConfig(
            enabled=False,
            operator_queue_depth_threshold=2,
        ),
    )
    _seed_operator_queue_issue(app, 201, terminal_since="2026-01-01T00:00:00Z")
    _seed_operator_queue_issue(app, 202, terminal_since="2026-01-02T00:00:00Z")
    _seed_operator_queue_issue(app, 203, terminal_since="2026-01-03T00:00:00Z")

    app._maybe_emit_operator_queue_impact()

    events = query_events(app.paths.state_file, kind="operator_queue_impact")
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["blocked_ready_count"] == 3
    assert payload["threshold"] == 2
    assert sorted(payload["root_issue_numbers"]) == [201, 202, 203]


def test_compute_impact_diamond_dependency_transitive_closure() -> None:
    config = OrchestratorConfig()
    ready = config.labels.ready
    gh = FakeGitHub()
    gh.issues = [
        _issue(1, []),
        _blocked_issue(2, [ready], blocked_by=1),
        _blocked_issue(3, [ready], blocked_by=2),
        _blocked_issue(4, [ready], blocked_by=1),
        _issue(5, [ready]),
    ]

    impact = compute_operator_queue_impact(gh, config, {1})

    assert impact.roots == (1,)
    assert impact.blocked_ready_issue_numbers == (2, 3, 4)
    assert impact.blocked_ready_count == 3


def test_compute_impact_non_ready_intermediate_does_not_cut_the_chain() -> None:
    config = OrchestratorConfig()
    ready = config.labels.ready
    gh = FakeGitHub()
    gh.issues = [
        _issue(10, []),
        _blocked_issue(11, [], blocked_by=10),
        _blocked_issue(12, [ready], blocked_by=11),
    ]

    impact = compute_operator_queue_impact(gh, config, {10})

    assert impact.blocked_ready_issue_numbers == (12,)
    assert impact.blocked_ready_count == 1


def test_compute_impact_fresh_eyes_shape_one_root_blocks_most_of_backlog() -> None:
    config = OrchestratorConfig()
    ready = config.labels.ready
    gh = FakeGitHub()
    gh.issues = (
        [_issue(12, [])]
        + [_blocked_issue(n, [ready], blocked_by=12) for n in range(13, 29)]
        + [_issue(n, [ready]) for n in range(29, 33)]
    )

    impact = compute_operator_queue_impact(gh, config, {12})

    assert impact.blocked_ready_count == 16
    assert set(impact.blocked_ready_issue_numbers) == set(range(13, 29))


def test_compute_impact_empty_roots_is_zero_impact_no_gh_call() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub()
    call_count = {"n": 0}
    original = gh.issue_list

    def _counting_issue_list(*args: Any, **kwargs: Any) -> Any:
        call_count["n"] += 1
        return original(*args, **kwargs)

    gh.issue_list = _counting_issue_list  # type: ignore[method-assign]

    impact = compute_operator_queue_impact(gh, config, set())

    assert impact == OperatorQueueImpact((), (), 0, None)
    assert call_count["n"] == 0


def test_compute_impact_success_is_observed() -> None:
    config = OrchestratorConfig()
    ready = config.labels.ready
    gh = FakeGitHub()
    gh.issues = [_issue(1, []), _blocked_issue(2, [ready], blocked_by=1)]

    impact = compute_operator_queue_impact(gh, config, {1})

    assert impact.observed is True


def test_compute_impact_empty_open_issue_list_reports_unobserved() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub()
    gh.issues = []

    impact = compute_operator_queue_impact(gh, config, {99})

    assert impact.roots == (99,)
    assert impact.blocked_ready_count == 0
    assert impact.observed is False


def test_compute_impact_github_error_reports_unobserved() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub()

    def _raising_issue_list(*args: Any, **kwargs: Any) -> Any:
        raise GitHubError("gh: command timed out")

    gh.issue_list = _raising_issue_list  # type: ignore[method-assign]

    impact = compute_operator_queue_impact(gh, config, {99})

    assert impact.roots == (99,)
    assert impact.blocked_ready_count == 0
    assert impact.observed is False


def test_age_bucket_label_boundaries() -> None:
    assert age_bucket_label(None) == "unknown"
    assert age_bucket_label(0.5) == "<1d"
    assert age_bucket_label(0.999) == "<1d"
    assert age_bucket_label(1.0) == "<3d"
    assert age_bucket_label(2.9) == "<3d"
    assert age_bucket_label(3.0) == "<7d"
    assert age_bucket_label(29.9) == "<30d"
    assert age_bucket_label(30.0) == ">=30d"
    assert age_bucket_label(90.0) == ">=30d"


def test_should_fire_no_baseline_always_fires() -> None:
    current = operator_queue_impact_signature(
        root_issue_numbers=[12], over_threshold=False, age_bucket="<1d"
    )
    assert should_fire_operator_queue_impact(None, current, now=datetime.now(UTC)) is True


def test_should_fire_unchanged_below_threshold_does_not_fire() -> None:
    signature = operator_queue_impact_signature(
        root_issue_numbers=[12], over_threshold=False, age_bucket="<1d"
    )
    baseline = {**signature, "alerted_at": "2026-01-01T00:00:00Z"}
    assert should_fire_operator_queue_impact(baseline, signature, now=datetime.now(UTC)) is False


def test_should_fire_root_set_change_fires() -> None:
    baseline = {
        **operator_queue_impact_signature(
            root_issue_numbers=[12], over_threshold=False, age_bucket="<1d"
        ),
        "alerted_at": "2026-01-01T00:00:00Z",
    }
    current = operator_queue_impact_signature(
        root_issue_numbers=[12, 13], over_threshold=False, age_bucket="<1d"
    )
    assert should_fire_operator_queue_impact(baseline, current, now=datetime.now(UTC)) is True


def test_should_fire_threshold_crossing_fires() -> None:
    baseline = {
        **operator_queue_impact_signature(
            root_issue_numbers=[12], over_threshold=False, age_bucket="<1d"
        ),
        "alerted_at": "2026-01-01T00:00:00Z",
    }
    current = operator_queue_impact_signature(
        root_issue_numbers=[12], over_threshold=True, age_bucket="<1d"
    )
    assert should_fire_operator_queue_impact(baseline, current, now=datetime.now(UTC)) is True


def test_should_fire_age_bucket_crossing_fires() -> None:
    baseline = {
        **operator_queue_impact_signature(
            root_issue_numbers=[12], over_threshold=False, age_bucket="<1d"
        ),
        "alerted_at": "2026-01-01T00:00:00Z",
    }
    current = operator_queue_impact_signature(
        root_issue_numbers=[12], over_threshold=False, age_bucket="<3d"
    )
    assert should_fire_operator_queue_impact(baseline, current, now=datetime.now(UTC)) is True


def test_should_fire_unchanged_over_threshold_reminder_not_elapsed() -> None:
    signature = operator_queue_impact_signature(
        root_issue_numbers=[12], over_threshold=True, age_bucket="<1d"
    )
    now = datetime.now(UTC)
    baseline = {
        **signature,
        "alerted_at": (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
    }
    assert should_fire_operator_queue_impact(baseline, signature, now=now) is False


def test_should_fire_unchanged_over_threshold_reminder_elapsed() -> None:
    signature = operator_queue_impact_signature(
        root_issue_numbers=[12], over_threshold=True, age_bucket="<1d"
    )
    now = datetime.now(UTC)
    baseline = {
        **signature,
        "alerted_at": (now - timedelta(hours=25)).isoformat().replace("+00:00", "Z"),
    }
    assert should_fire_operator_queue_impact(baseline, signature, now=now) is True


def test_should_fire_no_baseline_not_qualifying_does_not_fire() -> None:
    current = operator_queue_impact_signature(
        root_issue_numbers=[12], over_threshold=False, age_bucket="<1d"
    )
    assert (
        should_fire_operator_queue_impact(None, current, now=datetime.now(UTC), qualifies=False)
        is False
    )


def test_should_fire_root_set_change_not_qualifying_does_not_fire() -> None:
    baseline = {
        **operator_queue_impact_signature(
            root_issue_numbers=[12], over_threshold=False, age_bucket="<1d"
        ),
        "alerted_at": "2026-01-01T00:00:00Z",
    }
    current = operator_queue_impact_signature(
        root_issue_numbers=[12, 13], over_threshold=False, age_bucket="<1d"
    )
    assert (
        should_fire_operator_queue_impact(
            baseline, current, now=datetime.now(UTC), qualifies=False
        )
        is False
    )


def test_should_fire_threshold_crossing_fires_even_when_not_qualifying() -> None:
    baseline = {
        **operator_queue_impact_signature(
            root_issue_numbers=[12], over_threshold=False, age_bucket="<1d"
        ),
        "alerted_at": "2026-01-01T00:00:00Z",
    }
    current = operator_queue_impact_signature(
        root_issue_numbers=[12], over_threshold=True, age_bucket="<1d"
    )
    assert (
        should_fire_operator_queue_impact(
            baseline, current, now=datetime.now(UTC), qualifies=False
        )
        is True
    )


def test_should_fire_malformed_alerted_at_fires() -> None:
    signature = operator_queue_impact_signature(
        root_issue_numbers=[12], over_threshold=True, age_bucket="<1d"
    )
    baseline = {**signature, "alerted_at": "not-a-timestamp"}
    assert should_fire_operator_queue_impact(baseline, signature, now=datetime.now(UTC)) is True


def _fresh_eyes_gh(root: int, ready_label: str, dependents: range) -> FakeGitHub:
    gh = FakeGitHub()
    gh.issues = [_issue(root, [])] + [
        _blocked_issue(n, [ready_label], blocked_by=root) for n in dependents
    ]
    return gh


def test_impact_fires_on_fresh_eyes_shape_first_occurrence(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    gh = _fresh_eyes_gh(12, config.labels.ready, range(13, 29))
    app = _app(
        tmp_path,
        gh=gh,
        deescalation=DeescalationConfig(enabled=False, operator_queue_depth_threshold=5),
        notify=NotifyConfig(enabled=True, sink="file", file_path=str(tmp_path / "digest.jsonl")),
    )
    _seed_operator_queue_issue(
        app, 12, terminal_since="2026-01-01T00:00:00Z", reason_class="judgment"
    )

    app._maybe_emit_operator_queue_impact()

    events = query_events(app.paths.state_file, kind="operator_queue_impact")
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["root_issue_numbers"] == [12]
    assert payload["blocked_ready_count"] == 16
    assert sorted(payload["blocked_ready_issue_numbers"]) == list(range(13, 29))

    assert query_events(app.paths.state_file, kind="operator_queue_depth") == []


def test_impact_delivers_attention_digest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import charlie_work.workflow as _wf

    config = OrchestratorConfig()
    gh = _fresh_eyes_gh(12, config.labels.ready, range(13, 29))
    app = _app(
        tmp_path,
        gh=gh,
        deescalation=DeescalationConfig(enabled=False, operator_queue_depth_threshold=5),
        notify=NotifyConfig(enabled=True, sink="file", file_path=str(tmp_path / "digest.jsonl")),
    )
    _seed_operator_queue_issue(
        app, 12, terminal_since="2026-01-01T00:00:00Z", reason_class="judgment"
    )

    captured: list[Any] = []
    original_emit = _wf.emit_digest

    def _capture(notify_config: Any, digest: Any) -> Any:
        captured.append(digest)
        return original_emit(notify_config, digest)

    monkeypatch.setattr(_wf, "emit_digest", _capture)

    app._maybe_emit_operator_queue_impact()

    assert len(captured) == 1
    digest = captured[0]
    assert len(digest.transitions) == 1
    entry = digest.transitions[0]
    assert entry.issue_number == 0
    assert entry.adapter_kind == "operator_queue"
    assert entry.health == "OPERATOR_QUEUE_IMPACT"
    assert "16" in (entry.last_log_line or "")


def test_impact_no_digest_when_notify_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import charlie_work.workflow as _wf

    config = OrchestratorConfig()
    gh = _fresh_eyes_gh(12, config.labels.ready, range(13, 29))
    app = _app(
        tmp_path,
        gh=gh,
        deescalation=DeescalationConfig(enabled=False, operator_queue_depth_threshold=5),
        notify=NotifyConfig(enabled=False),
    )
    _seed_operator_queue_issue(
        app, 12, terminal_since="2026-01-01T00:00:00Z", reason_class="judgment"
    )

    calls: list[Any] = []
    monkeypatch.setattr(_wf, "emit_digest", lambda *a, **k: calls.append((a, k)))

    app._maybe_emit_operator_queue_impact()

    assert calls == []
    assert len(query_events(app.paths.state_file, kind="operator_queue_impact")) == 1


def test_impact_second_pass_unchanged_emits_nothing(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    gh = _fresh_eyes_gh(12, config.labels.ready, range(13, 29))
    app = _app(
        tmp_path,
        gh=gh,
        deescalation=DeescalationConfig(enabled=False, operator_queue_depth_threshold=5),
    )
    _seed_operator_queue_issue(
        app, 12, terminal_since="2026-01-01T00:00:00Z", reason_class="judgment"
    )

    app._maybe_emit_operator_queue_impact()
    assert len(query_events(app.paths.state_file, kind="operator_queue_impact")) == 1

    app._maybe_emit_operator_queue_impact()
    assert len(query_events(app.paths.state_file, kind="operator_queue_impact")) == 1, (
        "an unchanged root set / impact / age bucket must not re-fire on the very next pass"
    )


def test_impact_fires_again_on_root_set_change(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    gh = _fresh_eyes_gh(12, config.labels.ready, range(13, 29))
    app = _app(
        tmp_path,
        gh=gh,
        deescalation=DeescalationConfig(enabled=False, operator_queue_depth_threshold=5),
    )
    _seed_operator_queue_issue(
        app, 12, terminal_since="2026-01-01T00:00:00Z", reason_class="judgment"
    )
    app._maybe_emit_operator_queue_impact()
    assert len(query_events(app.paths.state_file, kind="operator_queue_impact")) == 1

    _seed_operator_queue_issue(
        app, 13, terminal_since="2026-01-02T00:00:00Z", reason_class="mechanical"
    )
    app._maybe_emit_operator_queue_impact()

    events = query_events(app.paths.state_file, kind="operator_queue_impact")
    assert len(events) == 2
    assert events[-1]["payload"]["root_issue_numbers"] == [12, 13]


def test_impact_no_emit_when_no_roots(tmp_path: Path) -> None:
    app = _app(
        tmp_path,
        deescalation=DeescalationConfig(enabled=False, operator_queue_depth_threshold=5),
    )
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        save_state(app.paths.state_file, state)
    before_bytes = app.paths.state_file.read_bytes()

    app._maybe_emit_operator_queue_impact()

    assert query_events(app.paths.state_file, kind="operator_queue_impact") == []
    assert app.paths.state_file.read_bytes() == before_bytes


def test_impact_drain_then_refill_fires_fresh(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    gh = _fresh_eyes_gh(12, config.labels.ready, range(13, 29))
    app = _app(
        tmp_path,
        gh=gh,
        deescalation=DeescalationConfig(enabled=False, operator_queue_depth_threshold=5),
    )
    _seed_operator_queue_issue(
        app, 12, terminal_since="2026-01-01T00:00:00Z", reason_class="judgment"
    )
    app._maybe_emit_operator_queue_impact()
    assert len(query_events(app.paths.state_file, kind="operator_queue_impact")) == 1

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        del state["issues"]["12"]
        save_state(app.paths.state_file, state)
    app._maybe_emit_operator_queue_impact()
    assert len(query_events(app.paths.state_file, kind="operator_queue_impact")) == 1, (
        "draining to empty must not itself emit"
    )

    _seed_operator_queue_issue(
        app, 12, terminal_since="2026-01-03T00:00:00Z", reason_class="judgment"
    )
    app._maybe_emit_operator_queue_impact()

    assert len(query_events(app.paths.state_file, kind="operator_queue_impact")) == 2, (
        "a drain-then-refill of the identical root/impact shape must fire again, "
        "not be silently suppressed by a stale baseline"
    )


def test_impact_disabled_when_threshold_zero(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    gh = _fresh_eyes_gh(12, config.labels.ready, range(13, 29))
    app = _app(
        tmp_path,
        gh=gh,
        deescalation=DeescalationConfig(enabled=False, operator_queue_depth_threshold=0),
    )
    _seed_operator_queue_issue(
        app, 12, terminal_since="2026-01-01T00:00:00Z", reason_class="judgment"
    )

    app._maybe_emit_operator_queue_impact()

    assert query_events(app.paths.state_file, kind="operator_queue_impact") == []


def test_impact_respects_review_cadence(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    gh = _fresh_eyes_gh(12, config.labels.ready, range(13, 29))
    app = _app(
        tmp_path,
        gh=gh,
        deescalation=DeescalationConfig(
            enabled=False,
            operator_queue_depth_threshold=5,
            operator_queue_review_interval_minutes=30,
        ),
    )
    _seed_operator_queue_issue(
        app, 12, terminal_since="2026-01-01T00:00:00Z", reason_class="judgment"
    )

    future = (datetime.now(UTC) + timedelta(minutes=30)).isoformat().replace("+00:00", "Z")
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state = arm_operator_queue_review(state, future)
        save_state(app.paths.state_file, state)

    app._maybe_emit_operator_queue_impact()

    assert query_events(app.paths.state_file, kind="operator_queue_impact") == []


def test_impact_emits_when_review_cadence_due(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    gh = _fresh_eyes_gh(12, config.labels.ready, range(13, 29))
    app = _app(
        tmp_path,
        gh=gh,
        deescalation=DeescalationConfig(
            enabled=False,
            operator_queue_depth_threshold=5,
            operator_queue_review_interval_minutes=30,
        ),
    )
    _seed_operator_queue_issue(
        app, 12, terminal_since="2026-01-01T00:00:00Z", reason_class="judgment"
    )

    past = (datetime.now(UTC) - timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state = arm_operator_queue_review(state, past)
        save_state(app.paths.state_file, state)

    app._maybe_emit_operator_queue_impact()

    events = query_events(app.paths.state_file, kind="operator_queue_impact")
    assert len(events) == 1
    assert events[0]["payload"]["blocked_ready_count"] == 16


def test_impact_silent_under_dry_run_with_high_impact_queue(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    gh = _fresh_eyes_gh(12, config.labels.ready, range(13, 29))
    app = _app(
        tmp_path,
        gh=gh,
        dry_run=True,
        deescalation=DeescalationConfig(enabled=False, operator_queue_depth_threshold=5),
    )
    _seed_operator_queue_issue(
        app, 12, terminal_since="2026-01-01T00:00:00Z", reason_class="judgment"
    )

    before_bytes = app.paths.state_file.read_bytes()

    app._maybe_emit_operator_queue_impact()

    assert query_events(app.paths.state_file, kind="operator_queue_impact") == [], (
        "dry_run=True must not emit operator_queue_impact even for a "
        "first-occurrence fresh-eyes-shaped queue"
    )
    assert app.paths.state_file.read_bytes() == before_bytes, (
        "dry_run=True must not mutate state.json"
    )


def _raising_gh() -> FakeGitHub:
    gh = FakeGitHub()

    def _raise(*args: Any, **kwargs: Any) -> Any:
        raise GitHubError("gh: command timed out")

    gh.issue_list = _raise  # type: ignore[method-assign]
    return gh


def test_impact_check_failure_does_not_fire_or_touch_baseline(tmp_path: Path) -> None:
    app = _app(
        tmp_path,
        gh=_raising_gh(),
        deescalation=DeescalationConfig(enabled=False, operator_queue_depth_threshold=5),
    )
    _seed_operator_queue_issue(
        app, 12, terminal_since="2026-01-01T00:00:00Z", reason_class="judgment"
    )

    app._maybe_emit_operator_queue_impact()

    assert query_events(app.paths.state_file, kind="operator_queue_impact") == []
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
    assert operator_queue_impact_baseline(state) is None


def test_impact_check_failure_still_rearms_review_cadence(tmp_path: Path) -> None:
    app = _app(
        tmp_path,
        gh=_raising_gh(),
        deescalation=DeescalationConfig(
            enabled=False,
            operator_queue_depth_threshold=5,
            operator_queue_review_interval_minutes=30,
        ),
    )
    _seed_operator_queue_issue(
        app, 12, terminal_since="2026-01-01T00:00:00Z", reason_class="judgment"
    )

    app._maybe_emit_operator_queue_impact()

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
    assert is_operator_queue_review_due(state) is False


def test_impact_rearms_cadence_on_non_firing_pass(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    gh = _fresh_eyes_gh(12, config.labels.ready, range(13, 29))
    app = _app(
        tmp_path,
        gh=gh,
        deescalation=DeescalationConfig(
            enabled=False,
            operator_queue_depth_threshold=5,
            operator_queue_review_interval_minutes=30,
        ),
    )
    _seed_operator_queue_issue(
        app, 12, terminal_since="2026-01-01T00:00:00Z", reason_class="judgment"
    )

    app._maybe_emit_operator_queue_impact()
    assert len(query_events(app.paths.state_file, kind="operator_queue_impact")) == 1

    forced_past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat().replace("+00:00", "Z")
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state = arm_operator_queue_review(state, forced_past)
        save_state(app.paths.state_file, state)

    app._maybe_emit_operator_queue_impact()

    assert len(query_events(app.paths.state_file, kind="operator_queue_impact")) == 1
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
    second_next_review = state["deescalation_pass"]["next_operator_queue_review_at"]
    assert is_operator_queue_review_due(state) is False
    assert second_next_review != forced_past


def test_impact_zero_impact_root_never_fires(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub()
    gh.issues = [_issue(999, [config.labels.ready])]
    app = _app(
        tmp_path,
        gh=gh,
        deescalation=DeescalationConfig(enabled=False, operator_queue_depth_threshold=5),
    )
    _seed_operator_queue_issue(
        app, 50, terminal_since="2026-01-01T00:00:00Z", reason_class="judgment"
    )

    app._maybe_emit_operator_queue_impact()
    assert query_events(app.paths.state_file, kind="operator_queue_impact") == []

    _seed_operator_queue_issue(
        app, 51, terminal_since="2026-01-02T00:00:00Z", reason_class="mechanical"
    )
    app._maybe_emit_operator_queue_impact()

    assert query_events(app.paths.state_file, kind="operator_queue_impact") == []
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
    assert operator_queue_impact_baseline(state) is None


def test_impact_digest_includes_blocked_issue_numbers(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    gh = _fresh_eyes_gh(12, config.labels.ready, range(13, 16))
    app = _app(
        tmp_path,
        gh=gh,
        deescalation=DeescalationConfig(enabled=False, operator_queue_depth_threshold=1),
        notify=NotifyConfig(enabled=True, sink="file", file_path=str(tmp_path / "digest.jsonl")),
    )
    _seed_operator_queue_issue(
        app, 12, terminal_since="2026-01-01T00:00:00Z", reason_class="judgment"
    )

    app._maybe_emit_operator_queue_impact()

    digest_lines = (tmp_path / "digest.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(digest_lines) == 1
    last_log_line = json.loads(digest_lines[0])["transitions"][0]["last_log_line"]
    assert "blocked_issues=" in last_log_line
    for number in (13, 14, 15):
        assert str(number) in last_log_line


def test_impact_payload_bounds_blocked_ready_issue_numbers(tmp_path: Path) -> None:
    total_dependents = _BLOCKED_READY_ISSUE_NUMBERS_LIMIT + 10
    config = OrchestratorConfig()
    gh = _fresh_eyes_gh(12, config.labels.ready, range(13, 13 + total_dependents))
    app = _app(
        tmp_path,
        gh=gh,
        deescalation=DeescalationConfig(enabled=False, operator_queue_depth_threshold=5),
    )
    _seed_operator_queue_issue(
        app, 12, terminal_since="2026-01-01T00:00:00Z", reason_class="judgment"
    )

    app._maybe_emit_operator_queue_impact()

    events = query_events(app.paths.state_file, kind="operator_queue_impact")
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["blocked_ready_count"] == total_dependents
    assert len(payload["blocked_ready_issue_numbers"]) == _BLOCKED_READY_ISSUE_NUMBERS_LIMIT
    assert payload["blocked_ready_truncated"] == 10


def test_impact_file_sink_end_to_end(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    gh = _fresh_eyes_gh(12, config.labels.ready, range(13, 29))
    digest_path = tmp_path / "digest.jsonl"
    app = _app(
        tmp_path,
        gh=gh,
        deescalation=DeescalationConfig(enabled=False, operator_queue_depth_threshold=5),
        notify=NotifyConfig(enabled=True, sink="file", file_path=str(digest_path)),
    )
    _seed_operator_queue_issue(
        app, 12, terminal_since="2026-01-01T00:00:00Z", reason_class="judgment"
    )

    app._maybe_emit_operator_queue_impact()

    assert digest_path.exists()
    lines = digest_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["repo"] == tmp_path.name
    assert len(record["transitions"]) == 1
    entry = record["transitions"][0]
    assert entry["health"] == "OPERATOR_QUEUE_IMPACT"
    assert entry["adapter_kind"] == "operator_queue"
    assert "16" in entry["last_log_line"]


def test_impact_emitter_low_rate_reminder(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    gh = _fresh_eyes_gh(12, config.labels.ready, range(13, 29))
    app = _app(
        tmp_path,
        gh=gh,
        deescalation=DeescalationConfig(enabled=False, operator_queue_depth_threshold=5),
    )
    _seed_operator_queue_issue(
        app, 12, terminal_since="2026-01-01T00:00:00Z", reason_class="judgment"
    )

    app._maybe_emit_operator_queue_impact()
    assert len(query_events(app.paths.state_file, kind="operator_queue_impact")) == 1

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        stale_alerted_at = (
            (datetime.now(UTC) - timedelta(hours=25)).isoformat().replace("+00:00", "Z")
        )
        state = _wf_record_signature_at(state, stale_alerted_at)
        save_state(app.paths.state_file, state)

    app._maybe_emit_operator_queue_impact()

    assert len(query_events(app.paths.state_file, kind="operator_queue_impact")) == 2, (
        "an unchanged, still-over-threshold queue must re-fire once the "
        "low-rate reminder window has elapsed"
    )


def _wf_record_signature_at(state: dict[str, Any], alerted_at: str) -> dict[str, Any]:
    from charlie_work.state import record_operator_queue_impact_signature

    baseline = operator_queue_impact_baseline(state)
    assert baseline is not None
    return record_operator_queue_impact_signature(
        state,
        root_issue_numbers=baseline["root_issue_numbers"],
        over_threshold=baseline["over_threshold"],
        age_bucket=baseline["age_bucket"],
        alerted_at=alerted_at,
    )


def test_is_operator_queue_review_due_no_timestamp_is_due() -> None:
    state = empty_state()
    assert is_operator_queue_review_due(state) is True


def test_is_operator_queue_review_due_future_timestamp_not_due() -> None:
    future = (datetime.now(UTC) + timedelta(minutes=30)).isoformat().replace("+00:00", "Z")
    state = arm_operator_queue_review(empty_state(), future)
    assert is_operator_queue_review_due(state) is False


def test_is_operator_queue_review_due_past_timestamp_is_due() -> None:
    past = (datetime.now(UTC) - timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
    state = arm_operator_queue_review(empty_state(), past)
    assert is_operator_queue_review_due(state) is True


def test_is_operator_queue_review_due_malformed_timestamp_is_due() -> None:
    state = arm_operator_queue_review(empty_state(), "not-a-timestamp")
    assert is_operator_queue_review_due(state) is True


def test_arm_operator_queue_review_does_not_mutate() -> None:
    original = empty_state()
    future = (datetime.now(UTC) + timedelta(minutes=30)).isoformat().replace("+00:00", "Z")
    result = arm_operator_queue_review(original, future)
    assert "next_operator_queue_review_at" not in original.get("deescalation_pass", {})
    assert result["deescalation_pass"]["next_operator_queue_review_at"] == future


def test_deescalation_config_defaults() -> None:
    cfg = DeescalationConfig()
    assert cfg.operator_queue_review_interval_minutes == 0
    assert cfg.operator_queue_depth_threshold == 5


def test_deescalation_config_parsed_from_yaml(tmp_path: Path) -> None:
    from charlie_work.config import build_config_from_data

    data = {
        "deescalation": {
            "enabled": False,
            "interval_minutes": 15,
            "operator_queue_review_interval_minutes": 10,
            "operator_queue_depth_threshold": 3,
        }
    }
    config = build_config_from_data(data)
    assert config.deescalation.operator_queue_review_interval_minutes == 10
    assert config.deescalation.operator_queue_depth_threshold == 3
    assert config.deescalation.enabled is True
    assert config.deescalation.interval_minutes == 30


def test_deescalation_config_tolerates_unknown_keys(tmp_path: Path) -> None:
    from charlie_work.config import build_config_from_data

    data = {
        "deescalation": {
            "typo_key": "whatever",
            "future_field": 99,
            "operator_queue_depth_threshold": 7,
        }
    }
    config = build_config_from_data(data)
    assert config.deescalation.operator_queue_depth_threshold == 7


def test_deescalation_config_ignores_enabled_override(tmp_path: Path) -> None:
    from charlie_work.config import build_config_from_data

    config = build_config_from_data({"deescalation": {"enabled": False}})
    assert config.deescalation.enabled is True


def test_deescalation_config_ignores_interval_minutes_override(tmp_path: Path) -> None:
    from charlie_work.config import build_config_from_data

    config = build_config_from_data({"deescalation": {"interval_minutes": 5}})
    assert config.deescalation.interval_minutes == 30


def test_deescalation_config_rejects_negative_review_interval(tmp_path: Path) -> None:
    from charlie_work.config import ConfigError, build_config_from_data

    with pytest.raises(ConfigError, match="operator_queue_review_interval_minutes"):
        build_config_from_data({"deescalation": {"operator_queue_review_interval_minutes": -1}})


def test_deescalation_config_rejects_non_int_review_interval(tmp_path: Path) -> None:
    from charlie_work.config import ConfigError, build_config_from_data

    with pytest.raises(ConfigError, match="operator_queue_review_interval_minutes"):
        build_config_from_data({"deescalation": {"operator_queue_review_interval_minutes": "ten"}})


def test_deescalation_config_rejects_negative_depth_threshold(tmp_path: Path) -> None:
    from charlie_work.config import ConfigError, build_config_from_data

    with pytest.raises(ConfigError, match="operator_queue_depth_threshold"):
        build_config_from_data({"deescalation": {"operator_queue_depth_threshold": -1}})


def test_deescalation_config_rejects_non_int_threshold(tmp_path: Path) -> None:
    from charlie_work.config import ConfigError, build_config_from_data

    with pytest.raises(ConfigError, match="operator_queue_depth_threshold"):
        build_config_from_data({"deescalation": {"operator_queue_depth_threshold": "five"}})


def test_deescalation_config_threshold_errors_name_the_unit(tmp_path: Path) -> None:
    from charlie_work.config import ConfigError, build_config_from_data

    with pytest.raises(ConfigError, match="blocked-ready-issue count"):
        build_config_from_data({"deescalation": {"operator_queue_depth_threshold": -1}})
    with pytest.raises(ConfigError, match="blocked-ready-issue count"):
        build_config_from_data({"deescalation": {"operator_queue_depth_threshold": "five"}})


def _app_with_issues(
    tmp_path: Path,
    issues: list[dict[str, Any]],
) -> OrchestratorApp:
    config = OrchestratorConfig(
        post_mortem=PostMortemConfig(db_path=str(tmp_path / "missing-sessions.db")),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeGitHub()
    gh.issues = issues
    return OrchestratorApp(tmp_path, paths, config, gh)


def test_operator_queue_command_lists_issues(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        post_mortem=PostMortemConfig(db_path=str(tmp_path / "missing-sessions.db")),
    )
    now = datetime.now(UTC)
    gh = FakeGitHub()
    gh.issues = [
        _issue(701, [config.labels.operator_queue]),
        _issue(702, [config.labels.operator_queue]),
    ]
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, gh)

    _seed_operator_queue_issue(
        app, 701, terminal_since=(now - timedelta(days=3)).isoformat().replace("+00:00", "Z")
    )
    _seed_operator_queue_issue(
        app, 702, terminal_since=(now - timedelta(days=1)).isoformat().replace("+00:00", "Z")
    )

    result = app.operator_queue()

    assert result.ok
    assert result.data["depth"] == 2
    queue = result.data["queue"]
    assert len(queue) == 2
    assert queue[0]["number"] == 701
    assert queue[1]["number"] == 702
    for entry in queue:
        assert "reason_class" in entry
        assert "escalation_reason" in entry
        assert "terminal_since" in entry
        assert "age_days" in entry
        assert "last_escalation_event" in entry
        assert "labels" in entry
        assert "title" in entry
        assert "url" in entry


def test_operator_queue_command_includes_state_only_issues(tmp_path: Path) -> None:
    app = _app_with_issues(tmp_path, issues=[])

    _seed_operator_queue_issue(app, 801, terminal_since="2026-01-01T00:00:00Z")

    result = app.operator_queue()

    assert result.ok
    assert result.data["depth"] == 1
    assert result.data["queue"][0]["number"] == 801
    assert result.data["queue"][0]["reason_class"] == "mechanical"


def test_operator_queue_command_includes_label_only_issues(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        post_mortem=PostMortemConfig(db_path=str(tmp_path / "missing-sessions.db")),
    )
    app = _app_with_issues(tmp_path, issues=[_issue(901, [config.labels.operator_queue])])

    result = app.operator_queue()

    assert result.ok
    assert result.data["depth"] == 1
    entry = result.data["queue"][0]
    assert entry["number"] == 901
    assert entry["reason_class"] is None
    assert entry["age_days"] is None


def test_operator_queue_command_empty(tmp_path: Path) -> None:
    app = _app_with_issues(tmp_path, issues=[])

    result = app.operator_queue()

    assert result.ok
    assert result.data["depth"] == 0
    assert result.data["queue"] == []


def test_operator_queue_command_excludes_judgment_escalations(tmp_path: Path) -> None:
    app = _app_with_issues(tmp_path, issues=[])

    _seed_operator_queue_issue(app, 1001, reason_class="judgment")

    result = app.operator_queue()

    assert result.ok
    assert result.data["depth"] == 0

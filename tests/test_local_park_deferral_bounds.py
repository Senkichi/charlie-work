from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from _dws_facts import run_reap

from _local_park_fixtures import (
    _add_worktree_commit,
    _events,
    _git,
    _init_repo,
    _label_names,
    _local_config,
    _run_sweep,
    _seed_dead_dispatched,
    _sessions_dir,
    _wg,
    _write_issue,
)
from _local_park_fixtures import _shallow_wts as _register_shallow_wts  # noqa: F401
from charlie_work.config import LabelConfig
from charlie_work.dead_dispatched_timer import (
    LOCAL_PARK_DEFER_FIELDS,
    LOCAL_PARK_DEFER_MAX_PASSES,
    dead_dispatched_reap_due,
    defer_or_expire_local_park,
)
from charlie_work.local_issues import LocalFileGitHub
from charlie_work.local_lane import probe_branch_ref
from charlie_work.local_work_park import (
    LocalParkResult,
    park_backstop_due_local_orphans,
    park_labelless_dead_local_session,
)
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state
from charlie_work.subprocess_runner import RunResult

_NOW = datetime(2026, 9, 29, 12, 0, tzinfo=UTC)


_GIT_STDERR = "git diff main...agent/x: fatal: bad revision 'main...agent/x'"


def _probe_error():
    return patch(
        "charlie_work.local_work_park.branch_diff_result",
        return_value=(None, _GIT_STDERR),
    )


def _drift(state_file: Path, issue_number: int) -> list[dict[str, Any]]:
    return [
        event
        for event in _events(state_file, "orphaned_worker_drift", issue_number)
        if event["payload"].get("reason") == "dead_dispatched_local_park_deferred"
    ]


def _worktree_gone_setup(tmp_path: Path, shallow_wts: Path, number: int, labels: tuple[str, ...]):
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    config = _local_config(repo_root, shallow_wts)
    branch = f"agent/issue-{number}-x"
    worktree_path = _add_worktree_commit(repo_root, config, branch)
    _git(repo_root, "worktree", "remove", "--force", str(worktree_path))
    issues_dir = repo_root / config.local_issues.issues_dir
    _write_issue(issues_dir, number, title="fix the flaky test", labels=labels)
    gh = LocalFileGitHub(repo_root=repo_root, issues_dir=issues_dir)
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    return repo_root, config, gh, paths, branch


def test_reclaim_lane_probe_failed_skips_reclaim_then_parks(
    tmp_path: Path, shallow_wts: Path, monkeypatch
) -> None:
    labels_cfg = LabelConfig()
    number = 1981
    _, config, gh, paths, branch = _worktree_gone_setup(
        tmp_path, shallow_wts, number, (labels_cfg.in_progress,)
    )
    _seed_dead_dispatched(paths.state_file, number, branch, armed_drift_minutes_ago=5)
    sessions_dir = _sessions_dir(tmp_path)

    with _probe_error():
        _run_sweep(
            sessions_dir,
            paths.state_file,
            config,
            gh,
            _wg(paths.state_file),
            tmp_path / "fleet",
            monkeypatch=monkeypatch,
        )

    current = _label_names(gh, number)
    assert labels_cfg.in_progress in current
    assert labels_cfg.ready not in current
    assert labels_cfg.review_ready not in current
    assert _events(paths.state_file, "session_failed_relabeled", number) == []
    drift = _drift(paths.state_file, number)
    assert len(drift) == 1
    assert "bad revision" in drift[0]["payload"]["detail"]
    entry = load_state(paths.state_file)["issues"][str(number)]
    assert entry["status"] == "dispatched"
    assert entry["local_park_defer_count"] == 1

    _run_sweep(
        sessions_dir,
        paths.state_file,
        config,
        gh,
        _wg(paths.state_file),
        tmp_path / "fleet",
        monkeypatch=monkeypatch,
    )
    current = _label_names(gh, number)
    assert labels_cfg.review_ready in current
    assert labels_cfg.in_progress not in current
    entry = load_state(paths.state_file)["issues"][str(number)]
    assert entry["status"] == "open_passive"
    assert "local_park_defer_count" not in entry


def test_reclaim_lane_probe_failure_budget_spent_reclaims_with_git_error(
    tmp_path: Path, shallow_wts: Path, monkeypatch
) -> None:
    labels_cfg = LabelConfig()
    number = 1982
    _, config, gh, paths, branch = _worktree_gone_setup(
        tmp_path, shallow_wts, number, (labels_cfg.in_progress,)
    )
    _seed_dead_dispatched(paths.state_file, number, branch, armed_drift_minutes_ago=5)
    sessions_dir = _sessions_dir(tmp_path)

    for _ in range(LOCAL_PARK_DEFER_MAX_PASSES - 1):
        with _probe_error():
            _run_sweep(
                sessions_dir,
                paths.state_file,
                config,
                gh,
                _wg(paths.state_file),
                tmp_path / "fleet",
                monkeypatch=monkeypatch,
            )
        assert labels_cfg.in_progress in _label_names(gh, number)
        assert _events(paths.state_file, "session_failed_relabeled", number) == []

    with _probe_error():
        _run_sweep(
            sessions_dir,
            paths.state_file,
            config,
            gh,
            _wg(paths.state_file),
            tmp_path / "fleet",
            monkeypatch=monkeypatch,
        )

    current = _label_names(gh, number)
    assert labels_cfg.in_progress not in current
    assert labels_cfg.ready in current
    relabeled = _events(paths.state_file, "session_failed_relabeled", number)
    assert len(relabeled) == 1
    payload = relabeled[0]["payload"]
    assert payload["salvage_failed"] is True
    assert "bad revision" in payload["salvage_error"]
    assert str(LOCAL_PARK_DEFER_MAX_PASSES) in payload["salvage_error"]
    assert len(_drift(paths.state_file, number)) == 1


def test_backstop_deferral_is_bounded_and_escalation_carries_probe_error(
    tmp_path: Path, shallow_wts: Path, monkeypatch
) -> None:
    labels_cfg = LabelConfig()
    number = 1983
    _, config, gh, paths, branch = _worktree_gone_setup(tmp_path, shallow_wts, number, ())
    _seed_dead_dispatched(paths.state_file, number, branch)
    sessions_dir = _sessions_dir(tmp_path)

    for expected_count in range(1, LOCAL_PARK_DEFER_MAX_PASSES):
        with _probe_error():
            _run_sweep(
                sessions_dir,
                paths.state_file,
                config,
                gh,
                _wg(paths.state_file),
                tmp_path / "fleet",
                monkeypatch=monkeypatch,
            )
        entry = load_state(paths.state_file)["issues"][str(number)]
        assert entry["status"] == "dispatched"
        assert entry["local_park_defer_count"] == expected_count
        assert _events(paths.state_file, "dead_dispatched_worker_reaped", number) == []
        assert len(_drift(paths.state_file, number)) == 1

    with _probe_error():
        _run_sweep(
            sessions_dir,
            paths.state_file,
            config,
            gh,
            _wg(paths.state_file),
            tmp_path / "fleet",
            monkeypatch=monkeypatch,
        )

    entry = load_state(paths.state_file)["issues"][str(number)]
    assert entry["status"] == "escalated"
    assert "bad revision" in entry["local_park_defer_reason"]
    reaped = _events(paths.state_file, "dead_dispatched_worker_reaped", number)
    assert len(reaped) == 1
    assert "bad revision" in reaped[0]["payload"]["local_park_defer_error"]
    assert labels_cfg.review_ready not in _label_names(gh, number)


def test_defer_emits_one_drift_event_per_distinct_reason() -> None:
    entry: dict[str, Any] = {"status": "dispatched"}
    events: list[tuple[str, dict[str, Any]]] = []
    kwargs = {"issue_number": 7, "orphan_drift_at": None, "sweep_events": events}

    def defer(reason: str, minutes: int) -> bool:
        return defer_or_expire_local_park(
            entry, reason=reason, now=_NOW + timedelta(minutes=minutes), **kwargs
        )

    assert defer("reason-a", 0) and defer("reason-a", 1)
    assert [e[1]["detail"] for e in events] == ["reason-a"]
    assert entry["local_park_defer_count"] == 2
    entry["local_park_defer_count"] = 0
    entry["local_park_defer_pass_key"] = None
    assert defer("reason-b", 2)
    assert [e[1]["detail"] for e in events] == ["reason-a", "reason-b"]
    assert all(e[0] == "orphaned_worker_drift" for e in events)


def _drain_setup(tmp_path: Path, shallow_wts: Path, number: int, labels: tuple[str, ...]):
    repo_root, config, gh, paths, branch = _worktree_gone_setup(
        tmp_path, shallow_wts, number, labels
    )
    _seed_dead_dispatched(paths.state_file, number, branch)
    state = load_state(paths.state_file)
    return repo_root, config, gh, paths, state


def _drain_call(
    env,
    number: int,
    *,
    escalations: tuple[frozenset[int], ...] = (),
    reclaim_results: dict[int, dict[str, Any]] | None = None,
    park_verdicts: dict[int, LocalParkResult] | None = None,
) -> tuple[dict[int, str], MagicMock]:
    repo_root, config, gh, paths, state = env
    with patch(
        "charlie_work.local_work_park.park_salvageable_local_orphan",
        return_value=LocalParkResult("parked"),
    ) as park:
        deferred = park_backstop_due_local_orphans(
            gh=gh,
            config=config,
            repo_root=repo_root,
            worktrees_dir=None,
            state=state,
            state_file=paths.state_file,
            no_pr_orphans=[number],
            issues_by_number={number: gh.issue_view(number)},
            worker_outcomes={},
            reclaim_results=reclaim_results or {},
            escalations=escalations,
            park_verdicts=park_verdicts or {},
            dead_dispatched_reap_minutes=config.watchdog.dead_dispatched_reap_minutes,
            now=datetime.now(UTC),
            write_gate=_wg(paths.state_file),
        )
    return deferred, park


@pytest.fixture
def _unguarded_due(tmp_path: Path, shallow_wts: Path):
    return _drain_setup(tmp_path, shallow_wts, 1990, ())


def test_drain_control_parks_an_unguarded_due_orphan(_unguarded_due) -> None:
    deferred, park = _drain_call(_unguarded_due, 1990)
    assert park.call_count == 1
    assert deferred == {}


@pytest.fixture
def _terminal_labeled_due(tmp_path: Path, shallow_wts: Path, request: pytest.FixtureRequest):
    label = getattr(LabelConfig(), request.param)
    return _drain_setup(tmp_path, shallow_wts, 1991, (label,))


@pytest.mark.parametrize("_terminal_labeled_due", ["human_needed", "done"], indirect=True)
def test_drain_skips_terminal_labeled_issue(_terminal_labeled_due) -> None:
    _, park = _drain_call(_terminal_labeled_due, 1991)
    park.assert_not_called()


@pytest.fixture
def _escalation_slot_due(tmp_path: Path, shallow_wts: Path, request: pytest.FixtureRequest):
    return _drain_setup(tmp_path, shallow_wts, 1992, ()), request.param


@pytest.mark.parametrize("_escalation_slot_due", [0, 1, 2], indirect=True)
def test_drain_skips_same_pass_escalations(_escalation_slot_due) -> None:
    env, slot = _escalation_slot_due
    groups = [frozenset(), frozenset(), frozenset()]
    groups[slot] = frozenset({1992})
    _, park = _drain_call(env, 1992, escalations=tuple(groups))
    park.assert_not_called()


@pytest.fixture
def _reclaimed_due(tmp_path: Path, shallow_wts: Path):
    return _drain_setup(tmp_path, shallow_wts, 1993, ())


def test_drain_skips_reclaimed_issue(_reclaimed_due) -> None:
    _, park = _drain_call(_reclaimed_due, 1993, reclaim_results={1993: {"label_write_ok": True}})
    park.assert_not_called()


@pytest.fixture
def _verdict_due_pair(tmp_path: Path, shallow_wts: Path):
    return (
        _drain_setup(tmp_path, shallow_wts, 1994, ()),
        _drain_setup(tmp_path, shallow_wts, 1995, ()),
    )


def test_drain_skips_prior_verdict_and_forwards_failed_ones(_verdict_due_pair) -> None:
    prior_env, failed_env = _verdict_due_pair
    deferred, park = _drain_call(prior_env, 1994, park_verdicts={1994: LocalParkResult("parked")})
    park.assert_not_called()
    assert deferred == {}
    deferred, park = _drain_call(
        failed_env,
        1995,
        park_verdicts={1995: LocalParkResult("probe_failed", "boom")},
    )
    park.assert_not_called()
    assert deferred == {1995: "boom"}


def _labelless_setup(tmp_path: Path, shallow_wts: Path, number: int, entry: dict[str, Any]):
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    config = _local_config(repo_root, shallow_wts)
    issues_dir = repo_root / config.local_issues.issues_dir
    _write_issue(issues_dir, number, labels=())
    gh = LocalFileGitHub(repo_root=repo_root, issues_dir=issues_dir)
    state_file = tmp_path / "state.json"
    state = {"version": 1, "issues": {str(number): entry}, "prs": {}, "events": []}
    save_state(state_file, state)
    return repo_root, config, gh, state_file


def _call_labelless(number: int, tmp_path: Path, shallow_wts: Path, entry, worker_kwargs):
    repo_root, config, gh, state_file = _labelless_setup(tmp_path, shallow_wts, number, entry)
    worker = SimpleNamespace(
        issue_number=number, branch=worker_kwargs.get("branch", ""), worktree_path=""
    )
    worker.worktree_path = worker_kwargs.get("worktree_path", "")
    with (
        patch(
            "charlie_work.local_work_park.park_salvageable_local_orphan",
            return_value=LocalParkResult("parked"),
        ) as park,
        patch("charlie_work.local_work_park.read_worker_outcome") as read_outcome,
    ):
        result = park_labelless_dead_local_session(
            gh=gh,
            config=config,
            repo_root=repo_root,
            issue_labels=set(),
            worker=worker,
            write_gate=_wg(state_file),
        )
    return result, park, read_outcome


def test_labelless_session_park_control(tmp_path: Path, shallow_wts: Path) -> None:
    result, park, _ = _call_labelless(1996, tmp_path, shallow_wts, {"status": "dispatched"}, {})
    assert result is True
    assert park.call_count == 1


def test_labelless_session_park_skips_non_dispatched_entry(
    tmp_path: Path, shallow_wts: Path
) -> None:
    result, park, _ = _call_labelless(1997, tmp_path, shallow_wts, {"status": "open_passive"}, {})
    assert result is False
    park.assert_not_called()


def test_labelless_session_empty_worktree_path_never_reads_outcome(
    tmp_path: Path, shallow_wts: Path
) -> None:
    result, park, read_outcome = _call_labelless(
        1998, tmp_path, shallow_wts, {"status": "dispatched"}, {"worktree_path": ""}
    )
    assert result is True
    read_outcome.assert_not_called()
    assert park.call_args.kwargs["worker_outcome"] is None


def test_labelless_session_backfills_branch_from_sidecar(
    tmp_path: Path, shallow_wts: Path
) -> None:
    _, park, _ = _call_labelless(
        1999, tmp_path, shallow_wts, {"status": "dispatched"}, {"branch": "agent/issue-1999-old"}
    )
    passed_entry = park.call_args.kwargs["state"]["issues"]["1999"]
    assert passed_entry["branch_name"] == "agent/issue-1999-old"


def test_labelless_session_keeps_recorded_branch_over_sidecar(
    tmp_path: Path, shallow_wts: Path
) -> None:
    _, park, _ = _call_labelless(
        2000,
        tmp_path,
        shallow_wts,
        {"status": "dispatched", "branch_name": "agent/recorded"},
        {"branch": "agent/sidecar"},
    )
    assert park.call_args.kwargs["state"]["issues"]["2000"]["branch_name"] == "agent/recorded"


def _iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


_REAP_DUE_CASES = [
    (None, 10, None, False),
    (None, 120, None, True),
    (None, 120, 30, True),
    (None, 120, -4, True),
    ("rate_limited", 10, None, False),
    ("rate_limited", 120, None, True),
    ("rate_limited", 120, 30, False),
    ("rate_limited", 500, 30, False),
    ("quota_exhausted", 120, -4, False),
    ("quota_exhausted", 10, -90, False),
    ("quota_exhausted", 120, -90, True),
]


@pytest.mark.parametrize(("kind", "drift_ago", "until_offset", "expected"), _REAP_DUE_CASES)
def test_reap_due_matches_documented_semantics(
    tmp_path: Path, kind: str | None, drift_ago: int, until_offset: int | None, expected: bool
) -> None:
    entry: dict[str, Any] = {
        "status": "dispatched",
        "orphan_drift_at": _iso(_NOW - timedelta(minutes=drift_ago)),
    }
    if kind is not None:
        entry["dead_worker_failure_kind"] = kind
    state: dict[str, Any] = {"issues": {"42": dict(entry)}, "prs": {}}
    if until_offset is not None:
        state["throttled_until"] = _iso(_NOW + timedelta(minutes=until_offset))
    assert (
        dead_dispatched_reap_due(
            state=state, entry=entry, dead_dispatched_reap_minutes=60, now=_NOW
        )
        is expected
    )
    run = run_reap(
        state["issues"]["42"],
        issue=42,
        reap_minutes=60,
        max_rearms=0,
        throttled_until=state.get("throttled_until"),
        now=_NOW,
    )
    assert run.reaped is expected


def test_probe_branch_ref_true_false_and_none(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _git(repo, "branch", "agent/issue-7-x")
    assert probe_branch_ref(repo, "agent/issue-7-x") == (True, None)
    assert probe_branch_ref(repo, "ghost-branch") == (False, None)

    for result in (
        RunResult(returncode=128, stdout="", stderr="fatal: not a git repository"),
        RunResult(returncode=None, stdout="", stderr="", error="spawn failed"),
        RunResult(returncode=None, stdout="", stderr="", timed_out=True, error="timeout"),
    ):
        with patch("charlie_work.local_lane.run_captured", return_value=result):
            exists, detail = probe_branch_ref(repo, "agent/issue-7-x")
            assert exists is None and detail


@pytest.fixture
def _drift_cleared_due(tmp_path: Path, shallow_wts: Path):
    env = _drain_setup(tmp_path, shallow_wts, 2004, ())
    paths = env[3]
    fresh = load_state(paths.state_file)
    fresh["issues"]["2004"].pop("orphan_drift_at", None)
    save_state(paths.state_file, fresh)
    return env


def test_drain_rechecks_due_against_fresh_state(_drift_cleared_due) -> None:
    deferred, park = _drain_call(_drift_cleared_due, 2004)
    park.assert_not_called()
    assert deferred == {}


def test_probe_failed_then_conclusive_verdict_clears_deferral(
    tmp_path: Path, shallow_wts: Path, monkeypatch
) -> None:
    labels_cfg = LabelConfig()
    number = 2005
    _, config, gh, paths, branch = _worktree_gone_setup(
        tmp_path, shallow_wts, number, (labels_cfg.in_progress,)
    )
    _seed_dead_dispatched(paths.state_file, number, branch, armed_drift_minutes_ago=5)
    sessions_dir = _sessions_dir(tmp_path)

    with _probe_error():
        _run_sweep(
            sessions_dir,
            paths.state_file,
            config,
            gh,
            _wg(paths.state_file),
            tmp_path / "fleet",
            monkeypatch=monkeypatch,
        )
    entry = load_state(paths.state_file)["issues"][str(number)]
    assert entry["local_park_defer_count"] == 1

    with (
        _probe_error(),
        patch("charlie_work.local_work_park.probe_branch_ref", return_value=(False, None)),
    ):
        _run_sweep(
            sessions_dir,
            paths.state_file,
            config,
            gh,
            _wg(paths.state_file),
            tmp_path / "fleet",
            monkeypatch=monkeypatch,
        )

    entry = load_state(paths.state_file)["issues"][str(number)]
    for field_name in LOCAL_PARK_DEFER_FIELDS:
        assert field_name not in entry
    assert labels_cfg.ready in _label_names(gh, number)


def test_reap_due_throttle_exemption_is_not_vacuous() -> None:
    entry = {
        "orphan_drift_at": _iso(_NOW - timedelta(minutes=500)),
        "dead_worker_failure_kind": "rate_limited",
    }
    open_window = {"throttled_until": _iso(_NOW + timedelta(minutes=30))}
    assert not dead_dispatched_reap_due(
        state=open_window, entry=entry, dead_dispatched_reap_minutes=60, now=_NOW
    )
    assert dead_dispatched_reap_due(
        state={}, entry=entry, dead_dispatched_reap_minutes=60, now=_NOW
    )


@pytest.mark.parametrize(
    ("issue_labels", "reaped"),
    [
        ((("ready",)), False),
        ((("in-progress",)), True),
        ((), True),
    ],
)
def test_reap_flow_skips_issue_already_reclaimed_to_ready(
    tmp_path: Path, issue_labels: tuple[str], reaped: bool
) -> None:
    label_map = {"ready": LabelConfig().ready, "in-progress": LabelConfig().in_progress}
    resolved_labels = [label_map[name] for name in issue_labels]
    active = [name for name in resolved_labels if name != label_map["ready"]]
    entry = {
        "status": "dispatched",
        "orphan_drift_at": _iso(_NOW - timedelta(minutes=120)),
        "orphan_flagged_at": _iso(_NOW - timedelta(minutes=30)),
    }
    details = {
        42: {"issue_labels": resolved_labels, "active_labels": active},
    }
    run = run_reap(entry, issue=42, reap_minutes=60, max_rearms=0, now=_NOW, issue_details=details)
    assert run.reaped is reaped
    if not reaped:
        assert [kind for kind, _payload in run.events] == [], (
            "the reclaimed-ready issue must reap nothing"
        )
    state: dict[str, Any] = {"issues": {"42": dict(entry)}, "prs": {}}
    assert dead_dispatched_reap_due(
        state=state,
        entry=state["issues"]["42"],
        dead_dispatched_reap_minutes=60,
        now=_NOW,
    )

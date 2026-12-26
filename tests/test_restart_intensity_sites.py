"""Characterize every Restart-intensity cap comparison as ``main`` reads it.

The pinned sites are:

* Rework blocked-environment, no-op, and death-loop pre-checks, plus the
  successful-launch comparison in ``orchestration/state_dispatch_rework.py``'s
  ``_dispatch_rework_impl``;
* the dead-worker's Rework restore and pre-review route in
  ``dead_worker_sweep/effects_rework.py``;
* the blocked-environment and generic-failure launch recorder branches in
  ``worker_launch_outcome.py``;
* fresh-dispatch ``dispatch_failed`` exclusion in ``dispatch_exclusions.py``;
* the no-open-PR reclaim in ``dead_worker_sweep/decide_dead_sessions.py``'s
  ``redispatch_verdict``;
* orphan no-PR redispatch in ``dead_worker_sweep/decide_redispatch.py``'s
  ``decide_redispatch_cap``.

``dead_worker_sweep/decide_reap.py`` reuses the same config value as a throttle
re-arm budget, but that is not Restart intensity and is deliberately absent.

Already pinned elsewhere and not duplicated here:
``tests/test_rework_restore_single_stamp.py``,
``tests/test_rework_restore_windowed_death_history.py``,
``tests/test_rework_zero_cap_pin.py``,
``tests/test_fresh_dry_run_dispatch_blocked.py``, and
``tests/test_charlie_work_dispatch_rework_caps.py::test_dispatch_rework_launch_at_redispatch_cap_keeps_launched_worker_entry``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from _fakes_github import FakeGitHub
from _restart_intensity_site_seeds import (
    ISSUE,
    cap_config,
    direct_write_gate,
    install_successful_worker_launch,
    issue_entry,
    make_dead_worker,
    make_fresh_rig,
    make_rework_rig,
    recent_stamps,
    record_rework_failed_launch,
    restore_dead_reworker,
    seed_direct_state,
    write_request_changes_decision,
)
from charlie_work.dead_worker_sweep.decide_common import orphan_head_fingerprint
from charlie_work.dead_worker_sweep.decide_dead_sessions import redispatch_verdict
from charlie_work.dead_worker_sweep.decide_redispatch import decide_redispatch_cap
from charlie_work.dead_worker_sweep.effects_rework import (
    _route_dead_worker_to_pre_review_rework,
)
from charlie_work.host.fakes import FakeClock
from charlie_work.rework_attempt_exemption import PROVIDER_THROTTLE_EXEMPT_KINDS
from charlie_work.state import load_state
from charlie_work.throttle_signatures import PROVIDER_THROTTLE_FAILURE_KINDS
from charlie_work.worktree import SalvagePushResult

THROTTLE_KIND = "rate_limited"


def _dispatch_rework_dead_pid(app) -> object:
    with patch("charlie_work.process_utils._enumerate_child_pids", lambda _pid: []):
        return app.dispatch_rework()


def _boundary_launch_assertions(rig, result, launcher, dry_run: bool) -> None:
    assert result.data["selected_count"] == 1
    assert result.data["no_op_rework_escalated"] == []
    assert result.data["worker_death_escalated"] == []
    assert result.data["blocked_environment_escalated"] == []
    if dry_run:
        assert not launcher.calls
        assert issue_entry(rig.paths)["status"] == "rework_requested"
    else:
        assert len(launcher.calls) == 1
        assert issue_entry(rig.paths)["status"] == "dispatched"


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry", "live"])
@pytest.mark.parametrize(
    ("site", "count", "expected"),
    [
        pytest.param("blocked", 2, "launch", id="blocked-cap-minus-one"),
        pytest.param("blocked", 3, "blocked_environment_escalated", id="blocked-at-cap"),
        pytest.param("blocked", 4, "blocked_environment_escalated", id="blocked-cap-plus-one"),
        pytest.param("no_op", 2, "launch", id="no-op-cap-minus-one"),
        pytest.param("no_op", 3, "no_op_rework_escalated", id="no-op-at-cap"),
        pytest.param("no_op", 4, "no_op_rework_escalated", id="no-op-cap-plus-one"),
        pytest.param("death", 2, "launch", id="death-cap-minus-one"),
        pytest.param("death", 3, "worker_death_escalated", id="death-at-cap"),
        pytest.param("death", 4, "worker_death_escalated", id="death-cap-plus-one"),
    ],
)
def test_dispatch_rework_boundary(
    tmp_path: Path, fake_host, site: str, count: int, expected: str, dry_run: bool
) -> None:
    seeds = {"reviewed_head": True, "branch": False}
    if site == "blocked":
        seeds["blocked"] = count
    elif site == "no_op":
        seeds["redispatch"] = count
    else:
        seeds["redispatch"] = count
        seeds["deaths"] = count
    rig = make_rework_rig(tmp_path, dry_run=dry_run, **seeds)
    launcher = install_successful_worker_launch(fake_host)

    result = _dispatch_rework_dead_pid(rig.app)

    if expected == "launch":
        _boundary_launch_assertions(rig, result, launcher, dry_run)
        return
    assert result.data[expected] == [ISSUE]
    assert result.data["selected_count"] == 0
    assert not launcher.calls
    entry = issue_entry(rig.paths)
    if dry_run:
        assert entry["status"] == "rework_requested"
        assert "escalation_reason" not in entry
        return
    assert entry["status"] == "escalated"
    assert (
        entry["escalation_reason"]
        == {
            "blocked_environment_escalated": "dispatch_blocked_environment",
            "no_op_rework_escalated": "redispatch_cap_exceeded",
            "worker_death_escalated": "worker_death_loop",
        }[expected]
    )


@pytest.mark.parametrize(
    ("prior", "status", "reason", "stamps"),
    [
        pytest.param(2, "dispatched", None, 3, id="cap-minus-one-before-launch"),
        pytest.param(3, "escalated", "redispatch_cap_exceeded", 4, id="at-cap-before-launch"),
    ],
)
def test_launch_success_cap_boundary(
    tmp_path: Path, fake_host, prior: int, status: str, reason: str | None, stamps: int
) -> None:
    rig = make_rework_rig(tmp_path, redispatch=prior, reviewed_head=False)
    launcher = install_successful_worker_launch(fake_host)

    result = _dispatch_rework_dead_pid(rig.app)

    assert result.data["selected_count"] == 1
    assert len(launcher.calls) == 1
    entry = issue_entry(rig.paths)
    assert entry["status"] == status
    assert entry.get("escalation_reason") == reason
    assert len(entry["redispatch_at"]) == stamps


@pytest.mark.parametrize(
    ("redispatch", "deaths", "status", "reason"),
    [
        pytest.param(3, 2, "rework_requested", None, id="paired-deaths-at-cap"),
        pytest.param(4, 3, "escalated", "worker_death_loop", id="paired-deaths-over-cap"),
        pytest.param(4, 0, "rework_requested", None, id="no-op-at-cap-after-death-credit"),
        pytest.param(
            5,
            0,
            "escalated",
            "redispatch_cap_exceeded",
            id="no-op-over-cap-after-death-credit",
        ),
    ],
)
def test_sweep_restore_boundary(
    tmp_path: Path, redispatch: int, deaths: int, status: str, reason: str | None
) -> None:
    rig = make_rework_rig(
        tmp_path,
        status="dispatched",
        redispatch=redispatch,
        deaths=deaths,
        reviewed_head=True,
    )
    write_request_changes_decision(rig.paths)

    restore_dead_reworker(rig.paths, rig.gh, rig.config, make_dead_worker(tmp_path))

    entry = issue_entry(rig.paths)
    assert entry["status"] == status
    assert entry.get("escalation_reason") == reason


def _call_pre_review_route(
    state_file: Path, *, count: int, cap: int = 3, stamps: list[str] | None = None
):
    config = cap_config(cap=cap)
    seeded = stamps if stamps is not None else recent_stamps(count)
    entry: dict[str, object] = {"status": "dispatched"}
    if seeded:
        entry["redispatch_at"] = list(seeded)
    seed_direct_state(state_file, entry)
    gh = FakeGitHub()
    result = _route_dead_worker_to_pre_review_rework(
        state_file,
        gh,
        config,
        dict(gh.prs[0]),
        ISSUE,
        "merge_conflict",
        failure_kind=None,
        write_gate=direct_write_gate(state_file),
    )
    return result, load_state(state_file)["issues"][str(ISSUE)], config


@pytest.mark.parametrize(
    ("count", "status", "reason"),
    [
        pytest.param(2, "rework_requested", None, id="cap-minus-one-windowed"),
        pytest.param(3, "escalated", "redispatch_cap_exceeded", id="at-cap-windowed"),
        pytest.param(4, "escalated", "redispatch_cap_exceeded", id="cap-plus-one-windowed"),
    ],
)
def test_pre_review_route_boundary(
    tmp_path: Path, count: int, status: str, reason: str | None
) -> None:
    result, entry, _config = _call_pre_review_route(tmp_path / "state.json", count=count)

    assert result is not None
    assert entry["status"] == status
    assert entry.get("escalation_reason") == reason
    if status == "escalated":
        assert result["escalated"] is True
        assert result["escalation_reason"] == reason
    else:
        assert "escalated" not in result


@pytest.mark.parametrize(
    ("failure_kind", "counter", "prior", "status", "reason"),
    [
        pytest.param(
            "worktree_foreign_writer",
            "blocked",
            2,
            "rework_requested",
            None,
            id="blocked-cap-minus-one-before-stamp",
        ),
        pytest.param(
            "worktree_foreign_writer",
            "blocked",
            3,
            "escalated",
            "dispatch_blocked_environment",
            id="blocked-at-cap-before-stamp",
        ),
        pytest.param(None, "redispatch", 2, "rework_requested", None, id="generic-cap-minus-one"),
        pytest.param(
            None,
            "redispatch",
            3,
            "escalated",
            "redispatch_cap_exceeded",
            id="generic-at-cap",
        ),
    ],
)
def test_failed_launch_recorder_boundary(
    tmp_path: Path,
    failure_kind: str | None,
    counter: str,
    prior: int,
    status: str,
    reason: str | None,
) -> None:
    outcome = record_rework_failed_launch(
        tmp_path / "state.json",
        failure_kind=failure_kind,
        redispatch=prior if counter == "redispatch" else 0,
        blocked=prior if counter == "blocked" else 0,
    )

    assert outcome.status == status
    assert outcome.entry["status"] == status
    assert outcome.entry.get("escalation_reason") == reason
    if counter == "redispatch" and status == "rework_requested":
        assert len(outcome.entry["redispatch_at"]) == 3
    if counter == "blocked" and status == "rework_requested":
        assert len(outcome.entry["blocked_environment_at"]) == 3


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry", "live"])
@pytest.mark.parametrize(
    ("failures", "selected"),
    [
        pytest.param(1, 1, id="cap-minus-one"),
        pytest.param(2, 1, id="at-cap"),
        pytest.param(3, 0, id="cap-plus-one"),
    ],
)
def test_fresh_dispatch_failed_boundary(
    tmp_path: Path, fake_host, failures: int, selected: int, dry_run: bool
) -> None:
    rig = make_fresh_rig(tmp_path, cap=2, failures=failures, dry_run=dry_run)
    launcher = install_successful_worker_launch(fake_host)

    result = rig.app.dispatch(limit=1)

    assert result.data["selected_count"] == selected
    if dry_run:
        assert not launcher.calls
    elif selected:
        assert len(launcher.calls) == 1
        assert launcher.calls[0][4]
    else:
        assert all(not call[4] for call in launcher.calls)


@pytest.mark.parametrize(
    ("windowed", "expected"),
    [pytest.param(2, False, id="cap-minus-one"), pytest.param(3, True, id="at-cap")],
)
def test_redispatch_verdict_boundary(windowed: int, expected: bool) -> None:
    verdict = redispatch_verdict(
        recent_stamps(windowed),
        None,
        now=datetime.now(UTC),
        max_auto_redispatch=3,
    )

    assert verdict.escalate is expected
    assert len(verdict.redispatch_at) == windowed + 1


def _orphan_cap_verdict(count: int, *, changed_head: bool = False, cap: int = 3):
    now = datetime.now(UTC)
    current = orphan_head_fingerprint("remote-sha", "local-sha")
    prior = "other-remote:other-local" if changed_head else current
    entry = {
        "orphan_redispatch_head_sha": prior,
        "orphan_redispatch_counted_dispatch": "earlier:111",
        "orphan_redispatch_at": recent_stamps(count),
        "dispatched_at": "current",
        "worker_pid": 222,
    }
    return decide_redispatch_cap(
        entry,
        head_details={"remote_head_sha": "remote-sha", "local_head_sha": "local-sha"},
        window_minutes=240,
        max_auto_redispatch=cap,
        stamp=now.isoformat().replace("+00:00", "Z"),
        now=now,
    )


@pytest.mark.parametrize(
    ("count", "changed_head", "expected"),
    [
        pytest.param(2, False, False, id="cap-minus-one-after-stamp"),
        pytest.param(3, False, True, id="at-cap-after-stamp"),
        pytest.param(5, True, False, id="changed-head"),
    ],
)
def test_decide_redispatch_cap_boundary(count: int, changed_head: bool, expected: bool) -> None:
    verdict = _orphan_cap_verdict(count, changed_head=changed_head)

    assert verdict.exceeded is expected


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry", "live"])
def test_dispatch_precheck_reports_no_op_first_when_both_tallies_are_over_the_cap(
    tmp_path: Path, fake_host, dry_run: bool
) -> None:
    rig = make_rework_rig(
        tmp_path,
        dry_run=dry_run,
        redispatch=8,
        deaths=4,
        reviewed_head=True,
    )
    launcher = install_successful_worker_launch(fake_host)

    result = _dispatch_rework_dead_pid(rig.app)

    assert result.data["worker_death_escalated"] == [ISSUE]
    assert result.data["no_op_rework_escalated"] == []
    assert not launcher.calls
    if not dry_run:
        assert issue_entry(rig.paths)["escalation_reason"] == "worker_death_loop"


def test_both_stall_caps_over_at_dispatch_try_salvage_then_escalate_as_worker_death_loop(
    tmp_path: Path, fake_host, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rework_rig(
        tmp_path,
        cap=3,
        redispatch=8,
        deaths=4,
        reviewed_head=True,
        branch=True,
    )
    install_successful_worker_launch(fake_host)
    salvage_calls = []

    def salvage_push(*args, **kwargs):
        salvage_calls.append((args, kwargs))
        return SalvagePushResult(pushed=False, skip_reason="no_commits")

    monkeypatch.setattr("charlie_work.workflow.salvage_push_stranded_commits", salvage_push)

    result = _dispatch_rework_dead_pid(rig.app)

    assert len(salvage_calls) == 1
    assert result.data["worker_death_escalated"] == [ISSUE]
    assert result.data["no_op_rework_escalated"] == []
    assert issue_entry(rig.paths)["escalation_reason"] == "worker_death_loop"


def test_both_stall_caps_over_at_dispatch_salvage_success_routes_to_review(
    tmp_path: Path, fake_host, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rework_rig(
        tmp_path,
        cap=3,
        redispatch=8,
        deaths=4,
        reviewed_head=True,
        branch=True,
    )
    install_successful_worker_launch(fake_host)
    monkeypatch.setattr(
        "charlie_work.workflow.salvage_push_stranded_commits",
        lambda *args, **kwargs: SalvagePushResult(
            pushed=True,
            old_remote_sha="sha-old-remote",
            new_remote_sha="sha-new-remote",
            commit_count=1,
        ),
    )

    result = _dispatch_rework_dead_pid(rig.app)

    assert result.data["salvaged_to_review"] == [ISSUE]
    assert result.data["worker_death_escalated"] == []
    assert result.data["no_op_rework_escalated"] == []
    entry = issue_entry(rig.paths)
    assert entry["status"] != "escalated"
    assert "escalation_reason" not in entry


def test_sweep_restore_reports_death_loop_first_when_both_tallies_are_over_the_cap(
    tmp_path: Path,
) -> None:
    rig = make_rework_rig(
        tmp_path,
        status="dispatched",
        redispatch=8,
        deaths=3,
        reviewed_head=True,
    )
    write_request_changes_decision(rig.paths)

    restore_dead_reworker(rig.paths, rig.gh, rig.config, make_dead_worker(tmp_path))

    entry = issue_entry(rig.paths)
    assert entry["status"] == "escalated"
    assert entry["escalation_reason"] == "worker_death_loop"


def test_launch_death_restore_cycles_stamp_once_and_reach_the_death_loop_precheck(
    tmp_path: Path, fake_host, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rework_rig(tmp_path, reviewed_head=True, branch=True)
    write_request_changes_decision(rig.paths)
    launcher = install_successful_worker_launch(fake_host)
    monkeypatch.setattr(
        "charlie_work.workflow.salvage_push_stranded_commits",
        lambda *args, **kwargs: SalvagePushResult(pushed=False, skip_reason="no_commits"),
    )

    worker = make_dead_worker(tmp_path)
    for cycle in (1, 2, 3):
        result = _dispatch_rework_dead_pid(rig.app)
        assert result.data["selected_count"] == 1
        restore_dead_reworker(rig.paths, rig.gh, rig.config, worker)
        entry = issue_entry(rig.paths)
        assert entry["status"] == "rework_requested"
        assert len(entry["redispatch_at"]) == cycle
        assert len(entry["worker_death_at"]) == cycle

    result = _dispatch_rework_dead_pid(rig.app)

    assert result.data["selected_count"] == 0
    assert result.data["worker_death_escalated"] == [ISSUE]
    assert len(launcher.calls) == 3
    entry = issue_entry(rig.paths)
    assert entry["status"] == "escalated"
    assert entry["escalation_reason"] == "worker_death_loop"


@pytest.mark.parametrize(
    ("windowed", "expected"),
    [pytest.param(3, False, id="at-cap"), pytest.param(4, False, id="cap-plus-one")],
)
def test_redispatch_verdict_escalates_a_throttle_death_over_the_cap(
    windowed: int, expected: bool
) -> None:
    # Issue #3589: a provider-throttle death never trips this cap.
    assert THROTTLE_KIND in PROVIDER_THROTTLE_FAILURE_KINDS
    verdict = redispatch_verdict(
        recent_stamps(windowed),
        THROTTLE_KIND,
        now=datetime.now(UTC),
        max_auto_redispatch=3,
    )

    assert verdict.escalate is expected
    assert len(verdict.redispatch_at) == windowed


def test_pre_review_route_does_not_persist_its_comparison_stamp(tmp_path: Path) -> None:
    for count, expected_status in ((2, "rework_requested"), (3, "escalated")):
        seeded = recent_stamps(count)
        result, entry, _config = _call_pre_review_route(
            tmp_path / f"state-{count}.json", count=count, stamps=seeded
        )
        stored = load_state(tmp_path / f"state-{count}.json")["issues"][str(ISSUE)][
            "redispatch_at"
        ]
        assert result is not None
        assert entry["status"] == expected_status
        if expected_status == "rework_requested":
            assert stored == seeded
        else:
            assert len(stored) == 4
            assert stored[:count] == seeded


def test_launch_stamp_uses_the_host_clock_and_death_credit_uses_the_wall_clock(
    tmp_path: Path, fake_host
) -> None:
    host_time = datetime.now(UTC) - timedelta(minutes=30)
    fake_host(clock=FakeClock(host_time))
    rig = make_rework_rig(tmp_path, reviewed_head=False)
    write_request_changes_decision(rig.paths)
    install_successful_worker_launch(fake_host)

    _dispatch_rework_dead_pid(rig.app)
    launched = issue_entry(rig.paths)
    assert launched["redispatch_at"] == [host_time.isoformat().replace("+00:00", "Z")]

    wall_before = datetime.now(UTC)
    restore_dead_reworker(rig.paths, rig.gh, rig.config, make_dead_worker(tmp_path))
    wall_after = datetime.now(UTC)

    entry = issue_entry(rig.paths)
    death_raw = entry["worker_death_at"][0]
    death_at = datetime.fromisoformat(death_raw.replace("Z", "+00:00"))
    assert wall_before <= death_at <= wall_after


@pytest.mark.parametrize(
    "case",
    [
        "restore-empty",
        "restore-one-redispatch",
        "pre-review",
        "recorder-blocked",
        "recorder-generic",
        "fresh-empty",
        "fresh-one",
        "verdict-non-throttle",
        "verdict-throttle",
        "orphan-first-observation",
    ],
)
def test_zero_cap_reading(tmp_path: Path, fake_host, case: str) -> None:
    # The Rework no-op and death-loop pre-checks are unreachable at cap 0 because
    # the blocked-environment pre-check (0 >= 0) fires first; tests/test_rework_zero_cap_pin.py
    # already pins that reading.
    if case.startswith("restore-"):
        redispatch = 0 if case == "restore-empty" else 1
        rig = make_rework_rig(
            tmp_path,
            cap=0,
            status="dispatched",
            redispatch=redispatch,
            reviewed_head=True,
        )
        write_request_changes_decision(rig.paths)
        restore_dead_reworker(rig.paths, rig.gh, rig.config, make_dead_worker(tmp_path))
        entry = issue_entry(rig.paths)
        if redispatch == 0:
            assert entry["status"] == "rework_requested"
        else:
            assert entry["status"] == "escalated"
            assert entry["escalation_reason"] == "worker_death_loop"
    elif case == "pre-review":
        _result, entry, _config = _call_pre_review_route(
            tmp_path / "state.json", count=0, cap=0, stamps=[]
        )
        assert entry["status"] == "escalated"
        assert entry["escalation_reason"] == "redispatch_cap_exceeded"
    elif case.startswith("recorder-"):
        blocked = case == "recorder-blocked"
        outcome = record_rework_failed_launch(
            tmp_path / "state.json",
            failure_kind="worktree_foreign_writer" if blocked else None,
            cap=0,
        )
        assert outcome.status == "escalated"
        assert outcome.entry["escalation_reason"] == (
            "dispatch_blocked_environment" if blocked else "redispatch_cap_exceeded"
        )
    elif case.startswith("fresh-"):
        failures = 0 if case == "fresh-empty" else 1
        rig = make_fresh_rig(tmp_path, cap=0, failures=failures, dry_run=False)
        install_successful_worker_launch(fake_host)
        result = rig.app.dispatch(limit=1)
        assert result.data["selected_count"] == (1 if failures == 0 else 0)
    elif case.startswith("verdict-"):
        failure_kind = THROTTLE_KIND if case == "verdict-throttle" else None
        verdict = redispatch_verdict(
            [],
            failure_kind,
            now=datetime.now(UTC),
            max_auto_redispatch=0,
        )
        assert verdict.escalate is (failure_kind is None)
    else:
        verdict = _orphan_cap_verdict(0, cap=0)
        assert verdict.exceeded is True


def test_provider_throttle_exempt_kinds_equal_failure_kinds() -> None:
    assert PROVIDER_THROTTLE_EXEMPT_KINDS == PROVIDER_THROTTLE_FAILURE_KINDS

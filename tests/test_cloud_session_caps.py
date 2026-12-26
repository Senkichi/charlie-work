"""Cloud sessions are counted against their own cap, not the host's session caps.

``claude-cloud`` workers run off the fleet host (``HarnessCapabilities.remote``), so
they must not eat ``fleet.global_max_concurrent_sessions`` slots, and local workers
must not eat the cloud cap. The cloud cap is 0 when ``cloud.enabled`` is false or
``cloud.trigger_id`` or ``cloud.fire_token_env`` is empty (the repo has no cloud task to
fire, or no token to fire it with), whatever ``fleet.max_concurrent_sessions_by_harness``
says; otherwise that map's entry for the harness, else ``cloud.max_concurrent_sessions``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from _fakes_github import FakeGitHub
from charlie_work.cloud_config import CloudConfig
from charlie_work.config import (
    DispatchConfig,
    FleetConfig,
    OrchestratorConfig,
    WorkerRoleConfig,
)
from charlie_work.fleet_harness_caps import effective_harness_caps
from charlie_work.harnesses import HARNESS_REGISTRY, HarnessCapabilities
from charlie_work.host.fakes import FakeSessionCounter
from charlie_work.live_session_count import host_live_count
from charlie_work.paths import runtime_paths
from charlie_work import role_quota_ledger
from charlie_work.adapters import AdapterSettings, SessionRequest
from charlie_work.role_chain import RoleEntry
from charlie_work.state import load_state, save_state, set_throttled_until
from charlie_work.worker_launch_gate import (
    CLAMPED_BY_HARNESS_MAX,
    WorkerLaunchPermit,
    _LaunchLedger,
    _tier_groups,
    issue_worker_launch_permit,
    try_acquire_fleet_lock,
)
from charlie_work.worker_launch_gates import lock_free_launch_gates
from charlie_work.workflow import OrchestratorApp

CLOUD = RoleEntry("claude-cloud", "claude-sonnet-5-5")
LOCAL = RoleEntry("claude-code", "claude-sonnet-5-5")
TOKEN_ENV = "TOKEN_ENV_PLACEHOLDER"
PREFIX = ("wrapper-placeholder", "run", TOKEN_ENV, "--")
WITH_TASK = CloudConfig(trigger_id="task-1", fire_token_env=TOKEN_ENV, launch_prefix=PREFIX)


def _config(
    *chain: RoleEntry,
    cloud: CloudConfig = WITH_TASK,
    caps: Mapping[str, int] | None = None,
    total_cap: int = 0,
) -> OrchestratorConfig:
    primary, *fallbacks = chain
    return OrchestratorConfig(
        worker=WorkerRoleConfig(
            harness=primary.harness, model=primary.model, fallbacks=tuple(fallbacks)
        ),
        # The tree-headroom term ships ON and would clamp a 5-wide request on a small
        # host; pin both host-load knobs to 0 so only the caps under test act.
        dispatch=DispatchConfig(
            default_limit=5,
            host_load_max_pytest_processes=0,
            host_load_max_pytest_trees=0,
        ),
        fleet=FleetConfig(
            global_max_concurrent_sessions=total_cap,
            max_concurrent_sessions_by_harness=caps or {},
        ),
        cloud=cloud,
    )


def _app(tmp_path: Path, config: OrchestratorConfig) -> OrchestratorApp:
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.root.mkdir(parents=True, exist_ok=True)
    gh = FakeGitHub()
    gh.issues[0]["labels"] = [{"name": "automated-ready"}]
    return OrchestratorApp(tmp_path, paths, config, gh, fleet_dir_override=str(tmp_path / "fleet"))


def _live(fake_host, *, cloud: int = 0, local: int = 0) -> FakeSessionCounter:
    """Script the fleet census: ``cloud`` claude-cloud and ``local`` claude-code workers.

    The total includes both, as the real walker's does; the governor is what keeps
    the remote ones out of the host cap.
    """
    by_kind = {k: v for k, v in {"claude-cloud": cloud, "claude-code": local}.items() if v}
    total = cloud + local
    counter = FakeSessionCounter(
        fleet_workers=(total, []),
        fleet_workers_with_adapter_kinds=(total, by_kind, []),
    )
    fake_host(sessions=counter)
    return counter


def _permit(app: OrchestratorApp, requested: int = 5) -> WorkerLaunchPermit:
    permit = issue_worker_launch_permit(app, requested)
    assert isinstance(permit, WorkerLaunchPermit), permit
    return permit


# --- the two counts are kept apart ---------------------------------------------------


def test_remote_sessions_do_not_count_against_the_host_cap(tmp_path: Path, fake_host) -> None:
    _live(fake_host, cloud=3)
    app = _app(tmp_path, _config(LOCAL, total_cap=3))
    with _permit(app, 3) as permit:  # the whole host cap is free
        assert permit.max_launches == 3
        assert permit.role_selection.entry == LOCAL
        assert permit.governor.clamped_by is None
        assert permit.governor.fleet_live_count == 0


def test_local_sessions_still_count_against_the_host_cap(tmp_path: Path, fake_host) -> None:
    _live(fake_host, cloud=2, local=3)
    app = _app(tmp_path, _config(LOCAL, total_cap=3))
    with _permit(app) as permit:
        assert permit.max_launches == 0
        assert permit.governor.clamped_by == "fleet_max"
        assert permit.governor.fleet_live_count == 3


def test_local_sessions_do_not_count_against_the_cloud_cap(tmp_path: Path, fake_host) -> None:
    _live(fake_host, local=3)
    app = _app(
        tmp_path,
        _config(
            CLOUD,
            cloud=CloudConfig(
                trigger_id="t",
                fire_token_env=TOKEN_ENV,
                launch_prefix=PREFIX,
                max_concurrent_sessions=2,
            ),
        ),
    )
    with _permit(app) as permit:
        assert permit.role_selection.entry == CLOUD
        assert permit.max_launches == 2  # the whole cloud cap is free
        assert permit.governor.harness_live_counts == {"claude-cloud": 0}


# --- the cloud cap -------------------------------------------------------------------


def _assert_cloud_is_passed_over(
    tmp_path: Path,
    fake_host,
    cloud: CloudConfig,
    live: int,
    caps: Mapping[str, int] | None = None,
) -> None:
    """A cloud-first chain moves to its next entry; a lone cloud entry defers."""
    _live(fake_host, cloud=live)
    chained = _app(tmp_path / "chained", _config(CLOUD, LOCAL, cloud=cloud, caps=caps))
    with _permit(chained) as permit:
        assert permit.role_selection.entry == LOCAL
        assert permit.role_selection.is_fallback
        assert [item.entry for item in permit.role_selection.capped] == [CLOUD]
        assert permit.max_launches == 5
        assert permit.governor.clamped_by is None
    alone = _app(tmp_path / "alone", _config(CLOUD, cloud=cloud, caps=caps))
    with _permit(alone) as permit:
        assert permit.max_launches == 0
        assert permit.governor.clamped_by == CLAMPED_BY_HARNESS_MAX


def test_cloud_cap_is_enforced(tmp_path: Path, fake_host) -> None:
    _assert_cloud_is_passed_over(
        tmp_path,
        fake_host,
        CloudConfig(
            trigger_id="t",
            fire_token_env=TOKEN_ENV,
            launch_prefix=PREFIX,
            max_concurrent_sessions=2,
        ),
        live=2,
    )


def test_cloud_cap_leaves_the_free_slots(tmp_path: Path, fake_host) -> None:
    _live(fake_host, cloud=1)
    app = _app(
        tmp_path,
        _config(
            CLOUD,
            cloud=CloudConfig(
                trigger_id="t",
                fire_token_env=TOKEN_ENV,
                launch_prefix=PREFIX,
                max_concurrent_sessions=2,
            ),
        ),
    )
    with _permit(app) as permit:
        assert permit.role_selection.entry == CLOUD
        assert permit.max_launches == 1
        assert permit.governor.clamped_by == CLAMPED_BY_HARNESS_MAX


def test_cloud_disabled_behaves_as_cap_zero(tmp_path: Path, fake_host) -> None:
    _assert_cloud_is_passed_over(
        tmp_path,
        fake_host,
        CloudConfig(enabled=False, trigger_id="t", fire_token_env=TOKEN_ENV, launch_prefix=PREFIX),
        live=0,
    )


def test_cloud_without_a_trigger_behaves_as_cap_zero(tmp_path: Path, fake_host) -> None:
    default = CloudConfig(fire_token_env=TOKEN_ENV, launch_prefix=PREFIX)
    assert default.trigger_id == ""
    _assert_cloud_is_passed_over(tmp_path, fake_host, default, live=0)


def test_a_whitespace_trigger_is_no_trigger(tmp_path: Path, fake_host) -> None:
    _assert_cloud_is_passed_over(
        tmp_path,
        fake_host,
        CloudConfig(trigger_id="  ", fire_token_env=TOKEN_ENV, launch_prefix=PREFIX),
        live=0,
    )


@pytest.mark.parametrize("token_env", ["", "   "])
def test_a_trigger_without_a_token_variable_behaves_as_cap_zero(
    tmp_path: Path, fake_host, token_env: str
) -> None:
    cloud = CloudConfig(trigger_id="t", fire_token_env=token_env)
    _assert_cloud_is_passed_over(tmp_path, fake_host, cloud, live=0)


@pytest.mark.parametrize("prefix", [(), ("",), ("  ", "run")])
def test_a_token_variable_with_no_launch_wrapper_behaves_as_cap_zero(
    tmp_path: Path, fake_host, prefix: tuple[str, ...]
) -> None:
    cloud = CloudConfig(trigger_id="t", fire_token_env=TOKEN_ENV, launch_prefix=prefix)
    _assert_cloud_is_passed_over(tmp_path, fake_host, cloud, live=0, caps={"claude-cloud": 3})
    assert effective_harness_caps(_config(CLOUD, cloud=cloud)) == {"claude-cloud": 0}


def test_a_launch_wrapper_makes_the_cloud_usable() -> None:
    cloud = CloudConfig(trigger_id="t", fire_token_env=TOKEN_ENV, launch_prefix=("wrap", "run"))

    assert effective_harness_caps(_config(CLOUD, cloud=cloud)) == {"claude-cloud": 5}


def test_a_missing_token_variable_beats_an_explicit_map_entry(tmp_path: Path, fake_host) -> None:
    _assert_cloud_is_passed_over(
        tmp_path, fake_host, CloudConfig(trigger_id="t"), live=0, caps={"claude-cloud": 3}
    )


def test_disabled_cloud_beats_an_explicit_map_entry(tmp_path: Path, fake_host) -> None:
    _assert_cloud_is_passed_over(
        tmp_path,
        fake_host,
        CloudConfig(enabled=False, trigger_id="t", fire_token_env=TOKEN_ENV, launch_prefix=PREFIX),
        live=0,
        caps={"claude-cloud": 3},
    )


def test_an_empty_trigger_beats_an_explicit_map_entry(tmp_path: Path, fake_host) -> None:
    _assert_cloud_is_passed_over(
        tmp_path,
        fake_host,
        CloudConfig(trigger_id="", fire_token_env=TOKEN_ENV, launch_prefix=PREFIX),
        live=0,
        caps={"claude-cloud": 3},
    )


def test_explicit_per_harness_cap_overrides_the_section_default(tmp_path: Path, fake_host) -> None:
    _live(fake_host, cloud=1)
    config = _config(
        CLOUD,
        LOCAL,
        caps={"claude-cloud": 1},
        cloud=CloudConfig(
            trigger_id="t",
            fire_token_env=TOKEN_ENV,
            launch_prefix=PREFIX,
            max_concurrent_sessions=5,
        ),
    )
    with _permit(_app(tmp_path, config)) as permit:
        assert permit.role_selection.entry == LOCAL  # one live, explicit cap 1: full
        assert permit.governor.harness_caps == {"claude-cloud": 1}
    _live(fake_host, cloud=0)
    with _permit(_app(tmp_path / "again", config)) as permit:
        assert permit.role_selection.entry == CLOUD
        assert permit.max_launches == 1  # not the section's 5


# --- the one cap reader ----------------------------------------------------------------


def test_a_chain_without_a_remote_harness_reads_no_cloud_cap() -> None:
    assert effective_harness_caps(_config(LOCAL)) == {}
    assert effective_harness_caps(_config(LOCAL, cloud=CloudConfig(enabled=False))) == {}


def test_a_remote_entry_anywhere_in_the_chain_reads_the_section_cap() -> None:
    config = _config(
        LOCAL,
        CLOUD,
        cloud=CloudConfig(
            trigger_id="t",
            fire_token_env=TOKEN_ENV,
            launch_prefix=PREFIX,
            max_concurrent_sessions=4,
        ),
    )
    assert effective_harness_caps(config) == {"claude-cloud": 4}


@pytest.mark.parametrize(
    "cloud",
    [
        CloudConfig(enabled=False, trigger_id="t", fire_token_env=TOKEN_ENV, launch_prefix=PREFIX),
        CloudConfig(trigger_id="", fire_token_env=TOKEN_ENV, launch_prefix=PREFIX),
        CloudConfig(trigger_id="t"),
    ],
)
def test_a_remote_entry_with_no_usable_task_reads_cap_zero(cloud: CloudConfig) -> None:
    assert effective_harness_caps(_config(CLOUD, cloud=cloud)) == {"claude-cloud": 0}


@pytest.mark.parametrize(
    "cloud",
    [
        CloudConfig(enabled=False, trigger_id="t", fire_token_env=TOKEN_ENV, launch_prefix=PREFIX),
        CloudConfig(trigger_id="", fire_token_env=TOKEN_ENV, launch_prefix=PREFIX),
    ],
)
def test_an_unusable_cloud_reads_cap_zero_whatever_the_map_says(cloud: CloudConfig) -> None:
    named_and_in_chain = _config(
        CLOUD, LOCAL, caps={"claude-cloud": 3, "devin-shell": 2}, cloud=cloud
    )
    assert effective_harness_caps(named_and_in_chain) == {"claude-cloud": 0, "devin-shell": 2}
    named_only = _config(LOCAL, caps={"claude-cloud": 3}, cloud=cloud)
    assert effective_harness_caps(named_only) == {"claude-cloud": 0}


def test_the_explicit_map_entry_wins_and_other_entries_pass_through() -> None:
    config = _config(CLOUD, caps={"claude-cloud": 1, "devin-shell": 2})
    assert effective_harness_caps(config) == {"claude-cloud": 1, "devin-shell": 2}


# --- a harness whose every cap is zero needs no fleet accounting ---------------------


def _refuse_the_lock(_fleet_dir_override: str | None) -> None:
    raise AssertionError("the fleet launch lock was taken")


@pytest.mark.parametrize(
    "cloud",
    [
        CloudConfig(enabled=False, trigger_id="t", fire_token_env=TOKEN_ENV, launch_prefix=PREFIX),
        CloudConfig(fire_token_env=TOKEN_ENV, launch_prefix=PREFIX),
        CloudConfig(trigger_id="t"),
    ],
    ids=["disabled", "no-trigger", "no-token-variable"],
)
def test_caps_that_are_all_zero_take_no_fleet_lock_and_walk_nothing(
    tmp_path: Path, fake_host, cloud: CloudConfig
) -> None:
    counter = _live(fake_host)
    app = _app(tmp_path, _config(CLOUD, LOCAL, cloud=cloud))
    assert effective_harness_caps(app.config) == {"claude-cloud": 0}

    permit = issue_worker_launch_permit(app, 5, acquire=_refuse_the_lock)

    assert isinstance(permit, WorkerLaunchPermit), permit
    with permit:
        assert permit.role_selection.entry == LOCAL
        assert permit.max_launches == 5
    assert "fleet_live_workers_with_adapter_kinds" not in [name for name, _ in counter.calls]


def test_a_cap_above_zero_still_takes_the_fleet_lock_and_walks(tmp_path: Path, fake_host) -> None:
    counter = _live(fake_host)
    app = _app(tmp_path, _config(CLOUD, LOCAL))
    locks: list[str | None] = []

    def recording(fleet_dir_override: str | None):
        locks.append(fleet_dir_override)
        return try_acquire_fleet_lock(fleet_dir_override)

    permit = issue_worker_launch_permit(app, 5, acquire=recording)

    assert isinstance(permit, WorkerLaunchPermit), permit
    with permit:
        assert permit.role_selection.entry == CLOUD
    assert locks
    assert "fleet_live_workers_with_adapter_kinds" in [name for name, _ in counter.calls]


def test_remoteness_is_read_from_the_registry_not_from_a_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(
        HARNESS_REGISTRY,
        "elsewhere",
        HarnessCapabilities(worker=True, review=False, adapter_kind="elsewhere", remote=True),
    )
    config = _config(
        RoleEntry("elsewhere", "m"),
        cloud=CloudConfig(trigger_id="t", fire_token_env=TOKEN_ENV, launch_prefix=PREFIX),
    )
    assert effective_harness_caps(config) == {"elsewhere": 5}
    assert host_live_count(7, {"elsewhere": 3, "claude-code": 2}) == 4


# --- a cap-0 first entry in the lock-free gates ------------------------------------------


def _cap0_chain_app(tmp_path: Path, *, total_cap: int = 0) -> OrchestratorApp:
    """Cloud first, but unusable in this repo: its effective ceiling is exactly 0."""
    cloud = CloudConfig(trigger_id="task-1")
    config = _config(CLOUD, LOCAL, cloud=cloud, total_cap=total_cap)
    app = _app(tmp_path, config)
    assert effective_harness_caps(config) == {"claude-cloud": 0}
    return app


def test_cap0_first_chain_preserves_the_ledger_deferral_without_the_fleet_lock(
    tmp_path: Path, fake_host
) -> None:
    _live(fake_host)
    app = _cap0_chain_app(tmp_path, total_cap=4)
    until = (datetime.now(UTC) + timedelta(hours=1)).replace(microsecond=0)
    assert role_quota_ledger.record_restriction(
        LOCAL.harness, LOCAL.model, until, reason="quota_exhausted", source="test"
    )

    selection, deferral = lock_free_launch_gates(app)

    assert selection is not None and selection.exhausted
    assert [item.entry for item in selection.capped] == [CLOUD]
    assert [item.entry for item in selection.skipped] == [LOCAL]
    assert deferral is not None
    assert deferral.reason == "provider_throttled"
    assert deferral.extra["chain_retry_at"] == until.isoformat().replace("+00:00", "Z")
    assert deferral.throttled_until == deferral.extra["chain_retry_at"]

    decision = issue_worker_launch_permit(app, 5, acquire=_refuse_the_lock)
    assert not isinstance(decision, WorkerLaunchPermit)
    assert decision.reason == "provider_throttled"
    assert decision.extra["chain_retry_at"] == deferral.extra["chain_retry_at"]


def test_cap0_first_chain_lock_free_selection_lands_on_the_unlocked_local_entry(
    tmp_path: Path, fake_host
) -> None:
    _live(fake_host)
    app = _cap0_chain_app(tmp_path)

    selection, deferral = lock_free_launch_gates(app)

    assert deferral is None
    assert selection is not None
    assert selection.entry == LOCAL
    assert selection.is_fallback
    assert [item.entry for item in selection.capped] == [CLOUD]


def test_empty_pass_reports_the_local_harness_fleet_throttle_window(
    tmp_path: Path, fake_host
) -> None:
    _live(fake_host)
    app = _cap0_chain_app(tmp_path / "launching")
    app.gh.issues = []  # the empty-pass lane: no ready issue can launch
    peer = _cap0_chain_app(tmp_path / "peer")
    fleet = Path(str(app.fleet_dir_override))
    fleet.mkdir(parents=True, exist_ok=True)
    (fleet / "fleet.json").write_text(
        json.dumps({"repos": {"o/peer": {"state_dir": str(peer.paths.state_file.parent)}}}),
        encoding="utf-8",
    )
    until = (datetime.now(UTC) + timedelta(hours=1)).replace(microsecond=0)
    save_state(
        peer.paths.state_file,
        set_throttled_until(
            load_state(peer.paths.state_file),
            until.isoformat().replace("+00:00", "Z"),
            reason="rate_limited",
            adapter_kind="claude-code",
            source="test",
        ),
    )

    result = app.dispatch()

    assert result.ok is False
    assert result.data["deferred_reason"] == "provider_throttled_fleet"
    assert result.data["throttled_until"] == until.isoformat()


def test_a_tier_label_skips_a_cap0_family_entry_and_serves_the_local_one(
    tmp_path: Path, fake_host
) -> None:
    _live(fake_host)
    app = _cap0_chain_app(tmp_path)
    selection, deferral = lock_free_launch_gates(app)
    assert deferral is None and selection is not None
    request = SessionRequest(
        issue_number=123,
        issue_title="tiered",
        prompt_path=Path("prompt.md"),
        branch_name="agent/issue-123",
        labels=("automated-ready", "model:sonnet"),
    )

    groups = _tier_groups(
        app,
        selection,
        AdapterSettings(adapter="claude-code", config=app.config, role="worker"),
        [request],
        _LaunchLedger(harness_free={"claude-cloud": 0}),
    )

    tiered = [
        (group_selection.entry, tier) for group_selection, tier, members in groups if members
    ]
    assert tiered == [(LOCAL, "sonnet")]


# --- the host count --------------------------------------------------------------------


def test_host_live_count_leaves_out_remote_kinds_and_ghosts_stay_in() -> None:
    # 6 live: 2 cloud, 3 local sidecars, 1 ghost (counted in the total, never in a kind).
    assert host_live_count(6, {"claude-cloud": 2, "claude-code": 3}) == 4
    assert host_live_count(0, {}) == 0
    assert host_live_count(2, {"claude-cloud": 5}) == 0  # never negative


def test_the_census_total_still_counts_remote_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Self-deploy and boot repair defer on this total: the watcher runs from the venv."""
    from charlie_work import live_session_count

    class _View:
        def __init__(self, adapter_kind: str, issue_number: int) -> None:
            self.adapter_kind = adapter_kind
            self.issue_number = issue_number

        def is_alive(self) -> bool:
            return True

    views = [_View("claude-cloud", 1), _View("claude-cloud", 2), _View("claude-code", 3)]
    monkeypatch.setattr("charlie_work.worker.iter_workers", lambda _dir: views)
    total, counts = live_session_count.count_live_sessions_with_adapter_kinds(
        tmp_path, None, live_session_count.WORKER_LANE
    )
    assert (total, counts) == (3, {"claude-cloud": 2, "claude-code": 1})
    assert host_live_count(total, counts) == 1

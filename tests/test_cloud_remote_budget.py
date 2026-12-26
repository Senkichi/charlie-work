"""A full host does not hold back a launch that runs off the host.

``fleet.global_max_concurrent_sessions`` and the host-load term protect this
machine. A session of a ``remote`` harness spends neither, so a fresh launch whose
role-chain entry is remote is bounded by the terms that bind a session wherever it
runs (the per-repo cap, open-PR backpressure, CI headroom) and by the harness's own
cap, not by how many local sessions are live. Launches that do land on this host
keep the host's limit.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from _fakes_github import FakeGitHub
from charlie_work.cloud_config import CloudConfig
from charlie_work.concurrency_governor_result import ConcurrencyGovernorResult
from charlie_work.config import (
    DispatchConfig,
    FleetConfig,
    OrchestratorConfig,
    WorkerRoleConfig,
)
from charlie_work.adapters import SessionDispatchResult
from charlie_work.host.fakes import FakeSessionCounter, FakeWorkerLauncher
from charlie_work.host_load import HostLoad
from charlie_work.instrumentation import query_events
from charlie_work.model_tier import HOST_CAP as HOST_CAP_REASON
from charlie_work.orchestration import reap_dispatch
from charlie_work.paths import runtime_paths
from charlie_work.role_chain import RoleEntry
from charlie_work.worker_launch_gate import (
    CLAMPED_BY_HARNESS_MAX,
    WorkerLaunchPermit,
    _refusal_reason,
    issue_worker_launch_permit,
)
from charlie_work.workflow import OrchestratorApp

CLOUD = RoleEntry("claude-cloud", "claude-sonnet-5-5")
LOCAL = RoleEntry("claude-code", "claude-sonnet-5-5")
LOCAL_OPUS = RoleEntry("claude-code", "claude-opus-5-5")
TOKEN_ENV = "TOKEN_ENV_PLACEHOLDER"
HOST_CAP = 3


def _config(
    *chain: RoleEntry, cloud_cap: int = 5, dispatch: DispatchConfig | None = None
) -> OrchestratorConfig:
    primary, *fallbacks = chain
    return OrchestratorConfig(
        worker=WorkerRoleConfig(
            harness=primary.harness, model=primary.model, fallbacks=tuple(fallbacks)
        ),
        dispatch=dispatch
        or DispatchConfig(
            default_limit=5, host_load_max_pytest_processes=0, host_load_max_pytest_trees=0
        ),
        fleet=FleetConfig(global_max_concurrent_sessions=HOST_CAP),
        cloud=CloudConfig(
            trigger_id="task-1",
            fire_token_env=TOKEN_ENV,
            launch_prefix=("wrapper-placeholder", "run", TOKEN_ENV, "--"),
            max_concurrent_sessions=cloud_cap,
        ),
    )


def _app(tmp_path: Path, config: OrchestratorConfig, *, dry_run: bool = False) -> OrchestratorApp:
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.root.mkdir(parents=True, exist_ok=True)
    gh = FakeGitHub()
    gh.issues[0]["labels"] = [{"name": "automated-ready"}]
    gh.prs[0]["state"] = "CLOSED"
    return OrchestratorApp(
        tmp_path, paths, config, gh, fleet_dir_override=str(tmp_path / "fleet"), dry_run=dry_run
    )


def _live(fake_host, *, cloud: int = 0, local: int = 0) -> None:
    by_kind = {k: v for k, v in {"claude-cloud": cloud, "claude-code": local}.items() if v}
    total = cloud + local
    fake_host(
        sessions=FakeSessionCounter(
            fleet_workers=(total, []),
            fleet_workers_with_adapter_kinds=(total, by_kind, []),
        )
    )


def _permit(app: OrchestratorApp, requested: int = 5, **kwargs: object) -> WorkerLaunchPermit:
    permit = issue_worker_launch_permit(app, requested, **kwargs)
    assert isinstance(permit, WorkerLaunchPermit), permit
    return permit


# --- the fresh lane's permit -----------------------------------------------------------


def test_a_full_host_leaves_a_remote_fresh_launch_its_own_budget(
    tmp_path: Path, fake_host
) -> None:
    _live(fake_host, local=HOST_CAP)
    app = _app(tmp_path, _config(CLOUD, LOCAL, cloud_cap=2))
    with _permit(app, remote_budget=True) as permit:
        assert permit.role_selection.entry == CLOUD
        assert permit.max_launches == 2
        assert permit.governor.clamped_by == CLAMPED_BY_HARNESS_MAX
        assert permit.governor.host_dispatch_limit == 0
        assert permit.governor.report_fields()["host_dispatch_limit"] == 0


def test_a_partly_free_host_does_not_shrink_a_remote_fresh_launch(
    tmp_path: Path, fake_host
) -> None:
    _live(fake_host, local=HOST_CAP - 1)
    app = _app(tmp_path, _config(CLOUD, LOCAL))
    with _permit(app, 3, remote_budget=True) as permit:
        assert permit.role_selection.entry == CLOUD
        assert permit.max_launches == 3
        assert permit.governor.clamped is False
        assert permit.governor.clamped_by is None
        assert permit.governor.host_dispatch_limit == 1


def test_the_other_lanes_keep_the_host_limit_on_a_remote_entry(tmp_path: Path, fake_host) -> None:
    _live(fake_host, local=HOST_CAP)
    app = _app(tmp_path, _config(CLOUD, LOCAL))
    with _permit(app) as permit:
        assert permit.max_launches == 0
        assert permit.governor.clamped_by == "fleet_max"
        assert permit.governor.host_dispatch_limit is None


def test_a_full_cloud_falls_back_to_the_host_and_its_limit(tmp_path: Path, fake_host) -> None:
    _live(fake_host, cloud=2, local=HOST_CAP - 1)
    app = _app(tmp_path, _config(CLOUD, LOCAL, cloud_cap=2))
    with _permit(app, remote_budget=True) as permit:
        assert permit.role_selection.entry == LOCAL
        assert permit.max_launches == 1
        assert permit.governor.clamped_by == "fleet_max"
        assert permit.governor.host_dispatch_limit is None


def test_a_full_cloud_and_a_full_host_launch_nothing(tmp_path: Path, fake_host) -> None:
    _live(fake_host, cloud=2, local=HOST_CAP)
    app = _app(tmp_path, _config(CLOUD, LOCAL, cloud_cap=2))
    with _permit(app, remote_budget=True) as permit:
        assert permit.max_launches == 0


def test_a_local_first_chain_is_unchanged_by_the_remote_budget(tmp_path: Path, fake_host) -> None:
    _live(fake_host, local=HOST_CAP)
    app = _app(tmp_path, _config(LOCAL, CLOUD))
    with _permit(app, remote_budget=True) as permit:
        assert permit.role_selection.entry == LOCAL
        assert permit.max_launches == 0
        assert permit.governor.clamped_by == "fleet_max"


def test_the_per_repo_cap_still_binds_a_remote_fresh_launch(tmp_path: Path, fake_host) -> None:
    _live(fake_host, local=HOST_CAP)
    dispatch = DispatchConfig(
        default_limit=5,
        max_concurrent_sessions=2,
        host_load_max_pytest_processes=0,
        host_load_max_pytest_trees=0,
    )
    app = _app(tmp_path, _config(CLOUD, LOCAL, dispatch=dispatch))
    with _permit(app, live_count=1, remote_budget=True) as permit:
        assert permit.role_selection.entry == CLOUD
        assert permit.max_launches == 1
        assert permit.governor.clamped_by == "max_concurrent"


def test_open_pr_backpressure_still_binds_a_remote_fresh_launch(tmp_path: Path, fake_host) -> None:
    _live(fake_host, local=HOST_CAP)
    dispatch = DispatchConfig(
        default_limit=5,
        max_open_agent_prs=2,
        host_load_max_pytest_processes=0,
        host_load_max_pytest_trees=0,
    )
    app = _app(tmp_path, _config(CLOUD, LOCAL, dispatch=dispatch))
    app.gh.prs[0]["state"] = "OPEN"  # one open agent PR of the two allowed
    with _permit(app, apply_open_pr_backpressure=True, remote_budget=True) as permit:
        assert permit.role_selection.entry == CLOUD
        assert permit.max_launches == 1
        assert permit.governor.clamped_by == "open_pr_max"


# --- what a permit on the remote budget may launch on this host ------------------------


def test_a_launch_as_configured_on_the_remote_budget_needs_host_room(
    tmp_path: Path, fake_host
) -> None:
    _live(fake_host, local=HOST_CAP)
    app = _app(tmp_path, _config(CLOUD, LOCAL))
    rescue = replace(app._adapter_settings(), role="")
    with _permit(app, remote_budget=True) as permit:
        assert _refusal_reason(permit, 1, app._adapter_settings()) is None
        reason = _refusal_reason(permit, 1, rescue)
        assert reason is not None and "host" in reason


def _spy(fake_host) -> list[tuple[str, int]]:
    """Record ``(adapter, issue number)`` for each launch instead of starting a worker."""
    calls: list[tuple[str, int]] = []

    def _fake(_repo_root, _manifest, _results, settings, requests):
        calls.extend((settings.adapter, request.issue_number) for request in requests)
        return [
            SessionDispatchResult(
                issue_number=request.issue_number,
                issue_title=request.issue_title,
                prompt_path=str(request.prompt_path),
                branch_name=request.branch_name,
                adapter=settings.adapter,
                ok=True,
                pid=999999,
                process_start_time=1.0,
            )
            for request in requests
        ]

    fake_host(worker_launch=FakeWorkerLauncher([_fake]))
    return calls


def _tier_fallbacks(app: OrchestratorApp) -> list[tuple[str, str]]:
    events = query_events(app.paths.state_file, kind="worker_model_tier_fallback")
    return [(event["payload"]["tier"], event["payload"]["reason"]) for event in events]


def test_a_tier_group_bound_for_a_full_host_rides_the_remote_entry(
    tmp_path: Path, fake_host
) -> None:
    app = _app(tmp_path, _config(CLOUD, LOCAL_OPUS))
    app.gh.issues[0]["labels"].append({"name": "model:opus"})
    calls = _spy(fake_host)
    _live(fake_host, local=HOST_CAP)
    result = app.dispatch()
    assert result.ok, result.message
    assert calls == [("claude-cloud", 123)]
    assert _tier_fallbacks(app) == [("opus", HOST_CAP_REASON)]


def test_a_tier_group_launches_on_this_host_while_it_has_room(tmp_path: Path, fake_host) -> None:
    app = _app(tmp_path, _config(CLOUD, LOCAL_OPUS))
    app.gh.issues[0]["labels"].append({"name": "model:opus"})
    calls = _spy(fake_host)
    _live(fake_host, local=HOST_CAP - 1)
    result = app.dispatch()
    assert result.ok, result.message
    assert calls == [("claude-code", 123)]
    assert _tier_fallbacks(app) == []


# --- the governor's own numbers --------------------------------------------------------


def _result(**fields: object) -> ConcurrencyGovernorResult:
    base: dict[str, object] = {
        "clamped": True,
        "max_concurrent": 0,
        "live_count": 0,
        "available_slots": 5,
        "dispatch_limit": 0,
        "fleet_max": HOST_CAP,
        "fleet_live_count": HOST_CAP,
        "clamped_by": "fleet_max",
        "requested_limit": 5,
    }
    return ConcurrencyGovernorResult(**{**base, **fields})  # type: ignore[arg-type]


def test_the_remote_limit_is_the_request_less_the_terms_that_follow_a_session() -> None:
    assert _result().remote_limit() == (5, None)
    assert _result(max_concurrent=4, live_count=1, available_slots=3).remote_limit() == (
        3,
        "max_concurrent",
    )
    assert _result(open_pr_max=4, open_pr_count=2).remote_limit() == (2, "open_pr_max")
    assert _result(ci_headroom=1, ci_headroom_ratio=0.5).remote_limit() == (1, "ci_headroom")
    both = _result(open_pr_max=4, open_pr_count=2, ci_headroom=3, ci_headroom_ratio=0.5)
    assert both.remote_limit() == (2, "open_pr_max")


def test_a_result_built_without_the_request_has_no_remote_limit() -> None:
    result = _result(requested_limit=None)
    assert result.remote_limit() is None
    assert result.on_remote_budget() is result
    assert result.fresh_wave_limit == 0


def test_the_fresh_wave_is_widened_only_by_free_remote_slots() -> None:
    assert _result().fresh_wave_limit == 0
    assert _result(remote_free=2).fresh_wave_limit == 2
    assert _result(remote_free=9).fresh_wave_limit == 5
    assert _result(dispatch_limit=3, remote_free=1).fresh_wave_limit == 3


def test_the_governor_reports_the_request_and_the_free_remote_slots(
    tmp_path: Path, fake_host
) -> None:
    _live(fake_host, cloud=1, local=HOST_CAP)
    gov = _app(tmp_path, _config(CLOUD, LOCAL, cloud_cap=4))._apply_concurrency_governor(5)
    assert (gov.dispatch_limit, gov.requested_limit, gov.remote_free) == (0, 5, 3)
    assert gov.fresh_wave_limit == 3
    local_only = _app(tmp_path / "local", _config(LOCAL))._apply_concurrency_governor(5)
    assert (local_only.remote_free, local_only.fresh_wave_limit) == (0, 0)


def test_a_remote_harness_behind_a_host_entry_offers_no_remote_slots(
    tmp_path: Path, fake_host
) -> None:
    """Selection does not move past a host entry because the host is full."""
    _live(fake_host, local=HOST_CAP)
    behind = _app(tmp_path, _config(LOCAL, CLOUD))._apply_concurrency_governor(5)
    assert (behind.remote_free, behind.fresh_wave_limit) == (0, 0)
    mapped = replace(
        _config(LOCAL),
        fleet=FleetConfig(
            global_max_concurrent_sessions=HOST_CAP,
            max_concurrent_sessions_by_harness={"claude-cloud": 4},
        ),
    )
    only_mapped = _app(tmp_path / "mapped", mapped)._apply_concurrency_governor(5)
    assert (only_mapped.remote_free, only_mapped.fresh_wave_limit) == (0, 0)


def test_a_busy_host_does_not_shrink_a_remote_fresh_launch(
    tmp_path: Path, fake_host, monkeypatch: pytest.MonkeyPatch
) -> None:
    busy = HostLoad(pytest_tree_count=9, pytest_process_count=99)
    monkeypatch.setattr(reap_dispatch, "measure_host_load", lambda *_a, **_kw: busy)
    config = _config(
        CLOUD,
        LOCAL,
        dispatch=DispatchConfig(default_limit=5, host_load_max_pytest_processes=4),
    )
    app = _app(tmp_path, config)
    _live(fake_host, local=1)
    with _permit(app, requested=3) as held:
        assert (held.max_launches, held.governor.clamped_by) == (0, "host_load")
    with _permit(app, requested=3, remote_budget=True) as permit:
        assert (permit.max_launches, permit.governor.clamped) == (3, False)
        assert permit.governor.host_dispatch_limit == 0


# --- the loop's wave budget ------------------------------------------------------------


def test_the_loop_offers_the_fresh_lane_the_remote_budget_on_a_full_host(
    tmp_path: Path, fake_host
) -> None:
    _live(fake_host, local=HOST_CAP)
    app = _app(tmp_path, _config(CLOUD, LOCAL), dry_run=True)
    result = app.loop()
    assert result.ok, result.message
    assert result.data["dispatch"]["selected_count"] == 1
    assert result.data["dispatch_rework"]["selected_count"] == 0


@pytest.mark.parametrize("chain", [(LOCAL,), (LOCAL, CLOUD)], ids=["local", "local-then-cloud"])
def test_the_loop_offers_a_host_first_chain_nothing_on_a_full_host(
    tmp_path: Path, fake_host, chain: tuple[RoleEntry, ...]
) -> None:
    _live(fake_host, local=HOST_CAP)
    app = _app(tmp_path, _config(*chain), dry_run=True)
    result = app.loop()
    assert result.ok, result.message
    assert result.data["dispatch"]["selected_count"] == 0

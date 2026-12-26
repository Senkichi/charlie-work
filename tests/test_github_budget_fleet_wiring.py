"""``fleet_loop`` hands each lane the fleet-level state path (#2439).

The lane emits ``github_budget_pass`` into whatever ``fleet_state_path`` it is
given, so a call site that dropped the argument would silently disable the
accounting. ``fleet_state_path`` is a required parameter of the lane (a missing
one is a ``TypeError``); this drives the real call site end to end and checks
the event lands in the fleet-level ``events.db``.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from _fake_transport import FakeAdapter, make_github, ok, send_via_guard
from _fleet_dispatch_fixtures import (
    _make_fleet_json,
    _patch_ci_fleet_dirty_for_hermetic_tests as _patch_ci_fleet_dirty_for_hermetic_tests,
    _patch_self_deploy_for_fleet_tests as _patch_self_deploy_for_fleet_tests,
    _per_repo_runtime_paths,
)
from charlie_work import fleet_dispatch, fleet_lanes, layout
from charlie_work.command_result import CommandResult
from charlie_work.config import OrchestratorConfig
from charlie_work.fleet_dispatch import fleet_loop
from charlie_work.fleet_lanes import REAL_LANE_PORTS
from charlie_work.fleet_paths import fleet_dir
from charlie_work.github_transport import RestRequest
from charlie_work.github_transport.guarded import UsedCursor
from charlie_work.instrumentation import close_db, query_events


def test_fleet_loop_threads_the_fleet_state_path_into_the_lane(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = tmp_path / "repo1"
    repo_root.mkdir()
    fleet_root = tmp_path / "fleet"
    _make_fleet_json(
        tmp_path,
        fleet_root,
        {
            "owner/repo1": {
                "repo_root": str(repo_root),
                "config_path": "orchestrator.config.yaml",
            }
        },
    )
    monkeypatch.setattr(
        fleet_dispatch,
        "_run_fleet_config_retirement_sweep",
        lambda *_args, **_kwargs: [],
    )

    gh, _, _ = make_github(
        tmp_path,
        http=FakeAdapter(
            "http",
            [
                ok([], headers={"X-RateLimit-Used": "7", "X-RateLimit-Reset": "9000"}),
                ok([], headers={"X-RateLimit-Used": "9", "X-RateLimit-Reset": "9000"}),
            ],
        ),
    )
    gh._transport_v2.budget._cursor = UsedCursor()

    def loop(*args, **kwargs) -> CommandResult:
        issues = RestRequest.of("GET", "repos/{owner}/{repo}/issues")
        send_via_guard(gh, issues)
        send_via_guard(gh, issues)
        return CommandResult(True, "done", {})

    app = MagicMock()
    app.gh = gh
    app.loop.side_effect = loop

    opened_state_paths = []

    def _open(repo, policy, *, fleet_state_path, **_ignored):
        opened_state_paths.append(fleet_state_path)
        return fleet_lanes.open_lane(
            repo,
            policy,
            fleet_state_path=fleet_state_path,
            ports=dataclasses.replace(
                REAL_LANE_PORTS,
                load_layered_config=lambda *_args, **_kwargs: OrchestratorConfig(),
                runtime_paths=_per_repo_runtime_paths,
                GitHub=lambda **_kwargs: gh,
                OrchestratorApp=lambda *_args, **_kwargs: app,
            ),
        )

    monkeypatch.setattr(fleet_dispatch, "open_lane", _open)

    fleet_state = layout.state_file_path(fleet_dir(override=str(fleet_root)))
    result = fleet_loop(
        fleet_dir_override=str(fleet_root),
        global_config=None,
        repos=None,
        limit=1,
        merge=True,
        dry_run=False,
        work_only=False,
    )
    try:
        assert result.ok is True
        assert opened_state_paths == [fleet_state]
        (event,) = query_events(fleet_state, kind="github_budget_pass")
    finally:
        close_db(fleet_state)
    payload = event["payload"]
    assert (payload["pass_kind"], payload["repo_key"]) == ("lane", "owner/repo1")
    assert (payload["requests"], payload["points"]) == (2, 2)

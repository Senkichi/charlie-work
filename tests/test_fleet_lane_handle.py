"""The Lane resource handle (issue #3483)."""

from __future__ import annotations

import dataclasses
from contextvars import Token
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from _fake_transport import make_github, send_via_guard
from _fleet_dispatch_fixtures import registered_repo
from charlie_work import markdown_guard
from charlie_work.command_result import CommandResult
from charlie_work.config import OrchestratorConfig, ReviewDispatchConfig
from charlie_work.fleet_lanes import Lane, LanePolicy, _run_fleet_repo_lane
from charlie_work.github_transport import RestRequest
from charlie_work.instrumentation import close_db, query_events


def test_lane_body_reads_the_lane_config_not_the_app_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = MagicMock()
    app.config = OrchestratorConfig(review_dispatch=ReviewDispatchConfig(enabled=False))
    app.repo_root = tmp_path
    app.paths.state_file = tmp_path / "repo-state.json"
    app.dispatch.return_value = CommandResult(True, "dispatched", {"selected_count": 1})
    app.dispatch_reviews.return_value = CommandResult(True, "reviews", {"selected_count": 1})
    monkeypatch.setattr("charlie_work.fleet_lanes.budget_deferral", lambda *_: None)
    lane_config = OrchestratorConfig(review_dispatch=ReviewDispatchConfig(enabled=True))

    _run_fleet_repo_lane(
        Lane.adopt(
            registered_repo(),
            app,
            app.gh,
            lane_config,
            policy=LanePolicy(),
            fleet_state_path=tmp_path / "fleet-state.json",
            lock=MagicMock(),
        ),
        work_only=True,
        limit=1,
        merge=None,
        ensure_labels=False,
    )

    app.dispatch_reviews.assert_called_once_with(1)


def test_lane_close_emits_against_the_lane_client(tmp_path: Path) -> None:
    state = tmp_path / "fleet" / "state.json"
    lane_gh, _, _ = make_github(tmp_path / "lane-repo")
    app_gh, _, _ = make_github(tmp_path / "app-repo")
    send_via_guard(lane_gh, RestRequest.of("GET", "repos/{owner}/{repo}/issues"))
    app = MagicMock()
    app.gh = app_gh
    lane = Lane.adopt(
        registered_repo("octo/hello"),
        app,
        lane_gh,
        OrchestratorConfig(),
        policy=LanePolicy(),
        fleet_state_path=state,
        lock=MagicMock(),
    )

    lane.close()

    try:
        (event,) = query_events(state, kind="github_budget_pass")
    finally:
        close_db(state)
    assert event["payload"]["pass_kind"] == "lane"
    assert event["payload"]["repo_key"] == "octo/hello"
    assert event["payload"]["requests"] == 1


def test_lane_close_is_idempotent_and_releases_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    emit = MagicMock()
    monkeypatch.setattr("charlie_work.fleet_lanes.emit_github_budget_pass", emit)
    lock = MagicMock()
    gh = MagicMock()
    lane = Lane.adopt(
        registered_repo(),
        MagicMock(),
        gh,
        OrchestratorConfig(),
        policy=LanePolicy(),
        fleet_state_path=tmp_path / "fleet-state.json",
        lock=lock,
    )

    lane.close()
    lane.close()

    emit.assert_called_once_with(
        gh, tmp_path / "fleet-state.json", pass_kind="lane", repo_key="owner/repo1"
    )
    lock.release.assert_called_once()


def test_lane_close_releases_when_emission_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    emit = MagicMock(side_effect=RuntimeError("budget write failed"))
    monkeypatch.setattr("charlie_work.fleet_lanes.emit_github_budget_pass", emit)
    lock = MagicMock()
    lane = Lane.adopt(
        registered_repo(),
        MagicMock(),
        MagicMock(),
        OrchestratorConfig(),
        policy=LanePolicy(),
        fleet_state_path=tmp_path / "fleet-state.json",
        lock=lock,
    )

    lane.close()

    lock.release.assert_called_once()


def test_lane_context_manager_closes(tmp_path: Path) -> None:
    lock = MagicMock()
    lane = Lane.adopt(
        registered_repo(),
        MagicMock(),
        MagicMock(),
        OrchestratorConfig(),
        policy=LanePolicy(),
        fleet_state_path=tmp_path / "fleet-state.json",
        lock=lock,
    )

    with lane as entered:
        assert entered is lane

    lock.release.assert_called_once()


def test_lane_body_enters_the_lane_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []

    class RecordingLane(Lane):
        def __enter__(self) -> Lane:
            events.append("enter")
            return super().__enter__()

        def __exit__(self, *exc_info: object) -> None:
            events.append("exit")
            super().__exit__(*exc_info)

    monkeypatch.setattr("charlie_work.fleet_lanes.emit_github_budget_pass", MagicMock())
    monkeypatch.setattr("charlie_work.fleet_lanes.run_wind_down", lambda _: {})
    lane = RecordingLane.adopt(
        registered_repo(),
        MagicMock(),
        MagicMock(),
        OrchestratorConfig(),
        policy=LanePolicy(),
        fleet_state_path=tmp_path / "fleet-state.json",
        lock=MagicMock(),
        retired=True,
    )

    result = _run_fleet_repo_lane(
        lane,
        work_only=False,
        limit=1,
        merge=None,
        ensure_labels=False,
    )

    assert result.ok
    assert events == ["enter", "exit"]


def test_lane_body_releases_the_lock_when_sink_unbinding_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    emit = MagicMock()
    lock = MagicMock()
    real_unbind = markdown_guard.unbind_sink

    def raise_after_unbind(token: Token[markdown_guard.Sink | None] | None) -> None:
        real_unbind(token)
        raise RuntimeError("unbind failed")

    monkeypatch.setattr("charlie_work.fleet_lanes.emit_github_budget_pass", emit)
    monkeypatch.setattr("charlie_work.fleet_lanes.run_wind_down", lambda _: {})
    monkeypatch.setattr("charlie_work.markdown_guard.unbind_sink", raise_after_unbind)
    app = MagicMock()
    app.paths.state_file = tmp_path / "repo-state.json"
    app.repo_root = tmp_path
    lane = Lane.adopt(
        registered_repo(),
        app,
        MagicMock(),
        OrchestratorConfig(),
        policy=LanePolicy(),
        fleet_state_path=tmp_path / "fleet-state.json",
        lock=lock,
        retired=True,
    )

    with pytest.raises(RuntimeError, match="unbind failed"):
        _run_fleet_repo_lane(
            lane,
            work_only=False,
            limit=1,
            merge=None,
            ensure_labels=False,
        )

    lock.release.assert_called_once()
    emit.assert_called_once()


def test_lane_policy_is_frozen() -> None:
    policy = LanePolicy()
    with pytest.raises(dataclasses.FrozenInstanceError):
        policy.drain = True  # type: ignore[misc]

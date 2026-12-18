"""The Lane opener (issue #3484)."""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import fields, replace
from pathlib import Path
from types import ModuleType

import pytest

from _fake_transport import make_github
from _local_lane_fixtures import _init_repo
from charlie_work import layout
from charlie_work.config import ConfigError
from charlie_work.fleet_lanes import (
    Lane,
    LanePolicy,
    LanePorts,
    LaneSkip,
    LaneSkipped,
    REAL_LANE_PORTS,
    late_bound_ports,
    open_lane,
)
from charlie_work.fleet_stop import apply_fleet_drain_config
from charlie_work.github import GitHub
from charlie_work.instrumentation import close_db, query_events
from charlie_work.registered_repos import RegisteredRepo, UnresolvedReason, parse_registry
from charlie_work.supervise import try_acquire_supervisor_lock

KEY = "owner/open"


def _prepare_repo(
    tmp_path: Path,
    *,
    local_issues: bool = True,
    retired: bool = False,
    config_text: str | None = None,
) -> tuple[Path, Path, Path]:
    """A real local-issues git repo, its fleet dir, and its config path."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "docs" / "issues").mkdir(parents=True)
    (repo / ".var" / "charlie-work").mkdir(parents=True)
    fleet_dir = tmp_path / "fleet"
    fleet_dir.mkdir()
    config_path = repo / "orchestrator.config.yaml"
    if config_text is None:
        config_text = (
            "local_issues:\n"
            f"  enabled: {'true' if local_issues else 'false'}\n"
            "  issues_dir: docs/issues\n"
        )
        if retired:
            config_text += "fleet:\n  retired: true\n"
    config_path.write_text(config_text, encoding="utf-8")
    return repo, fleet_dir, config_path


def _registered_repo(
    repo_root: Path | None,
    fleet_dir: Path,
    *,
    config_path: Path | None = None,
    key: str = KEY,
) -> RegisteredRepo:
    """One typed registry entry parsed from JSON text, never constructed by hand."""
    entry: dict[str, object] = {"name_with_owner": key}
    if repo_root is not None:
        entry["repo_root"] = str(repo_root)
        entry["state_dir"] = str(repo_root / ".var" / "charlie-work")
        if config_path is not None:
            entry["config_path"] = str(config_path)
    registry = parse_registry(
        json.dumps({"version": 1, "repos": {key: entry}}),
        path=fleet_dir / "fleet.json",
        fleet_dir_override=str(fleet_dir),
    )
    repo = registry.get(key)
    assert repo is not None
    return repo


@contextmanager
def _closing(result: Lane | LaneSkipped) -> Iterator[Lane | LaneSkipped]:
    try:
        yield result
    finally:
        if isinstance(result, Lane):
            result.close()


def _fleet_state_path(fleet_dir: Path) -> Path:
    return fleet_dir / "state.json"


def _state_root(repo: Path) -> Path:
    return repo / ".var" / "charlie-work"


def _assert_lock_free(repo: Path) -> None:
    lock = try_acquire_supervisor_lock(layout.supervisor_lock_path(_state_root(repo)))
    assert lock is not None, "the repo supervisor lock must be free"
    lock.release()


def test_open_lane_silences_notify_and_copies_drain(tmp_path: Path) -> None:
    repo_root, fleet_dir, config_path = _prepare_repo(tmp_path)
    repo = _registered_repo(repo_root, fleet_dir, config_path=config_path)
    loaded = []

    def recording_load(*args: object, **kwargs: object):
        config = REAL_LANE_PORTS.load_layered_config(*args, **kwargs)
        loaded.append(config)
        return config

    ports = replace(REAL_LANE_PORTS, load_layered_config=recording_load)

    with _closing(
        open_lane(repo, LanePolicy(), fleet_state_path=_fleet_state_path(fleet_dir), ports=ports)
    ) as opened:
        assert isinstance(opened, Lane)
        assert opened.config.notify.enabled is False
        assert opened.raw_config is loaded[0]
        silenced = replace(loaded[0], notify=replace(loaded[0].notify, enabled=False))
        assert opened.config == silenced

    with _closing(
        open_lane(
            repo,
            LanePolicy(drain=True),
            fleet_state_path=_fleet_state_path(fleet_dir),
            ports=ports,
        )
    ) as draining:
        assert isinstance(draining, Lane)
        assert draining.raw_config is loaded[1]
        silenced = replace(loaded[1], notify=replace(loaded[1].notify, enabled=False))
        assert draining.config == apply_fleet_drain_config(silenced)


def test_open_lane_stale_when_root_unrecorded(tmp_path: Path) -> None:
    fleet_dir = tmp_path / "fleet"
    fleet_dir.mkdir()
    repo = _registered_repo(None, fleet_dir)

    skipped = open_lane(repo, LanePolicy(), fleet_state_path=_fleet_state_path(fleet_dir))

    assert isinstance(skipped, LaneSkipped)
    assert skipped.reason is LaneSkip.STALE
    assert skipped.unresolved is not None
    assert skipped.unresolved.reason is UnresolvedReason.NO_REPO_ROOT
    assert skipped.unresolved.detail == "repo_root not recorded"


def test_open_lane_stale_when_root_missing(tmp_path: Path) -> None:
    fleet_dir = tmp_path / "fleet"
    fleet_dir.mkdir()
    missing = tmp_path / "missing-repo"
    repo = _registered_repo(missing, fleet_dir)

    skipped = open_lane(repo, LanePolicy(), fleet_state_path=_fleet_state_path(fleet_dir))

    assert isinstance(skipped, LaneSkipped)
    assert skipped.reason is LaneSkip.STALE
    assert skipped.unresolved is not None
    assert skipped.unresolved.reason is UnresolvedReason.REPO_ROOT_MISSING
    assert skipped.unresolved.detail == str(missing)


def test_open_lane_second_open_is_lock_held_until_close(tmp_path: Path) -> None:
    repo_root, fleet_dir, config_path = _prepare_repo(tmp_path)
    repo = _registered_repo(repo_root, fleet_dir, config_path=config_path)

    first = open_lane(repo, LanePolicy(), fleet_state_path=_fleet_state_path(fleet_dir))
    try:
        assert isinstance(first, Lane)
        second = open_lane(repo, LanePolicy(), fleet_state_path=_fleet_state_path(fleet_dir))
        try:
            assert isinstance(second, LaneSkipped)
            assert second.reason is LaneSkip.LOCK_HELD
            assert second.raw_config is not None
            assert second.retired is False
        finally:
            if isinstance(second, Lane):
                second.close()
    finally:
        if isinstance(first, Lane):
            first.close()

    with _closing(
        open_lane(repo, LanePolicy(), fleet_state_path=_fleet_state_path(fleet_dir))
    ) as third:
        assert isinstance(third, Lane)


def test_lane_close_records_one_lane_budget_row_then_releases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root, fleet_dir, config_path = _prepare_repo(tmp_path)
    repo = _registered_repo(repo_root, fleet_dir, config_path=config_path)
    lane_github, _http, _gh = make_github(repo_root)

    def github_port(
        _repo_root: Path,
        _config: object,
        *,
        github: object,
        dry_run: bool = False,
    ) -> object:
        return lane_github

    monkeypatch.setattr(GitHub, "validate_field_lists", lambda self: None)
    ports = replace(REAL_LANE_PORTS, github_client_for=github_port)
    state_path = _fleet_state_path(fleet_dir)

    with _closing(
        open_lane(repo, LanePolicy(), fleet_state_path=state_path, ports=ports)
    ) as opened:
        assert isinstance(opened, Lane)
        assert opened.gh is lane_github
        lane_github.run(["api", "repos/{owner}/{repo}/issues"])

    try:
        events = query_events(state_path, kind="github_budget_pass")
    finally:
        close_db(state_path)
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["pass_kind"] == "lane"
    assert payload["repo_key"] == KEY
    assert payload["requests"] == 1
    _assert_lock_free(repo_root)


def test_open_lane_config_error_is_open_failed_and_lock_free(tmp_path: Path) -> None:
    repo_root, fleet_dir, config_path = _prepare_repo(tmp_path, config_text="bogus_section: {}\n")
    repo = _registered_repo(repo_root, fleet_dir, config_path=config_path)

    skipped = open_lane(repo, LanePolicy(), fleet_state_path=_fleet_state_path(fleet_dir))

    assert isinstance(skipped, LaneSkipped)
    assert skipped.reason is LaneSkip.OPEN_FAILED
    assert isinstance(skipped.error, ConfigError)
    assert skipped.raw_config is None
    _assert_lock_free(repo_root)


def test_open_lane_failure_after_config_carries_raw_config(tmp_path: Path) -> None:
    repo_root, fleet_dir, config_path = _prepare_repo(tmp_path)
    repo = _registered_repo(repo_root, fleet_dir, config_path=config_path)
    loaded = []

    def recording_load(*args: object, **kwargs: object):
        config = REAL_LANE_PORTS.load_layered_config(*args, **kwargs)
        loaded.append(config)
        return config

    def raising_runtime_paths(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("paths boom")

    ports = replace(
        REAL_LANE_PORTS,
        load_layered_config=recording_load,
        runtime_paths=raising_runtime_paths,
    )

    skipped = open_lane(
        repo, LanePolicy(), fleet_state_path=_fleet_state_path(fleet_dir), ports=ports
    )

    assert isinstance(skipped, LaneSkipped)
    assert skipped.reason is LaneSkip.OPEN_FAILED
    assert isinstance(skipped.error, RuntimeError)
    assert str(skipped.error) == "paths boom"
    assert skipped.raw_config is loaded[0]
    assert skipped.retired is None
    _assert_lock_free(repo_root)


def test_open_lane_app_failure_releases_the_lock(tmp_path: Path) -> None:
    repo_root, fleet_dir, config_path = _prepare_repo(tmp_path)
    repo = _registered_repo(repo_root, fleet_dir, config_path=config_path)

    def raise_app_error(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("app boom")

    ports = replace(REAL_LANE_PORTS, OrchestratorApp=raise_app_error)
    skipped = open_lane(
        repo, LanePolicy(), fleet_state_path=_fleet_state_path(fleet_dir), ports=ports
    )

    assert isinstance(skipped, LaneSkipped)
    assert skipped.reason is LaneSkip.OPEN_FAILED
    assert isinstance(skipped.error, RuntimeError)
    assert str(skipped.error) == "app boom"
    assert skipped.raw_config is not None
    assert skipped.retired is False
    _assert_lock_free(repo_root)

    def raise_interrupt(*_args: object, **_kwargs: object) -> object:
        raise KeyboardInterrupt()

    interrupting_ports = replace(REAL_LANE_PORTS, OrchestratorApp=raise_interrupt)
    with pytest.raises(KeyboardInterrupt):
        open_lane(
            repo,
            LanePolicy(),
            fleet_state_path=_fleet_state_path(fleet_dir),
            ports=interrupting_ports,
        )
    _assert_lock_free(repo_root)


def test_open_lane_retired_quiescent_skips_before_the_lock(tmp_path: Path) -> None:
    repo_root, fleet_dir, config_path = _prepare_repo(tmp_path, retired=True)
    repo = _registered_repo(repo_root, fleet_dir, config_path=config_path)
    lock_calls = []

    def recording_lock(path: Path) -> object:
        lock_calls.append(path)
        return REAL_LANE_PORTS.try_acquire_supervisor_lock(path)

    ports = replace(REAL_LANE_PORTS, try_acquire_supervisor_lock=recording_lock)

    skipped = open_lane(
        repo, LanePolicy(), fleet_state_path=_fleet_state_path(fleet_dir), ports=ports
    )

    assert isinstance(skipped, LaneSkipped)
    assert skipped.reason is LaneSkip.RETIRED_QUIESCENT
    assert skipped.retired is True
    assert skipped.raw_config is not None
    assert lock_calls == []


def test_open_lane_call_shapes(tmp_path: Path) -> None:
    repo_root, fleet_dir, config_path = _prepare_repo(tmp_path, local_issues=False)
    repo = _registered_repo(repo_root, fleet_dir, config_path=config_path)
    load_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    github_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    app_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    fake_github = object()
    fake_app = object()

    def recording_load(*args: object, **kwargs: object):
        load_calls.append((args, kwargs))
        return REAL_LANE_PORTS.load_layered_config(*args, **kwargs)

    def recording_github(*args: object, **kwargs: object) -> object:
        github_calls.append((args, kwargs))
        return fake_github

    def recording_app(*args: object, **kwargs: object) -> object:
        app_calls.append((args, kwargs))
        return fake_app

    ports = replace(
        REAL_LANE_PORTS,
        load_layered_config=recording_load,
        GitHub=recording_github,
        OrchestratorApp=recording_app,
    )
    policy = LanePolicy(dry_run=True, drain=True, ignore_pause=True)

    with _closing(
        open_lane(repo, policy, fleet_state_path=_fleet_state_path(fleet_dir), ports=ports)
    ) as opened:
        assert isinstance(opened, Lane)
        ((load_args, load_kwargs),) = load_calls
        assert load_args == (repo_root, repo.config_path)
        assert load_kwargs == {"fleet_dir_override": str(fleet_dir)}

        ((github_args, github_kwargs),) = github_calls
        assert github_args == ()
        assert set(github_kwargs) == {"repo_root", "runtime", "dry_run"}
        assert github_kwargs["repo_root"] == repo_root
        assert github_kwargs["runtime"] is opened.config.runtime
        assert github_kwargs["dry_run"] is True

        ((app_args, app_kwargs),) = app_calls
        assert len(app_args) == 4
        assert app_args[0] == repo_root
        assert app_args[2] is opened.config
        assert app_args[2].notify.enabled is False
        assert app_args[2].review_dispatch.enabled is False
        assert app_args[3] is fake_github
        assert app_kwargs == {
            "dry_run": True,
            "fleet_dir_override": str(fleet_dir),
            "ignore_pause": True,
        }
        assert opened.app is fake_app


def test_late_bound_ports_resolve_at_call_time(monkeypatch: pytest.MonkeyPatch) -> None:
    module = ModuleType("lane_ports_fake")
    monkeypatch.setitem(sys.modules, module.__name__, module)
    ports = late_bound_ports(module.__name__)
    calls: dict[str, list[tuple[tuple[object, ...], dict[str, object]]]] = {}

    for port_field in fields(LanePorts):
        name = port_field.name

        def fake(
            *args: object,
            _name: str = name,
            **kwargs: object,
        ) -> tuple[str, tuple[object, ...], dict[str, object]]:
            calls.setdefault(_name, []).append((args, kwargs))
            return _name, args, kwargs

        setattr(module, name, fake)

    for port_field in fields(LanePorts):
        marker = object()
        result = getattr(ports, port_field.name)("positional", marker=marker)
        assert result == (port_field.name, ("positional",), {"marker": marker})

    assert set(calls) == {port_field.name for port_field in fields(LanePorts)}

    def replacement(*_args: object, **_kwargs: object) -> str:
        return "replacement"

    module.load_layered_config = replacement
    assert ports.load_layered_config("anything") == "replacement"


def test_late_bound_ports_missing_name_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    module = ModuleType("lane_ports_missing_fake")
    monkeypatch.setitem(sys.modules, module.__name__, module)
    ports = late_bound_ports(module.__name__)

    with pytest.raises(AttributeError):
        ports.load_layered_config()

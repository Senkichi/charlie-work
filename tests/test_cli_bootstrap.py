from __future__ import annotations

from pathlib import Path

import pytest

from _cli_fixtures import _FakeGitHub
from charlie_work import cli
from charlie_work.config import (
    ConfigError,
    OrchestratorConfig,
)
from charlie_work.paths import runtime_paths


def _fake_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / ".git").mkdir(exist_ok=True)
    return root


def test_config_from_another_repo_is_refused(tmp_path: Path) -> None:
    repo_a = _fake_repo(tmp_path / "charlie-work")
    repo_b = _fake_repo(tmp_path / "job-cannon")
    foreign_config = repo_b / "orchestrator.config.yaml"
    foreign_config.write_text("runtime:\n  state_dir: .var/charlie-work\n", encoding="utf-8")

    with pytest.raises(ConfigError) as excinfo:
        cli._assert_config_repo_matches(foreign_config, repo_a)

    message = str(excinfo.value)
    assert str(repo_b) in message
    assert str(repo_a) in message
    assert "--repo" in message


def test_config_from_the_same_repo_is_allowed(tmp_path: Path) -> None:
    repo = _fake_repo(tmp_path / "charlie-work")
    own_config = repo / "orchestrator.config.yaml"
    own_config.write_text("runtime:\n  state_dir: .var/charlie-work\n", encoding="utf-8")

    cli._assert_config_repo_matches(own_config, repo)


def test_config_outside_any_git_repo_is_allowed(tmp_path: Path) -> None:
    repo = _fake_repo(tmp_path / "charlie-work")
    shared = tmp_path / "shared-config"
    shared.mkdir()
    loose_config = shared / "orchestrator.config.yaml"
    loose_config.write_text("runtime:\n  state_dir: .var/charlie-work\n", encoding="utf-8")

    cli._assert_config_repo_matches(loose_config, repo)


def test_no_config_flag_is_allowed(tmp_path: Path) -> None:
    repo = _fake_repo(tmp_path / "charlie-work")
    cli._assert_config_repo_matches(None, repo)


def test_bootstrap_command_returns_frozen_context_with_all_four_fields(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    repo = _fake_repo(tmp_path / "charlie-work")
    config = OrchestratorConfig()

    monkeypatch.setattr(cli, "find_repo_root", lambda repo_arg, explicit=False, **kw: repo)
    monkeypatch.setattr(cli, "load_layered_config", lambda *a, **k: config)
    monkeypatch.setattr(cli, "GitHub", _FakeGitHub)

    args = cli.build_parser().parse_args(["--repo", str(repo), "roll-call"])
    ctx = cli.bootstrap_command(args)

    assert isinstance(ctx, cli.CommandContext)
    assert ctx.repo_root == repo
    assert ctx.config is config
    expected_paths = runtime_paths(repo, config.runtime.state_dir)
    assert ctx.paths == expected_paths
    assert isinstance(ctx.gh, _FakeGitHub)


def test_command_context_is_frozen(tmp_path: Path) -> None:
    import dataclasses

    repo = _fake_repo(tmp_path / "charlie-work")
    ctx = cli.CommandContext(
        repo_root=repo,
        config=OrchestratorConfig(),
        paths=runtime_paths(repo, OrchestratorConfig().runtime.state_dir),
        gh=_FakeGitHub(),
    )
    assert dataclasses.is_dataclass(ctx)
    with pytest.raises(dataclasses.FrozenInstanceError):
        ctx.repo_root = tmp_path  # type: ignore[misc]


def test_bootstrap_command_includes_config_repo_misroute_guard(
    tmp_path: Path,
) -> None:
    repo_a = _fake_repo(tmp_path / "charlie-work")
    repo_b = _fake_repo(tmp_path / "job-cannon")
    foreign_config = repo_b / "orchestrator.config.yaml"
    foreign_config.write_text("runtime:\n  state_dir: .var/charlie-work\n", encoding="utf-8")

    args = cli.build_parser().parse_args(
        ["--repo", str(repo_a), "--config", str(foreign_config), "roll-call"]
    )
    with pytest.raises(ConfigError) as excinfo:
        cli.bootstrap_command(args)
    assert str(repo_b) in str(excinfo.value)
    assert "--repo" in str(excinfo.value)

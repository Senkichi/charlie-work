from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import pytest

from charlie_work import cli
from charlie_work.config import (
    ClaudeCodeConfig,
    DevinConfig,
    NotifyConfig,
    OrchestratorConfig,
    ReviewDispatchConfig,
    RuntimeConfig,
)
from charlie_work.layout import resolve_state_child
from charlie_work.paths import prompt_override_dirs, resolved_layout, runtime_paths
from charlie_work.worktree import WorktreeCleanResult
from charlie_work.workflow import OrchestratorApp


class _NullGitHub: ...


def _make_repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    return tmp_path


def test_resolved_layout_default_config_matches_historical_literals(tmp_path: Path) -> None:
    config = OrchestratorConfig()

    layout_view = resolved_layout(config, tmp_path)

    assert layout_view.sessions_dir == tmp_path / ".var/charlie-work/dispatches/sessions"
    assert (
        layout_view.session_manifest
        == tmp_path / ".var/charlie-work/dispatches/session-manifest.json"
    )
    assert (
        layout_view.session_results
        == tmp_path / ".var/charlie-work/dispatches/session-results.json"
    )
    assert layout_view.reviews_dir == tmp_path / ".var/charlie-work/dispatches/reviews"
    assert layout_view.worktrees == tmp_path / ".var/charlie-work/worktrees"
    assert layout_view.notify.file_path == str(tmp_path / ".var/charlie-work/notify/digest.jsonl")


def test_resolved_layout_overridden_state_dir_moves_every_child(tmp_path: Path) -> None:
    config = OrchestratorConfig(runtime=RuntimeConfig(state_dir="custom-state"))
    new_root = tmp_path / "custom-state"

    layout_view = resolved_layout(config, tmp_path)

    assert layout_view.sessions_dir == new_root / "dispatches" / "sessions"
    assert layout_view.session_manifest == new_root / "dispatches" / "session-manifest.json"
    assert layout_view.session_results == new_root / "dispatches" / "session-results.json"
    assert layout_view.reviews_dir == new_root / "dispatches" / "reviews"
    assert layout_view.worktrees == new_root / "worktrees"
    assert layout_view.notify.file_path == str(new_root / "notify" / "digest.jsonl")


def test_resolved_layout_explicit_child_override_wins_over_state_dir(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        runtime=RuntimeConfig(state_dir="custom-state"),
        devin=DevinConfig(
            sessions_dir="explicit-sessions",
            session_manifest="explicit-manifest.json",
            session_results="explicit-results.json",
        ),
        review_dispatch=ReviewDispatchConfig(reviews_dir="explicit-reviews"),
        claude_code=ClaudeCodeConfig(worktrees_dir="explicit-worktrees"),
        notify=NotifyConfig(file_path="explicit-notify/digest.jsonl"),
    )

    layout_view = resolved_layout(config, tmp_path)

    assert layout_view.sessions_dir == tmp_path / "explicit-sessions"
    assert layout_view.session_manifest == tmp_path / "explicit-manifest.json"
    assert layout_view.session_results == tmp_path / "explicit-results.json"
    assert layout_view.reviews_dir == tmp_path / "explicit-reviews"
    assert layout_view.worktrees == tmp_path / "explicit-worktrees"
    assert layout_view.notify.file_path == str(tmp_path / "explicit-notify" / "digest.jsonl")


def test_resolve_state_child_absolute_path_does_not_join_repo_root(tmp_path: Path) -> None:
    default = tmp_path / ".var" / "charlie-work" / "default-sessions"
    absolute = tmp_path.parent / "elsewhere" / "sessions"

    assert resolve_state_child(str(absolute), repo_root=tmp_path, default=default) == absolute
    assert (
        resolve_state_child("relative/sessions", repo_root=tmp_path, default=default)
        == tmp_path / "relative" / "sessions"
    )
    assert resolve_state_child("", repo_root=tmp_path, default=default) == default


def _dispatch_worktrees_root(repo: Path, config: OrchestratorConfig) -> Path:
    paths = runtime_paths(repo, config.runtime.state_dir)
    app = OrchestratorApp(repo, paths, config, _NullGitHub())
    return app._adapter_settings().worktrees_dir


def _clean_worktrees_root(
    repo: Path, config: OrchestratorConfig, monkeypatch: pytest.MonkeyPatch
) -> Path:
    captured: dict[str, Path] = {}

    def _fake_clean_worktrees(
        repo_root: Path,
        worktrees_dir: Path,
        state: Any,
        cfg: OrchestratorConfig,
        gh: Any,
        *,
        dry_run: bool = False,
    ) -> WorktreeCleanResult:
        captured["worktrees_dir"] = worktrees_dir
        return WorktreeCleanResult(ok=True, message="ok", data={})

    monkeypatch.setattr(cli, "GitHub", lambda *a, **k: _NullGitHub())
    monkeypatch.setattr(cli, "load_layered_config", lambda *a, **k: config)
    monkeypatch.setattr(cli, "clean_worktrees", _fake_clean_worktrees)

    args = argparse.Namespace(repo=repo, config=None, fleet_dir=None, dry_run=False)
    result = cli.run_worktree_clean_command(args)
    assert result.ok is True
    return captured["worktrees_dir"]


def test_dispatch_and_clean_worktrees_root_agree_state_dir_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_repo(tmp_path)
    config = OrchestratorConfig(runtime=RuntimeConfig(state_dir="custom-state"))

    dispatch_root = _dispatch_worktrees_root(repo, config)
    clean_root = _clean_worktrees_root(repo, config, monkeypatch)

    assert dispatch_root == clean_root
    assert dispatch_root == repo / "custom-state" / "worktrees"


def test_dispatch_and_clean_worktrees_root_agree_explicit_worktrees_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_repo(tmp_path)
    config = OrchestratorConfig(claude_code=ClaudeCodeConfig(worktrees_dir="alt-worktrees-root"))

    dispatch_root = _dispatch_worktrees_root(repo, config)
    clean_root = _clean_worktrees_root(repo, config, monkeypatch)

    assert dispatch_root == clean_root
    assert dispatch_root == repo / "alt-worktrees-root"


def test_prompt_override_dirs_repo_root_none(tmp_path: Path) -> None:
    relative = OrchestratorConfig(runtime=RuntimeConfig(prompts_dir="override-prompts"))
    assert prompt_override_dirs(relative, None) == (Path("override-prompts"),)
    assert prompt_override_dirs(relative, tmp_path) == (tmp_path / "override-prompts",)

    absolute = OrchestratorConfig(runtime=RuntimeConfig(prompts_dir=str(tmp_path / "abs-prompts")))
    assert prompt_override_dirs(absolute, None) == (tmp_path / "abs-prompts",)

    unset = OrchestratorConfig()
    assert prompt_override_dirs(unset, None) == ()
    assert prompt_override_dirs(unset, tmp_path) == ()

from __future__ import annotations

import argparse
from pathlib import Path

import pytest
from _cli_fixtures import _FakeGitHub

from charlie_work import cli
from charlie_work.ast_equivalence_gate_command import (
    run_ast_equivalence_check_command,
)
from charlie_work.config import OrchestratorConfig
from charlie_work.subprocess_runner import RunResult


def _make_run_result(stdout: str = "", ok: bool = True) -> RunResult:
    return RunResult(
        returncode=0 if ok else 1,
        stdout=stdout,
        stderr="",
        error=None if ok else "error",
    )


def _fake_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / ".git").mkdir(exist_ok=True)
    return root


def test_cli_ast_equivalence_check_passes_no_redirect_to_bootstrap(
    monkeypatch, tmp_path: Path
) -> None:
    from charlie_work import cli as cli_module

    captured: dict[str, object] = {}

    def mock_bootstrap(args, **kwargs):
        captured["kwargs"] = kwargs
        from charlie_work.config import OrchestratorConfig
        from charlie_work.github import GitHub
        from charlie_work.paths import RuntimePaths

        return cli_module.CommandContext(
            repo_root=tmp_path,
            config=OrchestratorConfig(),
            paths=RuntimePaths.__new__(RuntimePaths),
            gh=GitHub(repo_root=tmp_path, runtime=None, dry_run=True),
        )

    def mock_run_captured(cmd, cwd, timeout_seconds=60, **kw):
        return _make_run_result(stdout="")

    monkeypatch.setattr(cli_module, "bootstrap_command", mock_bootstrap)
    monkeypatch.setattr(cli_module, "run_captured", mock_run_captured)

    args = argparse.Namespace(
        command="ast-equivalence-check",
        base="base",
        shim_file=None,
        output=None,
        generate_shims=None,
        repo=None,
        config=None,
        fleet_dir=None,
        dry_run=True,
    )
    result = run_ast_equivalence_check_command(args)
    assert result.ok is True
    assert captured["kwargs"] == {"redirect_to_main_worktree": False}


def test_bootstrap_command_forwards_redirect_to_main_worktree_false(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    repo = _fake_repo(tmp_path / "charlie-work")
    config = OrchestratorConfig()

    captured: dict[str, object] = {}

    def capturing_find_repo_root(cwd, *, explicit=False, redirect_to_main_worktree=True):
        captured["cwd"] = cwd
        captured["explicit"] = explicit
        captured["redirect_to_main_worktree"] = redirect_to_main_worktree
        return repo

    monkeypatch.setattr(cli, "find_repo_root", capturing_find_repo_root)
    monkeypatch.setattr(cli, "load_layered_config", lambda *a, **k: config)
    monkeypatch.setattr(cli, "GitHub", _FakeGitHub)

    args = cli.build_parser().parse_args(["--repo", str(repo), "roll-call"])

    cli.bootstrap_command(args, redirect_to_main_worktree=False)
    assert captured["redirect_to_main_worktree"] is False

    cli.bootstrap_command(args)
    assert captured["redirect_to_main_worktree"] is True

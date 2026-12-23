from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from pathlib import Path

import pytest

from _cli_fixtures import _FakeGitHub
from _worktree_fixtures import _init_repo, _init_repo_with_origin
from charlie_work import cli
from charlie_work.config import (
    ConfigError,
    OrchestratorConfig,
)
from charlie_work.paths import RuntimePaths, runtime_paths


def _init_git_repo_with_origin(root: Path, remote_url: str) -> Path:
    _init_repo_with_origin(root, remote_url)
    return root


@pytest.fixture(autouse=True)
def _prewarmed_git_templates(tmp_path: Path) -> None:
    _init_repo(tmp_path / "_warm-plain")
    _init_repo_with_origin(tmp_path / "_warm-origin", "https://github.com/test/canonical.git")


def _write_fleet_registry(
    fleet_dir: Path, name_with_owner: str, repo_root: Path, state_dir: Path
) -> None:
    fleet_dir.mkdir(parents=True, exist_ok=True)
    entry = {
        "repo_root": str(repo_root),
        "name_with_owner": name_with_owner,
        "config_path": str(repo_root / "orchestrator.config.yaml"),
        "state_dir": str(state_dir),
        "first_seen": "2026-01-01T00:00:00Z",
        "last_seen": "2026-01-01T00:00:00Z",
    }
    registry = {"version": 1, "repos": {name_with_owner: entry}}
    (fleet_dir / "fleet.json").write_text(json.dumps(registry), encoding="utf-8")


def _make_sibling_clone_ctx(sibling_root: Path, config: OrchestratorConfig) -> cli.CommandContext:
    from charlie_work.github import GitHub
    from charlie_work.paths import runtime_paths

    paths = runtime_paths(sibling_root, config.runtime.state_dir)
    gh = GitHub(repo_root=sibling_root, runtime=config.runtime, dry_run=True)
    return cli.CommandContext(repo_root=sibling_root, config=config, paths=paths, gh=gh)


def test_init_git_repo_with_origin_goes_through_git_template(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import _git_templates

    monkeypatch.delenv(_git_templates.REUSE_ENV, raising=False)
    remote_url = "https://github.com/test/canonical.git"
    before = _git_templates._REGISTRY.materialized["plain-origin"]
    repo = _init_git_repo_with_origin(tmp_path / "repo", remote_url)
    assert _git_templates._REGISTRY.materialized["plain-origin"] == before + 1

    config_text = (repo / ".git" / "config").read_text(encoding="utf-8")
    assert '[remote "origin"]' in config_text
    assert f"url = {remote_url}" in config_text
    assert _git_templates._ORIGIN_URL_PLACEHOLDER not in config_text
    main_ref = repo / ".git" / "refs" / "heads" / "main"
    assert main_ref.is_file() and main_ref.read_text(encoding="utf-8").strip()


@dataclass(frozen=True)
class _SiblingCloneVerdictScenario:
    canonical: Path
    ctx: cli.CommandContext
    args: argparse.Namespace


@pytest.fixture
def _sibling_clone_verdict_scenario(tmp_path: Path) -> _SiblingCloneVerdictScenario:
    remote_url = "https://github.com/test/canonical.git"
    canonical = _init_git_repo_with_origin(tmp_path / "canonical", remote_url)
    sibling = _init_git_repo_with_origin(tmp_path / "sibling", remote_url)

    fleet_dir = tmp_path / "fleet"
    canonical_state = canonical / ".var" / "charlie-work"
    _write_fleet_registry(fleet_dir, "test/canonical", canonical, canonical_state)

    ctx = _make_sibling_clone_ctx(sibling, OrchestratorConfig())
    args = cli.build_parser().parse_args(
        ["--fleet-dir", str(fleet_dir), "verdict", "--pr", "1", "--decision", "approved"]
    )
    return _SiblingCloneVerdictScenario(canonical=canonical, ctx=ctx, args=args)


def test_sibling_clone_verdict_refused(
    _sibling_clone_verdict_scenario: _SiblingCloneVerdictScenario,
) -> None:
    scenario = _sibling_clone_verdict_scenario

    with pytest.raises(ConfigError) as excinfo:
        cli._assert_not_sibling_clone(scenario.ctx, scenario.args)

    message = str(excinfo.value)
    assert str(scenario.ctx.paths.root) in message
    assert str(scenario.canonical.resolve()) in message
    assert "--repo" in message


def test_sibling_clone_merge_authorize_refused(tmp_path: Path) -> None:
    remote_url = "https://github.com/test/canonical.git"
    canonical = _init_git_repo_with_origin(tmp_path / "canonical", remote_url)
    sibling = _init_git_repo_with_origin(tmp_path / "sibling", remote_url)

    fleet_dir = tmp_path / "fleet"
    _write_fleet_registry(
        fleet_dir, "test/canonical", canonical, canonical / ".var" / "charlie-work"
    )

    config = OrchestratorConfig()
    ctx = _make_sibling_clone_ctx(sibling, config)
    args = cli.build_parser().parse_args(
        ["--fleet-dir", str(fleet_dir), "merge-authorize", "1", "--reason", "ok"]
    )

    with pytest.raises(ConfigError):
        cli._assert_not_sibling_clone(ctx, args)


def test_sibling_clone_unescalate_refused(tmp_path: Path) -> None:
    remote_url = "https://github.com/test/canonical.git"
    canonical = _init_git_repo_with_origin(tmp_path / "canonical", remote_url)
    sibling = _init_git_repo_with_origin(tmp_path / "sibling", remote_url)

    fleet_dir = tmp_path / "fleet"
    _write_fleet_registry(
        fleet_dir, "test/canonical", canonical, canonical / ".var" / "charlie-work"
    )

    config = OrchestratorConfig()
    ctx = _make_sibling_clone_ctx(sibling, config)
    args = cli.build_parser().parse_args(
        ["--fleet-dir", str(fleet_dir), "unescalate", "--pr", "1"]
    )

    with pytest.raises(ConfigError):
        cli._assert_not_sibling_clone(ctx, args)


def test_canonical_repo_verdict_allowed(tmp_path: Path) -> None:
    remote_url = "https://github.com/test/canonical.git"
    canonical = _init_git_repo_with_origin(tmp_path / "canonical", remote_url)

    fleet_dir = tmp_path / "fleet"
    _write_fleet_registry(
        fleet_dir, "test/canonical", canonical, canonical / ".var" / "charlie-work"
    )

    config = OrchestratorConfig()
    ctx = _make_sibling_clone_ctx(canonical, config)
    args = cli.build_parser().parse_args(
        ["--fleet-dir", str(fleet_dir), "verdict", "--pr", "1", "--decision", "approved"]
    )

    cli._assert_not_sibling_clone(ctx, args)


def test_linked_worktree_verdict_allowed_via_canonical_resolution(
    tmp_path: Path,
) -> None:
    import subprocess

    from charlie_work.paths import find_repo_root

    remote_url = "https://github.com/test/canonical.git"
    canonical = _init_git_repo_with_origin(tmp_path / "canonical", remote_url)

    linked_wt = tmp_path / "linked-wt"
    subprocess.run(
        ["git", "worktree", "add", "-b", "feature/test", str(linked_wt), "HEAD"],
        cwd=canonical,
        check=True,
        capture_output=True,
        text=True,
    )
    try:
        fleet_dir = tmp_path / "fleet"
        _write_fleet_registry(
            fleet_dir, "test/canonical", canonical, canonical / ".var" / "charlie-work"
        )

        resolved = find_repo_root(linked_wt)
        assert resolved == canonical.resolve()

        config = OrchestratorConfig()
        ctx = _make_sibling_clone_ctx(resolved, config)
        args = cli.build_parser().parse_args(
            ["--fleet-dir", str(fleet_dir), "verdict", "--pr", "1", "--decision", "approved"]
        )

        cli._assert_not_sibling_clone(ctx, args)
    finally:
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(linked_wt)],
            cwd=canonical,
            check=True,
            capture_output=True,
            text=True,
        )


def test_explicit_repo_skips_sibling_clone_guard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    remote_url = "https://github.com/test/canonical.git"
    canonical = _init_git_repo_with_origin(tmp_path / "canonical", remote_url)
    sibling = _init_git_repo_with_origin(tmp_path / "sibling", remote_url)

    fleet_dir = tmp_path / "fleet"
    _write_fleet_registry(
        fleet_dir, "test/canonical", canonical, canonical / ".var" / "charlie-work"
    )

    config = OrchestratorConfig()

    def _guard_should_not_fire(ctx, args):  # noqa: ANN001
        raise AssertionError("guard should not fire when --repo is explicit")

    monkeypatch.setattr(cli, "_assert_not_sibling_clone", _guard_should_not_fire)
    monkeypatch.setattr(cli, "find_repo_root", lambda repo, explicit=False, **kw: sibling)
    monkeypatch.setattr(cli, "load_layered_config", lambda *a, **k: config)
    monkeypatch.setattr(cli, "GitHub", _FakeGitHub)
    monkeypatch.setattr(cli, "touch_repo", lambda *a, **k: {})

    args = cli.build_parser().parse_args(
        [
            "--repo",
            str(sibling),
            "--fleet-dir",
            str(fleet_dir),
            "verdict",
            "--pr",
            "1",
            "--decision",
            "approved",
        ]
    )
    cli.build_app(args)


def test_guard_fails_open_for_unregistered_repo(tmp_path: Path) -> None:
    remote_url = "https://github.com/test/fresh.git"
    repo = _init_git_repo_with_origin(tmp_path / "fresh", remote_url)

    fleet_dir = tmp_path / "fleet"

    config = OrchestratorConfig()
    ctx = _make_sibling_clone_ctx(repo, config)
    args = cli.build_parser().parse_args(
        ["--fleet-dir", str(fleet_dir), "verdict", "--pr", "1", "--decision", "approved"]
    )

    cli._assert_not_sibling_clone(ctx, args)


def test_guard_fails_open_for_no_origin_remote(tmp_path: Path) -> None:
    repo = tmp_path / "no-remote"
    _init_repo(repo)

    fleet_dir = tmp_path / "fleet"
    _write_fleet_registry(
        fleet_dir, "test/canonical", tmp_path / "canonical", tmp_path / "canonical" / ".var"
    )

    config = OrchestratorConfig()
    ctx = _make_sibling_clone_ctx(repo, config)
    args = cli.build_parser().parse_args(
        ["--fleet-dir", str(fleet_dir), "verdict", "--pr", "1", "--decision", "approved"]
    )

    cli._assert_not_sibling_clone(ctx, args)


def test_guard_fails_open_for_stale_registered_root(tmp_path: Path) -> None:
    remote_url = "https://github.com/test/canonical.git"
    sibling = _init_git_repo_with_origin(tmp_path / "sibling", remote_url)

    fleet_dir = tmp_path / "fleet"
    _write_fleet_registry(
        fleet_dir, "test/canonical", tmp_path / "deleted", tmp_path / "deleted" / ".var"
    )

    config = OrchestratorConfig()
    ctx = _make_sibling_clone_ctx(sibling, config)
    args = cli.build_parser().parse_args(
        ["--fleet-dir", str(fleet_dir), "verdict", "--pr", "1", "--decision", "approved"]
    )

    cli._assert_not_sibling_clone(ctx, args)


def test_read_only_command_skips_guard(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    remote_url = "https://github.com/test/canonical.git"
    canonical = _init_git_repo_with_origin(tmp_path / "canonical", remote_url)
    sibling = _init_git_repo_with_origin(tmp_path / "sibling", remote_url)

    fleet_dir = tmp_path / "fleet"
    _write_fleet_registry(
        fleet_dir, "test/canonical", canonical, canonical / ".var" / "charlie-work"
    )

    config = OrchestratorConfig()

    def _guard_should_not_fire(ctx, args):  # noqa: ANN001
        raise AssertionError("guard should not fire for read-only commands")

    monkeypatch.setattr(cli, "_assert_not_sibling_clone", _guard_should_not_fire)
    monkeypatch.setattr(cli, "find_repo_root", lambda repo, explicit=False, **kw: sibling)
    monkeypatch.setattr(cli, "load_layered_config", lambda *a, **k: config)
    monkeypatch.setattr(cli, "GitHub", _FakeGitHub)
    monkeypatch.setattr(cli, "touch_repo", lambda *a, **k: {})

    args = cli.build_parser().parse_args(["--fleet-dir", str(fleet_dir), "roll-call"])
    cli.build_app(args)


def test_build_app_guard_no_attribute_error_when_command_absent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_ctx = cli.CommandContext(repo_root=tmp_path, config=config, paths=paths, gh=_FakeGitHub())
    monkeypatch.setattr(cli, "bootstrap_command", lambda args: fake_ctx)
    monkeypatch.setattr(cli, "touch_repo", lambda *a, **k: {})
    monkeypatch.setattr(cli, "OrchestratorApp", lambda *a, **k: object())

    def _guard_must_not_fire(ctx, args):  # noqa: ANN001
        raise AssertionError("guard must not fire when command attribute is absent")

    monkeypatch.setattr(cli, "_assert_not_sibling_clone", _guard_must_not_fire)

    args_explicit = argparse.Namespace(repo=tmp_path, config=None, dry_run=False, fleet_dir=None)
    cli.build_app(args_explicit)

    args_no_repo = argparse.Namespace(repo=None, config=None, dry_run=False, fleet_dir=None)
    cli.build_app(args_no_repo)


def test_verdict_round_trip_linked_worktree_to_canonical_merge_check(
    tmp_path: Path,
) -> None:
    import subprocess

    from charlie_work.paths import find_repo_root
    from charlie_work.state import load_state
    from charlie_work.workflow import OrchestratorApp

    remote_url = "https://github.com/test/canonical.git"
    canonical = _init_git_repo_with_origin(tmp_path / "canonical", remote_url)

    linked_wt = tmp_path / "linked-wt"
    subprocess.run(
        ["git", "worktree", "add", "-b", "feature/round-trip", str(linked_wt), "HEAD"],
        cwd=canonical,
        check=True,
        capture_output=True,
        text=True,
    )
    try:
        resolved_from_wt = find_repo_root(linked_wt)
        resolved_from_canonical = find_repo_root(canonical)
        assert resolved_from_wt == resolved_from_canonical == canonical.resolve()

        config = OrchestratorConfig()
        paths_wt = runtime_paths(resolved_from_wt, config.runtime.state_dir)
        paths_canonical = runtime_paths(resolved_from_canonical, config.runtime.state_dir)
        assert paths_wt.root == paths_canonical.root
        assert paths_wt.state_file == paths_canonical.state_file
        assert paths_wt.prs == paths_canonical.prs

        app_wt = OrchestratorApp(resolved_from_wt, paths_wt, config, _FakeGitHub())
        result = app_wt.record_review(
            1,
            "approved",
            verdict_provenance="operator_manual",
            allow_stale_head=True,
        )
        assert result.ok, f"verdict recording failed: {result.message}"

        decision_path = paths_canonical.prs / "pr-1" / "review-decision.json"
        assert decision_path.exists(), "verdict must land in the canonical prs tree"
        decision = json.loads(decision_path.read_text(encoding="utf-8"))
        assert decision["decision"] == "approved"
        assert decision["reviewed_head_sha"] == "sha-abc"

        state = load_state(paths_canonical.state_file)
        assert state["prs"]["1"]["decision"] == "approved"

        app_canonical = OrchestratorApp(
            resolved_from_canonical, paths_canonical, config, _FakeGitHub()
        )
        mc = app_canonical.merge_check(1)
        assert mc.ok is True
        assert mc.data["authorized"] is True
        assert mc.data["reason"] == "approved_at_head"
    finally:
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(linked_wt)],
            cwd=canonical,
            check=True,
            capture_output=True,
            text=True,
        )


def test_touch_repo_refuses_sibling_clone_repoint_keeps_canonical(
    tmp_path: Path,
) -> None:
    from charlie_work.fleet_registry import touch_repo
    from charlie_work.github import GitHub

    class _NWOGitHub(GitHub):
        def name_with_owner(self) -> str:
            return "test/canonical"

    remote_url = "https://github.com/test/canonical.git"
    canonical = _init_git_repo_with_origin(tmp_path / "canonical", remote_url)
    sibling = _init_git_repo_with_origin(tmp_path / "sibling", remote_url)

    fleet_dir = tmp_path / "fleet"
    canonical_paths = runtime_paths(canonical, ".var/charlie-work")

    touch_repo(str(fleet_dir), canonical, canonical_paths, _NWOGitHub(repo_root=canonical))
    fleet_json = fleet_dir / "fleet.json"
    registry = json.loads(fleet_json.read_text(encoding="utf-8"))
    assert registry["repos"]["test/canonical"]["repo_root"] == str(canonical)

    sibling_paths = runtime_paths(sibling, ".var/charlie-work")
    touch_repo(str(fleet_dir), sibling, sibling_paths, _NWOGitHub(repo_root=sibling))

    registry = json.loads(fleet_json.read_text(encoding="utf-8"))
    entry = registry["repos"]["test/canonical"]
    assert entry["repo_root"] == str(canonical)
    assert entry["state_dir"] == str(canonical_paths.root)
    assert entry["config_path"] == str(canonical / "orchestrator.config.yaml")

    config = OrchestratorConfig()
    ctx = _make_sibling_clone_ctx(canonical, config)
    args = cli.build_parser().parse_args(
        ["--fleet-dir", str(fleet_dir), "verdict", "--pr", "1", "--decision", "approved"]
    )
    cli._assert_not_sibling_clone(ctx, args)


def test_touch_repo_allows_repoint_when_old_root_no_longer_a_git_repo(
    tmp_path: Path,
) -> None:
    from charlie_work.fleet_registry import touch_repo
    from charlie_work.github import GitHub

    class _NWOGitHub(GitHub):
        def name_with_owner(self) -> str:
            return "test/canonical"

    remote_url = "https://github.com/test/canonical.git"
    old_root = _init_git_repo_with_origin(tmp_path / "old", remote_url)
    new_root = _init_git_repo_with_origin(tmp_path / "new", remote_url)

    fleet_dir = tmp_path / "fleet"
    old_paths = runtime_paths(old_root, ".var/charlie-work")
    touch_repo(str(fleet_dir), old_root, old_paths, _NWOGitHub(repo_root=old_root))

    import os

    os.rename(old_root / ".git", old_root / ".git-disabled")

    new_paths = runtime_paths(new_root, ".var/charlie-work")
    touch_repo(str(fleet_dir), new_root, new_paths, _NWOGitHub(repo_root=new_root))

    fleet_json = fleet_dir / "fleet.json"
    registry = json.loads(fleet_json.read_text(encoding="utf-8"))
    entry = registry["repos"]["test/canonical"]
    assert entry["repo_root"] == str(new_root)
    assert entry["state_dir"] == str(new_paths.root)


class _CanonicalNameGitHub(_FakeGitHub):
    def name_with_owner(self) -> str:
        return "test/canonical"


@dataclass(frozen=True)
class _TouchRepoSteadyStateScenario:
    canonical: Path
    canonical_paths: RuntimePaths
    fleet_dir: Path
    gh: _CanonicalNameGitHub
    first_seen: str
    first_last_seen: str


@pytest.fixture
def _touch_repo_steady_state_scenario(tmp_path: Path) -> _TouchRepoSteadyStateScenario:
    from charlie_work.fleet_registry import touch_repo

    canonical = tmp_path / "canonical"
    canonical.mkdir()
    canonical_paths = runtime_paths(canonical, ".var/charlie-work")
    fleet_dir = tmp_path / "fleet"
    gh = _CanonicalNameGitHub()

    touch_repo(str(fleet_dir), canonical, canonical_paths, gh)
    fleet_json = fleet_dir / "fleet.json"
    registry = json.loads(fleet_json.read_text(encoding="utf-8"))
    entry = registry["repos"]["test/canonical"]
    return _TouchRepoSteadyStateScenario(
        canonical=canonical,
        canonical_paths=canonical_paths,
        fleet_dir=fleet_dir,
        gh=gh,
        first_seen=entry["first_seen"],
        first_last_seen=entry["last_seen"],
    )


def test_touch_repo_steady_state_skips_canonical_resolution(
    _touch_repo_steady_state_scenario: _TouchRepoSteadyStateScenario,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import charlie_work.fleet_registry as fr
    from charlie_work.fleet_registry import touch_repo

    scenario = _touch_repo_steady_state_scenario

    def _no_resolution_call(path: Path) -> Path | None:  # noqa: ANN001
        raise AssertionError(
            "_resolved_canonical_root must not be called on a steady-state "
            "touch (same repo_root string); the short-circuit should skip it "
            f"(called with {path!r})"
        )

    monkeypatch.setattr(fr, "_resolved_canonical_root", _no_resolution_call)

    touch_repo(str(scenario.fleet_dir), scenario.canonical, scenario.canonical_paths, scenario.gh)

    fleet_json = scenario.fleet_dir / "fleet.json"
    registry = json.loads(fleet_json.read_text(encoding="utf-8"))
    entry = registry["repos"]["test/canonical"]
    assert entry["repo_root"] == str(scenario.canonical)
    assert entry["first_seen"] == scenario.first_seen
    assert entry["last_seen"] >= scenario.first_last_seen

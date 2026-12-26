from __future__ import annotations

from pathlib import Path

import pytest

from charlie_work.adapter_launch import checkout as launch_checkout
from charlie_work.config import (
    ApiProviderConfig,
    ApiWorkerConfig,
    OrchestratorConfig,
)
from charlie_work.env_sanitize import (
    DEFAULT_PYTEST_XDIST_AUTO_NUM_WORKERS,
    PYTEST_XDIST_AUTO_NUM_WORKERS_VAR,
    UV_NO_SYNC_VAR,
    resolve_pytest_cap,
    resolve_uv_no_sync,
    sanitize_env,
)
from charlie_work.worktree import WorktreeInfo, _create_junction_or_symlink, is_junction


def test_sanitize_env_injects_default_pytest_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()
    monkeypatch.delenv(PYTEST_XDIST_AUTO_NUM_WORKERS_VAR, raising=False)

    env = sanitize_env(worktree_path)

    assert env[PYTEST_XDIST_AUTO_NUM_WORKERS_VAR] == DEFAULT_PYTEST_XDIST_AUTO_NUM_WORKERS


def test_sanitize_env_respects_ambient_pytest_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()
    monkeypatch.setenv(PYTEST_XDIST_AUTO_NUM_WORKERS_VAR, "4")

    env = sanitize_env(worktree_path)

    assert env[PYTEST_XDIST_AUTO_NUM_WORKERS_VAR] == "4"


def test_sanitize_env_sets_uv_no_sync_when_venv_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()
    (worktree_path / ".venv").mkdir()
    monkeypatch.delenv(UV_NO_SYNC_VAR, raising=False)

    env = sanitize_env(worktree_path)

    assert env[UV_NO_SYNC_VAR] == "1"


def test_sanitize_env_omits_uv_no_sync_when_no_venv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()
    monkeypatch.delenv(UV_NO_SYNC_VAR, raising=False)

    env = sanitize_env(worktree_path)

    assert UV_NO_SYNC_VAR not in env


def test_sanitize_env_respects_ambient_uv_no_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()
    (worktree_path / ".venv").mkdir()
    monkeypatch.setenv(UV_NO_SYNC_VAR, "0")

    env = sanitize_env(worktree_path)

    assert env[UV_NO_SYNC_VAR] == "0"


def test_sanitize_env_drops_inherited_pwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PWD", str(tmp_path / "orchestrator-checkout"))
    monkeypatch.setenv("OLDPWD", str(tmp_path / "elsewhere"))

    env = sanitize_env(tmp_path)

    assert "PWD" not in env
    assert "OLDPWD" not in env


def test_sanitize_env_drops_inherited_acp_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ACP_BACKEND", "devin-desktop")

    env = sanitize_env(tmp_path)

    assert "ACP_BACKEND" not in env


def test_resolve_pytest_cap_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()
    monkeypatch.delenv(PYTEST_XDIST_AUTO_NUM_WORKERS_VAR, raising=False)

    sanitized = sanitize_env(worktree_path)
    value, source = resolve_pytest_cap(sanitized, None)

    assert (value, source) == (DEFAULT_PYTEST_XDIST_AUTO_NUM_WORKERS, "default")


def test_resolve_pytest_cap_ambient_env_wins_over_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()
    monkeypatch.setenv(PYTEST_XDIST_AUTO_NUM_WORKERS_VAR, "6")

    sanitized = sanitize_env(worktree_path)
    value, source = resolve_pytest_cap(sanitized, None)

    assert (value, source) == ("6", "env")


def test_resolve_pytest_cap_config_wins_over_ambient_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()
    monkeypatch.setenv(PYTEST_XDIST_AUTO_NUM_WORKERS_VAR, "6")

    sanitized = sanitize_env(worktree_path)
    value, source = resolve_pytest_cap(sanitized, {PYTEST_XDIST_AUTO_NUM_WORKERS_VAR: "1"})

    assert (value, source) == ("1", "config")


def test_resolve_uv_no_sync_no_venv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()
    monkeypatch.delenv(UV_NO_SYNC_VAR, raising=False)

    sanitized = sanitize_env(worktree_path)
    value, source = resolve_uv_no_sync(worktree_path, sanitized, None)

    assert (value, source) == (None, "no-venv")


def test_resolve_uv_no_sync_default_with_venv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()
    (worktree_path / ".venv").mkdir()
    monkeypatch.delenv(UV_NO_SYNC_VAR, raising=False)

    sanitized = sanitize_env(worktree_path)
    value, source = resolve_uv_no_sync(worktree_path, sanitized, None)

    assert (value, source) == ("1", "default")


def test_resolve_uv_no_sync_ambient_env_wins_over_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()
    (worktree_path / ".venv").mkdir()
    monkeypatch.setenv(UV_NO_SYNC_VAR, "0")

    sanitized = sanitize_env(worktree_path)
    value, source = resolve_uv_no_sync(worktree_path, sanitized, None)

    assert (value, source) == ("0", "env")


def test_resolve_uv_no_sync_config_wins_over_ambient_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()
    (worktree_path / ".venv").mkdir()
    monkeypatch.setenv(UV_NO_SYNC_VAR, "0")

    sanitized = sanitize_env(worktree_path)
    value, source = resolve_uv_no_sync(worktree_path, sanitized, {UV_NO_SYNC_VAR: "1"})

    assert (value, source) == ("1", "config")


def test_resolve_uv_no_sync_ambient_env_survives_without_venv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()
    monkeypatch.setenv(UV_NO_SYNC_VAR, "1")

    sanitized = sanitize_env(worktree_path)
    value, source = resolve_uv_no_sync(worktree_path, sanitized, None)

    assert (value, source) == ("1", "env")


def test_resolve_uv_no_sync_config_can_force_it_without_a_venv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()
    monkeypatch.delenv(UV_NO_SYNC_VAR, raising=False)

    sanitized = sanitize_env(worktree_path)
    value, source = resolve_uv_no_sync(worktree_path, sanitized, {UV_NO_SYNC_VAR: "1"})

    assert (value, source) == ("1", "config")


def test_resolve_uv_no_sync_reparse_point_reports_no_venv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()
    (worktree_path / ".git").write_text("gitdir: /fake/path", encoding="utf-8")

    shared_venv = tmp_path / "shared-venv"
    shared_venv.mkdir()
    _create_junction_or_symlink(worktree_path / ".venv", shared_venv)
    assert is_junction(worktree_path / ".venv")

    monkeypatch.delenv(UV_NO_SYNC_VAR, raising=False)
    sanitized = sanitize_env(worktree_path)
    value, source = resolve_uv_no_sync(worktree_path, sanitized, None)

    assert (value, source) == (None, "no-venv")


def test_sanitize_env_sets_virtual_env_and_uv_no_sync_for_owned_venv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()
    worktree_venv = worktree_path / ".venv"
    worktree_venv.mkdir()
    monkeypatch.delenv("UV_PROJECT_ENVIRONMENT", raising=False)
    monkeypatch.delenv(UV_NO_SYNC_VAR, raising=False)

    env = sanitize_env(worktree_path)

    assert env.get("VIRTUAL_ENV") == str(worktree_venv)
    assert "UV_PROJECT_ENVIRONMENT" not in env, (
        "UV_PROJECT_ENVIRONMENT is uv's default .venv path; setting it is a no-op"
    )
    assert env[UV_NO_SYNC_VAR] == "1"


def test_sanitize_env_omits_uv_project_environment_when_no_venv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()
    monkeypatch.delenv("UV_PROJECT_ENVIRONMENT", raising=False)

    env = sanitize_env(worktree_path)

    assert "UV_PROJECT_ENVIRONMENT" not in env


def test_sanitize_env_orchestrator_uv_project_environment_never_survives_unchanged_with_venv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orchestrator_venv = "/orchestrator/.venv"
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", orchestrator_venv)

    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()
    worktree_venv = worktree_path / ".venv"
    worktree_venv.mkdir()

    env = sanitize_env(worktree_path)

    assert "UV_PROJECT_ENVIRONMENT" not in env, (
        "UV_PROJECT_ENVIRONMENT must be dropped, not pinned to the worktree venv"
    )
    assert env.get("VIRTUAL_ENV") == str(worktree_venv)
    assert env.get("VIRTUAL_ENV") != orchestrator_venv


def test_sanitize_env_orchestrator_uv_project_environment_never_survives_unchanged_without_venv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", "/orchestrator/.venv")

    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()

    env = sanitize_env(worktree_path)

    assert "UV_PROJECT_ENVIRONMENT" not in env


def test_sanitize_env_unlinks_junctioned_shared_venv_in_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()
    (worktree_path / ".git").write_text("gitdir: /fake/path", encoding="utf-8")

    shared_venv = tmp_path / "shared-venv"
    shared_venv.mkdir()
    marker = shared_venv / "site-packages-marker.txt"
    marker.write_text("shared\n", encoding="utf-8")

    _create_junction_or_symlink(worktree_path / ".venv", shared_venv)
    assert is_junction(worktree_path / ".venv")

    monkeypatch.setenv("VIRTUAL_ENV", "/orchestrator/.venv")
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", "/orchestrator/.venv")
    monkeypatch.delenv(UV_NO_SYNC_VAR, raising=False)

    env = sanitize_env(worktree_path)

    assert not is_junction(worktree_path / ".venv")
    assert not (worktree_path / ".venv").exists()
    assert marker.read_text(encoding="utf-8") == "shared\n"

    assert "VIRTUAL_ENV" not in env
    assert "UV_PROJECT_ENVIRONMENT" not in env
    assert UV_NO_SYNC_VAR not in env


def test_sanitize_env_does_not_unlink_repo_root_venv_junction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    (repo_root / ".git").mkdir()

    shared_venv = tmp_path / "shared-venv"
    shared_venv.mkdir()
    marker = shared_venv / "site-packages-marker.txt"
    marker.write_text("shared\n", encoding="utf-8")

    _create_junction_or_symlink(repo_root / ".venv", shared_venv)
    assert is_junction(repo_root / ".venv")

    monkeypatch.setenv("VIRTUAL_ENV", "/orchestrator/.venv")
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", "/orchestrator/.venv")

    env = sanitize_env(repo_root)

    assert is_junction(repo_root / ".venv")
    assert marker.read_text(encoding="utf-8") == "shared\n"

    assert "VIRTUAL_ENV" not in env
    assert "UV_PROJECT_ENVIRONMENT" not in env


def _api_orchestrator_config(
    *,
    provider_name: str = "kimi-k3",
    api_key_env: str = "MOONSHOT_API_KEY",
) -> OrchestratorConfig:
    provider = ApiProviderConfig(
        base_url="https://api.moonshot.ai/anthropic",
        api_key_env=api_key_env,
        model="kimi-k3",
        input_usd_per_mtok=3.0,
        output_usd_per_mtok=15.0,
        cached_input_usd_per_mtok=0.30,
    )
    api_cfg = ApiWorkerConfig(
        enabled=True,
        provider=provider_name,
        max_concurrent_sessions=1,
        providers={provider_name: provider},
    )
    return OrchestratorConfig(api_worker=api_cfg)


def test_sanitize_env_pops_configured_provider_api_key_env_vars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _api_orchestrator_config()
    monkeypatch.setenv("MOONSHOT_API_KEY", "sk-configured-provider-key")

    env_without_config = sanitize_env(tmp_path)
    assert env_without_config["MOONSHOT_API_KEY"] == "sk-configured-provider-key"

    env = sanitize_env(tmp_path, config=config)
    assert "MOONSHOT_API_KEY" not in env, (
        "a configured apiKeyName under api_worker.providers must be popped from "
        "the sanitized worker env (issue #2795)"
    )


def test_sanitize_env_strips_every_providers_env_name_not_only_the_active_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = ApiProviderConfig(
        base_url="https://api.example.com/anthropic",
        api_key_env="EXAMPLE_API_KEY",
        model="example-m",
        input_usd_per_mtok=3.0,
        output_usd_per_mtok=15.0,
    )
    api_cfg = ApiWorkerConfig(
        enabled=True,
        provider="shared",
        providers={
            "shared": provider,
            "alt": ApiProviderConfig(
                base_url="https://api.example.com/anthropic",
                api_key_env="ALT_EXAMPLE_API_KEY",
                model="example-m",
                input_usd_per_mtok=3.0,
                output_usd_per_mtok=15.0,
            ),
        },
    )
    config = OrchestratorConfig(api_worker=api_cfg)
    monkeypatch.setenv("EXAMPLE_API_KEY", "sk-active")
    monkeypatch.setenv("ALT_EXAMPLE_API_KEY", "sk-alt")

    env = sanitize_env(tmp_path, config=config)

    assert "EXAMPLE_API_KEY" not in env
    assert "ALT_EXAMPLE_API_KEY" not in env


def test_api_worker_launch_strips_provider_key_but_routes_auth_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import sys
    import textwrap

    from _worker_marker_wait import read_worker_marker

    from charlie_work.api_worker import launch_api_worker

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    worktrees_dir = tmp_path / "worktrees"
    worktree_path = worktrees_dir / "worktree"
    worktree_path.mkdir(parents=True)
    sessions_dir = tmp_path / "sessions"

    def fake_create_worktree(
        repo_root,
        branch,
        *,
        base_ref="HEAD",
        worktrees_dir=None,
        venv_source=None,
        materialize_dirs=(),
        rework=False,
        recovery=None,
        issue_number=None,
        config=None,
        sessions_dir=None,
    ):
        return WorktreeInfo(path=worktree_path, branch=branch, venv_junction=None)

    monkeypatch.setattr(launch_checkout, "create_worktree", fake_create_worktree)
    monkeypatch.setenv("MOONSHOT_API_KEY", "sk-test-key-value-1234")

    script_path = tmp_path / "env_probe.py"
    script_path.write_text(
        textwrap.dedent(
            """
            import os
            from pathlib import Path

            Path("env-probe.txt").write_text(
                "|".join(
                    [
                        os.environ.get("ANTHROPIC_AUTH_TOKEN", "<unset>"),
                        os.environ.get("MOONSHOT_API_KEY", "<unset>"),
                    ]
                ),
                encoding="utf-8",
            )
            """
        ),
        encoding="utf-8",
    )

    config = _api_orchestrator_config()
    record = launch_api_worker(
        100,
        "agent/issue-100-sanitize",
        "prompt",
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        api_worker_config=config.api_worker,
        command_template=(sys.executable, str(script_path)),
        config=config,
    )

    assert record.ok, record.error
    probe_path = Path(record.worktree_path) / "env-probe.txt"
    auth_token, provider_key = read_worker_marker(
        probe_path,
        expected="sk-test-key-value-1234|<unset>",
        reason=(
            "issue #2795: the api child receives ANTHROPIC_AUTH_TOKEN (provider "
            "env merged after sanitization) but NOT the ambient provider key "
            "variable itself"
        ),
    ).split("|")
    assert auth_token == "sk-test-key-value-1234"
    assert provider_key == "<unset>"


def test_sanitize_env_provider_key_pop_is_case_insensitive_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _api_orchestrator_config(
        provider_name="mixed-provider", api_key_env="Empericus_Anthropic_Api_Key"
    )
    monkeypatch.setenv("Empericus_Anthropic_Api_Key", "sk-mixed-case-key")

    env = sanitize_env(tmp_path, config=config)

    leaked = [k for k in env if k.upper() == "EMPERICUS_ANTHROPIC_API_KEY"]
    assert not leaked, (
        f"a configured provider key env var must not survive sanitization under "
        f"any casing on this platform: {leaked} (issue #2795)"
    )


def test_sanitize_env_sets_claudeai_mcp_gate_false_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work.env_sanitize import ENABLE_CLAUDEAI_MCP_SERVERS_VAR

    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()
    monkeypatch.delenv(ENABLE_CLAUDEAI_MCP_SERVERS_VAR, raising=False)

    env = sanitize_env(worktree_path, config=OrchestratorConfig())

    assert env[ENABLE_CLAUDEAI_MCP_SERVERS_VAR] == "false"


def test_sanitize_env_overrides_planted_true_mcp_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work.env_sanitize import ENABLE_CLAUDEAI_MCP_SERVERS_VAR

    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()
    monkeypatch.setenv(ENABLE_CLAUDEAI_MCP_SERVERS_VAR, "true")

    env = sanitize_env(worktree_path, config=OrchestratorConfig())

    assert env[ENABLE_CLAUDEAI_MCP_SERVERS_VAR] == "false"


def test_sanitize_env_isolate_mcp_false_leaves_gate_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work.env_sanitize import ENABLE_CLAUDEAI_MCP_SERVERS_VAR
    from charlie_work.config import ClaudeCodeConfig

    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()
    monkeypatch.setenv(ENABLE_CLAUDEAI_MCP_SERVERS_VAR, "true")

    env = sanitize_env(
        worktree_path,
        config=OrchestratorConfig(claude_code=ClaudeCodeConfig(isolate_mcp=False)),
    )

    assert ENABLE_CLAUDEAI_MCP_SERVERS_VAR not in env

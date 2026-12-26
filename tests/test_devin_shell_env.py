from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest
from _devin_shell_fixtures import _install_fake_create_worktree

from charlie_work import layout
from charlie_work.config import ApiProviderConfig, ApiWorkerConfig, OrchestratorConfig
from charlie_work.devin_shell import launch_devin_session
from charlie_work.env_sanitize import sanitize_env


def test_sanitize_env_drops_virtual_env_when_no_worktree_venv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()

    monkeypatch.setenv("VIRTUAL_ENV", "/orchestrator/.venv")
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", "/orchestrator/.venv")

    env = sanitize_env(worktree_path)

    assert "VIRTUAL_ENV" not in env, "VIRTUAL_ENV must be dropped when worktree has no .venv"
    assert "UV_PROJECT_ENVIRONMENT" not in env, (
        "UV_PROJECT_ENVIRONMENT must be dropped when worktree has no .venv"
    )


def test_sanitize_env_sets_worktree_venv_when_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()
    worktree_venv = worktree_path / ".venv"
    worktree_venv.mkdir()

    monkeypatch.setenv("VIRTUAL_ENV", "/orchestrator/.venv")
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", "/orchestrator/.venv")

    env = sanitize_env(worktree_path)

    assert env.get("VIRTUAL_ENV") == str(worktree_venv), (
        "VIRTUAL_ENV must be set to worktree .venv"
    )
    assert "UV_PROJECT_ENVIRONMENT" not in env, (
        "UV_PROJECT_ENVIRONMENT must be dropped; uv's default is the same .venv path (issue #649)"
    )


def test_sanitize_env_preserves_other_env_vars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()

    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("HOME", "/home/user")
    monkeypatch.setenv("VIRTUAL_ENV", "/orchestrator/.venv")

    env = sanitize_env(worktree_path)

    assert env.get("PATH") == "/usr/bin:/bin", "PATH must be preserved"
    assert env.get("HOME") == "/home/user", "HOME must be preserved"
    assert "VIRTUAL_ENV" not in env, "VIRTUAL_ENV must be dropped"


def test_sanitize_env_drops_github_tokens(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()

    monkeypatch.setenv("GH_TOKEN", "admin-orchestrator-token")
    monkeypatch.setenv("GITHUB_TOKEN", "admin-orchestrator-token")

    env = sanitize_env(worktree_path)

    assert "GH_TOKEN" not in env, "GH_TOKEN must be dropped"
    assert "GITHUB_TOKEN" not in env, "GITHUB_TOKEN must be dropped"


def test_sanitize_env_drops_enterprise_github_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()

    monkeypatch.setenv("GH_ENTERPRISE_TOKEN", "ghes-admin-token")
    monkeypatch.setenv("GITHUB_ENTERPRISE_TOKEN", "ghes-admin-token")

    env = sanitize_env(worktree_path)

    assert "GH_ENTERPRISE_TOKEN" not in env, "GH_ENTERPRISE_TOKEN must be dropped"
    assert "GITHUB_ENTERPRISE_TOKEN" not in env, "GITHUB_ENTERPRISE_TOKEN must be dropped"


def test_sanitize_env_isolates_gh_config_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()

    orchestrator_config_dir = tmp_path / "orchestrator-gh-config"
    orchestrator_config_dir.mkdir()
    monkeypatch.setenv("GH_CONFIG_DIR", str(orchestrator_config_dir))

    env = sanitize_env(worktree_path)

    expected_gh_config_dir = worktree_path / ".var" / "gh-config"
    assert env.get("GH_CONFIG_DIR") == str(expected_gh_config_dir), (
        f"GH_CONFIG_DIR must be isolated to the worktree, got {env.get('GH_CONFIG_DIR')!r}"
    )
    assert expected_gh_config_dir.is_dir(), "isolated gh config directory must be created"
    assert env.get("GH_CONFIG_DIR") != str(orchestrator_config_dir)


def test_sanitize_env_leaves_no_channel_for_orchestrator_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()

    secret = "ghp_orchestrator_admin_secret_do_not_leak"

    orchestrator_config_dir = tmp_path / "orchestrator-gh-config"
    orchestrator_config_dir.mkdir()
    (orchestrator_config_dir / "hosts.yml").write_text(
        f"github.com:\n    oauth_token: {secret}\n    user: orchestrator\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GH_CONFIG_DIR", str(orchestrator_config_dir))
    monkeypatch.setenv("GH_TOKEN", secret)
    monkeypatch.setenv("GITHUB_TOKEN", secret)
    monkeypatch.setenv("GH_ENTERPRISE_TOKEN", secret)
    monkeypatch.setenv("GITHUB_ENTERPRISE_TOKEN", secret)

    env = sanitize_env(worktree_path)

    leaked = sorted(name for name, value in env.items() if secret in str(value))
    assert leaked == [], f"orchestrator credential leaked via env var(s): {leaked}"

    worker_config_dir = Path(env["GH_CONFIG_DIR"])
    assert worker_config_dir.is_dir()
    assert not (worker_config_dir / "hosts.yml").exists(), (
        "worker gh config dir must not contain a credential store"
    )
    assert list(worker_config_dir.iterdir()) == [], (
        f"worker gh config dir must be empty, found {list(worker_config_dir.iterdir())}"
    )
    assert worker_config_dir.resolve() != orchestrator_config_dir.resolve()


def test_launch_sanitizes_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    sessions_dir = tmp_path / "sessions"
    prompt_path = tmp_path / "prompt.md"
    prompt_path.write_text("x", encoding="utf-8")

    env_script = tmp_path / "echo_env.py"
    env_script.write_text(
        "import os, sys\nsys.stdout.write(os.environ.get('VIRTUAL_ENV', 'UNSET') + '\\n')\nsys.stdout.flush()\n",
        encoding="utf-8",
    )

    _install_fake_create_worktree(monkeypatch, tmp_path)

    monkeypatch.setenv("VIRTUAL_ENV", "/orchestrator/.venv")

    record = launch_devin_session(
        55,
        "agent/issue-55-test",
        prompt_path,
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        command_template=(sys.executable, str(env_script)),
    )

    assert record.error is None
    assert record.pid is not None

    deadline = time.time() + 5
    while time.time() < deadline:
        log_text = Path(record.log_path).read_text(encoding="utf-8")
        if log_text.strip():
            break
        time.sleep(0.05)
    log_text = Path(record.log_path).read_text(encoding="utf-8").strip()

    assert log_text == "UNSET", (
        f"Worker inherited VIRTUAL_ENV={log_text!r}, expected UNSET (sanitized)"
    )


def test_launch_devin_session_tmp_dir_creation_failure_returns_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    sessions_dir = tmp_path / "sessions"
    prompt_path = tmp_path / "prompt.md"
    prompt_path.write_text("x", encoding="utf-8")

    _install_fake_create_worktree(monkeypatch, tmp_path)

    original_mkdir = Path.mkdir

    def failing_mkdir(self, mode=0o777, parents=False, exist_ok=False):
        if self.name == layout.WORKER_TMP_DIRNAME:
            raise OSError("Mock tmp dir creation failure")
        return original_mkdir(self, mode=mode, parents=parents, exist_ok=exist_ok)

    monkeypatch.setattr(Path, "mkdir", failing_mkdir)

    record = launch_devin_session(
        57,
        "agent/issue-57-tmp-fail",
        prompt_path,
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        command_template=(sys.executable, "-c", "print('should not run')"),
    )

    assert record.error is not None
    assert "failed to prepare worker environment" in record.error
    assert record.pid is None


def test_launch_passes_operator_scoped_gh_token_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    sessions_dir = tmp_path / "sessions"
    prompt_path = tmp_path / "prompt.md"
    prompt_path.write_text("x", encoding="utf-8")

    env_script = tmp_path / "echo_gh_token.py"
    env_script.write_text(
        "import os, sys\n"
        "sys.stdout.write(os.environ.get('GH_TOKEN', 'UNSET') + '\\n')\n"
        "sys.stdout.flush()\n",
        encoding="utf-8",
    )

    _install_fake_create_worktree(monkeypatch, tmp_path)

    monkeypatch.setenv("GH_TOKEN", "admin-orchestrator-token")

    record = launch_devin_session(
        56,
        "agent/issue-56-test",
        prompt_path,
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        command_template=(sys.executable, str(env_script)),
        worker_env={"GH_TOKEN": "scoped-worker-pat"},
    )

    assert record.error is None
    assert record.pid is not None

    deadline = time.time() + 5
    while time.time() < deadline:
        log_text = Path(record.log_path).read_text(encoding="utf-8")
        if log_text.strip():
            break
        time.sleep(0.05)
    log_text = Path(record.log_path).read_text(encoding="utf-8").strip()

    assert log_text == "scoped-worker-pat", (
        f"worker_env GH_TOKEN must survive sanitization, worker saw {log_text!r}"
    )


def _provider_orchestrator_config(api_key_env: str = "MOONSHOT_API_KEY") -> OrchestratorConfig:
    return OrchestratorConfig(
        api_worker=ApiWorkerConfig(
            enabled=True,
            provider="kimi-k3",
            max_concurrent_sessions=1,
            providers={
                "kimi-k3": ApiProviderConfig(
                    base_url="https://api.moonshot.ai/anthropic",
                    api_key_env=api_key_env,
                    model="kimi-k3",
                    input_usd_per_mtok=3.0,
                    output_usd_per_mtok=15.0,
                    cached_input_usd_per_mtok=0.30,
                )
            },
        )
    )


def test_launch_devin_session_strips_configured_provider_key_from_child_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    sessions_dir = tmp_path / "sessions"
    prompt_path = tmp_path / "prompt.md"
    prompt_path.write_text("x", encoding="utf-8")

    env_script = tmp_path / "echo_provider_key.py"
    env_script.write_text(
        "import os, sys\n"
        "sys.stdout.write(os.environ.get('MOONSHOT_API_KEY', 'UNSET') + '\\n')\n"
        "sys.stdout.flush()\n",
        encoding="utf-8",
    )

    _install_fake_create_worktree(monkeypatch, tmp_path)
    monkeypatch.setenv("MOONSHOT_API_KEY", "sk-configured-provider-key")

    config = _provider_orchestrator_config()
    record = launch_devin_session(
        58,
        "agent/issue-58-provider-key",
        prompt_path,
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        command_template=(sys.executable, str(env_script)),
        config=config,
    )

    assert record.error is None, record.error
    assert record.pid is not None

    deadline = time.time() + 5
    while time.time() < deadline:
        log_text = Path(record.log_path).read_text(encoding="utf-8")
        if log_text.strip():
            break
        time.sleep(0.05)
    log_text = Path(record.log_path).read_text(encoding="utf-8").strip()

    assert log_text == "UNSET", (
        f"devin worker inherited the configured provider key "
        f"(MOONSHOT_API_KEY={log_text!r}); config= wiring must strip it "
        f"(issue #2795)"
    )

    record2 = launch_devin_session(
        59,
        "agent/issue-59-provider-key-unset",
        prompt_path,
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        command_template=(sys.executable, str(env_script)),
    )
    assert record2.error is None, record2.error
    deadline = time.time() + 5
    while time.time() < deadline:
        log_text2 = Path(record2.log_path).read_text(encoding="utf-8")
        if log_text2.strip():
            break
        time.sleep(0.05)
    assert log_text2.strip() == "sk-configured-provider-key", (
        "without config= no provider key may be stripped (the name comes from "
        "config, not a hardcoded list)"
    )

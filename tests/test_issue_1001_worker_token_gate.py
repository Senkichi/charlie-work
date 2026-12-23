from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from charlie_work.config import (
    AutoMergeConfig,
    ConfigError,
    DevinConfig,
    DispatchConfig,
    OrchestratorConfig,
    WorkerRoleConfig,
    build_config_from_data,
)
from charlie_work.env_sanitize import (
    STRIPPED_GH_TOKEN_VARS,
    sanitize_env,
)
from charlie_work.host.fakes import FakeWorkerLauncher
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state

from _fakes_github import FakeGitHub


def _config(
    *,
    adapter: str = "devin-shell",
    devin_worker_env: dict[str, str] | None = None,
) -> OrchestratorConfig:
    return OrchestratorConfig(
        auto_merge=AutoMergeConfig(required_checks=(), enabled=False),
        devin=DevinConfig(
            sessions_dir="sessions",
            worker_env=devin_worker_env or {},
        ),
        worker=WorkerRoleConfig(harness=adapter),
    )


def _events_of_kind(state: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    return [e for e in state.get("events", []) if e.get("kind") == kind]


def test_dispatch_proceeds_with_no_token_and_no_escalation(tmp_path: Path, fake_host) -> None:
    from charlie_work.adapters import SessionDispatchResult
    from charlie_work.workflow import OrchestratorApp

    config = _config(adapter="devin-shell")
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=False)

    def _fake_dispatch_sessions(repo_root, manifest_path, results_path, settings, requests):
        return [
            SessionDispatchResult(
                issue_number=req.issue_number,
                issue_title=req.issue_title,
                prompt_path=req.prompt_path,
                branch_name=req.branch_name,
                adapter=settings.adapter,
                ok=True,
                pid=999,
            )
            for req in requests
        ]

    fake_host(worker_launch=FakeWorkerLauncher([_fake_dispatch_sessions]))

    fake_gh.prs[0]["state"] = "CLOSED"
    result = app.dispatch(limit=1)

    assert result.ok is True
    assert result.data["selected_count"] == 1
    assert result.data.get("deferred_reason") != "worker_token_missing"
    state = load_state(paths.state_file)
    assert _events_of_kind(state, "worker_token_missing") == []
    assert state.get("worker_token_escalated") in (None, False)


def test_deprecated_require_flag_no_longer_defers() -> None:
    with pytest.raises(TypeError, match="require_worker_github_token"):
        DispatchConfig(require_worker_github_token=True)
    with pytest.raises(ConfigError, match="unknown key"):
        build_config_from_data({"dispatch": {"require_worker_github_token": True}})


def test_config_with_retired_key_still_loads(tmp_path: Path) -> None:
    import yaml

    config_path = tmp_path / "orchestrator.config.yaml"
    config_path.write_text("dispatch:\n  require_worker_github_token: true\n", encoding="utf-8")
    data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert data["dispatch"]["require_worker_github_token"] is True
    with pytest.raises(ConfigError, match="unknown key"):
        build_config_from_data(data)


def test_config_retired_key_must_still_be_bool() -> None:
    with pytest.raises(ConfigError, match="unknown key"):
        build_config_from_data({"dispatch": {"require_worker_github_token": True}})


def test_sanitize_env_still_strips_all_token_vars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()

    for var in STRIPPED_GH_TOKEN_VARS:
        monkeypatch.setenv(var, f"secret-value-for-{var}")

    env = sanitize_env(worktree_path)

    for var in STRIPPED_GH_TOKEN_VARS:
        assert var not in env, f"{var} must be stripped by sanitize_env"


def test_sanitize_env_uses_shared_constant() -> None:
    import inspect

    src = inspect.getsource(sanitize_env)
    assert "STRIPPED_GH_TOKEN_VARS" in src, (
        "sanitize_env must use the STRIPPED_GH_TOKEN_VARS constant, not an inline tuple"
    )


def test_token_gate_predicate_is_removed() -> None:
    import charlie_work.env_sanitize as env_sanitize_mod
    import charlie_work.local_work_park as lwp_mod

    assert not hasattr(env_sanitize_mod, "worker_github_token_findings")
    assert not hasattr(env_sanitize_mod, "WorkerTokenFinding")
    assert not hasattr(lwp_mod, "worker_github_token_findings_if_publishing")


def test_dispatch_impl_has_no_token_gate() -> None:
    import inspect

    import charlie_work.orchestration.dispatch_state as dispatch_state_mod

    src = inspect.getsource(dispatch_state_mod._dispatch_impl)
    assert "worker_github_token" not in src
    assert "worker_token" not in src


def test_doctor_has_no_token_check() -> None:
    import charlie_work.doctor as doctor_mod

    assert not hasattr(doctor_mod, "_check_worker_github_token")

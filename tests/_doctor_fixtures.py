from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import _git_templates
from charlie_work.config import (
    ApiBudgetConfig,
    OrchestratorConfig,
    ReviewDispatchConfig,
)
from charlie_work.config import (
    ApiProviderConfig,
    ApiWorkerConfig,
)
from charlie_work.github_capabilities._base import GitHubRunResult


@pytest.fixture(scope="module", autouse=True)
def _warm_plain_git_template(
    tmp_path_factory: pytest.TempPathFactory,
) -> _git_templates.EnvKey | None:
    if not _git_templates.reuse_enabled():
        return None
    from _worktree_fixtures import _init_repo

    with pytest.MonkeyPatch.context() as mp:
        for key, value in _git_templates.GIT_CONFIG_ENV.items():
            mp.setenv(key, value)
        _init_repo(tmp_path_factory.mktemp("plain-template-warmup") / "repo")
        if _git_templates._REGISTRY.lookup("plain") is None:
            return None
        return _git_templates.env_fingerprint()


def _write_workflow(repo_root: Path, body: str) -> None:
    workflows = repo_root / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "ci.yml").write_text(body, encoding="utf-8")


def _collect_allocation_checks(
    config: Any, fleet_dir: Path, *, now: Any = None
) -> list[tuple[str, bool, str]]:
    from charlie_work.doctor_allocation import _check_runner_allocation

    collected: list[tuple[str, bool, str]] = []

    def add(name: str, ok: bool, detail: str, *, severity: str = "error") -> None:
        collected.append((name, ok, detail))

    _check_runner_allocation(add, config, fleet_dir_override=str(fleet_dir), now=now)
    return collected


def _patch_resolve_to_diverge(monkeypatch: Any, literal: Path, redirected: Path) -> None:
    import os as _os
    import pathlib

    real_resolve = pathlib.Path.resolve

    def fake_resolve(self, *args, **kwargs):
        result = real_resolve(self, *args, **kwargs)
        if _os.path.normcase(_os.fspath(result)) == _os.path.normcase(_os.fspath(literal)):
            return redirected
        return result

    monkeypatch.setattr(pathlib.Path, "resolve", fake_resolve)


def _api_provider(
    *,
    api_key_env: str = "MOONSHOT_API_KEY",
    base_url: str = "https://api.moonshot.ai/anthropic",
) -> ApiProviderConfig:
    return ApiProviderConfig(
        base_url=base_url,
        api_key_env=api_key_env,
        model="kimi-k3",
        input_usd_per_mtok=3.0,
        output_usd_per_mtok=15.0,
        cached_input_usd_per_mtok=0.30,
    )


def _write_sidecar(sessions_dir: Path, name: str, payload: dict) -> None:
    (sessions_dir / name).write_text(json.dumps(payload), encoding="utf-8")


def _write_workflow_named(repo_root: Path, filename: str, body: str) -> None:
    workflows = repo_root / ".github" / "workflows"
    workflows.mkdir(parents=True, exist_ok=True)
    (workflows / filename).write_text(body, encoding="utf-8")


def _doctor_allocation_config(*, enabled: bool = True, budget: int = 8) -> Any:
    from dataclasses import replace

    from charlie_work.config import OrchestratorConfig

    base = OrchestratorConfig()
    return replace(
        base,
        runner_allocation=replace(
            base.runner_allocation, enabled=enabled, max_running_runners=budget
        ),
    )


def _write_allocation_stamp(
    fleet_dir: Path,
    *,
    age_seconds: float,
    source: Any,
    full_pass_interval_seconds: int | None = None,
    skip_reason: str | None = None,
    now: Any = None,
) -> None:
    import datetime

    from ci_fleet.charlie_work_adapter import ALLOCATION_STATE_FILENAME

    reference = now if now is not None else datetime.datetime.now(datetime.timezone.utc)
    when = reference - datetime.timedelta(seconds=age_seconds)
    payload: dict[str, Any] = {"version": 1, "updated_at": when.isoformat(), "repos": {}}
    if source is not None:
        payload["source"] = source
    if full_pass_interval_seconds is not None:
        payload["full_pass_interval_seconds"] = full_pass_interval_seconds
    if skip_reason is not None:
        payload["skip_reason"] = skip_reason
    (fleet_dir / ALLOCATION_STATE_FILENAME).write_text(json.dumps(payload), encoding="utf-8")


def _write_supervisor_heartbeat(fleet_dir: Path, payload: dict) -> None:
    from charlie_work.supervisor_lifecycle import HEARTBEAT_FILENAME

    (fleet_dir / HEARTBEAT_FILENAME).write_text(json.dumps(payload), encoding="utf-8")


def _config(**kwargs) -> OrchestratorConfig:
    kwargs.setdefault("review_dispatch", ReviewDispatchConfig(enabled=True))
    return OrchestratorConfig(**kwargs)


class FakeDoctorGitHub:
    def __init__(self, labels: list[str] | None = None) -> None:
        self.labels = labels if labels is not None else []

    def auth_status(self) -> GitHubRunResult:
        return GitHubRunResult(ok=True, returncode=0, stdout="", stderr="", value="", error=None)

    def label_list(self):
        return [{"name": name} for name in self.labels]


def _api_worker_config(
    *,
    enabled: bool = True,
    provider: ApiProviderConfig | None = None,
    budget: ApiBudgetConfig | None = None,
    provider_name: str = "kimi-k3",
) -> ApiWorkerConfig:
    return ApiWorkerConfig(
        enabled=enabled,
        provider=provider_name,
        providers={provider_name: provider or _api_provider()},
        budget=budget or ApiBudgetConfig(),
    )


def _make_fleet_json(tmp_path: Path, state_dir: Path) -> Path:
    fleet_dir_path = tmp_path / "fleet"
    fleet_dir_path.mkdir(parents=True, exist_ok=True)
    fleet_json = fleet_dir_path / "fleet.json"
    fleet_json.write_text(
        json.dumps(
            {
                "version": 1,
                "repos": {
                    "owner/repo": {
                        "repo_root": str(tmp_path),
                        "state_dir": str(state_dir),
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return fleet_json

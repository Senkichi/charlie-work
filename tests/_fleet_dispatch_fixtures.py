from __future__ import annotations

import dataclasses
import inspect
import json as _json
import os
import subprocess
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock
import pytest
from charlie_work import fleet_dispatch as _fleet_dispatch_module
from charlie_work import layout
from charlie_work.config import (
    OrchestratorConfig,
    RunnerAllocationConfig,
    RunnerScalingConfig,
)
from charlie_work.fleet_dispatch import _CiFleetDirtyCheck
from charlie_work.fleet_lanes import (
    REAL_LANE_PORTS,
    Lane,
    LanePolicy,
    LaneSkip,
    LaneSkipped,
    open_lane,
)
from charlie_work.main_sync import MainSyncPassResult
from charlie_work.notify import NotifyResult
from charlie_work.pending_sync import BootSyncRepair
from charlie_work.registered_repos import RegisteredRepo, Unresolved, UnresolvedReason
from charlie_work.supervise import SelfDeployResult
from charlie_work.command_result import CommandResult


ISOLATED_NOTIFY_DIGEST_REL = Path("notify") / "digest.jsonl"


def _iso(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


_supervisor_started = datetime.now(UTC).replace(microsecond=0)


SUPERVISOR_STARTED_AT = _iso(_supervisor_started)


SUPERVISOR_BEAT_AT = _iso(_supervisor_started + timedelta(seconds=2609))


def registered_repo(key: str = "owner/repo1", repo_root: Path | None = None) -> RegisteredRepo:
    return RegisteredRepo(key, repo_root, None, None, False, "", None)


class ScriptedLanes:
    def __init__(
        self, outcomes: Mapping[str, object], *, fleet_dir: Path, config: OrchestratorConfig
    ):
        self.outcomes = dict(outcomes)
        self.fleet_dir = fleet_dir
        self.config = config
        self.calls: list[tuple[str, LanePolicy]] = []

    def __call__(self, repo: RegisteredRepo, policy: LanePolicy) -> Lane | LaneSkipped:
        self.calls.append((repo.key, policy))
        if repo.repo_root is None or not repo.repo_root.is_dir():
            return open_lane(
                repo,
                policy,
                fleet_state_path=layout.state_file_path(self.fleet_dir),
                ports=REAL_LANE_PORTS,
            )
        if repo.key not in self.outcomes:
            raise AssertionError(f"scripted_lanes has no outcome for {repo.key}")
        outcome = self.outcomes[repo.key]
        if isinstance(outcome, (Lane, LaneSkipped)):
            return outcome
        if isinstance(outcome, LaneSkip):
            if outcome is LaneSkip.STALE:
                return LaneSkipped(
                    repo,
                    LaneSkip.STALE,
                    unresolved=Unresolved(
                        UnresolvedReason.REPO_ROOT_MISSING,
                        str(repo.repo_root),
                    ),
                )
            if outcome is LaneSkip.RETIRED_QUIESCENT:
                return LaneSkipped(
                    repo,
                    LaneSkip.RETIRED_QUIESCENT,
                    raw_config=self.config,
                    retired=True,
                )
            if outcome is LaneSkip.LOCK_HELD:
                return LaneSkipped(
                    repo,
                    LaneSkip.LOCK_HELD,
                    raw_config=self.config,
                    retired=False,
                )
            return LaneSkipped(
                repo,
                LaneSkip.OPEN_FAILED,
                error=RuntimeError("scripted open failure"),
            )
        if isinstance(outcome, Exception):
            return LaneSkipped(repo, LaneSkip.OPEN_FAILED, error=outcome)
        if isinstance(outcome, BaseException):
            raise outcome
        if inspect.isfunction(outcome):
            return outcome(repo, policy)
        return Lane.adopt(
            repo,
            outcome,
            outcome.gh,
            self.config,
            policy=policy,
            fleet_state_path=layout.state_file_path(self.fleet_dir),
            lock=None,
            retired=False,
            raw_config=self.config,
        )


def scripted_lanes(
    outcomes: Mapping[str, object] | None = None,
    *,
    fleet_dir: Path,
    config: OrchestratorConfig | None = None,
) -> ScriptedLanes:
    return ScriptedLanes(
        outcomes or {},
        fleet_dir=fleet_dir,
        config=OrchestratorConfig() if config is None else config,
    )


class _StepClock:
    def __init__(self, steps: list[float], after: float) -> None:
        self._steps = list(steps)
        self._after = after
        self._n = 0

    def __call__(self) -> float:
        value = self._steps[self._n] if self._n < len(self._steps) else self._after
        self._n += 1
        return value


@pytest.fixture(autouse=True)
def _patch_self_deploy_for_fleet_tests(monkeypatch: Any, tmp_path: Path) -> dict[str, MagicMock]:
    monkeypatch.setattr(
        "charlie_work.fleet_dispatch.self_deploy",
        lambda _repo_root, **_kwargs: SelfDeployResult(
            ok=True,
            pulled=False,
            changed=False,
            synced=False,
            message="test no-op",
        ),
    )
    monkeypatch.setattr(
        "charlie_work.fleet_dispatch.heal_pending_sync_at_boot",
        lambda *a, **k: BootSyncRepair(),
    )
    monkeypatch.setattr(
        "charlie_work.fleet_dispatch.run_main_sync_pass",
        lambda **_kwargs: MainSyncPassResult(),
    )
    mocks: dict[str, MagicMock] = {}
    for name in (
        "detect_prior_abnormal_exit",
        "record_prior_abnormal_exit",
        "record_supervisor_started",
        "update_supervisor_heartbeat",
        "record_supervisor_exit",
        "is_exit_alertable",
    ):
        m = MagicMock(name=name)
        monkeypatch.setattr("charlie_work.fleet_dispatch." + name, m)
        mocks[name] = m
    mocks["detect_prior_abnormal_exit"].return_value = None
    mocks["is_exit_alertable"].return_value = False

    real_emit_digest = _fleet_dispatch_module.emit_digest
    isolated_digest = tmp_path / ISOLATED_NOTIFY_DIGEST_REL

    def _isolated_emit_digest(config: Any, digest: Any) -> NotifyResult:
        sink = str(getattr(config, "sink", "") or "").lower()
        if sink != "file":
            return NotifyResult(ok=True)
        file_path = getattr(config, "file_path", "")
        if not file_path:
            return real_emit_digest(config, digest)
        try:
            redirected = dataclasses.replace(config, file_path=str(isolated_digest))
        except TypeError:
            return NotifyResult(
                ok=False,
                error="test isolation: notify config is not a dataclass; refusing real emit",
            )
        return real_emit_digest(redirected, digest)

    monkeypatch.setattr("charlie_work.fleet_dispatch.emit_digest", _isolated_emit_digest)
    return mocks


@pytest.fixture(autouse=True)
def _patch_ci_fleet_dirty_for_hermetic_tests(monkeypatch: Any) -> None:
    monkeypatch.setattr(
        "charlie_work.fleet_dispatch._ci_fleet_worktree_dirty",
        lambda _module_file=None: _CiFleetDirtyCheck(is_dirty=False),
    )


def _stub_fleet_config_retirement_sweep(monkeypatch: Any) -> None:
    monkeypatch.setattr(
        "charlie_work.fleet_dispatch._run_fleet_config_retirement_sweep",
        lambda *_args, **_kwargs: [],
    )


def _per_repo_runtime_paths(repo_root: Any, _state_dir: Any = None, **_kwargs: Any) -> MagicMock:
    paths = MagicMock()
    paths.root = Path(repo_root) / ".var" / "charlie-work"
    return paths


def _drained_fleet_result() -> CommandResult:
    return CommandResult(
        True,
        "fleet pass complete",
        {
            "repos": {"owner/repo": {"ok": True}},
            "digest": {"count": 0, "events": []},
        },
    )


def _active_fleet_result(dispatched: int = 1) -> CommandResult:
    return CommandResult(
        True,
        "fleet pass complete",
        {
            "repos": {
                "owner/repo": {
                    "ok": True,
                    "dispatch": {"selected_count": dispatched},
                }
            },
            "digest": {"count": 0, "events": []},
        },
    )


def _failed_fleet_result(
    repo_messages: dict[str, str | None],
) -> CommandResult:
    repos = {key: {"ok": False, "message": message} for key, message in repo_messages.items()}
    return CommandResult(
        False,
        "fleet pass complete",
        {"repos": repos, "digest": {"count": 0, "events": []}},
    )


def _mixed_fleet_result(
    conditions: dict[str, str | None] | None = None,
    errored: dict[str, str | None] | None = None,
    ok: dict[str, dict[str, Any]] | None = None,
) -> CommandResult:
    repos: dict[str, dict[str, Any]] = {}
    for key, msg in (conditions or {}).items():
        repos[key] = {"ok": False, "message": msg}
    for key, msg in (errored or {}).items():
        repos[key] = {"ok": False, "message": msg, "errored": True}
    for key, data in (ok or {}).items():
        entry = {"ok": True}
        entry.update(data)
        repos[key] = entry
    return CommandResult(
        False,
        "fleet pass complete",
        {"repos": repos, "digest": {"count": 0, "events": []}},
    )


def _repair_payload(
    issue_numbers: list[int] | None = None,
    failures: list[int] | None = None,
    errored: list[int] | None = None,
    deferred: int = 0,
) -> dict[str, Any]:
    return {
        "issue_numbers": issue_numbers or [],
        "failures": failures or [],
        "errored": errored or [],
        "deferred": deferred,
    }


_API_WORKER_YAML = """\
api_worker:
  enabled: {enabled}
  provider: kimi-k3
  providers:
    kimi-k3:
      base_url: https://api.moonshot.ai/anthropic
      api_key_env: MOONSHOT_API_KEY
      model: kimi-k3
      input_usd_per_mtok: 3.0
      output_usd_per_mtok: 15.0
      cached_input_usd_per_mtok: 0.30
  budget:
    max_usd_per_day: 5.0
    lifetime_usd: 15.0
"""


_BASE_YAML = """\
labels:
  ready: automated-ready
  queued: agent:queued
  in_progress: agent:in-progress
runtime:
  state_dir: .var/charlie-work
"""


def _make_repo(tmp_path: Path, name: str, *, api_worker: str | None) -> Path:
    repo = tmp_path / name
    repo.mkdir(parents=True)
    config = repo / "orchestrator.config.yaml"
    content = _BASE_YAML
    if api_worker is not None:
        content += "\n" + api_worker
    config.write_text(content, encoding="utf-8")
    (repo / ".var" / "charlie-work").mkdir(parents=True)
    return repo


def _make_fleet_json(tmp_path: Path, fleet_dir: Path, repos: dict[str, dict[str, Any]]) -> None:
    fleet_json = fleet_dir / "fleet.json"
    fleet_json.parent.mkdir(parents=True, exist_ok=True)
    registry = {"version": 1, "repos": repos}
    fleet_json.write_text(_json.dumps(registry, indent=2), encoding="utf-8")


def _allocation_config(**overrides: Any) -> OrchestratorConfig:
    return OrchestratorConfig(
        runner_allocation=RunnerAllocationConfig(**overrides),
        runner_scaling=RunnerScalingConfig(managed_root="C:/fallback-root"),
    )


def _make_ci_fleet_git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "ci_fleet_repo"
    repo.mkdir()
    pkg = repo / "src" / "ci_fleet"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("# ci_fleet", encoding="utf-8")

    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text("[user]\n\tname = Test\n\temail = test@test\n", encoding="utf-8")
    env = dict(os.environ, GIT_CONFIG_GLOBAL=str(gitconfig))

    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=repo,
        check=True,
        capture_output=True,
        env=env,
    )
    return repo

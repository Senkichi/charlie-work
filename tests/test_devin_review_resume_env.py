from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import charlie_work.process_utils as process_utils
from charlie_work import devin_review_resume
from charlie_work.adapter_launch import spawned as spawned_phase
from charlie_work.config import (
    ApiProviderConfig,
    ApiWorkerConfig,
    OrchestratorConfig,
    ReviewDispatchConfig,
)
from charlie_work.paths import runtime_paths


def _provider_api_worker_config() -> ApiWorkerConfig:
    return ApiWorkerConfig(
        enabled=True,
        provider="kimi-k3",
        max_concurrent_sessions=1,
        providers={
            "kimi-k3": ApiProviderConfig(
                base_url="https://api.moonshot.ai/anthropic",
                api_key_env="MOONSHOT_API_KEY",
                model="kimi-k3",
                input_usd_per_mtok=3.0,
                output_usd_per_mtok=15.0,
                cached_input_usd_per_mtok=0.30,
            )
        },
    )


def test_review_resume_strips_configured_provider_key_from_popen_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from _fakes_github import FakeGitHub
    from charlie_work.workflow import OrchestratorApp

    reviews_dir = tmp_path / "reviews"
    reviews_dir.mkdir()
    checkout = reviews_dir / "pr-2087"
    checkout.mkdir()
    log_path = reviews_dir / "issue-2087.log"
    log_path.write_text(
        "warning: rejected a tool call that requires confirmation. "
        "Running in non-interactive mode.\n",
        encoding="utf-8",
    )
    (reviews_dir / "issue-2087.json").write_text(
        json.dumps(
            {
                "issue_number": 2087,
                "branch": "agent/issue-2081-x",
                "worktree_path": str(checkout),
                "prompt_path": str(reviews_dir / "p.md"),
                "command": ["devin", "--model", "swe-2-high", "--print"],
                "pid": 40001,
                "started_at": "2026-09-30T18:18:26Z",
                "log_path": str(log_path),
                "process_start_time": 1_790_792_306.5,
                "session_id": "sess-1",
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        devin_review_resume,
        "run_captured",
        lambda *a, **k: SimpleNamespace(
            ok=True,
            stdout=json.dumps([{"id": "sess-1", "last_activity_at": 4_000_000_000}]),
            returncode=0,
        ),
    )
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *a, **k: False)
    monkeypatch.setenv("MOONSHOT_API_KEY", "sk-configured-provider-key")

    captured: dict[str, Any] = {}

    class FakeProcess:
        pid = 40042

    def fake_popen_worker(command: list[str], **kwargs: Any) -> FakeProcess:
        captured["command"] = list(command)
        captured["env"] = kwargs.get("env")
        return FakeProcess()

    monkeypatch.setattr(devin_review_resume, "popen_worker", fake_popen_worker)
    monkeypatch.setattr(process_utils, "get_process_start_time", lambda *a, **k: 1.0)
    monkeypatch.setattr(spawned_phase, "start_terminal_status_watcher", lambda *a, **k: None)

    config = OrchestratorConfig(
        review_dispatch=ReviewDispatchConfig(enabled=True),
        api_worker=_provider_api_worker_config(),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.root.mkdir(parents=True, exist_ok=True)
    (paths.root / "state.json").write_text(
        json.dumps({"version": 1, "issues": {}, "prs": {}, "events": []}),
        encoding="utf-8",
    )
    app = OrchestratorApp(tmp_path, paths, config, FakeGitHub())

    worker = SimpleNamespace(adapter_kind="devin", log_path=str(log_path))
    ok = devin_review_resume.resume_exec_rejected_review(app, worker, 2087, reviews_dir)

    assert ok is True, captured
    env = captured["env"]
    assert env is not None, "popen_worker must receive the sanitized env kwarg"
    assert "MOONSHOT_API_KEY" not in env, (
        "the resumed reviewer's env must not carry the configured provider key (issue #2795)"
    )
    assert "GH_CONFIG_DIR" in env

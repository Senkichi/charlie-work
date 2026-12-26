from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from charlie_work.api_budget import LEDGER_FILENAME, ledger_path, load_ledger
from charlie_work.claude_code import _sidecar_path
from charlie_work.config import ApiProviderConfig, ApiWorkerConfig


def api_provider(
    *,
    input_usd_per_mtok: float = 3.0,
    output_usd_per_mtok: float = 15.0,
    cached_input_usd_per_mtok: float = 0.30,
) -> ApiProviderConfig:
    return ApiProviderConfig(
        base_url="https://api.example.com/anthropic",
        api_key_env="EXAMPLE_API_KEY",
        model="example-model",
        input_usd_per_mtok=input_usd_per_mtok,
        output_usd_per_mtok=output_usd_per_mtok,
        cached_input_usd_per_mtok=cached_input_usd_per_mtok,
    )


def api_worker_config(provider_name: str = "example") -> ApiWorkerConfig:
    return ApiWorkerConfig(
        enabled=True,
        provider=provider_name,
        providers={provider_name: api_provider()},
    )


def write_api_sidecar(
    sessions_dir: Path,
    issue_number: int,
    *,
    provider: str = "example",
    pid: int | None = None,
    error: str | None = None,
    failure_kind: str | None = None,
    session_id: str = "sess-1",
    started_at: str = "2026-07-22T10:00:00Z",
) -> Path:
    sidecar = _sidecar_path(sessions_dir, issue_number, "api")
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    log_path = sessions_dir / f"issue-{issue_number}.claude.log"
    payload: dict[str, Any] = {
        "issue_number": issue_number,
        "branch": f"agent/issue-{issue_number}",
        "worktree_path": "",
        "prompt_path": "",
        "command": [],
        "pid": pid,
        "started_at": started_at,
        "log_path": str(log_path),
        "error": error,
        "failure_kind": failure_kind,
        "process_start_time": None,
        "reclaimed": None,
        "adapter_kind": "api",
        "provider": provider,
        "session_id": session_id,
    }
    sidecar.write_text(json.dumps(payload), encoding="utf-8")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if not log_path.exists():
        log_path.write_text("", encoding="utf-8")
    return sidecar


def write_api_events(
    sessions_dir: Path,
    issue_number: int,
    *,
    input_tokens: int = 1_000_000,
    output_tokens: int = 200_000,
    cache_read: int = 500_000,
) -> Path:
    events_path = sessions_dir / f"issue-{issue_number}.events.jsonl"
    events_path.parent.mkdir(parents=True, exist_ok=True)
    event = {
        "type": "result",
        "subtype": "success",
        "session_id": "sess-1",
        "total_cost_usd": 0.0,
        "usage": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": cache_read,
        },
    }
    events_path.write_text(json.dumps(event) + "\n", encoding="utf-8")
    return events_path


def ledger_entries(state_dir: Path):
    return load_ledger(ledger_path(state_dir)).sessions


def ledger_file(state_dir: Path) -> Path:
    return Path(state_dir) / LEDGER_FILENAME

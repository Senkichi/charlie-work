"""The claude-cloud harness is registered everywhere a worker harness must be."""

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

import pytest

from charlie_work import adapter_fate_profile, adapters, harnesses
from charlie_work.claude_code import (
    _ADAPTER_SIDECAR_SUFFIXES,
    CLAUDE_RECORD_KINDS,
    ClaudeWorkerRecord,
    _write_record,
)
from charlie_work.cloud_config import CloudConfig
from charlie_work.cloud_session.driver import BILLING_ENV
from charlie_work.config import ConfigError, OrchestratorConfig, build_config_from_data
from charlie_work.worker import iter_workers


def test_registry_entry() -> None:
    cloud = harnesses.HARNESS_REGISTRY["claude-cloud"]
    assert cloud.worker is True
    assert cloud.review is False
    assert cloud.adapter_kind == "claude-cloud"
    assert cloud.remote is True
    assert cloud.requires_model is False
    assert "claude-cloud" in harnesses.WORKER_HARNESSES
    assert "claude-cloud" not in harnesses.REVIEWER_HARNESSES


def test_only_the_cloud_harness_is_remote() -> None:
    remote = {name for name, caps in harnesses.HARNESS_REGISTRY.items() if caps.remote}
    assert remote == {"claude-cloud"}


def test_fate_profile_covers_the_harness() -> None:
    profile = adapter_fate_profile.profile_for("claude-cloud")
    assert profile is not None
    assert profile.harness == "claude-cloud"
    assert profile.writes_terminal_record is True
    assert profile.account_error_detection is False
    assert profile.releases_blocked_tool is False
    assert profile.log_digest is None
    assert profile.quota_reset is None


def test_fate_profile_reads_the_cloud_sidecar() -> None:
    profile = adapter_fate_profile.profile_for("claude-cloud")
    assert profile is not None and profile.sidecar is not None
    path = profile.sidecar.path(Path("sessions"), 7)
    assert path.name == "issue-7.cloud.json"
    assert profile.sidecar.terminal_suffix == "cloud"


def test_sidecar_suffix() -> None:
    assert _ADAPTER_SIDECAR_SUFFIXES["claude-cloud"] == "cloud"
    assert "claude-cloud" in CLAUDE_RECORD_KINDS


def test_dispatch_table_covers_the_harness() -> None:
    assert "claude-cloud" in adapters._ADAPTER_DISPATCHERS


def test_config_defaults_ship_on() -> None:
    cloud = OrchestratorConfig().cloud
    assert cloud.enabled is True
    assert cloud.max_concurrent_sessions == 5
    assert cloud.poll_seconds == 60
    assert cloud.max_session_minutes == 120
    assert cloud.command == ()
    assert (cloud.trigger_id, cloud.fire_token_env, cloud.launch_prefix) == ("", "", ())
    assert cloud.worker_env == {}


def test_cloud_section_loads_from_config_data() -> None:
    config = build_config_from_data(
        {
            "cloud": {
                "trigger_id": "trig_01Xyz",
                "fire_token_env": "FIRE_TOKEN",
                "launch_prefix": ["secretenv", "run", "FIRE_TOKEN", "--"],
                "max_concurrent_sessions": 2,
            }
        }
    )
    assert config.cloud.trigger_id == "trig_01Xyz"
    assert config.cloud.fire_token_env == "FIRE_TOKEN"
    assert config.cloud.launch_prefix == ("secretenv", "run", "FIRE_TOKEN", "--")
    assert config.cloud.max_concurrent_sessions == 2


def test_cloud_section_rejects_a_negative_cap() -> None:
    with pytest.raises(ConfigError, match=r"^cloud\.max_concurrent_sessions"):
        build_config_from_data({"cloud": {"max_concurrent_sessions": -1}})


def test_cloud_worker_harness_loads_in_a_role_chain() -> None:
    config = build_config_from_data(
        {
            "worker": {
                "harness": "claude-code",
                "model": "m",
                "fallbacks": [{"harness": "claude-cloud"}],
            }
        }
    )
    assert [entry.harness for entry in config.worker.fallbacks] == ["claude-cloud"]


@pytest.mark.parametrize("name", BILLING_ENV)
def test_a_billing_variable_cannot_hold_the_fire_token(name: str) -> None:
    with pytest.raises(ValueError, match=name):
        CloudConfig(fire_token_env=name)


def test_a_billing_variable_is_rejected_at_config_load() -> None:
    with pytest.raises(ConfigError, match="ANTHROPIC_API_KEY"):
        build_config_from_data({"cloud": {"fire_token_env": "ANTHROPIC_API_KEY"}})


def test_a_named_fire_token_variable_is_accepted() -> None:
    assert CloudConfig(fire_token_env="FIRE_TOKEN").fire_token_env == "FIRE_TOKEN"


def _cloud_record(tmp_path: Path, issue: int) -> ClaudeWorkerRecord:
    return ClaudeWorkerRecord(
        issue_number=issue,
        branch=f"agent/issue-{issue}",
        worktree_path=str(tmp_path / "wt"),
        prompt_path=str(tmp_path / "prompt.md"),
        command=("python", "-m", "charlie_work.cloud_session.watch"),
        pid=999_999_937,
        started_at="2026-12-11T00:00:00+00:00",
        log_path=str(tmp_path / "log.txt"),
        adapter_kind="claude-cloud",
    )


def test_iter_workers_discovers_a_cloud_sidecar(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    _write_record(sessions_dir, _cloud_record(tmp_path, 41))
    assert (sessions_dir / "issue-41.cloud.json").exists()

    [view] = iter_workers(sessions_dir)
    assert view.issue_number == 41
    assert view.adapter_kind == "claude-cloud"
    # Liveness follows the watcher's pid, like any other process-backed worker.
    assert replace(view, pid=os.getpid(), process_start_time=None).is_alive() is True
    assert replace(view, pid=999_999_937, process_start_time=None).is_alive() is False


def test_reaping_a_cloud_worker_removes_its_sidecar(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    _write_record(sessions_dir, _cloud_record(tmp_path, 42))

    [view] = iter_workers(sessions_dir)
    view.reap_sidecar(sessions_dir)
    assert not (sessions_dir / "issue-42.cloud.json").exists()

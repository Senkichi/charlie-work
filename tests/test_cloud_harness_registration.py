"""The claude-cloud harness is registered everywhere a worker harness must be."""

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from charlie_work import adapter_fate_profile, adapters, harnesses, launch_events
from charlie_work.claude_code import (
    _ADAPTER_SIDECAR_SUFFIXES,
    CLAUDE_RECORD_KINDS,
    ClaudeWorkerRecord,
    _write_record,
)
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
    assert profile.record_failure is not None

    with patch(
        "charlie_work.sidecar_failure.record_sidecar_failure", return_value=("patched", None)
    ) as mock_writer:
        result = profile.record_failure("sessions", 7, fallback_kind="stalled")

    assert result == ("patched", None)
    mock_writer.assert_called_once_with("claude-cloud", "sessions", 7, fallback_kind="stalled")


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
    assert cloud.strip_session_footer is True
    assert cloud.allow_public_repo is False


def test_cloud_section_loads_from_config_data() -> None:
    config = build_config_from_data(
        {
            "cloud": {
                "trigger_id": "trig_01Xyz",
                "fire_token_env": "FIRE_TOKEN",
                "launch_prefix": ["secret-wrapper", "run", "FIRE_TOKEN", "--"],
                "max_concurrent_sessions": 2,
                "strip_session_footer": False,
                "allow_public_repo": True,
            }
        }
    )
    assert config.cloud.allow_public_repo is True
    assert config.cloud.trigger_id == "trig_01Xyz"
    assert config.cloud.fire_token_env == "FIRE_TOKEN"
    assert config.cloud.launch_prefix == ("secret-wrapper", "run", "FIRE_TOKEN", "--")
    assert config.cloud.max_concurrent_sessions == 2
    assert config.cloud.strip_session_footer is False


def test_cloud_section_rejects_a_negative_cap() -> None:
    with pytest.raises(ConfigError, match=r"^cloud\.max_concurrent_sessions"):
        build_config_from_data({"cloud": {"max_concurrent_sessions": -1}})


def test_cloud_section_rejects_a_non_bool_footer_strip_switch() -> None:
    with pytest.raises(ConfigError, match=r"^cloud\.strip_session_footer: expected bool"):
        build_config_from_data({"cloud": {"strip_session_footer": "yes"}})


@pytest.mark.parametrize("field", ["poll_seconds", "max_session_minutes"])
@pytest.mark.parametrize("value", [0, -5])
def test_cloud_section_rejects_a_duration_that_is_not_positive(field: str, value: int) -> None:
    with pytest.raises(ConfigError, match=f"^cloud[.]{field}"):
        build_config_from_data({"cloud": {field: value}})


def test_cloud_section_accepts_the_smallest_durations() -> None:
    config = build_config_from_data({"cloud": {"poll_seconds": 1, "max_session_minutes": 1}})

    assert (config.cloud.poll_seconds, config.cloud.max_session_minutes) == (1, 1)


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


def test_the_manifest_instructions_describe_the_cloud_watcher() -> None:
    text = " ".join(adapters._instructions("claude-cloud"))
    assert "cloud session" in text
    assert "Devin" not in text


def _dispatch_one_cloud_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, write_prompt: bool = True
) -> tuple[adapters.SessionDispatchResult, list[dict[str, object]]]:
    events: list[dict[str, object]] = []
    monkeypatch.setattr(
        launch_events, "emit_launch_failed", lambda state_path, **kwargs: events.append(kwargs)
    )
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    prompt_path = tmp_path / "prompt.md"
    if write_prompt:
        prompt_path.write_text("Do the thing.", encoding="utf-8")
    request = adapters.SessionRequest(
        issue_number=51, issue_title="t", prompt_path=prompt_path, branch_name="agent/issue-51"
    )
    settings = adapters.AdapterSettings(
        adapter="claude-cloud", sessions_dir=sessions_dir, config=OrchestratorConfig()
    )
    [result] = adapters.dispatch_sessions(
        tmp_path, tmp_path / "manifest.json", tmp_path / "results.json", settings, [request]
    )
    return result, events


def test_a_cloud_launch_failure_is_a_failed_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failed_launch(issue_number, branch, prompt_text, **kwargs):
        return replace(
            _cloud_record(tmp_path, issue_number), pid=None, error="worktree creation failed: x"
        )

    monkeypatch.setattr("charlie_work.cloud_worker.launch_cloud_worker", failed_launch)

    result, _ = _dispatch_one_cloud_request(tmp_path, monkeypatch)

    assert result.ok is False
    assert result.adapter == "claude-cloud"
    assert result.error == "worktree creation failed: x"


def test_a_raising_cloud_launcher_is_a_failed_result_not_an_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def raising_launch(issue_number, branch, prompt_text, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("charlie_work.cloud_worker.launch_cloud_worker", raising_launch)

    result, events = _dispatch_one_cloud_request(tmp_path, monkeypatch)

    assert result.ok is False
    assert result.adapter == "claude-cloud"
    assert "boom" in (result.error or "")
    assert [(e["harness"], e["error_class"]) for e in events] == [
        ("claude-cloud", launch_events.LAUNCH_ERR_INTERNAL)
    ]


def test_an_unreadable_cloud_prompt_is_a_failed_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected_launch(*args, **kwargs):
        raise AssertionError("the launcher must not run without a prompt")

    monkeypatch.setattr("charlie_work.cloud_worker.launch_cloud_worker", unexpected_launch)

    result, events = _dispatch_one_cloud_request(tmp_path, monkeypatch, write_prompt=False)

    assert result.ok is False
    assert result.adapter == "claude-cloud"
    assert [(e["harness"], e["error_class"]) for e in events] == [
        ("claude-cloud", launch_events.LAUNCH_ERR_PROMPT)
    ]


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

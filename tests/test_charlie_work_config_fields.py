from __future__ import annotations

import errno
from pathlib import Path
import pytest
from _fakes_github import FakeGitHub
from _helpers import EXAMPLES_DIR
from charlie_work.config import (
    AutoMergeConfig,
    OrchestratorConfig,
    SignatureRule,
    find_config_path,
    load_config,
)
from charlie_work.paths import runtime_paths
from charlie_work.workflow import OrchestratorApp
import charlie_work.state as state_module


def test_runner_scaling_config_parses_with_enabled_flag(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    config_file.write_text(
        """
runner_scaling:
  enabled: true
  managed_root: "C:\\\\actions-runners"
  runner_dir_prefix: "jc-"
  runner_name_template: "jc-selfhost-{n}"
  package_zip: "C:\\\\packages\\\\runner.zip"
  min_runners: 2
  max_runners: 20
  ram_per_job_gb: 4.0
  min_free_ram_gb: 8.0
  max_host_cpu_pct: 90.0
  idle_scale_down_minutes: 30
  cooldown_minutes: 10
"""
    )
    config = load_config(config_file)
    assert config.runner_scaling.enabled is True
    assert config.runner_scaling.managed_root == "C:\\actions-runners"
    assert config.runner_scaling.runner_dir_prefix == "jc-"
    assert config.runner_scaling.runner_name_template == "jc-selfhost-{n}"
    assert config.runner_scaling.package_zip == "C:\\packages\\runner.zip"
    assert config.runner_scaling.min_runners == 2
    assert config.runner_scaling.max_runners == 20
    assert config.runner_scaling.ram_per_job_gb == 4.0
    assert config.runner_scaling.min_free_ram_gb == 8.0
    assert config.runner_scaling.max_host_cpu_pct == 90.0
    assert config.runner_scaling.idle_scale_down_minutes == 30
    assert config.runner_scaling.cooldown_minutes == 10


def test_runner_scaling_config_rejects_invalid_numeric_types(tmp_path: Path) -> None:
    from charlie_work.config import ConfigError

    config_file = tmp_path / "orchestrator.config.yaml"
    config_file.write_text(
        """
runner_scaling:
  enabled: true
  min_runners: "not-a-number"
"""
    )
    with pytest.raises(
        ConfigError,
        match=r"^runner_scaling\.min_runners: expected int, got 'not-a-number' \(str\)$",
    ):
        load_config(config_file)


def test_runner_scaling_config_rejects_invalid_string_types(tmp_path: Path) -> None:
    from charlie_work.config import ConfigError

    config_file = tmp_path / "orchestrator.config.yaml"
    config_file.write_text(
        """
runner_scaling:
  enabled: true
  managed_root: 123
"""
    )
    with pytest.raises(
        ConfigError, match=r"^runner_scaling\.managed_root: expected string, got 123 \(int\)$"
    ):
        load_config(config_file)


def test_runner_scaling_config_rejects_invalid_boolean_type(tmp_path: Path) -> None:
    from charlie_work.config import ConfigError

    config_file = tmp_path / "orchestrator.config.yaml"
    config_file.write_text(
        """
runner_scaling:
  enabled: "true"
"""
    )
    with pytest.raises(
        ConfigError, match=r"^runner_scaling\.enabled: expected bool, got 'true' \(str\)$"
    ):
        load_config(config_file)


def test_auto_merge_config_rejects_stale_base_deadlock(tmp_path: Path) -> None:
    from charlie_work.config import (
        AutoMergeConfig,
        ConfigError,
        build_config_from_data,
        load_config,
    )

    deadlock = r"^auto_merge\.require_current_base: expected false when .*permanent merge deadlock.*, got True$"
    for strategy in ("off", False):
        with pytest.raises(ConfigError, match=deadlock):
            build_config_from_data(
                {"auto_merge": {"require_current_base": True, "update_open_prs": strategy}}
            )

    config_file = tmp_path / "orchestrator.config.yaml"
    config_file.write_text(
        """
auto_merge:
  update_open_prs: off
"""
    )
    with pytest.raises(ConfigError, match=deadlock):
        load_config(config_file)

    assert AutoMergeConfig(require_current_base=False, update_open_prs="off")
    assert AutoMergeConfig(require_current_base=True, update_open_prs="next")
    assert AutoMergeConfig(require_current_base=True, update_open_prs="all")


def test_auto_merge_config_mergequeue_label_defaults_to_none(tmp_path: Path) -> None:
    from charlie_work.config import AutoMergeConfig

    assert AutoMergeConfig().mergequeue_label is None


def test_coverage_probe_config_is_frozen() -> None:
    from charlie_work.config import CoverageProbeConfig
    from dataclasses import FrozenInstanceError

    config = CoverageProbeConfig()
    try:
        config.enabled = True  # type: ignore[misc]
        raise AssertionError("expected FrozenInstanceError")
    except FrozenInstanceError:
        pass


def test_orchestrator_config_ctor_wires_coverage_probe_field() -> None:
    from charlie_work.config import CoverageProbeConfig

    config = OrchestratorConfig()

    assert config.coverage_probe == CoverageProbeConfig()


def test_find_config_path_prefers_explicit_then_repo_root(tmp_path: Path) -> None:
    explicit = tmp_path / "elsewhere.yaml"
    assert find_config_path(tmp_path, explicit) == explicit

    assert find_config_path(tmp_path) is None

    repo_config = tmp_path / "orchestrator.config.yaml"
    repo_config.write_text("labels:\n  ready: automated-ready\n", encoding="utf-8")
    assert find_config_path(tmp_path) == repo_config


def test_auto_merge_config_queue_bot_login_defaults_to_none(tmp_path: Path) -> None:
    assert AutoMergeConfig().queue_bot_login is None


def test_auto_merge_config_mergequeue_wedge_hours_defaults_to_24() -> None:
    assert AutoMergeConfig().mergequeue_wedge_hours == 24.0


def test_claude_code_example_config_selects_claude_worker() -> None:
    config = load_config(EXAMPLES_DIR / "orchestrator.config.claude-code.yaml")

    assert config.dispatch.worker_template == "worker_claude_code.md"


def test_claude_code_example_config_sets_bounded_xdist_worker_env() -> None:
    config = load_config(EXAMPLES_DIR / "orchestrator.config.claude-code.yaml")

    assert config.claude_code.worker_env == {"PYTEST_XDIST_AUTO_NUM_WORKERS": "2"}


def test_describe_config_file_separates_absent_from_unreachable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work.global_config import describe_config_file

    missing = tmp_path / "nope.yaml"
    assert describe_config_file(missing) == "absent"

    present = tmp_path / "config.yaml"
    present.write_text("dispatch: {}\n", encoding="utf-8")
    assert describe_config_file(present) == f"present bytes={present.stat().st_size}"

    real_stat = Path.stat

    def not_a_dir(self: Path, *args: object, **kwargs: object) -> object:
        if self == present:
            raise NotADirectoryError(errno.ENOTDIR, "Not a directory")
        return real_stat(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "stat", not_a_dir)

    assert present.exists() is False, "precondition: exists() collapses ENOTDIR to False"

    described = describe_config_file(present)
    assert described != "absent", "an unreachable config must not read as absent"
    assert described.startswith("UNREADABLE"), f"cause was lost: {described!r}"
    assert "NotADirectoryError" in described, "the failure cause must reach the log"


def test_signature_rule_is_frozen() -> None:
    import dataclasses

    rule = SignatureRule(pattern="x", kind="worker_blocked")
    assert dataclasses.is_dataclass(rule)
    with pytest.raises((dataclasses.FrozenInstanceError, TypeError, AttributeError)):
        rule.kind = "other"  # type: ignore[misc]


def test_orchestrator_app_init_wires_event_ring_size_from_config(tmp_path: Path) -> None:
    from charlie_work.config import RuntimeConfig

    custom_size = 7777
    config = OrchestratorConfig(runtime=RuntimeConfig(event_ring_size=custom_size))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    saved = state_module.EVENT_RING_SIZE
    try:
        OrchestratorApp(tmp_path, paths, config, FakeGitHub())
        assert state_module.EVENT_RING_SIZE == custom_size
    finally:
        state_module.EVENT_RING_SIZE = saved

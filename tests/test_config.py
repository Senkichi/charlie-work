from __future__ import annotations

from pathlib import Path

import pytest
from types import MappingProxyType

from charlie_work.config import (
    ApiBudgetConfig,
    ApiProviderConfig,
    ApiWorkerConfig,
    ConfigError,
    DispatchConfig,
    HeartbeatConfig,
    OrchestratorConfig,
    RuntimeConfig,
    build_config_from_data,
    load_config,
)
from charlie_work.global_config import load_layered_config


def _write_config(config_file: Path, content: str) -> None:
    config_file.write_text(content, encoding="utf-8")


def test_load_config_worktree_mtime_enabled_rejects_non_bool(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """
watchdog:
  worktree_mtime_enabled: "true"
""",
    )
    with pytest.raises(
        ConfigError, match=r"^watchdog\.worktree_mtime_enabled: expected bool, got "
    ):
        load_config(config_file)


def test_load_config_worktree_mtime_threshold_minutes_rejects_non_int(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """
watchdog:
  worktree_mtime_threshold_minutes: "45"
""",
    )
    with pytest.raises(
        ConfigError,
        match=r"^watchdog\.worktree_mtime_threshold_minutes: expected int, got ",
    ):
        load_config(config_file)


def test_load_config_worktree_mtime_max_depth_rejects_non_int(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """
watchdog:
  worktree_mtime_max_depth: "4"
""",
    )
    with pytest.raises(
        ConfigError, match=r"^watchdog\.worktree_mtime_max_depth: expected int, got "
    ):
        load_config(config_file)


def test_load_config_worktree_mtime_exclude_dirs_rejects_non_string_element(
    tmp_path: Path,
) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """
watchdog:
  worktree_mtime_exclude_dirs:
    - .git
    - 42
""",
    )
    with pytest.raises(
        ConfigError,
        match=r"^watchdog\.worktree_mtime_exclude_dirs\[1\]: expected string, got ",
    ):
        load_config(config_file)


def test_load_config_worktree_mtime_exclude_dirs_coerces_list_to_tuple(
    tmp_path: Path,
) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """
watchdog:
  worktree_mtime_enabled: true
  worktree_mtime_threshold_minutes: 45
  worktree_mtime_max_depth: 4
  worktree_mtime_exclude_dirs:
    - .git
    - .venv
""",
    )
    config = load_config(config_file)
    assert config.watchdog.worktree_mtime_enabled is True
    assert config.watchdog.worktree_mtime_threshold_minutes == 45
    assert config.watchdog.worktree_mtime_max_depth == 4
    assert config.watchdog.worktree_mtime_exclude_dirs == (".git", ".venv")


def test_dispatch_config_injected_paths_default_excludes_injected_files() -> None:
    from charlie_work.config import (
        CLAUDE_CODE_PROMPT_FILENAME,
        WORKER_OUTCOME_FILENAME,
        WRITER_MARKER_FILENAME,
    )

    config = DispatchConfig()
    assert config.injected_paths == (
        CLAUDE_CODE_PROMPT_FILENAME,
        WRITER_MARKER_FILENAME,
        WORKER_OUTCOME_FILENAME,
    )


def test_protocol_markers_survive_an_operator_injected_paths_override() -> None:
    from charlie_work.config import (
        CLAUDE_CODE_PROMPT_FILENAME,
        WORKER_OUTCOME_FILENAME,
        WRITER_MARKER_FILENAME,
    )

    config = DispatchConfig(injected_paths=(".devin/prompts/worker.md",))

    assert ".devin/prompts/worker.md" in config.injected_paths
    assert WRITER_MARKER_FILENAME in config.injected_paths
    assert WORKER_OUTCOME_FILENAME in config.injected_paths
    assert CLAUDE_CODE_PROMPT_FILENAME not in config.injected_paths


def test_claude_code_prompt_filename_in_default_injected_paths() -> None:
    from charlie_work.claude_code import PROMPT_FILENAME
    from charlie_work.config import CLAUDE_CODE_PROMPT_FILENAME

    assert PROMPT_FILENAME is CLAUDE_CODE_PROMPT_FILENAME
    assert CLAUDE_CODE_PROMPT_FILENAME in DispatchConfig().injected_paths


def test_load_config_injected_paths_coerces_list_to_tuple(tmp_path: Path) -> None:
    from charlie_work.config import WORKER_OUTCOME_FILENAME, WRITER_MARKER_FILENAME

    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """
dispatch:
  injected_paths:
    - .orchestrator-prompt.md
    - .devin/prompts/custom.md
""",
    )
    config = load_config(config_file)
    assert config.dispatch.injected_paths == (
        ".orchestrator-prompt.md",
        ".devin/prompts/custom.md",
        WRITER_MARKER_FILENAME,
        WORKER_OUTCOME_FILENAME,
    )


def test_dispatch_config_injected_paths_normalizes_backslashes() -> None:
    from charlie_work.config import WORKER_OUTCOME_FILENAME, WRITER_MARKER_FILENAME

    config = DispatchConfig(injected_paths=[r".devin\prompts\worker.md"])
    assert config.injected_paths == (
        ".devin/prompts/worker.md",
        WRITER_MARKER_FILENAME,
        WORKER_OUTCOME_FILENAME,
    )


def test_load_config_injected_paths_normalizes_backslashes(tmp_path: Path) -> None:
    from charlie_work.config import WORKER_OUTCOME_FILENAME, WRITER_MARKER_FILENAME

    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        r"""dispatch:
  injected_paths:
    - '.devin\prompts\worker.md'
""",
    )
    config = load_config(config_file)
    assert config.dispatch.injected_paths == (
        ".devin/prompts/worker.md",
        WRITER_MARKER_FILENAME,
        WORKER_OUTCOME_FILENAME,
    )


def test_load_config_review_dispatch_defaults() -> None:
    config_file = Path("nonexistent.yaml")
    config = load_config(config_file)
    assert config.review_dispatch.enabled is False
    assert config.review_dispatch.reviews_dir == ""
    assert config.review_dispatch.max_local_review_processes == 2


def test_load_config_review_dispatch_override(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """review_dispatch:
  enabled: true
  reviews_dir: .var/reviews
  max_local_review_processes: 4
""",
    )
    config = load_config(config_file)
    assert config.review_dispatch.enabled is True
    assert config.review_dispatch.reviews_dir == ".var/reviews"
    assert config.review_dispatch.max_local_review_processes == 4


def test_load_config_review_dispatch_file_size_cap_lines_override(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """review_dispatch:
  file_size_cap_lines: 1234
""",
    )
    config = load_config(config_file)
    assert config.review_dispatch.file_size_cap_lines == 1234


def test_load_config_review_dispatch_file_size_cap_lines_rejects_non_int(
    tmp_path: Path,
) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """review_dispatch:
  file_size_cap_lines: "not-an-int"
""",
    )
    with pytest.raises(
        ConfigError,
        match=r"^review_dispatch\.file_size_cap_lines: expected int, got ",
    ):
        load_config(config_file)


def test_load_config_quota_probe_defaults() -> None:
    config = load_config(Path("nonexistent.yaml"))
    assert config.quota_probe.enabled is True
    assert config.quota_probe.interval_minutes == 15
    assert config.quota_probe.model == "claude-haiku-4-5"
    assert config.quota_probe.timeout_seconds == 60
    assert config.quota_probe.prompt


def test_load_config_quota_probe_override(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """quota_probe:
  enabled: false
  interval_minutes: 30
  model: claude-haiku-custom
  timeout_seconds: 20
  prompt: "ping"
""",
    )
    config = load_config(config_file)
    assert config.quota_probe.enabled is False
    assert config.quota_probe.interval_minutes == 30
    assert config.quota_probe.model == "claude-haiku-custom"
    assert config.quota_probe.timeout_seconds == 20
    assert config.quota_probe.prompt == "ping"


def test_load_config_quota_probe_enabled_rejects_non_bool(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(config_file, "quota_probe:\n  enabled: not-a-bool\n")
    with pytest.raises(ConfigError, match=r"^quota_probe\.enabled: expected bool, got "):
        load_config(config_file)


def test_load_config_supervisor_self_deploy_pull_ci_fleet_default() -> None:
    config = load_config(Path("nonexistent.yaml"))
    assert config.fleet_supervisor.self_deploy_pull_ci_fleet is False


def test_load_config_supervisor_self_deploy_pull_ci_fleet_accepts_true(
    tmp_path: Path,
) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """fleet_supervisor:
  self_deploy_pull_ci_fleet: true
""",
    )
    config = load_config(config_file)
    assert config.fleet_supervisor.self_deploy_pull_ci_fleet is True


def test_load_config_supervisor_self_deploy_pull_ci_fleet_rejects_non_bool(
    tmp_path: Path,
) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(config_file, "supervisor:\n  self_deploy_pull_ci_fleet: not-a-bool\n")
    with pytest.raises(
        ConfigError,
        match=r"^supervisor: expected known keys .*unknown key\(s\) self_deploy_pull_ci_fleet",
    ):
        load_config(config_file)


@pytest.mark.parametrize("value", [0, -1])
def test_load_config_quota_probe_interval_minutes_rejects_non_positive(
    tmp_path: Path, value: int
) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(config_file, f"quota_probe:\n  interval_minutes: {value}\n")
    with pytest.raises(ConfigError, match=r"^quota_probe\.interval_minutes: expected >= 1, got "):
        load_config(config_file)


def test_load_config_quota_probe_interval_minutes_rejects_non_int(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(config_file, "quota_probe:\n  interval_minutes: '15'\n")
    with pytest.raises(ConfigError, match=r"^quota_probe\.interval_minutes: expected int, got "):
        load_config(config_file)


def test_load_config_reconcile_pass_terminal_state_alert_days_default() -> None:
    config = load_config(Path("nonexistent.yaml"))
    assert config.reconcile_pass.terminal_state_alert_days == 2


def test_load_config_reconcile_pass_terminal_state_alert_days_override(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(config_file, "reconcile_pass:\n  terminal_state_alert_days: 5\n")
    config = load_config(config_file)
    assert config.reconcile_pass.terminal_state_alert_days == 5


@pytest.mark.parametrize("value", [0, -1])
def test_load_config_reconcile_pass_terminal_state_alert_days_rejects_non_positive(
    tmp_path: Path, value: int
) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(config_file, f"reconcile_pass:\n  terminal_state_alert_days: {value}\n")
    with pytest.raises(
        ConfigError, match=r"^reconcile_pass\.terminal_state_alert_days: expected >= 1, got "
    ):
        load_config(config_file)


def test_load_config_reconcile_pass_terminal_state_alert_days_rejects_non_int(
    tmp_path: Path,
) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(config_file, "reconcile_pass:\n  terminal_state_alert_days: '2'\n")
    with pytest.raises(
        ConfigError,
        match=r"^reconcile_pass\.terminal_state_alert_days: expected int, got ",
    ):
        load_config(config_file)


def test_load_config_quota_probe_model_rejects_empty(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(config_file, "quota_probe:\n  model: '   '\n")
    with pytest.raises(ConfigError, match=r"^quota_probe\.model: expected non-empty string, got "):
        load_config(config_file)


def test_load_config_quota_probe_timeout_seconds_rejects_non_positive(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(config_file, "quota_probe:\n  timeout_seconds: 0\n")
    with pytest.raises(ConfigError, match=r"^quota_probe\.timeout_seconds: expected >= 1, got "):
        load_config(config_file)


def test_load_config_quota_probe_prompt_rejects_empty(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(config_file, "quota_probe:\n  prompt: ''\n")
    with pytest.raises(
        ConfigError, match=r"^quota_probe\.prompt: expected non-empty string, got ''$"
    ):
        load_config(config_file)


def test_runtime_config_event_ring_size_default() -> None:
    assert RuntimeConfig().event_ring_size == 2000


def test_load_config_event_ring_size_override(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """runtime:
  event_ring_size: 5000
""",
    )
    config = load_config(config_file)
    assert config.runtime.event_ring_size == 5000


def test_load_config_event_ring_size_rejects_invalid(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """runtime:
  event_ring_size: "lots"
""",
    )
    with pytest.raises(ConfigError, match=r"^runtime\.event_ring_size: expected int, got "):
        load_config(config_file)


def test_load_config_event_ring_size_rejects_bool(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """runtime:
  event_ring_size: true
""",
    )
    with pytest.raises(ConfigError, match=r"^runtime\.event_ring_size: expected int, got "):
        load_config(config_file)


def test_load_config_event_ring_size_rejects_zero(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """runtime:
  event_ring_size: 0
""",
    )
    with pytest.raises(ConfigError, match=r"^runtime\.event_ring_size: expected >= 1, got "):
        load_config(config_file)


def test_load_config_event_ring_size_rejects_negative(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """runtime:
  event_ring_size: -5
""",
    )
    with pytest.raises(ConfigError, match=r"^runtime\.event_ring_size: expected >= 1, got "):
        load_config(config_file)


def test_runtime_config_escalated_label_repair_max_per_pass_default() -> None:
    assert RuntimeConfig().escalated_label_repair_max_per_pass == 10


def test_load_config_escalated_label_repair_max_per_pass_override(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """runtime:
  escalated_label_repair_max_per_pass: 25
""",
    )
    config = load_config(config_file)
    assert config.runtime.escalated_label_repair_max_per_pass == 25


def test_load_config_escalated_label_repair_max_per_pass_rejects_non_int(
    tmp_path: Path,
) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """runtime:
  escalated_label_repair_max_per_pass: "lots"
""",
    )
    with pytest.raises(
        ConfigError,
        match=r"^runtime\.escalated_label_repair_max_per_pass: expected int, got ",
    ):
        load_config(config_file)


def test_load_config_escalated_label_repair_max_per_pass_rejects_bool(
    tmp_path: Path,
) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """runtime:
  escalated_label_repair_max_per_pass: true
""",
    )
    with pytest.raises(
        ConfigError,
        match=r"^runtime\.escalated_label_repair_max_per_pass: expected int, got ",
    ):
        load_config(config_file)


def test_load_config_escalated_label_repair_max_per_pass_rejects_negative(
    tmp_path: Path,
) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """runtime:
  escalated_label_repair_max_per_pass: -1
""",
    )
    with pytest.raises(
        ConfigError, match=r"^runtime\.escalated_label_repair_max_per_pass: expected >= 0, got "
    ):
        load_config(config_file)


def test_load_config_escalated_label_repair_max_per_pass_accepts_zero(
    tmp_path: Path,
) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """runtime:
  escalated_label_repair_max_per_pass: 0
""",
    )
    config = load_config(config_file)
    assert config.runtime.escalated_label_repair_max_per_pass == 0


def test_runtime_config_gh_timeout_seconds_default() -> None:
    assert RuntimeConfig().gh_timeout_seconds == 30.0


def test_load_config_gh_timeout_seconds_override(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """runtime:
  gh_timeout_seconds: 45.5
""",
    )
    config = load_config(config_file)
    assert config.runtime.gh_timeout_seconds == 45.5


def test_load_config_gh_timeout_seconds_rejects_zero(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """runtime:
  gh_timeout_seconds: 0
""",
    )
    with pytest.raises(ConfigError, match=r"^runtime\.gh_timeout_seconds: expected > 0, got "):
        load_config(config_file)


def test_load_config_gh_timeout_seconds_rejects_negative(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """runtime:
  gh_timeout_seconds: -1
""",
    )
    with pytest.raises(ConfigError, match=r"^runtime\.gh_timeout_seconds: expected > 0, got "):
        load_config(config_file)


def test_load_config_gh_timeout_seconds_rejects_bool(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """runtime:
  gh_timeout_seconds: true
""",
    )
    with pytest.raises(ConfigError, match=r"^runtime\.gh_timeout_seconds: expected number, got "):
        load_config(config_file)


def test_load_config_gh_timeout_seconds_rejects_non_number(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """runtime:
  gh_timeout_seconds: "120"
""",
    )
    with pytest.raises(ConfigError, match=r"^runtime\.gh_timeout_seconds: expected number, got "):
        load_config(config_file)


def test_load_config_runtime_throttle_resume_margin_default() -> None:
    from charlie_work.config import RuntimeConfig

    config = RuntimeConfig()
    assert config.throttle_resume_margin_s == 90


def test_load_config_runtime_throttle_resume_margin_override(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """runtime:
  throttle_resume_margin_s: 120
""",
    )
    config = load_config(config_file)
    assert config.runtime.throttle_resume_margin_s == 120


def test_load_config_runtime_throttle_resume_margin_rejects_non_int(
    tmp_path: Path,
) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """runtime:
  throttle_resume_margin_s: "90"
""",
    )
    with pytest.raises(
        ConfigError, match=r"^runtime\.throttle_resume_margin_s: expected int, got "
    ):
        load_config(config_file)


def test_load_config_runtime_throttle_resume_margin_rejects_negative(
    tmp_path: Path,
) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """runtime:
  throttle_resume_margin_s: -1
""",
    )
    with pytest.raises(
        ConfigError, match=r"^runtime\.throttle_resume_margin_s: expected >= 0, got "
    ):
        load_config(config_file)


def test_load_config_readiness_no_ci_minutes_rejects_bool_true(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """auto_merge:
  readiness_no_ci_minutes: true
""",
    )
    with pytest.raises(
        ConfigError,
        match=r"^auto_merge\.readiness_no_ci_minutes: expected int, got ",
    ):
        load_config(config_file)


def test_load_config_readiness_no_ci_minutes_rejects_bool_false(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """auto_merge:
  readiness_no_ci_minutes: false
""",
    )
    with pytest.raises(
        ConfigError,
        match=r"^auto_merge\.readiness_no_ci_minutes: expected int, got ",
    ):
        load_config(config_file)


def test_load_config_readiness_no_ci_minutes_rejects_negative(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """auto_merge:
  readiness_no_ci_minutes: -1
""",
    )
    with pytest.raises(
        ConfigError, match=r"^auto_merge\.readiness_no_ci_minutes: expected >= 0, got "
    ):
        load_config(config_file)


def test_load_config_readiness_no_ci_minutes_accepts_valid_int(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """auto_merge:
  readiness_no_ci_minutes: 0
""",
    )
    config = load_config(config_file)
    assert config.auto_merge.readiness_no_ci_minutes == 0

    _write_config(
        config_file,
        """auto_merge:
  readiness_no_ci_minutes: 30
""",
    )
    config = load_config(config_file)
    assert config.auto_merge.readiness_no_ci_minutes == 30


def test_load_config_stale_checks_grace_minutes_rejects_bool_true(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """review:
  stale_checks_grace_minutes: true
""",
    )
    with pytest.raises(
        ConfigError, match=r"^review\.stale_checks_grace_minutes: expected int, got "
    ):
        load_config(config_file)


def test_load_config_stale_checks_grace_minutes_rejects_bool_false(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """review:
  stale_checks_grace_minutes: false
""",
    )
    with pytest.raises(
        ConfigError,
        match=r"^review\.stale_checks_grace_minutes: expected int, got ",
    ):
        load_config(config_file)


def test_load_config_stale_checks_grace_minutes_rejects_negative(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """review:
  stale_checks_grace_minutes: -1
""",
    )
    with pytest.raises(
        ConfigError, match=r"^review\.stale_checks_grace_minutes: expected >= 0, got "
    ):
        load_config(config_file)


def test_load_config_stale_checks_grace_minutes_accepts_valid_int(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """review:
  stale_checks_grace_minutes: 0
""",
    )
    config = load_config(config_file)
    assert config.review.stale_checks_grace_minutes == 0

    _write_config(
        config_file,
        """review:
  stale_checks_grace_minutes: 20
""",
    )
    config = load_config(config_file)
    assert config.review.stale_checks_grace_minutes == 20


def test_load_config_stale_checks_max_retriggers_rejects_bool_true(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """review:
  stale_checks_max_retriggers: true
""",
    )
    with pytest.raises(
        ConfigError,
        match=r"^review\.stale_checks_max_retriggers: expected int, got ",
    ):
        load_config(config_file)


def test_load_config_stale_checks_max_retriggers_rejects_bool_false(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """review:
  stale_checks_max_retriggers: false
""",
    )
    with pytest.raises(
        ConfigError,
        match=r"^review\.stale_checks_max_retriggers: expected int, got ",
    ):
        load_config(config_file)


def test_load_config_stale_checks_max_retriggers_rejects_negative(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """review:
  stale_checks_max_retriggers: -1
""",
    )
    with pytest.raises(
        ConfigError, match=r"^review\.stale_checks_max_retriggers: expected >= 0, got "
    ):
        load_config(config_file)


def test_load_config_stale_checks_max_retriggers_accepts_valid_int(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """review:
  stale_checks_max_retriggers: 0
""",
    )
    config = load_config(config_file)
    assert config.review.stale_checks_max_retriggers == 0

    _write_config(
        config_file,
        """review:
  stale_checks_max_retriggers: 5
""",
    )
    config = load_config(config_file)
    assert config.review.stale_checks_max_retriggers == 5


def test_load_config_foreign_issue_ref_confirm_passes_rejects_bool_true(
    tmp_path: Path,
) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """review:
  foreign_issue_ref_confirm_passes: true
""",
    )
    with pytest.raises(
        ConfigError,
        match=r"^review\.foreign_issue_ref_confirm_passes: expected int, got ",
    ):
        load_config(config_file)


def test_load_config_foreign_issue_ref_confirm_passes_rejects_bool_false(
    tmp_path: Path,
) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """review:
  foreign_issue_ref_confirm_passes: false
""",
    )
    with pytest.raises(
        ConfigError,
        match=r"^review\.foreign_issue_ref_confirm_passes: expected int, got ",
    ):
        load_config(config_file)


def test_load_config_foreign_issue_ref_confirm_passes_rejects_below_one(
    tmp_path: Path,
) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """review:
  foreign_issue_ref_confirm_passes: 0
""",
    )
    with pytest.raises(
        ConfigError, match=r"^review\.foreign_issue_ref_confirm_passes: expected >= 1, got "
    ):
        load_config(config_file)


def test_load_config_foreign_issue_ref_confirm_passes_accepts_valid_int(
    tmp_path: Path,
) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """review:
  foreign_issue_ref_confirm_passes: 1
""",
    )
    config = load_config(config_file)
    assert config.review.foreign_issue_ref_confirm_passes == 1

    _write_config(
        config_file,
        """review:
  foreign_issue_ref_confirm_passes: 3
""",
    )
    config = load_config(config_file)
    assert config.review.foreign_issue_ref_confirm_passes == 3


def test_load_config_foreign_issue_ref_reprobe_hours_rejects_bool_true(
    tmp_path: Path,
) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """review:
  foreign_issue_ref_reprobe_hours: true
""",
    )
    with pytest.raises(
        ConfigError,
        match=r"^review\.foreign_issue_ref_reprobe_hours: expected int, got ",
    ):
        load_config(config_file)


def test_load_config_foreign_issue_ref_reprobe_hours_rejects_bool_false(
    tmp_path: Path,
) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """review:
  foreign_issue_ref_reprobe_hours: false
""",
    )
    with pytest.raises(
        ConfigError,
        match=r"^review\.foreign_issue_ref_reprobe_hours: expected int, got ",
    ):
        load_config(config_file)


def test_load_config_foreign_issue_ref_reprobe_hours_rejects_negative(
    tmp_path: Path,
) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """review:
  foreign_issue_ref_reprobe_hours: -1
""",
    )
    with pytest.raises(
        ConfigError, match=r"^review\.foreign_issue_ref_reprobe_hours: expected >= 0, got "
    ):
        load_config(config_file)


def test_load_config_foreign_issue_ref_reprobe_hours_accepts_valid_int(
    tmp_path: Path,
) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """review:
  foreign_issue_ref_reprobe_hours: 0
""",
    )
    config = load_config(config_file)
    assert config.review.foreign_issue_ref_reprobe_hours == 0

    _write_config(
        config_file,
        """review:
  foreign_issue_ref_reprobe_hours: 48
""",
    )
    config = load_config(config_file)
    assert config.review.foreign_issue_ref_reprobe_hours == 48


def test_load_config_stale_checks_defaults_when_absent(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(config_file, "review:\n  max_rework_cycles: 2\n")
    config = load_config(config_file)
    assert config.review.stale_checks_grace_minutes == 15
    assert config.review.stale_checks_max_retriggers == 3


def test_api_worker_config_defaults() -> None:
    config = load_config()
    assert config.api_worker.enabled is False
    assert config.api_worker.provider == ""
    assert config.api_worker.max_concurrent_sessions == 1
    assert config.api_worker.worker_template == "worker_claude_code.md"
    assert config.api_worker.rework_template == "rework.md"
    assert isinstance(config.api_worker.providers, MappingProxyType)
    assert len(config.api_worker.providers) == 0
    assert isinstance(config.api_worker.budget, ApiBudgetConfig)
    assert config.api_worker.budget.max_usd_per_session == 0.0
    assert config.api_worker.budget.preflight_reserve_usd == 1.0
    assert config.api_worker.budget.max_usd_per_day == 5.0
    assert config.api_worker.budget.lifetime_usd == 15.0


API_WORKER_SAMPLE = """api_worker:
  enabled: false
  provider: kimi-k3
  max_concurrent_sessions: 1
  providers:
    kimi-k3:
      base_url: https://api.moonshot.ai/anthropic
      api_key_env: MOONSHOT_API_KEY
      model: kimi-k3
      input_usd_per_mtok: 3.0
      output_usd_per_mtok: 15.0
      cached_input_usd_per_mtok: 0.30
  budget:
    max_usd_per_session: 0
    preflight_reserve_usd: 1.00
    max_usd_per_day: 5.00
    lifetime_usd: 15.00
  worker_template: worker_claude_code.md
  rework_template: rework.md
"""


def test_load_config_api_worker_parses_and_round_trips(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(config_file, API_WORKER_SAMPLE)
    config = load_config(config_file)

    assert config.api_worker.enabled is False
    assert config.api_worker.provider == "kimi-k3"
    assert isinstance(config.api_worker.providers, MappingProxyType)
    assert len(config.api_worker.providers) == 1
    assert "kimi-k3" in config.api_worker.providers
    assert config.api_worker.providers["kimi-k3"] == ApiProviderConfig(
        base_url="https://api.moonshot.ai/anthropic",
        api_key_env="MOONSHOT_API_KEY",
        model="kimi-k3",
        input_usd_per_mtok=3.0,
        output_usd_per_mtok=15.0,
        cached_input_usd_per_mtok=0.30,
    )
    assert config.api_worker.budget == ApiBudgetConfig(
        max_usd_per_session=0.0,
        preflight_reserve_usd=1.0,
        max_usd_per_day=5.0,
        lifetime_usd=15.0,
    )


def test_api_worker_providers_mapping_is_immutable(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(config_file, API_WORKER_SAMPLE)
    config = load_config(config_file)

    with pytest.raises(TypeError):
        config.api_worker.providers["new"] = ApiProviderConfig(
            base_url="https://example.com",
            api_key_env="KEY",
            model="m",
            input_usd_per_mtok=1.0,
            output_usd_per_mtok=2.0,
            cached_input_usd_per_mtok=0.1,
        )


def test_load_config_api_worker_enabled_validates_active_provider(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """api_worker:
  enabled: true
  provider: kimi-k3
  providers:
    kimi-k3:
      base_url: https://api.moonshot.ai/anthropic
      api_key_env: MOONSHOT_API_KEY
      model: kimi-k3
      input_usd_per_mtok: 3.0
      output_usd_per_mtok: 15.0
      cached_input_usd_per_mtok: 0.30
""",
    )
    config = load_config(config_file)
    assert config.api_worker.enabled is True
    assert config.api_worker.provider == "kimi-k3"


def test_load_config_api_worker_enabled_rejects_unknown_provider(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """api_worker:
  enabled: true
  provider: missing
  providers:
    kimi-k3:
      base_url: https://api.moonshot.ai/anthropic
      api_key_env: MOONSHOT_API_KEY
      model: kimi-k3
      input_usd_per_mtok: 3.0
      output_usd_per_mtok: 15.0
      cached_input_usd_per_mtok: 0.30
""",
    )
    with pytest.raises(
        ConfigError,
        match=r"^api_worker\.provider: expected a key in providers \(kimi-k3\), got ",
    ):
        load_config(config_file)


def test_load_config_api_worker_enabled_rejects_empty_api_key_env(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """api_worker:
  enabled: true
  provider: kimi-k3
  providers:
    kimi-k3:
      base_url: https://api.moonshot.ai/anthropic
      api_key_env: ""
      model: kimi-k3
      input_usd_per_mtok: 3.0
      output_usd_per_mtok: 15.0
      cached_input_usd_per_mtok: 0.30
""",
    )
    with pytest.raises(
        ConfigError,
        match=r"^api_worker\.providers\.kimi-k3\.api_key_env: expected non-empty string, got ",
    ):
        load_config(config_file)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("input_usd_per_mtok", 0),
        ("input_usd_per_mtok", -1.0),
        ("output_usd_per_mtok", 0.0),
        ("output_usd_per_mtok", -1.0),
    ],
)
def test_load_config_api_worker_enabled_rejects_non_positive_pricing(
    tmp_path: Path, field: str, value: float
) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    prices = {
        "input_usd_per_mtok": 3.0,
        "output_usd_per_mtok": 15.0,
        "cached_input_usd_per_mtok": 0.30,
    }
    prices[field] = value
    price_lines = "\n".join(f"      {k}: {v}" for k, v in prices.items())
    provider_yaml = (
        "      base_url: https://api.moonshot.ai/anthropic\n"
        "      api_key_env: MOONSHOT_API_KEY\n"
        f"      model: kimi-k3\n{price_lines}\n"
    )
    _write_config(
        config_file,
        f"""api_worker:
  enabled: true
  provider: kimi-k3
  providers:
    kimi-k3:
{provider_yaml}""",
    )
    with pytest.raises(
        ConfigError, match=rf"^api_worker\.providers\.kimi-k3\.{field}: expected > 0, got "
    ):
        load_config(config_file)


def test_load_config_api_worker_enabled_accepts_zero_cached_input_pricing(
    tmp_path: Path,
) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """api_worker:
  enabled: true
  provider: kimi-k3
  providers:
    kimi-k3:
      base_url: https://api.moonshot.ai/anthropic
      api_key_env: MOONSHOT_API_KEY
      model: kimi-k3
      input_usd_per_mtok: 3.0
      output_usd_per_mtok: 15.0
      cached_input_usd_per_mtok: 0.0
""",
    )
    config = load_config(config_file)
    assert config.api_worker.enabled is True
    assert config.api_worker.providers["kimi-k3"].cached_input_usd_per_mtok == 0.0


def test_load_config_api_worker_enabled_rejects_negative_cached_input_pricing(
    tmp_path: Path,
) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """api_worker:
  enabled: true
  provider: kimi-k3
  providers:
    kimi-k3:
      base_url: https://api.moonshot.ai/anthropic
      api_key_env: MOONSHOT_API_KEY
      model: kimi-k3
      input_usd_per_mtok: 3.0
      output_usd_per_mtok: 15.0
      cached_input_usd_per_mtok: -0.1
""",
    )
    with pytest.raises(
        ConfigError,
        match=r"^api_worker\.providers\.kimi-k3\.cached_input_usd_per_mtok: expected >= 0, got ",
    ):
        load_config(config_file)


def test_load_config_api_worker_rejects_missing_required_provider_key(
    tmp_path: Path,
) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """api_worker:
  enabled: false
  provider: kimi-k3
  providers:
    kimi-k3:
      api_key_env: MOONSHOT_API_KEY
      model: kimi-k3
      input_usd_per_mtok: 3.0
      output_usd_per_mtok: 15.0
""",
    )
    with pytest.raises(
        ConfigError,
        match=r"^api_worker\.providers\.kimi-k3\.base_url: expected required key, got ",
    ):
        load_config(config_file)


def test_load_config_api_worker_rejects_unknown_top_level_key(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """api_worker:
  unknown_key: value
""",
    )
    with pytest.raises(
        ConfigError,
        match=r"^api_worker: expected known keys \(valid: budget, enabled, max_concurrent_sessions, provider, providers, rework_template, worker_template\), got ",
    ):
        load_config(config_file)


def test_load_config_api_worker_rejects_unknown_provider_key(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """api_worker:
  enabled: false
  providers:
    kimi-k3:
      base_url: https://api.moonshot.ai/anthropic
      api_key_env: MOONSHOT_API_KEY
      model: kimi-k3
      input_usd_per_mtok: 3.0
      output_usd_per_mtok: 15.0
      cached_input_usd_per_mtok: 0.30
      extra: value
""",
    )
    with pytest.raises(
        ConfigError,
        match=r"^api_worker\.providers\.kimi-k3: expected known keys \(valid: api_key_env, base_url, cached_input_usd_per_mtok, input_usd_per_mtok, model, output_usd_per_",
    ):
        load_config(config_file)


@pytest.mark.parametrize("value", [True, False])
def test_load_config_api_worker_rejects_bool_max_concurrent_sessions(
    tmp_path: Path, value: bool
) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        f"""api_worker:
  max_concurrent_sessions: {str(value).lower()}
""",
    )
    with pytest.raises(
        ConfigError, match=r"^api_worker\.max_concurrent_sessions: expected int, got "
    ):
        load_config(config_file)


def test_load_config_api_worker_rejects_invalid_types(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """api_worker:
  enabled: "true"
  max_concurrent_sessions: "one"
  budget: not-a-mapping
  providers:
    - not-a-mapping
""",
    )
    with pytest.raises(
        ConfigError, match=r"^api_worker\.enabled: expected bool, got 'true' \(str\)$"
    ):
        load_config(config_file)


def test_load_config_api_worker_rejects_budget_negative(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """api_worker:
  budget:
    max_usd_per_session: -1.0
""",
    )
    with pytest.raises(
        ConfigError, match=r"^api_worker\.budget\.max_usd_per_session: expected >= 0, got "
    ):
        load_config(config_file)


def test_global_config_api_worker_layered_merge(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    fleet_dir_path = tmp_path / "fleet"
    fleet_dir_path.mkdir(parents=True, exist_ok=True)

    global_config_path = fleet_dir_path / "config.yaml"
    global_config_path.write_text(API_WORKER_SAMPLE, encoding="utf-8")

    repo_config_path = repo_root / "orchestrator.config.yaml"
    repo_config_path.write_text(
        """api_worker:
  enabled: true
""",
        encoding="utf-8",
    )

    config = load_layered_config(repo_root, None, fleet_dir_override=str(fleet_dir_path))

    assert config.api_worker.enabled is True
    assert config.api_worker.provider == "kimi-k3"
    assert "kimi-k3" in config.api_worker.providers
    assert config.api_worker.providers["kimi-k3"].api_key_env == "MOONSHOT_API_KEY"
    assert config.api_worker.budget.lifetime_usd == 15.0


def test_global_config_api_worker_per_repo_overrides_scalar_and_keeps_global_providers(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    fleet_dir_path = tmp_path / "fleet"
    fleet_dir_path.mkdir(parents=True, exist_ok=True)

    global_config_path = fleet_dir_path / "config.yaml"
    global_config_path.write_text(API_WORKER_SAMPLE, encoding="utf-8")

    repo_config_path = repo_root / "orchestrator.config.yaml"
    repo_config_path.write_text(
        """api_worker:
  max_concurrent_sessions: 4
""",
        encoding="utf-8",
    )

    config = load_layered_config(repo_root, None, fleet_dir_override=str(fleet_dir_path))

    assert config.api_worker.max_concurrent_sessions == 4
    assert config.api_worker.provider == "kimi-k3"
    assert "kimi-k3" in config.api_worker.providers


def test_global_config_api_worker_per_repo_partial_budget_keeps_other_caps(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    fleet_dir_path = tmp_path / "fleet"
    fleet_dir_path.mkdir(parents=True, exist_ok=True)

    global_config_path = fleet_dir_path / "config.yaml"
    global_config_path.write_text(API_WORKER_SAMPLE, encoding="utf-8")

    repo_config_path = repo_root / "orchestrator.config.yaml"
    repo_config_path.write_text(
        """api_worker:
  budget:
    max_usd_per_session: 10.0
""",
        encoding="utf-8",
    )

    config = load_layered_config(repo_root, None, fleet_dir_override=str(fleet_dir_path))

    assert config.api_worker.budget.max_usd_per_session == 10.0
    assert config.api_worker.budget.preflight_reserve_usd == 1.0
    assert config.api_worker.budget.max_usd_per_day == 5.0
    assert config.api_worker.budget.lifetime_usd == 15.0


def test_global_config_api_worker_per_repo_partial_providers_keeps_global_providers(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    fleet_dir_path = tmp_path / "fleet"
    fleet_dir_path.mkdir(parents=True, exist_ok=True)

    global_config_path = fleet_dir_path / "config.yaml"
    global_config_path.write_text(API_WORKER_SAMPLE, encoding="utf-8")

    repo_config_path = repo_root / "orchestrator.config.yaml"
    repo_config_path.write_text(
        """api_worker:
  enabled: true
  provider: local-k3
  providers:
    local-k3:
      base_url: http://localhost:11434/v1
      api_key_env: OLLAMA_API_KEY
      model: local-k3
      input_usd_per_mtok: 0.5
      output_usd_per_mtok: 0.5
      cached_input_usd_per_mtok: 0.0
""",
        encoding="utf-8",
    )

    config = load_layered_config(repo_root, None, fleet_dir_override=str(fleet_dir_path))

    assert "kimi-k3" in config.api_worker.providers
    assert "local-k3" in config.api_worker.providers
    assert config.api_worker.provider == "local-k3"
    assert config.api_worker.providers["local-k3"].cached_input_usd_per_mtok == 0.0
    assert config.api_worker.budget.preflight_reserve_usd == 1.0


def test_global_config_non_api_worker_dict_section_is_replaced_not_merged(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    fleet_dir_path = tmp_path / "fleet"
    fleet_dir_path.mkdir(parents=True, exist_ok=True)

    global_config_path = fleet_dir_path / "config.yaml"
    global_config_path.write_text(
        """claude_code:
  worker_env:
    GLOBAL: global
""",
        encoding="utf-8",
    )

    repo_config_path = repo_root / "orchestrator.config.yaml"
    repo_config_path.write_text(
        """claude_code:
  worker_env:
    REPO: repo
""",
        encoding="utf-8",
    )

    config = load_layered_config(repo_root, None, fleet_dir_override=str(fleet_dir_path))

    assert config.claude_code.worker_env == {"REPO": "repo"}


def test_orchestrator_config_defaults_include_api_worker() -> None:
    config = OrchestratorConfig()
    assert isinstance(config.api_worker, ApiWorkerConfig)
    assert config.api_worker.enabled is False


def test_label_config_is_frozen() -> None:
    from dataclasses import FrozenInstanceError

    from charlie_work.config import LabelConfig

    labels = LabelConfig()
    with pytest.raises(FrozenInstanceError):
        labels.operator_queue = "x"  # type: ignore[misc]


def test_label_config_operator_queue_default() -> None:
    from charlie_work.config import LabelConfig

    assert LabelConfig().operator_queue == "agent:operator-queue"


def test_label_config_operator_queue_in_terminal_set() -> None:
    from charlie_work.config import LabelConfig

    labels = LabelConfig()
    assert labels.operator_queue in labels.terminal


def test_label_config_operator_queue_in_workflow_labels() -> None:
    from charlie_work.config import LabelConfig

    labels = LabelConfig()
    assert labels.operator_queue in labels.workflow_labels


def test_label_config_operator_queue_in_all_for_bootstrap() -> None:
    from charlie_work.config import LabelConfig

    labels = LabelConfig()
    assert labels.operator_queue in labels.all


def test_label_config_operator_queue_not_in_active_set() -> None:
    from charlie_work.config import LabelConfig

    labels = LabelConfig()
    assert labels.operator_queue not in labels.active


def test_label_config_operator_queue_is_overridable(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """labels:
  operator_queue: agent:needs-operator
""",
    )
    config = load_config(config_file)
    assert config.labels.operator_queue == "agent:needs-operator"


def test_label_config_collect_gate_exempt_default() -> None:
    from charlie_work.config import LabelConfig

    assert LabelConfig().collect_gate_exempt == "collect-gate-exempt"


def test_label_config_collect_gate_exempt_in_all_for_bootstrap() -> None:
    from charlie_work.config import LabelConfig

    labels = LabelConfig()
    assert labels.collect_gate_exempt in labels.all


def test_label_config_collect_gate_exempt_not_in_workflow_labels() -> None:
    from charlie_work.config import LabelConfig

    labels = LabelConfig()
    assert labels.collect_gate_exempt not in labels.workflow_labels


def test_label_config_collect_gate_exempt_not_in_terminal_or_active() -> None:
    from charlie_work.config import LabelConfig

    labels = LabelConfig()
    assert labels.collect_gate_exempt not in labels.terminal
    assert labels.collect_gate_exempt not in labels.active


def test_label_config_collect_gate_exempt_is_overridable(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """labels:
  collect_gate_exempt: agent:collect-gate-exempt
""",
    )
    config = load_config(config_file)
    assert config.labels.collect_gate_exempt == "agent:collect-gate-exempt"


def test_label_config_cross_repo_override_default() -> None:
    from charlie_work.config import LabelConfig

    assert LabelConfig().cross_repo_override == "agent:cross-repo-override"


def test_label_config_cross_repo_override_in_all_for_bootstrap() -> None:
    from charlie_work.config import LabelConfig

    labels = LabelConfig()
    assert labels.cross_repo_override in labels.all


def test_label_config_cross_repo_override_not_in_workflow_labels() -> None:
    from charlie_work.config import LabelConfig

    labels = LabelConfig()
    assert labels.cross_repo_override not in labels.workflow_labels


def test_label_config_cross_repo_override_not_in_terminal_or_active() -> None:
    from charlie_work.config import LabelConfig

    labels = LabelConfig()
    assert labels.cross_repo_override not in labels.terminal
    assert labels.cross_repo_override not in labels.active


def test_label_config_cross_repo_override_is_overridable(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """labels:
  cross_repo_override: agent:skip-cross-repo-gate
""",
    )
    config = load_config(config_file)
    assert config.labels.cross_repo_override == "agent:skip-cross-repo-gate"


def test_load_layered_config_rejects_per_repo_runner_allocation(tmp_path: Path) -> None:
    fleet = tmp_path / "fleet"
    fleet.mkdir()
    (fleet / "config.yaml").write_text("runner_allocation:\n  enabled: true\n", encoding="utf-8")

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    _write_config(
        repo_root / "orchestrator.config.yaml",
        "runner_allocation:\n  enabled: true\n  min_running_per_repo: 2\n",
    )

    with pytest.raises(ConfigError, match="host-wide only"):
        load_layered_config(repo_root, fleet_dir_override=str(fleet))


def test_load_layered_config_accepts_global_runner_allocation(tmp_path: Path) -> None:
    fleet = tmp_path / "fleet"
    fleet.mkdir()
    (fleet / "config.yaml").write_text(
        "runner_allocation:\n  enabled: true\n  min_running_per_repo: 2\n",
        encoding="utf-8",
    )
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    config = load_layered_config(repo_root, fleet_dir_override=str(fleet))
    assert config.runner_allocation.enabled is True
    assert config.runner_allocation.min_running_per_repo == 2


def test_load_config_rejects_allocation_floor_above_scaling_floor(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """runner_scaling:
  enabled: true
  min_runners: 1
runner_allocation:
  enabled: true
  min_running_per_repo: 3
""",
    )
    with pytest.raises(ConfigError, match="floors disagree"):
        load_config(config_file)


def test_load_config_accepts_equal_floors_both_enabled(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """runner_scaling:
  enabled: true
  min_runners: 2
runner_allocation:
  enabled: true
  min_running_per_repo: 2
""",
    )
    config = load_config(config_file)
    assert config.runner_scaling.enabled is True
    assert config.runner_allocation.enabled is True
    assert config.runner_scaling.min_runners == config.runner_allocation.min_running_per_repo


def test_load_config_accepts_scaling_floor_above_allocation_floor(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """runner_scaling:
  enabled: true
  min_runners: 5
runner_allocation:
  enabled: true
  min_running_per_repo: 1
""",
    )
    config = load_config(config_file)
    assert config.runner_scaling.min_runners == 5
    assert config.runner_allocation.min_running_per_repo == 1


def test_load_config_skips_floor_check_when_only_one_enabled(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """runner_scaling:
  enabled: false
  min_runners: 1
runner_allocation:
  enabled: true
  min_running_per_repo: 9
""",
    )
    config = load_config(config_file)
    assert config.runner_scaling.enabled is False
    assert config.runner_allocation.enabled is True
    assert config.runner_allocation.min_running_per_repo == 9


def test_main_ci_reclaim_defaults_enabled_with_ci_yml(tmp_path: Path) -> None:
    config = load_config(None)
    assert config.main_ci_reclaim.enabled is True
    assert config.main_ci_reclaim.workflow_filename == "ci.yml"


def test_main_ci_reclaim_enabled_rejects_non_bool(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """
main_ci_reclaim:
  enabled: "true"
""",
    )
    with pytest.raises(ConfigError, match=r"^main_ci_reclaim\.enabled: expected bool, got "):
        load_config(config_file)


def test_main_ci_reclaim_workflow_filename_rejects_non_string(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """
main_ci_reclaim:
  workflow_filename: 5
""",
    )
    with pytest.raises(
        ConfigError, match=r"^main_ci_reclaim\.workflow_filename: expected string, got "
    ):
        load_config(config_file)


def test_main_ci_reclaim_rejects_unknown_key(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """
main_ci_reclaim:
  interval_minutes: 15
""",
    )
    with pytest.raises(ConfigError, match="unknown key"):
        load_config(config_file)


def test_main_ci_reclaim_can_be_disabled_and_repointed(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """
main_ci_reclaim:
  enabled: false
  workflow_filename: "tests.yml"
""",
    )
    config = load_config(config_file)
    assert config.main_ci_reclaim.enabled is False
    assert config.main_ci_reclaim.workflow_filename == "tests.yml"


def test_build_config_from_data_require_worker_github_token_rejects_non_bool() -> None:
    with pytest.raises(ConfigError, match="unknown key"):
        build_config_from_data({"dispatch": {"require_worker_github_token": "true"}})


def test_build_config_from_data_archive_unreachable_local_commits_rejects_non_bool() -> None:
    with pytest.raises(
        ConfigError,
        match=r"^dispatch\.archive_unreachable_local_commits: expected bool, got ",
    ):
        build_config_from_data({"dispatch": {"archive_unreachable_local_commits": "false"}})


def test_build_config_from_data_archive_unreachable_local_commits_accepts_bool() -> None:
    config = build_config_from_data({"dispatch": {"archive_unreachable_local_commits": False}})
    assert config.dispatch.archive_unreachable_local_commits is False


def test_build_config_from_data_ci_capacity_headroom_ratio_rejects_non_number() -> None:
    with pytest.raises(
        ConfigError,
        match=r"^dispatch\.ci_capacity_headroom_ratio: expected number, got ",
    ):
        build_config_from_data({"dispatch": {"ci_capacity_headroom_ratio": "1.5"}})


def test_build_config_from_data_ci_capacity_headroom_ratio_rejects_bool() -> None:
    with pytest.raises(
        ConfigError,
        match=r"^dispatch\.ci_capacity_headroom_ratio: expected number, got ",
    ):
        build_config_from_data({"dispatch": {"ci_capacity_headroom_ratio": True}})


def test_build_config_from_data_ci_capacity_headroom_ratio_rejects_negative() -> None:
    with pytest.raises(
        ConfigError, match=r"^dispatch\.ci_capacity_headroom_ratio: expected >= 0, got "
    ):
        build_config_from_data({"dispatch": {"ci_capacity_headroom_ratio": -0.5}})


def test_build_config_from_data_ci_capacity_headroom_ratio_defaults_to_off() -> None:
    config = build_config_from_data({})
    assert config.dispatch.ci_capacity_headroom_ratio == 0.0


def test_build_config_from_data_ci_capacity_headroom_ratio_accepts_float() -> None:
    config = build_config_from_data({"dispatch": {"ci_capacity_headroom_ratio": 1.5}})
    assert config.dispatch.ci_capacity_headroom_ratio == 1.5


def test_provider_suspended_is_deterministic_escalation_failure_kind() -> None:
    from charlie_work.config import DETERMINISTIC_ESCALATION_FAILURE_KINDS

    assert "provider_suspended" in DETERMINISTIC_ESCALATION_FAILURE_KINDS


def test_heartbeat_config_defaults() -> None:
    cfg = HeartbeatConfig()
    assert cfg.stale_mention_parked_labels == (
        "blocked",
        "needs-design",
        "human-action",
        "question",
        "wontfix",
        "duplicate",
        "invalid",
        "tracker",
        "umbrella",
        "epic",
    )


def test_heartbeat_config_normalizes_bare_string_to_tuple() -> None:
    cfg = HeartbeatConfig(stale_mention_parked_labels="custom-park")
    assert cfg.stale_mention_parked_labels == ("custom-park",)


def test_heartbeat_config_normalizes_list_to_tuple() -> None:
    cfg = HeartbeatConfig(stale_mention_parked_labels=["custom-park", "wontfix"])
    assert cfg.stale_mention_parked_labels == ("custom-park", "wontfix")


def test_orchestrator_config_heartbeat_section_defaults() -> None:
    config = OrchestratorConfig()
    assert config.heartbeat == HeartbeatConfig()


def test_build_config_from_data_heartbeat_section_loads() -> None:
    config = build_config_from_data(
        {"heartbeat": {"stale_mention_parked_labels": ["custom-park"]}}
    )
    assert config.heartbeat.stale_mention_parked_labels == ("custom-park",)


def test_build_config_from_data_heartbeat_section_bare_string() -> None:
    config = build_config_from_data({"heartbeat": {"stale_mention_parked_labels": "custom-park"}})
    assert config.heartbeat.stale_mention_parked_labels == ("custom-park",)


def test_build_config_from_data_heartbeat_rejects_non_list_parked_labels() -> None:
    with pytest.raises(
        ConfigError,
        match=r"^heartbeat\.stale_mention_parked_labels: expected list of label names or a string, got ",
    ):
        build_config_from_data({"heartbeat": {"stale_mention_parked_labels": 42}})

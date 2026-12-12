"""Doctor probes for the claude-cloud harness: CLI, billing posture and cloud task.

These exercise ``doctor_cloud`` through ``run_doctor`` with a fake ``probe_claude``
seam, so no real ``claude`` binary is spawned. The token-reach check runs a real
interpreter, since what it proves is that a variable survives a process boundary.
"""

from __future__ import annotations

import sys
import textwrap
from dataclasses import replace
from pathlib import Path

import pytest
from _doctor_fixtures import FakeDoctorGitHub, _config

from charlie_work import doctor_cloud
from charlie_work.cloud_config import CloudConfig
from charlie_work.config import OrchestratorConfig, WorkerRoleConfig
from charlie_work.doctor import DoctorCheck, run_doctor
from charlie_work.paths import runtime_paths
from charlie_work.role_chain import RoleEntry
from charlie_work.subprocess_runner import RunResult

TOKEN_VAR = "CLOUD_FIRE_TOKEN_TEST"
SENTINEL = "sentinel-token-value-0123"
TRIGGER = "trig_XXXX"
BILLING_MESSAGE = (
    "ANTHROPIC_API_KEY or ANTHROPIC_AUTH_TOKEN is set in the daemon environment; "
    "cloud sessions must run on the subscription login"
)


def _run(tmp_path: Path, config: OrchestratorConfig) -> tuple[bool, dict[str, DoctorCheck]]:
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeDoctorGitHub(labels=config.labels.all)
    ok, checks = run_doctor(tmp_path, paths, config, tmp_path / "c.yaml", gh, adapter_probe=True)
    return ok, {check.name: check for check in checks}


def _cloud_config(cloud: CloudConfig | None = None, *, primary: bool = True) -> OrchestratorConfig:
    if primary:
        worker = WorkerRoleConfig(harness="claude-cloud", model="claude-sonnet-5-5")
    else:
        worker = WorkerRoleConfig(
            harness="claude-code",
            model="claude-sonnet-5-5",
            fallbacks=(RoleEntry("claude-cloud"),),
        )
    return _config(worker=worker, cloud=cloud or CloudConfig())


@pytest.fixture(autouse=True)
def _subscription_login(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """A passing ``claude --version`` probe, and neither billing variable in the daemon env."""
    seen: list[tuple[str, ...]] = []

    def fake_probe(repo_root, *, command=None, **_kw):
        seen.append(tuple(command))
        return RunResult(returncode=0, stdout="2.1.337 (Claude Code)\n", stderr="")

    monkeypatch.setattr("charlie_work.claude_code.probe_claude", fake_probe)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.delenv(TOKEN_VAR, raising=False)
    return seen


def test_cloud_checks_run_when_claude_cloud_is_the_primary(
    tmp_path: Path, _subscription_login: list[tuple[str, ...]]
) -> None:
    _, by_name = _run(tmp_path, _cloud_config())
    assert ("claude", "--version") in _subscription_login
    assert by_name["claude cloud CLI probe"].ok is True
    assert "2.1.337" in by_name["claude cloud CLI probe"].detail
    assert by_name["claude cloud billing"].ok is True
    assert "claude cloud task" in by_name
    # A cloud primary has its own probe; the "launches nothing itself" row is for
    # the adapters that have none.
    assert "adapter probe" not in by_name


def test_cloud_checks_run_when_claude_cloud_is_only_a_fallback(tmp_path: Path) -> None:
    _, by_name = _run(tmp_path, _cloud_config(primary=False))
    assert {"claude cloud CLI probe", "claude cloud billing", "claude cloud task"} <= set(by_name)
    assert [name for name in by_name if name == "claude cloud CLI probe"] == [
        "claude cloud CLI probe"
    ]


def test_cloud_checks_are_absent_when_claude_cloud_is_not_in_the_chain(tmp_path: Path) -> None:
    worker = WorkerRoleConfig(harness="claude-code", model="claude-sonnet-5-5")
    _, by_name = _run(tmp_path, _config(worker=worker))
    assert not [name for name in by_name if name.startswith("claude cloud")]


def test_cloud_checks_run_once_for_a_cloud_primary_that_also_falls_back_to_cloud(
    tmp_path: Path, _subscription_login: list[tuple[str, ...]]
) -> None:
    worker = WorkerRoleConfig(
        harness="claude-cloud",
        model="claude-sonnet-5-5",
        fallbacks=(RoleEntry("claude-cloud"),),
    )
    _run(tmp_path, _config(worker=worker, cloud=CloudConfig()))
    assert _subscription_login.count(("claude", "--version")) == 1


def test_cli_probe_runs_the_configured_cloud_command(
    tmp_path: Path, _subscription_login: list[tuple[str, ...]]
) -> None:
    config = _cloud_config(CloudConfig(command=("claude-wrapper", "--profile", "ops")))
    _run(tmp_path, config)
    assert ("claude-wrapper", "--profile", "ops", "--version") in _subscription_login


def test_cli_probe_failure_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "charlie_work.claude_code.probe_claude",
        lambda repo_root, **_kw: RunResult(
            returncode=None, stdout="", stderr="", error="claude: not found"
        ),
    )
    _, by_name = _run(tmp_path, _cloud_config())
    assert by_name["claude cloud CLI probe"].ok is False
    assert "not found" in by_name["claude cloud CLI probe"].detail


@pytest.mark.parametrize("variable", ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"])
def test_billing_check_fails_when_either_variable_is_in_the_daemon_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variable: str
) -> None:
    monkeypatch.setenv(variable, "placeholder")
    ok, by_name = _run(tmp_path, _cloud_config())
    check = by_name["claude cloud billing"]
    assert check.ok is False
    assert check.severity == "error"
    assert check.detail == BILLING_MESSAGE
    assert ok is False


@pytest.mark.parametrize(
    "name", ["anthropic_api_key", " ANTHROPIC_AUTH_TOKEN ", "Anthropic_Auth_Token"]
)
def test_billing_check_matches_a_variable_name_in_any_case_and_padding(name: str) -> None:
    results: list[tuple[str, bool, str]] = []
    doctor_cloud._check_cloud_billing(
        lambda check, ok, detail, **_kw: results.append((check, ok, detail)),
        {"PATH": "/bin", name: "placeholder"},
    )
    assert results == [("claude cloud billing", False, BILLING_MESSAGE)]


def test_billing_check_passes_with_neither_variable(tmp_path: Path) -> None:
    _, by_name = _run(tmp_path, _cloud_config())
    assert by_name["claude cloud billing"].ok is True


def test_an_empty_trigger_is_a_warning_not_a_blocking_failure(tmp_path: Path) -> None:
    _, by_name = _run(tmp_path, _cloud_config(CloudConfig(trigger_id="")))
    check = by_name["claude cloud task"]
    assert check.ok is False
    assert check.severity == "warning"
    assert check.detail == "cloud.trigger_id is empty: claude-cloud is inactive for this repo"


def test_a_blank_trigger_counts_as_empty(tmp_path: Path) -> None:
    _, by_name = _run(tmp_path, _cloud_config(CloudConfig(trigger_id="  ")))
    assert by_name["claude cloud task"].severity == "warning"


def test_an_empty_token_variable_name_fails(tmp_path: Path) -> None:
    _, by_name = _run(tmp_path, _cloud_config(CloudConfig(trigger_id=TRIGGER)))
    check = by_name["claude cloud task"]
    assert check.ok is False
    assert check.severity == "error"
    assert check.detail == "cloud.fire_token_env is empty"


def test_the_token_variable_reaching_the_watcher_passes_and_is_never_shown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(TOKEN_VAR, SENTINEL)
    cloud = CloudConfig(trigger_id=TRIGGER, fire_token_env=TOKEN_VAR)
    _, by_name = _run(tmp_path, _cloud_config(cloud))
    check = by_name["claude cloud task"]
    assert check.ok is True
    assert TOKEN_VAR in check.detail
    assert all(SENTINEL not in c.detail for c in by_name.values())


def test_a_missing_token_variable_fails_with_its_name(tmp_path: Path) -> None:
    cloud = CloudConfig(trigger_id=TRIGGER, fire_token_env=TOKEN_VAR)
    _, by_name = _run(tmp_path, _cloud_config(cloud))
    check = by_name["claude cloud task"]
    assert check.ok is False
    assert check.severity == "error"
    assert check.detail == f"the fire token variable {TOKEN_VAR} does not reach the watcher"


_INJECTING_WRAPPER = textwrap.dedent(
    """\
    import os, subprocess, sys

    name, _, *command = sys.argv[1:]
    sys.exit(subprocess.run(command, env={**os.environ, name: "wrapper-supplied"}).returncode)
    """
)


def test_the_launch_prefix_can_supply_the_token_variable(tmp_path: Path) -> None:
    wrapper = tmp_path / "wrap.py"
    wrapper.write_text(_INJECTING_WRAPPER, encoding="utf-8")
    cloud = CloudConfig(
        trigger_id=TRIGGER,
        fire_token_env=TOKEN_VAR,
        launch_prefix=(sys.executable, str(wrapper), TOKEN_VAR, "--"),
    )
    _, by_name = _run(tmp_path, _cloud_config(cloud))
    assert by_name["claude cloud task"].ok is True


def test_a_launch_prefix_that_cannot_start_fails_as_a_value(tmp_path: Path) -> None:
    cloud = CloudConfig(
        trigger_id=TRIGGER,
        fire_token_env=TOKEN_VAR,
        launch_prefix=(str(tmp_path / "no-such-secret-store"), "run", TOKEN_VAR, "--"),
    )
    _, by_name = _run(tmp_path, _cloud_config(cloud))
    check = by_name["claude cloud task"]
    assert check.ok is False
    assert f"the fire token variable {TOKEN_VAR} does not reach the watcher" in check.detail


class _RecordingRunner:
    def __init__(self, result: RunResult) -> None:
        self.result = result
        self.calls: list[tuple[list[str], dict[str, object]]] = []

    def __call__(self, command, **kwargs) -> RunResult:
        self.calls.append((command, kwargs))
        return self.result


def test_the_token_probe_is_a_bounded_argv_run_in_the_subscription_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "placeholder")
    monkeypatch.setenv("Anthropic_Auth_Token", "placeholder")
    runner = _RecordingRunner(RunResult(returncode=0, stdout="", stderr=""))
    monkeypatch.setattr(doctor_cloud, "run_captured", runner)
    prefix = ("secret-store", "run", TOKEN_VAR, "--")
    cloud = CloudConfig(trigger_id=TRIGGER, fire_token_env=TOKEN_VAR, launch_prefix=prefix)
    results: list[tuple[str, bool, str]] = []
    doctor_cloud._probe_cloud(
        lambda name, ok, detail, **_kw: results.append((name, ok, detail)),
        tmp_path,
        _cloud_config(cloud),
    )
    ((command, kwargs),) = runner.calls
    assert isinstance(command, list)
    assert command[1:4] == list(prefix[1:])
    assert command[4] == sys.executable
    assert command[-1] == TOKEN_VAR
    assert TOKEN_VAR not in command[-2], "the name travels in argv, never inside the code string"
    assert not kwargs.get("shell")
    assert kwargs["cwd"] == tmp_path
    timeout = kwargs["timeout_seconds"]
    assert isinstance(timeout, int) and 0 < timeout <= 60
    base_env = kwargs["base_env"]
    assert not [key for key in base_env if key.upper().startswith("ANTHROPIC_A")]


def test_a_timed_out_token_probe_is_a_failure_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    timed_out = RunResult(
        returncode=None,
        stdout="",
        stderr="",
        timed_out=True,
        error="command timed out after 30s",
    )
    monkeypatch.setattr(doctor_cloud, "run_captured", _RecordingRunner(timed_out))
    cloud = CloudConfig(trigger_id=TRIGGER, fire_token_env=TOKEN_VAR)
    _, by_name = _run(tmp_path, _cloud_config(cloud))
    check = by_name["claude cloud task"]
    assert check.ok is False
    assert check.detail.startswith(f"the fire token variable {TOKEN_VAR} does not reach")
    assert "timed out" in check.detail


def test_the_token_probe_shows_neither_stream_of_the_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    noisy = RunResult(returncode=1, stdout=SENTINEL, stderr=SENTINEL, error="command exited 1")
    monkeypatch.setattr(doctor_cloud, "run_captured", _RecordingRunner(noisy))
    cloud = CloudConfig(trigger_id=TRIGGER, fire_token_env=TOKEN_VAR)
    _, by_name = _run(tmp_path, _cloud_config(cloud))
    assert all(SENTINEL not in c.detail for c in by_name.values())


def test_the_task_check_never_fires_the_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args, **_kwargs):
        raise AssertionError("the doctor fired the cloud task")

    monkeypatch.setattr("charlie_work.cloud_session.driver.post_json", refuse)
    monkeypatch.setattr("urllib.request.urlopen", refuse)
    monkeypatch.setenv(TOKEN_VAR, SENTINEL)
    cloud = CloudConfig(trigger_id=TRIGGER, fire_token_env=TOKEN_VAR)
    _, by_name = _run(tmp_path, _cloud_config(cloud))
    assert by_name["claude cloud task"].ok is True


def test_the_cloud_section_reaches_the_doctor_through_layered_config(tmp_path: Path) -> None:
    config = replace(_cloud_config(), cloud=CloudConfig(trigger_id=TRIGGER))
    _, by_name = _run(tmp_path, config)
    assert by_name["claude cloud task"].detail == "cloud.fire_token_env is empty"

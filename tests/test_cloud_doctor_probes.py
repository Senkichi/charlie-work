"""Doctor probes for the claude-cloud harness: CLI, billing posture and cloud task.

These exercise ``doctor_cloud`` through ``run_doctor`` with a fake ``--version``
run and a fake visibility lookup, so no real ``claude`` or ``gh`` is spawned. The
token-reach check runs a real interpreter, since what it proves is that a variable
survives a process boundary.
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
_REAL_REPO_VISIBILITY = getattr(doctor_cloud, "_repo_visibility", None)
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


class _VersionRuns(list):
    """The ``--version`` argv tuples the doctor ran; ``envs`` holds each run's base environment."""

    def __init__(self) -> None:
        super().__init__()
        self.envs: list[dict[str, str]] = []


@pytest.fixture(autouse=True)
def _subscription_login(monkeypatch: pytest.MonkeyPatch) -> _VersionRuns:
    """A passing ``claude --version`` probe, a private repo, and no billing variable in the env."""
    seen = _VersionRuns()
    real_run = doctor_cloud.run_captured

    def fake_run(command, **kwargs):
        if command and command[-1] == "--version":
            seen.append(tuple(command))
            seen.envs.append(dict(kwargs.get("base_env") or {}))
            return RunResult(returncode=0, stdout="2.1.337 (Claude Code)\n", stderr="")
        return real_run(command, **kwargs)

    monkeypatch.setattr(doctor_cloud, "resolve_cli_binary", lambda name: name)
    monkeypatch.setattr(doctor_cloud, "run_captured", fake_run)
    monkeypatch.setattr(
        doctor_cloud, "_repo_visibility", lambda repo_root: "PRIVATE", raising=False
    )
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
        doctor_cloud,
        "run_captured",
        lambda command, **_kw: RunResult(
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
    doctor_cloud._check_cloud_task(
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


# --- the CLI probe's environment -------------------------------------------------------


@pytest.mark.parametrize("name", ["ANTHROPIC_API_KEY", "Anthropic_Auth_Token"])
def test_the_cli_probe_runs_in_the_subscription_environment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _subscription_login: _VersionRuns,
    name: str,
) -> None:
    monkeypatch.setenv(name, "placeholder")

    _run(tmp_path, _cloud_config())

    assert _subscription_login.envs
    assert all(env for env in _subscription_login.envs), "the probe must get a complete env"
    for env in _subscription_login.envs:
        assert not [key for key in env if key.upper().startswith("ANTHROPIC_A")]


# --- a public repo ---------------------------------------------------------------------


def _visibility(monkeypatch: pytest.MonkeyPatch, value: str | None) -> None:
    monkeypatch.setattr(doctor_cloud, "_repo_visibility", lambda repo_root: value)


def test_a_public_repo_with_a_cloud_task_is_a_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _visibility(monkeypatch, "PUBLIC")

    ok, by_name = _run(tmp_path, _cloud_config(CloudConfig(trigger_id=TRIGGER)))

    check = by_name["claude cloud repo visibility"]
    assert check.ok is False
    assert check.severity == "warning"
    assert "public" in check.detail
    assert "prompt branch" in check.detail
    assert "operator" in check.detail
    assert TRIGGER not in check.detail


@pytest.mark.parametrize("value", ["PRIVATE", "INTERNAL"])
def test_a_private_repo_passes_the_visibility_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    _visibility(monkeypatch, value)

    _, by_name = _run(tmp_path, _cloud_config(CloudConfig(trigger_id=TRIGGER)))

    assert by_name["claude cloud repo visibility"].ok is True


def test_a_visibility_lookup_failure_is_a_warning_not_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _visibility(monkeypatch, None)

    ok, by_name = _run(tmp_path, _cloud_config(CloudConfig(trigger_id=TRIGGER)))

    check = by_name["claude cloud repo visibility"]
    assert check.ok is False
    assert check.severity == "warning"
    assert "could not" in check.detail


def test_a_repo_with_no_cloud_task_is_not_checked_for_visibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(repo_root: Path) -> str:
        raise AssertionError("the visibility was looked up for a repo with no cloud task")

    monkeypatch.setattr(doctor_cloud, "_repo_visibility", refuse)

    _, by_name = _run(tmp_path, _cloud_config(CloudConfig(trigger_id="  ")))

    assert "claude cloud repo visibility" not in by_name


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (RunResult(returncode=0, stdout='{"visibility":"PUBLIC"}\n', stderr=""), "PUBLIC"),
        (RunResult(returncode=0, stdout='{"visibility":"private"}', stderr=""), "PRIVATE"),
        (RunResult(returncode=0, stdout="not json", stderr=""), None),
        (RunResult(returncode=0, stdout='{"visibility":7}', stderr=""), None),
        (RunResult(returncode=0, stdout="[]", stderr=""), None),
        (RunResult(returncode=1, stdout="", stderr="no remote", error="exited 1"), None),
        (
            RunResult(returncode=None, stdout="", stderr="", timed_out=True, error="timed out"),
            None,
        ),
    ],
)
def test_the_visibility_lookup_reads_gh_as_a_bounded_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, result: RunResult, expected: str | None
) -> None:
    runner = _RecordingRunner(result)
    monkeypatch.setattr(doctor_cloud, "run_captured", runner)

    assert _REAL_REPO_VISIBILITY(tmp_path) == expected

    ((command, kwargs),) = runner.calls
    assert command[:3] == ["gh", "repo", "view"]
    assert "visibility" in command
    assert kwargs["cwd"] == tmp_path
    assert 0 < kwargs["timeout_seconds"] <= 60


# --- an empty launch prefix ------------------------------------------------------------


def test_a_token_variable_with_no_launch_prefix_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(TOKEN_VAR, SENTINEL)
    cloud = CloudConfig(trigger_id=TRIGGER, fire_token_env=TOKEN_VAR)

    ok, by_name = _run(tmp_path, _cloud_config(cloud))

    check = by_name["claude cloud token exposure"]
    assert check.ok is False
    assert check.severity == "error"
    assert "launch_prefix" in check.detail
    assert "disabled" in check.detail
    assert "every local worker" in check.detail
    assert all(SENTINEL not in c.detail for c in by_name.values())


def test_a_launch_prefix_clears_the_exposure_error(tmp_path: Path) -> None:
    wrapper = tmp_path / "wrap.py"
    wrapper.write_text(_INJECTING_WRAPPER, encoding="utf-8")
    cloud = CloudConfig(
        trigger_id=TRIGGER,
        fire_token_env=TOKEN_VAR,
        launch_prefix=(sys.executable, str(wrapper), TOKEN_VAR, "--"),
    )

    _, by_name = _run(tmp_path, _cloud_config(cloud))

    assert by_name["claude cloud token exposure"].ok is True


def test_no_token_variable_means_no_exposure_to_warn_about(tmp_path: Path) -> None:
    _, by_name = _run(tmp_path, _cloud_config(CloudConfig(trigger_id=TRIGGER)))

    assert "claude cloud token exposure" not in by_name


def test_a_blank_token_variable_means_no_exposure_to_warn_about(tmp_path: Path) -> None:
    config = CloudConfig(trigger_id=TRIGGER, fire_token_env="  ")

    _, by_name = _run(tmp_path, _cloud_config(config))

    assert "claude cloud token exposure" not in by_name


def test_a_blank_launch_prefix_is_still_an_exposure_error(tmp_path: Path) -> None:
    cloud = CloudConfig(trigger_id=TRIGGER, fire_token_env=TOKEN_VAR, launch_prefix=(" ",))

    _, by_name = _run(tmp_path, _cloud_config(cloud))

    check = by_name["claude cloud token exposure"]
    assert (check.ok, check.severity) == (False, "error")

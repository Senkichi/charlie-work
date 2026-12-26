"""Tests for the claude-cloud launcher (``cloud_worker``).

Modelled on tests/test_opencode_worker.py: ``create_worktree`` is faked and the
process launch is stubbed with a spy that records what it was asked to run and
starts a harmless stand-in, so the real watcher never runs.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

from charlie_work.adapter_launch import checkout as launch_checkout
from charlie_work import claude_code, cloud_worker, launch_events
from charlie_work.claude_code import _render_command
from charlie_work.cloud_config import CloudConfig
from charlie_work.cloud_session import watch
from charlie_work.cloud_session.billing import is_billing_variable
from charlie_work.config import WORKER_OUTCOME_FILENAME, OrchestratorConfig
from charlie_work.worktree import WorktreeInfo


@pytest.fixture(autouse=True)
def worktree_calls(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[dict[str, Any]]:
    """The keyword arguments of every faked ``create_worktree`` call."""
    calls: list[dict[str, Any]] = []

    def fake_create_worktree(repo_root, branch, **kwargs):
        calls.append(kwargs)
        path = tmp_path / "worktrees" / branch.replace("/", "-")
        path.mkdir(parents=True, exist_ok=True)
        return WorktreeInfo(path=path, branch=branch, venv_junction=None)

    monkeypatch.setattr(launch_checkout, "create_worktree", fake_create_worktree)
    return calls


@pytest.fixture
def spawned(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Every ``popen_worker`` call, with a no-op interpreter started in its place."""
    calls: list[dict[str, Any]] = []
    real_popen_worker = claude_code.popen_worker

    def spy(args, **kwargs):
        calls.append({"args": tuple(args), **kwargs})
        return real_popen_worker([sys.executable, "-c", "pass"], **kwargs)

    monkeypatch.setattr(claude_code, "popen_worker", spy)
    return calls


@pytest.fixture(autouse=True)
def unread_visibility(monkeypatch: pytest.MonkeyPatch) -> None:
    """No launch in this file asks git or ``gh`` about the test directory."""
    monkeypatch.setattr(cloud_worker, "repo_visibility", lambda repo: None)


def _cloud_config(**cloud: Any) -> OrchestratorConfig:
    cloud.setdefault("trigger_id", "trig_01Xyz")
    cloud.setdefault("fire_token_env", "FIRE_TOKEN")
    return OrchestratorConfig(cloud=CloudConfig(**cloud))


def _launch(tmp_path: Path, config: OrchestratorConfig, **kwargs: Any):
    repo_root = tmp_path / "repo"
    repo_root.mkdir(exist_ok=True)
    sessions_dir = tmp_path / "sessions"
    record = cloud_worker.launch_cloud_worker(
        7,
        "agent/issue-7-x",
        "Do the thing.",
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        config=config,
        **kwargs,
    )
    return record, repo_root, sessions_dir


def test_watcher_command_is_the_module_with_safe_path(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    command = cloud_worker.watcher_command(tmp_path / "sessions", tmp_path / "repo", config)
    assert command[:4] == (sys.executable, "-P", "-m", "charlie_work.cloud_session.watch")
    assert command[command.index("--issue") + 1] == "{issue_number}"
    assert command[command.index("--branch") + 1] == "{branch}"
    assert command[command.index("--prompt-path") + 1] == "{prompt_path}"
    assert command[command.index("--sessions-dir") + 1] == str(tmp_path / "sessions")
    assert command[command.index("--local-outcome-filename") + 1] == WORKER_OUTCOME_FILENAME
    assert command[command.index("--session-label") + 1] == "fleet-repo"
    assert command[command.index("--trigger-id") + 1] == ""
    assert command[command.index("--fire-token-env") + 1] == ""
    assert command[-2:] == ("--claude-command", "claude")


def test_launch_prefix_comes_before_the_interpreter(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        cloud=CloudConfig(
            trigger_id="trig_x", fire_token_env="FIRE_X", launch_prefix=("wrap", "FIRE_X", "--")
        )
    )
    command = cloud_worker.watcher_command(tmp_path / "s", tmp_path / "repo", config)
    assert command[:4] == ("wrap", "FIRE_X", "--", sys.executable)
    assert command[command.index("--trigger-id") + 1] == "trig_x"
    assert command[command.index("--fire-token-env") + 1] == "FIRE_X"


@pytest.mark.parametrize("allowed", [False, True])
def test_the_watcher_command_carries_the_public_repo_flag_only_when_allowed(
    tmp_path: Path, allowed: bool
) -> None:
    config = _cloud_config(allow_public_repo=allowed)

    command = cloud_worker.watcher_command(tmp_path / "s", tmp_path / "repo", config)

    assert ("--allow-public-repo" in command) is allowed
    if allowed:
        assert command.index("--allow-public-repo") < command.index("--claude-command")


def test_the_claude_command_stays_last_and_takes_every_configured_part(tmp_path: Path) -> None:
    config = _cloud_config(command=("claude", "--flag", "value"))
    command = cloud_worker.watcher_command(tmp_path / "s", tmp_path / "repo", config)
    assert command[-4:] == ("--claude-command", "claude", "--flag", "value")


def test_braces_in_configured_values_survive_template_rendering(tmp_path: Path) -> None:
    config = _cloud_config(
        launch_prefix=("wrap", "{NAME}", "--"),
        command=("claude", "--settings", '{"a":1}'),
        trigger_id="trig_{x}",
    )
    template = cloud_worker.watcher_command(tmp_path / "{s}", tmp_path / "repo", config)
    command = _render_command(template, Path("prompt.md"), issue_number=7, branch="agent/x")
    assert command[:3] == ("wrap", "{NAME}", "--")
    assert command[command.index("--sessions-dir") + 1] == str(tmp_path / "{s}")
    assert command[command.index("--trigger-id") + 1] == "trig_{x}"
    assert command[-3:] == ("claude", "--settings", '{"a":1}')
    assert command[command.index("--issue") + 1] == "7"
    assert command[command.index("--branch") + 1] == "agent/x"
    assert command[command.index("--prompt-path") + 1] == "prompt.md"


def test_the_release_command_names_the_token_variable_and_never_its_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FIRE_TOKEN", "s3cret-token-value")
    argv = cloud_worker.release_command(7, tmp_path / "s", tmp_path / "repo", _cloud_config())

    assert argv[argv.index("--fire-token-env") + 1] == "FIRE_TOKEN"
    assert argv.index("--fire-token-env") < argv.index("--claude-command")
    assert "s3cret-token-value" not in argv
    parser = watch.build_parser()
    args = parser.parse_args(argv[4:])
    watch._check_arguments(parser, args)
    assert args.fire_token_env == "FIRE_TOKEN"
    assert args.claude_command == ["claude"]


@pytest.mark.parametrize("name", ["", "  "])
def test_the_release_command_omits_an_empty_token_variable(tmp_path: Path, name: str) -> None:
    config = _cloud_config(fire_token_env=name)

    argv = cloud_worker.release_command(7, tmp_path / "s", tmp_path / "repo", config)

    assert "--fire-token-env" not in argv


def test_launch_runs_exactly_the_watcher_command(
    tmp_path: Path, spawned: list[dict[str, Any]]
) -> None:
    config = _cloud_config()
    record, repo_root, sessions_dir = _launch(tmp_path, config)

    assert record.adapter_kind == "claude-cloud"
    assert record.error is None and record.pid is not None
    expected = [
        part.format(prompt_path=record.prompt_path, issue_number=7, branch="agent/issue-7-x")
        for part in cloud_worker.watcher_command(sessions_dir, repo_root, config)
    ]
    assert list(record.command) == expected  # nothing appended: no model pin, no CLI flags
    assert [list(call["args"]) for call in spawned] == [expected]
    assert (sessions_dir / "issue-7.cloud.json").exists()


@pytest.mark.parametrize("found", ["PRIVATE", "PUBLIC", None])
def test_the_watcher_is_told_the_visibility_read_by_the_launcher(
    tmp_path: Path,
    spawned: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    found: str | None,
) -> None:
    """The watcher's environment has no ``gh`` login, so it cannot read it itself."""
    asked: list[tuple[Path, dict[str, Any]]] = []

    def lookup(repo: Path, **kwargs: Any) -> str | None:
        asked.append((repo, kwargs))
        return found

    monkeypatch.setattr(cloud_worker, "repo_visibility", lookup)

    record, repo_root, _ = _launch(tmp_path, _cloud_config())

    assert record.error is None
    assert asked == [(repo_root, {})]  # in the launcher's own environment
    [call] = spawned
    args = list(call["args"])
    if found is None:
        assert "--repo-visibility" not in args
    else:
        assert args[args.index("--repo-visibility") + 1] == found
        assert args.index("--repo-visibility") < args.index("--claude-command")


def test_the_visibility_the_launcher_read_reaches_the_watch_run(
    tmp_path: Path, spawned: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The launched command, parsed by the watcher's own entry point."""
    monkeypatch.setattr(cloud_worker, "repo_visibility", lambda repo: "PRIVATE")
    record, _, _ = _launch(tmp_path, _cloud_config())
    assert record.error is None
    [call] = spawned
    module_at = call["args"].index("charlie_work.cloud_session.watch")
    seen: list[watch.WatchConfig] = []

    def run(cfg: watch.WatchConfig, driver: object, **kwargs: Any) -> int:
        seen.append(cfg)
        return watch.EXIT_OK

    monkeypatch.setattr(watch, "run", run)
    monkeypatch.setenv("FIRE_TOKEN", "placeholder")
    monkeypatch.chdir(tmp_path)

    assert watch.main(list(call["args"][module_at + 1 :])) == watch.EXIT_OK

    [cfg] = seen
    assert cfg.repo_visibility == "PRIVATE"
    assert cfg.issue_number == 7


@pytest.mark.parametrize("rework", [False, True])
def test_a_rework_launch_reaches_the_watch_run_as_one(
    tmp_path: Path, spawned: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch, rework: bool
) -> None:
    record, _, _ = _launch(tmp_path, _cloud_config(), rework=rework)
    assert record.error is None
    [call] = spawned
    module_at = call["args"].index("charlie_work.cloud_session.watch")
    seen: list[watch.WatchConfig] = []

    def run(cfg: watch.WatchConfig, driver: object, **kwargs: Any) -> int:
        seen.append(cfg)
        return watch.EXIT_OK

    monkeypatch.setattr(watch, "run", run)
    monkeypatch.setenv("FIRE_TOKEN", "placeholder")
    monkeypatch.chdir(tmp_path)

    assert watch.main(list(call["args"][module_at + 1 :])) == watch.EXIT_OK

    [cfg] = seen
    assert cfg.rework is rework


def test_a_launcher_that_cannot_read_the_visibility_says_so(
    tmp_path: Path, spawned: list[dict[str, Any]], caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("WARNING", logger=cloud_worker.__name__):
        record, _, _ = _launch(tmp_path, _cloud_config())

    assert record.error is None
    assert any("visibility" in message for message in caplog.messages)


def test_an_allowed_public_repo_is_not_looked_up_by_the_launcher(
    tmp_path: Path, spawned: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    def lookup(repo: Path, **kwargs: Any) -> str | None:
        raise AssertionError("looked up")

    monkeypatch.setattr(cloud_worker, "repo_visibility", lookup)

    record, _, _ = _launch(tmp_path, _cloud_config(allow_public_repo=True))

    assert record.error is None
    [call] = spawned
    assert "--repo-visibility" not in call["args"]


def test_launch_materializes_no_venv(
    tmp_path: Path, spawned: list[dict[str, Any]], worktree_calls: list[dict[str, Any]]
) -> None:
    # The worktree needs no virtualenv: nothing runs tests on the host.
    record, _, _ = _launch(tmp_path, _cloud_config())
    assert record.error is None
    assert not (Path(record.worktree_path) / ".venv").exists()
    [kwargs] = worktree_calls
    assert kwargs["venv_source"] is None
    assert kwargs["materialize_dirs"] == ()


def test_a_worktree_failure_comes_back_as_a_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spawned: list[dict[str, Any]]
) -> None:
    def failing_create_worktree(repo_root, branch, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(launch_checkout, "create_worktree", failing_create_worktree)
    record, _, _ = _launch(tmp_path, _cloud_config())
    assert record.pid is None
    assert record.error and "disk full" in record.error
    assert record.adapter_kind == "claude-cloud"
    assert spawned == []


def test_the_watcher_environment_never_carries_a_billing_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spawned: list[dict[str, Any]]
) -> None:
    real_sanitize_env = claude_code.sanitize_env

    def parent_env_with_mixed_case_keys(*args, **kwargs):
        # os.environ folds names to upper case on Windows, so the parent's
        # spelling variants are injected into the sanitized copy directly.
        return {
            **real_sanitize_env(*args, **kwargs),
            "Anthropic_Api_Key": "parent-key",
            "anthropic_auth_token": "parent-token",
            "FIRE_TOKEN": "fire",
        }

    monkeypatch.setattr(claude_code, "sanitize_env", parent_env_with_mixed_case_keys)
    record, _, _ = _launch(
        tmp_path,
        _cloud_config(),
        worker_env={"ANTHROPIC_API_KEY": "from-worker-env", "KEEP_ME": "yes"},
    )

    assert record.error is None
    [call] = spawned
    env = call["env"]
    assert [key for key in env if is_billing_variable(key)] == []
    assert env["FIRE_TOKEN"] == "fire"
    assert env["KEEP_ME"] == "yes"


def _cloud_request(tmp_path: Path, *, prompt_text: str | None = "Do the issue.") -> Any:
    from charlie_work.adapters import SessionRequest

    prompt = tmp_path / "worker-prompt.md"
    if prompt_text is not None:
        prompt.write_text(prompt_text, encoding="utf-8")
    return SessionRequest(7, "An issue", prompt, "agent/issue-7")


def _cloud_settings() -> Any:
    from charlie_work.adapters import AdapterSettings

    return AdapterSettings(adapter="claude-cloud", config=OrchestratorConfig())


@pytest.fixture
def launch_failed_events(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The keyword arguments of every ``launch_failed`` emit, from either seam that makes one."""
    emitted: list[dict[str, Any]] = []

    def record(*_args: Any, **kwargs: Any) -> None:
        emitted.append(kwargs)

    monkeypatch.setattr(cloud_worker, "_emit_launch_failed", record)
    monkeypatch.setattr("charlie_work.dispatch_results._emit_launch_failed", record)
    return emitted


def test_the_dispatch_adapter_reports_an_unreadable_prompt_as_a_failed_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    launch_failed_events: list[dict[str, Any]],
) -> None:
    launches: list[object] = []
    monkeypatch.setattr(cloud_worker, "launch_cloud_worker", lambda *a, **k: launches.append(a))
    result = cloud_worker.run_claude_cloud_adapter(
        tmp_path, _cloud_request(tmp_path, prompt_text=None), tmp_path, _cloud_settings()
    )
    assert result.ok is False
    assert result.adapter == "claude-cloud"
    assert result.error
    assert [e["error_class"] for e in launch_failed_events] == [launch_events.LAUNCH_ERR_PROMPT]
    assert launch_failed_events[0]["harness"] == "claude-cloud"
    assert launches == []


def test_the_dispatch_adapter_reports_a_launcher_that_raises_as_a_failed_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    launch_failed_events: list[dict[str, Any]],
) -> None:
    def explode(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("worktree vanished")

    monkeypatch.setattr(cloud_worker, "launch_cloud_worker", explode)
    result = cloud_worker.run_claude_cloud_adapter(
        tmp_path, _cloud_request(tmp_path), tmp_path, _cloud_settings()
    )
    assert result.ok is False
    assert result.adapter == "claude-cloud"
    assert "worktree vanished" in (result.error or "")
    assert [e["error_class"] for e in launch_failed_events] == [launch_events.LAUNCH_ERR_INTERNAL]

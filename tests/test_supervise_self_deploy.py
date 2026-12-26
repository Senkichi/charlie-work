from __future__ import annotations

from pathlib import Path
from typing import Any

from _supervise_fixtures import (
    _make_fake_runner,
    no_fleet_live_sessions as no_fleet_live_sessions,
)
from charlie_work.git_retry import RetryOutcome
from charlie_work.instrumentation import query_events
from charlie_work.subprocess_runner import RunResult
from charlie_work.supervise import (
    SelfDeployResult,
    _command_failure_message,
    _log_self_deploy_git_retry,
    _self_deploy_state_path,
    orchestrator_root,
    self_deploy,
)


def test_self_deploy_code_only_change_does_not_sync(
    tmp_path: Path, no_fleet_live_sessions: None
) -> None:
    runner, calls = _make_fake_runner(
        [
            RunResult(0, "abc123\n", ""),
            RunResult(0, "", ""),
            RunResult(0, "def456\n", ""),
            RunResult(1, "", ""),
            RunResult(0, "src/foo.py\nREADME.md\n", ""),
            RunResult(0, "", ""),
        ]
    )
    result = self_deploy(tmp_path, run_command=runner)
    assert result == SelfDeployResult(
        ok=True,
        pulled=True,
        changed=True,
        synced=False,
        head_changed=True,
        from_sha="abc123",
        to_sha="def456",
        message="code-only update: def456",
    )
    assert len(calls) == 6
    assert [c[0] for c in calls] == [
        ["git", "rev-parse", "HEAD"],
        ["git", "fetch", "origin", "main"],
        ["git", "rev-parse", "origin/main"],
        ["git", "merge-base", "--is-ancestor", "def456", "HEAD"],
        ["git", "diff", "--name-only", "abc123..def456"],
        ["git", "merge", "--ff-only", "origin/main"],
    ]


def test_self_deploy_dependency_change_triggers_uv_sync(
    tmp_path: Path, no_fleet_live_sessions: None
) -> None:
    runner, calls = _make_fake_runner(
        [
            RunResult(0, "abc123\n", ""),
            RunResult(0, "", ""),
            RunResult(0, "def456\n", ""),
            RunResult(1, "", ""),
            RunResult(0, "pyproject.toml\nuv.lock\n", ""),
            RunResult(0, "", ""),
            RunResult(0, "", ""),
        ]
    )
    result = self_deploy(tmp_path, run_command=runner)
    assert result.ok is True
    assert result.pulled is True
    assert result.changed is True
    assert result.synced is True
    assert result.from_sha == "abc123"
    assert result.to_sha == "def456"
    assert "updated and synced" in result.message
    assert ["git", "merge", "--ff-only", "origin/main"] in [c[0] for c in calls]
    assert calls[-1][0] == ["uv", "sync", "--locked", "--inexact"]


def test_self_deploy_pull_failure_is_non_fatal(
    tmp_path: Path, no_fleet_live_sessions: None
) -> None:
    runner, calls = _make_fake_runner(
        [
            RunResult(0, "abc123\n", ""),
            RunResult(1, "", "fatal: could not read from remote repository."),
        ]
    )
    result = self_deploy(tmp_path, run_command=runner)
    assert result.ok is False
    assert result.pulled is False
    assert result.changed is False
    assert result.synced is False
    assert result.from_sha == "abc123"
    assert "could not read from remote" in (result.error or "")
    assert len(calls) == 2


def test_self_deploy_merge_failure_is_non_fatal(
    tmp_path: Path, no_fleet_live_sessions: None
) -> None:
    runner, calls = _make_fake_runner(
        [
            RunResult(0, "abc123\n", ""),
            RunResult(0, "", ""),
            RunResult(0, "def456\n", ""),
            RunResult(1, "", ""),
            RunResult(0, "src/foo.py\n", ""),
            RunResult(1, "", "fatal: Not possible to fast-forward, aborting."),
            RunResult(0, "abc123\n", ""),
            RunResult(0, "def999\n", ""),
            RunResult(1, "", ""),
        ]
    )
    result = self_deploy(tmp_path, run_command=runner)
    assert result.ok is False
    assert result.pulled is True
    assert result.changed is True
    assert result.synced is False
    assert result.from_sha == "abc123"
    assert "fast-forward" in (result.error or "")
    assert len(calls) == 9


def test_self_deploy_already_up_to_date(tmp_path: Path, no_fleet_live_sessions: None) -> None:
    runner, calls = _make_fake_runner(
        [
            RunResult(0, "abc123\n", ""),
            RunResult(0, "From https://x\n", ""),
            RunResult(0, "abc123\n", ""),
        ]
    )
    result = self_deploy(tmp_path, run_command=runner)
    assert result == SelfDeployResult(
        ok=True,
        pulled=True,
        changed=False,
        synced=False,
        head_changed=False,
        from_sha="abc123",
        to_sha="abc123",
        message="already up to date",
    )
    assert len(calls) == 3
    assert all(c[0] != ["uv", "sync", "--locked", "--inexact"] for c in calls)


def test_self_deploy_uv_sync_failure_is_non_fatal(
    tmp_path: Path, no_fleet_live_sessions: None
) -> None:
    runner, calls = _make_fake_runner(
        [
            RunResult(0, "abc123\n", ""),
            RunResult(0, "", ""),
            RunResult(0, "def456\n", ""),
            RunResult(1, "", ""),
            RunResult(0, "uv.lock\n", ""),
            RunResult(0, "", ""),
            RunResult(1, "", "failed to install"),
        ]
    )
    result = self_deploy(tmp_path, run_command=runner)
    assert result.ok is False
    assert result.pulled is True
    assert result.changed is True
    assert result.synced is False
    assert result.to_sha == "def456"
    assert "failed to install" in (result.error or "")


def test_self_deploy_pull_failure_surfaces_stderr_over_generic_error(
    tmp_path: Path, no_fleet_live_sessions: None
) -> None:
    runner, calls = _make_fake_runner(
        [
            RunResult(0, "abc123\n", ""),
            RunResult(0, "", ""),
            RunResult(0, "def456\n", ""),
            RunResult(1, "", ""),
            RunResult(0, "src/foo.py\n", ""),
            RunResult(
                returncode=1,
                stdout="",
                stderr=(
                    "error: Your local changes to the following files would be "
                    "overwritten by merge:\n\tsrc/charlie_work/config.py\n"
                    "Please commit your changes or stash them before you merge."
                ),
                error="command exited 1",
            ),
            RunResult(0, "abc123\n", ""),
            RunResult(0, "def999\n", ""),
            RunResult(1, "", ""),
        ]
    )
    result = self_deploy(tmp_path, run_command=runner)
    assert result.ok is False
    assert result.error is not None
    assert "src/charlie_work/config.py" in result.error
    assert "command exited 1" not in result.error
    assert result.error.startswith("git merge --ff-only origin/main: ")
    assert len(calls) == 9


def test_self_deploy_pull_retries_transient_failure_then_succeeds(
    tmp_path: Path, no_fleet_live_sessions: None, monkeypatch: Any
) -> None:
    import charlie_work.git_retry as git_retry_module

    monkeypatch.setattr(git_retry_module.time, "sleep", lambda _seconds: None)

    state_path = _self_deploy_state_path(tmp_path)
    runner, calls = _make_fake_runner(
        [
            RunResult(0, "abc123\n", ""),
            RunResult(
                returncode=128,
                stdout="",
                stderr=(
                    "fatal: unable to access 'https://github.com/x/y.git/': Failed to "
                    "connect to github.com port 443 after 2093 ms: Couldn't connect to "
                    "server"
                ),
            ),
            RunResult(0, "", ""),
            RunResult(0, "def456\n", ""),
            RunResult(1, "", ""),
            RunResult(0, "src/foo.py\n", ""),
            RunResult(0, "", ""),
        ]
    )

    result = self_deploy(tmp_path, run_command=runner)

    assert result.ok is True
    assert result.pulled is True
    assert result.from_sha == "abc123"
    assert result.to_sha == "def456"
    assert len(calls) == 7
    assert calls[1][0] == ["git", "fetch", "origin", "main"]

    retries = query_events(state_path, kind="git_network_retry")
    assert len(retries) == 1
    assert retries[0]["payload"]["site"] == "self_deploy_fetch"
    assert retries[0]["payload"]["cwd"] == str(tmp_path)
    assert retries[0]["payload"]["attempts"] == 2
    assert retries[0]["payload"]["ok"] is True


def test_log_self_deploy_git_retry_site_and_cwd_distinguish_call_sites(
    tmp_path: Path,
) -> None:
    sibling = tmp_path / "ci-fleet"
    for command, site, cwd in (
        (["git", "fetch", "origin", "main"], "self_deploy_fetch", tmp_path),
        (["git", "pull", "--ff-only", "origin", "main"], "ci_fleet_sibling_pull", sibling),
    ):
        _log_self_deploy_git_retry(
            tmp_path,
            command,
            RetryOutcome(attempts=2, ok=True, error=None),
            site=site,
            cwd=cwd,
        )

    events = query_events(_self_deploy_state_path(tmp_path), kind="git_network_retry")
    assert [e["payload"]["site"] for e in events] == [
        "self_deploy_fetch",
        "ci_fleet_sibling_pull",
    ]
    assert [e["payload"]["cwd"] for e in events] == [str(tmp_path), str(sibling)]


def test_command_failure_message_falls_back_to_error_then_fallback() -> None:
    stderr_result = RunResult(1, "", "  stderr detail  ")
    assert _command_failure_message(["git", "pull"], stderr_result, "pull failed") == (
        "git pull: stderr detail"
    )

    error_only_result = RunResult(returncode=None, stdout="", stderr="", error="boom")
    assert _command_failure_message(["uv", "sync"], error_only_result, "sync failed") == (
        "uv sync: boom"
    )

    empty_result = RunResult(returncode=1, stdout="", stderr="")
    assert _command_failure_message(["git", "diff"], empty_result, "diff failed") == (
        "git diff: diff failed"
    )


def test_self_deploy_records_events_db_outcome_for_every_pass(
    tmp_path: Path, no_fleet_live_sessions: None
) -> None:
    state_path = _self_deploy_state_path(tmp_path)

    runner1, _ = _make_fake_runner(
        [
            RunResult(0, "abc123\n", ""),
            RunResult(0, "", ""),
            RunResult(0, "def456\n", ""),
            RunResult(1, "", ""),
            RunResult(0, "src/foo.py\n", ""),
            RunResult(0, "", ""),
        ]
    )
    self_deploy(tmp_path, run_command=runner1)

    runner2, _ = _make_fake_runner(
        [
            RunResult(0, "def456\n", ""),
            RunResult(0, "", ""),
            RunResult(0, "def456\n", ""),
        ]
    )
    self_deploy(tmp_path, run_command=runner2)

    runner3, _ = _make_fake_runner(
        [
            RunResult(0, "def456\n", ""),
            RunResult(
                returncode=1,
                stdout="",
                stderr="fatal: could not read from remote repository.",
                error="command exited 1",
            ),
        ]
    )
    self_deploy(tmp_path, run_command=runner3)

    succeeded = query_events(state_path, kind="self_deploy_succeeded")
    skipped = query_events(state_path, kind="self_deploy_skipped")
    failed = query_events(state_path, kind="self_deploy_failed")
    assert len(succeeded) == 1
    assert len(skipped) == 1
    assert len(failed) == 1
    assert failed[0]["level"] == "error"
    assert "could not read from remote" in failed[0]["payload"]["error"]

    errors = query_events(state_path, level="error")
    assert any(e["kind"] == "self_deploy_failed" for e in errors)


def test_self_deploy_preview_does_not_record_events_db(
    tmp_path: Path, no_fleet_live_sessions: None
) -> None:
    state_path = _self_deploy_state_path(tmp_path)
    runner, _ = _make_fake_runner(
        [
            RunResult(0, "abc123\n", ""),
            RunResult(0, "abc123\n", ""),
        ]
    )
    result = self_deploy(tmp_path, run_command=runner, dry_run=True)
    assert result.previewed is True
    assert query_events(state_path, kind="self_deploy_succeeded") == []
    assert query_events(state_path, kind="self_deploy_skipped") == []
    assert query_events(state_path, kind="self_deploy_failed") == []


def test_orchestrator_root_contains_pyproject_toml() -> None:
    root = orchestrator_root()
    assert (root / "pyproject.toml").is_file()
    assert (root / "src" / "charlie_work" / "supervise.py").is_file()

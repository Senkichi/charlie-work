from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from _supervise_fixtures import (
    _make_fake_runner,
    no_fleet_live_sessions as no_fleet_live_sessions,
)
from charlie_work.subprocess_runner import RunResult
from charlie_work.supervise import _pull_ci_fleet_sibling, self_deploy


@pytest.fixture
def captured_log_events(monkeypatch: Any) -> list[tuple[Path, str, dict[str, Any]]]:
    calls: list[tuple[Path, str, dict[str, Any]]] = []

    def _fake_log_event(
        state_path: Path, kind: str, payload: dict[str, Any], **_kwargs: Any
    ) -> None:
        calls.append((state_path, kind, payload))

    monkeypatch.setattr("charlie_work.supervise.log_event", _fake_log_event)
    return calls


def _fake_declared_root(monkeypatch: Any, sibling: Path | None) -> None:
    monkeypatch.setattr(
        "charlie_work.ci_fleet_anchor.declared_ci_fleet_sibling_root", lambda: sibling
    )


def test_pull_ci_fleet_sibling_happy_path(
    tmp_path: Path,
    monkeypatch: Any,
    captured_log_events: list[tuple[Path, str, dict[str, Any]]],
) -> None:
    sibling = tmp_path / "ci-fleet"
    _fake_declared_root(monkeypatch, sibling)

    runner, calls = _make_fake_runner(
        [
            RunResult(0, "main\n", ""),
            RunResult(0, "", ""),
            RunResult(0, "abc123\n", ""),
            RunResult(0, "", ""),
            RunResult(0, "def456\n", ""),
        ]
    )

    outcome = _pull_ci_fleet_sibling(tmp_path, run_command=runner, timeout=60)

    assert outcome is None
    assert len(captured_log_events) == 1
    _, kind, payload = captured_log_events[0]
    assert kind == "self_deploy_ci_fleet_pull"
    assert payload["ok"] is True
    assert payload["changed"] is True
    assert payload["from_sha"] == "abc123"
    assert payload["to_sha"] == "def456"
    assert payload["from_sha"] != payload["to_sha"]
    assert len(calls) == 5
    assert all(c[1] == sibling for c in calls)


def test_pull_ci_fleet_sibling_unchanged_pull(
    tmp_path: Path,
    monkeypatch: Any,
    captured_log_events: list[tuple[Path, str, dict[str, Any]]],
) -> None:
    sibling = tmp_path / "ci-fleet"
    _fake_declared_root(monkeypatch, sibling)

    runner, _ = _make_fake_runner(
        [
            RunResult(0, "main\n", ""),
            RunResult(0, "", ""),
            RunResult(0, "abc123\n", ""),
            RunResult(0, "Already up to date.\n", ""),
            RunResult(0, "abc123\n", ""),
        ]
    )

    _pull_ci_fleet_sibling(tmp_path, run_command=runner, timeout=60)

    _, kind, payload = captured_log_events[0]
    assert kind == "self_deploy_ci_fleet_pull"
    assert payload["ok"] is True
    assert payload["changed"] is False
    assert payload["from_sha"] == payload["to_sha"] == "abc123"


def test_pull_ci_fleet_sibling_skips_non_main_branch(
    tmp_path: Path,
    monkeypatch: Any,
    captured_log_events: list[tuple[Path, str, dict[str, Any]]],
) -> None:
    sibling = tmp_path / "ci-fleet"
    _fake_declared_root(monkeypatch, sibling)

    runner, calls = _make_fake_runner(
        [
            RunResult(0, "feature-branch\n", ""),
            RunResult(0, "", ""),
        ]
    )

    _pull_ci_fleet_sibling(tmp_path, run_command=runner, timeout=60)

    _, kind, payload = captured_log_events[0]
    assert kind == "self_deploy_ci_fleet_pull"
    assert payload["ok"] is False
    assert "feature-branch" in payload["skipped_reason"]
    assert all(c[0] != ["git", "pull", "--ff-only", "origin", "main"] for c in calls)
    assert len(calls) == 2


def test_pull_ci_fleet_sibling_skips_dirty_tree(
    tmp_path: Path,
    monkeypatch: Any,
    captured_log_events: list[tuple[Path, str, dict[str, Any]]],
) -> None:
    sibling = tmp_path / "ci-fleet"
    _fake_declared_root(monkeypatch, sibling)

    runner, calls = _make_fake_runner(
        [
            RunResult(0, "main\n", ""),
            RunResult(0, " M some_file.py\n", ""),
        ]
    )

    _pull_ci_fleet_sibling(tmp_path, run_command=runner, timeout=60)

    _, kind, payload = captured_log_events[0]
    assert kind == "self_deploy_ci_fleet_pull"
    assert payload["ok"] is False
    assert payload["skipped_reason"] == "sibling tree is dirty"
    assert all(c[0] != ["git", "pull", "--ff-only", "origin", "main"] for c in calls)
    assert len(calls) == 2


def test_pull_ci_fleet_sibling_skips_when_no_declared_root(
    tmp_path: Path,
    monkeypatch: Any,
    captured_log_events: list[tuple[Path, str, dict[str, Any]]],
) -> None:
    _fake_declared_root(monkeypatch, None)

    runner, calls = _make_fake_runner([])

    _pull_ci_fleet_sibling(tmp_path, run_command=runner, timeout=60)

    _, kind, payload = captured_log_events[0]
    assert kind == "self_deploy_ci_fleet_pull"
    assert payload["ok"] is False
    assert "no declared" in payload["skipped_reason"]
    assert calls == []


def test_pull_ci_fleet_sibling_pull_failure_is_non_fatal(
    tmp_path: Path,
    monkeypatch: Any,
    captured_log_events: list[tuple[Path, str, dict[str, Any]]],
) -> None:
    sibling = tmp_path / "ci-fleet"
    _fake_declared_root(monkeypatch, sibling)

    runner, _ = _make_fake_runner(
        [
            RunResult(0, "main\n", ""),
            RunResult(0, "", ""),
            RunResult(0, "abc123\n", ""),
            RunResult(1, "", "fatal: could not read from remote repository."),
            RunResult(0, "abc123\n", ""),
        ]
    )

    outcome = _pull_ci_fleet_sibling(tmp_path, run_command=runner, timeout=60)

    assert outcome is None
    assert len(captured_log_events) == 1
    _, kind, payload = captured_log_events[0]
    assert kind == "self_deploy_ci_fleet_pull"
    assert payload["ok"] is False
    assert payload.get("error")


def test_pull_ci_fleet_sibling_declared_root_raises_is_caught(
    tmp_path: Path,
    monkeypatch: Any,
    captured_log_events: list[tuple[Path, str, dict[str, Any]]],
) -> None:
    def _boom() -> Path | None:
        raise RuntimeError("boom")

    monkeypatch.setattr("charlie_work.ci_fleet_anchor.declared_ci_fleet_sibling_root", _boom)

    runner, calls = _make_fake_runner([])

    outcome = _pull_ci_fleet_sibling(tmp_path, run_command=runner, timeout=60)

    assert outcome is None
    _, kind, payload = captured_log_events[0]
    assert kind == "self_deploy_ci_fleet_pull"
    assert payload["ok"] is False
    assert "RuntimeError" in payload["error"]
    assert calls == []


def test_pull_ci_fleet_sibling_retries_transient_failure_then_succeeds(
    tmp_path: Path,
    monkeypatch: Any,
    captured_log_events: list[tuple[Path, str, dict[str, Any]]],
) -> None:
    import charlie_work.git_retry as git_retry_module

    monkeypatch.setattr(git_retry_module.time, "sleep", lambda _seconds: None)

    sibling = tmp_path / "ci-fleet"
    _fake_declared_root(monkeypatch, sibling)

    runner, calls = _make_fake_runner(
        [
            RunResult(0, "main\n", ""),
            RunResult(0, "", ""),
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
        ]
    )

    outcome = _pull_ci_fleet_sibling(tmp_path, run_command=runner, timeout=60)

    assert outcome is None
    assert len(calls) == 6
    kinds = [kind for _, kind, _ in captured_log_events]
    assert kinds.count("git_network_retry") == 1
    assert kinds.count("self_deploy_ci_fleet_pull") == 1
    retry_payload = next(p for _, k, p in captured_log_events if k == "git_network_retry")
    assert retry_payload["site"] == "ci_fleet_sibling_pull"
    assert retry_payload["cwd"] == str(sibling)
    assert retry_payload["attempts"] == 2
    assert retry_payload["ok"] is True
    outcome_payload = next(
        p for _, k, p in captured_log_events if k == "self_deploy_ci_fleet_pull"
    )
    assert outcome_payload["ok"] is True
    assert outcome_payload["changed"] is True


def test_self_deploy_does_not_pull_ci_fleet_sibling_by_default(
    tmp_path: Path, monkeypatch: Any, no_fleet_live_sessions: None
) -> None:
    def _fail_if_called(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("_pull_ci_fleet_sibling must not be called when pull_ci_fleet=False")

    monkeypatch.setattr("charlie_work.supervise._pull_ci_fleet_sibling", _fail_if_called)

    runner, _ = _make_fake_runner(
        [
            RunResult(0, "abc123\n", ""),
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
    assert result.changed is True

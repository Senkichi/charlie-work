"""A Sidecar write failure on a launch error path must not emit a second launch_failed."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from _devin_shell_fixtures import _fake_worktree

from charlie_work.adapter_launch import checkout as launch_checkout
from charlie_work import claude_code, devin_shell
from charlie_work.adapters import AdapterSettings, SessionRequest, dispatch_sessions
from charlie_work.config import OrchestratorConfig
from charlie_work.instrumentation import query_events
from charlie_work.paths import runtime_paths

_MISSING_BINARY = ("this-binary-does-not-exist-xyz-2246",)


def _launch_failed(repo_root: Path) -> list[dict[str, Any]]:
    paths = runtime_paths(repo_root, OrchestratorConfig().runtime.state_dir)
    return query_events(paths.state_file, kind="launch_failed")


def _locked_sidecar_write(*args: Any, **kwargs: Any) -> None:
    raise PermissionError(5, "Access is denied", "issue-31.json")


@pytest.mark.parametrize(
    ("adapter", "write_attr", "settings_kwargs"),
    [
        ("claude-code", "_write_json_atomic", {"claude_command": _MISSING_BINARY}),
        ("devin-shell", "_write_json", {"shell_command": _MISSING_BINARY}),
    ],
)
def test_spawn_failure_with_locked_sidecar_emits_launch_failed_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    adapter: str,
    write_attr: str,
    settings_kwargs: dict[str, Any],
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    prompt_path = tmp_path / "prompt.md"
    prompt_path.write_text("prompt", encoding="utf-8")
    monkeypatch.setattr(
        launch_checkout, "create_worktree", lambda *a, **k: _fake_worktree(tmp_path, "b")
    )
    monkeypatch.setattr(launch_checkout, "remove_worktree", lambda *a, **k: True)
    module = claude_code if adapter == "claude-code" else devin_shell
    monkeypatch.setattr(module, write_attr, _locked_sidecar_write)

    request = SessionRequest(
        issue_number=31,
        issue_title="Test",
        prompt_path=prompt_path,
        branch_name="agent/issue-31",
    )
    settings = AdapterSettings(adapter=adapter, **settings_kwargs)

    results = dispatch_sessions(
        repo_root, tmp_path / "manifest.json", tmp_path / "results.json", settings, [request]
    )

    assert results[0].ok is False
    assert results[0].error is not None and "launch failed:" not in results[0].error
    events = _launch_failed(repo_root)
    classes = [e["payload"]["error_class"] for e in events]
    assert len(events) == 1, f"expected exactly one launch_failed, got {classes}"
    assert classes == ["spawn"]

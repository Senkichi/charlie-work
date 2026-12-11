"""The issue 646 launch INFO line must name the Adapter that launched the Worker."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from _claude_adapter_fixtures import _install_fake_create_worktree, _install_fake_popen_worker

from charlie_work import claude_code


@pytest.mark.parametrize("adapter_kind", ["claude-code", "api", "opencode"])
def test_launch_info_line_names_the_adapter(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    adapter_kind: str,
) -> None:
    _install_fake_create_worktree(monkeypatch, tmp_path)
    _install_fake_popen_worker(monkeypatch)
    repo_root = tmp_path / "repo"
    repo_root.mkdir()

    with caplog.at_level(logging.INFO, logger="charlie_work.claude_code"):
        record = claude_code.launch_claude_worker(
            51,
            "agent/issue-51",
            "prompt",
            repo_root=repo_root,
            sessions_dir=tmp_path / "sessions",
            adapter_kind=adapter_kind,
        )

    assert record.error is None and record.pid == 4242
    lines = [
        r.getMessage()
        for r in caplog.records
        if r.name == "charlie_work.claude_code" and r.getMessage().startswith("worker launch:")
    ]
    assert len(lines) == 1, lines
    assert lines[0].startswith(f"worker launch: adapter={adapter_kind} issue=51 "), lines[0]

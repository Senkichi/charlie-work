from __future__ import annotations

import sys
import textwrap
from pathlib import Path

import pytest

from _adapter_launch_fixtures import _install_fake_create_worktree

from charlie_work.claude_code import ClaudeWorkerRecord, launch_claude_worker


def _fake_claude_script(tmp_path: Path, name: str = "fake_claude.py") -> tuple[str, ...]:
    script_path = tmp_path / name
    script_path.write_text(
        textwrap.dedent(
            """
            import sys

            sys.stdin.read()
            print("ok")
            """
        ),
        encoding="utf-8",
    )
    return (sys.executable, str(script_path))


def _launch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    command_template: tuple[str, ...],
    tee_stream_json: bool,
) -> ClaudeWorkerRecord:
    repo_root = tmp_path / "repo"
    repo_root.mkdir(exist_ok=True)
    sessions_dir = tmp_path / "sessions"
    _install_fake_create_worktree(monkeypatch, tmp_path)

    return launch_claude_worker(
        99,
        "agent/issue-99-fix",
        "Do the thing.",
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        command_template=command_template,
        tee_stream_json=tee_stream_json,
    )


def test_tee_stream_json_enabled_pairs_verbose_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    record = _launch(
        monkeypatch,
        tmp_path,
        command_template=_fake_claude_script(tmp_path),
        tee_stream_json=True,
    )

    assert record.ok, record.error
    assert "--output-format" in record.command
    assert "stream-json" in record.command
    assert "--verbose" in record.command


def test_tee_stream_json_disabled_injects_neither_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    record = _launch(
        monkeypatch,
        tmp_path,
        command_template=_fake_claude_script(tmp_path),
        tee_stream_json=False,
    )

    assert record.ok, record.error
    assert "--output-format" not in record.command
    assert "stream-json" not in record.command
    assert "--verbose" not in record.command


def test_tee_stream_json_does_not_duplicate_existing_verbose_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    base = _fake_claude_script(tmp_path)
    template_with_verbose = (*base, "--verbose")

    record = _launch(
        monkeypatch,
        tmp_path,
        command_template=template_with_verbose,
        tee_stream_json=True,
    )

    assert record.ok, record.error
    assert record.command.count("--verbose") == 1
    assert "--output-format" in record.command
    assert "stream-json" in record.command

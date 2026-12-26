from __future__ import annotations

import os
import shutil
import subprocess
import sys
from types import SimpleNamespace
from typing import Any

import pytest
from _run_captured_fakes import monkeypatch_run_captured, patch_run_captured

import charlie_work.orphan_sweep as _sweep
import charlie_work.posix_processes as posix_processes
from charlie_work.orphan_sweep import sweep_orphan_processes
from charlie_work.quiesce import ProcessInfo


def test_sweep_orphan_processes_posix_returns_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_listing = (
        (
            ProcessInfo(pid=10, ppid=1, name="python3", command_line="/usr/bin/python3 -m idle"),
            ProcessInfo(pid=11, ppid=1, name="sh", command_line="/bin/sh /other/worktree/run.sh"),
        ),
        None,
    )
    monkeypatch.setattr(posix_processes, "list_processes_ps", lambda: fake_listing)
    monkeypatch.setattr(_sweep, "os", SimpleNamespace(name="posix", getpid=lambda: 12345))
    assert sweep_orphan_processes("/some/worktree/path") == []


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only test")
def test_sweep_orphan_processes_windows_no_powershell() -> None:
    from unittest.mock import patch

    with patch("shutil.which", return_value=None):
        orphans = sweep_orphan_processes("/some/worktree/path")
        assert orphans == []


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only test")
def test_sweep_orphan_processes_windows_parsing() -> None:
    import json
    from unittest.mock import patch

    sample = [
        {
            "ProcessId": 1234,
            "Name": "python.exe",
            "CommandLine": "python worker.py /some/worktree/path",
        },
        {
            "ProcessId": 5678,
            "Name": "node.exe",
            "CommandLine": "node server.js /some/worktree/path",
        },
    ]
    with patch("subprocess.run") as mock_run, patch_run_captured(mock_run):
        mock_run.return_value.returncode = 0
        mock_run.return_value.stdout = json.dumps(sample)
        orphans = sweep_orphan_processes("/some/worktree/path")
        assert orphans == [
            {
                "pid": 1234,
                "name": "python.exe",
                "command_line": "python worker.py /some/worktree/path",
            },
            {
                "pid": 5678,
                "name": "node.exe",
                "command_line": "node server.js /some/worktree/path",
            },
        ]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only test")
def test_sweep_orphan_processes_windows_empty_output() -> None:
    from unittest.mock import patch

    with patch("subprocess.run") as mock_run, patch_run_captured(mock_run):
        mock_run.return_value.returncode = 0
        mock_run.return_value.stdout = ""
        orphans = sweep_orphan_processes("/some/worktree/path")
        assert orphans == []


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only test")
def test_sweep_orphan_processes_windows_subprocess_error() -> None:
    from unittest.mock import patch

    with patch("subprocess.run") as mock_run, patch_run_captured(mock_run):
        mock_run.side_effect = subprocess.TimeoutExpired("powershell", 10)
        orphans = sweep_orphan_processes("/some/worktree/path")
        assert orphans == []


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only test")
@pytest.mark.parametrize("exc_type", [PermissionError, OSError])
def test_sweep_orphan_processes_windows_oserror(exc_type: type[OSError]) -> None:
    from unittest.mock import patch

    with patch("subprocess.run") as mock_run, patch_run_captured(mock_run):
        mock_run.side_effect = exc_type("denied")
        orphans = sweep_orphan_processes("/some/worktree/path")
        assert orphans == []


@pytest.mark.parametrize(
    "worktree_path",
    [
        "",
        "   ",
        " \t\n ",
        "C:\\",
        "C:\\a",
        "a/b",
        "worktrees",
        "D:\\worktrees\\*",
        "D:\\worktrees\\a?b",
        'D:\\worktrees\\"x',
        "D:\\worktrees\\a[b]",
    ],
)
def test_sweep_orphan_processes_rejects_degenerate_needles(
    monkeypatch: pytest.MonkeyPatch, worktree_path: str
) -> None:
    import json

    monkeypatch.setattr(_sweep.os, "name", "nt")
    monkeypatch.setattr(shutil, "which", lambda _name: "powershell")

    run_calls: list[Any] = []

    def fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        run_calls.append(args)
        payload = json.dumps(
            [
                {
                    "ProcessId": os.getpid(),
                    "Name": "pytest.exe",
                    "CommandLine": f"pytest.exe {worktree_path}",
                }
            ]
        )
        return subprocess.CompletedProcess(args, 0, payload, "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch_run_captured(monkeypatch, fake_run)

    orphans = sweep_orphan_processes(worktree_path)

    assert run_calls == [], f"degenerate worktree_path {worktree_path!r} reached the CIM query"
    assert all(orphan["pid"] != os.getpid() for orphan in orphans)
    assert orphans == []

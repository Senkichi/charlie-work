from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys

import pytest

from charlie_work.process_chain import ProcRow
from charlie_work.quiesce import (
    ProcessInfo,
    assert_quiescent,
    list_processes,
    self_process_chain,
)

_SUPERVISE_PATTERN = r"fleet supervise"


def _proc(
    pid: int, ppid: int, name: str, command_line: str, created: float | None = None
) -> ProcessInfo:
    return ProcessInfo(pid=pid, ppid=ppid, name=name, command_line=command_line, created=created)


def _fake_completed(stdout: str, returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=["powershell"], returncode=returncode, stdout=stdout, stderr=""
    )


def _win32_listing_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(shutil, "which", lambda name: name)


def test_self_process_chain_rejects_recycled_parent() -> None:
    processes = [
        _proc(100, 1, "a.exe", "a", created=1_000.0),
        _proc(200, 100, "b.exe", "b", created=9_000.0),
        _proc(300, 200, "c.exe", "c", created=5_000.0),
    ]

    assert self_process_chain(300, processes) == frozenset({300})


def test_self_process_chain_returns_full_chain_with_consistent_stamps() -> None:
    processes = [
        _proc(100, 1, "a.exe", "a", created=1_000.0),
        _proc(200, 100, "b.exe", "b", created=3_000.0),
        _proc(300, 200, "c.exe", "c", created=5_000.0),
    ]

    assert self_process_chain(300, processes) == frozenset({300, 200, 100, 1})


def test_recycled_parent_stranger_still_matches_pattern() -> None:
    stranger = _proc(
        200,
        100,
        "charlie.exe",
        "charlie.exe fleet supervise --repo x",
        created=9_000.0,
    )
    processes = [
        _proc(100, 1, "a.exe", "a", created=1_000.0),
        stranger,
        _proc(300, 200, "python.exe", "python quiesce_cli.py", created=5_000.0),
    ]

    report = assert_quiescent(patterns=[_SUPERVISE_PATTERN], processes=processes, self_pid=300)

    assert report.ok is False
    assert report.matched == (stranger,)
    assert report.excluded_pids == frozenset({300})


def test_list_processes_populates_created_from_ppid_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _win32_listing_env(monkeypatch)
    sample = [
        {
            "ProcessId": 111,
            "ParentProcessId": 1,
            "Name": "a.exe",
            "CommandLine": "a.exe",
        },
        {
            "ProcessId": 222,
            "ParentProcessId": 111,
            "Name": "b.exe",
            "CommandLine": "b.exe",
        },
    ]
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _fake_completed(json.dumps(sample)))
    calls: list[int] = []

    def _chain_rows(pid: int, **_kwargs: object) -> dict[int, ProcRow]:
        calls.append(pid)
        return {111: ProcRow(1, created=1234.5)}

    monkeypatch.setattr("charlie_work.quiesce.win32_ancestor_rows", _chain_rows)

    processes, error = list_processes()

    assert error is None
    assert calls == [os.getpid()]
    assert [p.created for p in processes] == [1234.5, None]


def test_list_processes_created_overlay_failure_degrades_with_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _win32_listing_env(monkeypatch)
    sample = [{"ProcessId": 111, "ParentProcessId": 1, "Name": "a.exe", "CommandLine": "a"}]
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _fake_completed(json.dumps(sample)))
    monkeypatch.setattr("charlie_work.quiesce.win32_ancestor_rows", lambda _pid, **_k: {})

    with caplog.at_level(logging.WARNING, logger="charlie_work.quiesce"):
        processes, error = list_processes()

    assert error is None
    assert [p.created for p in processes] == [None]
    assert any("creation-time" in r.getMessage() for r in caplog.records)

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys

import pytest

from charlie_work.quiesce import (
    ProcessInfo,
    QuiesceReport,
    assert_quiescent,
    check_quiescence,
    list_processes,
    self_process_chain,
)
from charlie_work.subprocess_runner import no_console_window_kwargs

_SUPERVISE_PATTERN = r"fleet supervise"
_REVIEWER_PATTERN = r"devin --model \S+ -p --prompt-file"


def _proc(pid: int, ppid: int, name: str, command_line: str) -> ProcessInfo:
    return ProcessInfo(pid=pid, ppid=ppid, name=name, command_line=command_line)


def test_self_pid_excluded_even_when_its_own_command_line_matches_pattern() -> None:
    processes = [
        _proc(
            100, 1, "powershell.exe", "powershell -Command Get-CimInstance ... 'fleet supervise'"
        ),
    ]

    report = assert_quiescent(patterns=[_SUPERVISE_PATTERN], processes=processes, self_pid=100)

    assert report.ok is True
    assert report.matched == ()
    assert 100 in report.excluded_pids
    assert "quiescent" in report.summary


def test_ancestor_two_levels_up_is_excluded() -> None:
    processes = [
        _proc(100, 1, "cmd.exe", "cmd /c run-quiesce-check.bat -- fleet supervise"),
        _proc(200, 100, "powershell.exe", "powershell -File check.ps1"),
        _proc(300, 200, "python.exe", "python quiesce_cli.py"),
    ]

    chain = self_process_chain(300, processes)
    assert chain == frozenset({300, 200, 100, 1})

    report = assert_quiescent(patterns=[_SUPERVISE_PATTERN], processes=processes, self_pid=300)

    assert report.ok is True
    assert report.matched == ()
    assert report.excluded_pids == frozenset({100, 200, 300, 1})


def test_ide_devin_acp_process_is_not_reported() -> None:
    processes = [
        _proc(500, 1, "devin.exe", "devin.exe acp --agent-type summarizer"),
        _proc(501, 1, "devin.exe", "devin.exe acp"),
    ]

    report = assert_quiescent(patterns=[_REVIEWER_PATTERN], processes=processes, self_pid=9999)

    assert report.ok is True
    assert report.matched == ()


def test_fleet_reviewer_invocation_is_matched_by_command_line() -> None:
    reviewer = _proc(
        502,
        1,
        "devin.exe",
        r"devin --model glm-5.2 -p --prompt-file C:\repo\.var\cross-family-prompt.md",
    )
    processes = [
        _proc(500, 1, "devin.exe", "devin.exe acp --agent-type summarizer"),
        reviewer,
    ]

    report = assert_quiescent(patterns=[_REVIEWER_PATTERN], processes=processes, self_pid=9999)

    assert report.ok is False
    assert report.matched == (reviewer,)
    assert "502" in report.summary


def test_name_matching_pattern_is_not_reported_when_command_line_does_not() -> None:
    impostor = _proc(600, 1, "fleet supervise.exe", r"C:\tools\unrelated.exe --idle")

    report = assert_quiescent(patterns=[_SUPERVISE_PATTERN], processes=[impostor], self_pid=9999)

    assert report.ok is True
    assert report.matched == ()
    assert report.excluded_pids == frozenset({9999})


def test_full_process_lineage_is_reported_not_just_one_pid() -> None:
    trampoline = _proc(10, 1, "wscript.exe", r"wscript.exe C:\fleet\launch.vbs")
    launcher = _proc(20, 10, "charlie.exe", "charlie.exe fleet supervise --repo charlie-work")
    outer_py = _proc(
        30, 20, "python.exe", "python -m charlie_work fleet supervise --repo charlie-work"
    )
    inner_py = _proc(40, 30, "python.exe", "python -c fleet supervise worker loop")
    processes = [trampoline, launcher, outer_py, inner_py]

    report = assert_quiescent(patterns=[_SUPERVISE_PATTERN], processes=processes, self_pid=9999)

    assert report.ok is False
    assert set(report.matched) == {launcher, outer_py, inner_py}
    assert trampoline not in report.matched


def test_empty_process_list_is_quiescent() -> None:
    report = assert_quiescent(patterns=[_SUPERVISE_PATTERN], processes=[], self_pid=1234)

    assert report.ok is True
    assert report.matched == ()
    assert report.excluded_pids == frozenset({1234})


def test_cyclic_parent_chain_terminates() -> None:
    processes = [
        _proc(1, 2, "a.exe", "a"),
        _proc(2, 3, "b.exe", "b"),
        _proc(3, 1, "c.exe", "c"),
    ]

    chain = self_process_chain(1, processes)

    assert chain == frozenset({1, 2, 3})


def test_self_referential_parent_terminates() -> None:
    processes = [_proc(7, 7, "weird.exe", "weird")]

    chain = self_process_chain(7, processes)

    assert chain == frozenset({7})


def test_pattern_matching_nothing_is_quiescent() -> None:
    processes = [
        _proc(1, 0, "explorer.exe", "explorer.exe"),
        _proc(2, 1, "chrome.exe", "chrome.exe --type=renderer"),
    ]

    report = assert_quiescent(
        patterns=[r"nothing-should-match-this-xyz"], processes=processes, self_pid=999
    )

    assert report.ok is True
    assert report.matched == ()


def test_pattern_with_regex_metacharacters_matches_literally_and_does_not_raise() -> None:
    reviewer = _proc(
        42,
        1,
        "devin.exe",
        r"devin --model glm-5.2 -p --prompt-file C:\repo\prompt (cross-family).md",
    )
    processes = [reviewer]

    report = assert_quiescent(
        patterns=[r"glm-5.2 -p --prompt-file"], processes=processes, self_pid=999
    )

    assert report.ok is False
    assert report.matched == (reviewer,)
    assert report.invalid_patterns == ()


def test_invalid_regex_pattern_is_skipped_not_raised() -> None:
    reviewer = _proc(42, 1, "devin.exe", "devin --model glm-5.2 -p --prompt-file C:\\x.md")
    processes = [reviewer]

    report = assert_quiescent(
        patterns=[r"\Users", _REVIEWER_PATTERN], processes=processes, self_pid=999
    )

    assert report.ok is False
    assert report.matched == (reviewer,)
    assert report.invalid_patterns == (r"\Users",)
    assert "invalid pattern" in report.summary


def test_all_invalid_patterns_are_not_quiescent() -> None:
    live_process = _proc(42, 1, "charlie.exe", "charlie.exe fleet supervise --repo charlie-work")

    report = assert_quiescent(
        patterns=[r"\Users\operator\repos\charlie-work"],
        processes=[live_process],
        self_pid=999,
    )

    assert report.ok is False
    assert report.matched == ()
    assert report.invalid_patterns == (r"\Users\operator\repos\charlie-work",)
    assert "no usable pattern" in report.summary


def test_check_quiescence_all_invalid_patterns_are_not_quiescent() -> None:
    live_process = _proc(42, 1, "charlie.exe", "charlie.exe fleet supervise --repo charlie-work")

    def _fake_lister() -> tuple[list[ProcessInfo], str | None]:
        return [live_process], None

    report = check_quiescence(
        patterns=[r"\Users\operator\repos\charlie-work"], self_pid=999, lister=_fake_lister
    )

    assert report.ok is False


def test_some_invalid_patterns_refuse_even_when_valid_ones_find_nothing() -> None:
    processes = [
        _proc(1, 0, "explorer.exe", "explorer.exe"),
        _proc(2, 1, "chrome.exe", "chrome.exe --type=renderer"),
    ]

    report = assert_quiescent(
        patterns=[r"\Users\bad\path", _SUPERVISE_PATTERN],
        processes=processes,
        self_pid=999,
    )

    assert report.ok is False
    assert report.matched == ()
    assert report.invalid_patterns == (r"\Users\bad\path",)
    assert "invalid pattern" in report.summary
    assert "narrowed by invalid pattern" in report.summary


def test_qu_report_is_frozen_dataclass() -> None:
    report = QuiesceReport(ok=True, matched=(), excluded_pids=frozenset(), summary="x")

    with pytest.raises(AttributeError):
        report.ok = False  # type: ignore[misc]


def test_list_processes_non_windows_returns_empty_and_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")

    processes, error = list_processes()

    assert processes == ()
    assert error is not None
    assert "win32" in error


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only test")
def test_list_processes_windows_powershell_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("shutil.which", lambda _name: None)

    processes, error = list_processes()

    assert processes == ()
    assert error is not None
    assert "powershell" in error


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only test")
def test_list_processes_windows_parses_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    sample = [
        {
            "ProcessId": 111,
            "ParentProcessId": 1,
            "Name": "charlie.exe",
            "CommandLine": "charlie.exe fleet supervise",
        },
        {
            "ProcessId": 222,
            "ParentProcessId": 111,
            "Name": "python.exe",
            "CommandLine": "python -m charlie_work fleet supervise",
        },
    ]

    class _FakeResult:
        returncode = 0
        stdout = json.dumps(sample)
        stderr = ""

    monkeypatch.setattr("shutil.which", lambda _name: "C:\\Windows\\powershell.exe")
    monkeypatch.setattr("subprocess.run", lambda *a, **k: _FakeResult())
    monkeypatch.setattr("charlie_work.quiesce.win32_ancestor_rows", lambda _pid, **_k: {})

    processes, error = list_processes()

    assert error is None
    assert processes == (
        ProcessInfo(
            pid=111, ppid=1, name="charlie.exe", command_line="charlie.exe fleet supervise"
        ),
        ProcessInfo(
            pid=222,
            ppid=111,
            name="python.exe",
            command_line="python -m charlie_work fleet supervise",
        ),
    )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only test")
def test_list_processes_windows_subprocess_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise(*_a: object, **_k: object) -> None:
        raise subprocess.TimeoutExpired("powershell", 15)

    monkeypatch.setattr("shutil.which", lambda _name: "C:\\Windows\\powershell.exe")
    monkeypatch.setattr("subprocess.run", _raise)

    processes, error = list_processes()

    assert processes == ()
    assert error is not None
    assert "powershell invocation failed" in error


@pytest.fixture(scope="module")
def _real_process_snapshot() -> tuple[tuple[ProcessInfo, ...], str | None]:
    if sys.platform != "win32":
        pytest.skip("list_processes is win32-only")
    return list_processes()


def test_check_quiescence_fails_closed_on_lister_error() -> None:
    def _broken_lister() -> tuple[list[ProcessInfo], str | None]:
        return [], "simulated CIM query failure"

    report = check_quiescence(patterns=[_SUPERVISE_PATTERN], self_pid=1, lister=_broken_lister)

    assert report.ok is False
    assert "simulated CIM query failure" in report.summary


def test_check_quiescence_delegates_to_assert_quiescent_on_success() -> None:
    reviewer = _proc(50, 1, "devin.exe", "devin --model glm-5.2 -p --prompt-file x.md")

    def _fake_lister() -> tuple[list[ProcessInfo], str | None]:
        return [reviewer], None

    report = check_quiescence(patterns=[_REVIEWER_PATTERN], self_pid=999, lister=_fake_lister)

    assert report.ok is False
    assert report.matched == (reviewer,)


@pytest.mark.skipif(sys.platform != "win32", reason="list_processes is win32-only")
def test_list_processes_actually_runs_against_this_host(
    _real_process_snapshot: tuple[tuple[ProcessInfo, ...], str | None],
) -> None:
    processes, error = _real_process_snapshot

    assert error is None, f"real process listing failed: {error}"

    assert error is None, f"real process listing failed: {error}"
    assert processes, "process listing returned no processes"

    own = [p for p in processes if p.pid == os.getpid()]
    assert own, "the running interpreter did not appear in its own process snapshot"
    assert own[0].command_line, "own process reported an empty command line"
    assert own[0].created is not None, "own process carried no creation stamp"


def _fake_completed(stdout: str, returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=["powershell"], returncode=returncode, stdout=stdout, stderr=""
    )


def _win32_listing_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(shutil, "which", lambda name: name)
    monkeypatch.setattr("charlie_work.quiesce.win32_ancestor_rows", lambda _pid, **_k: {})


def test_list_processes_retries_once_on_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    _win32_listing_env(monkeypatch)
    calls: list[int] = []
    payload = json.dumps(
        [{"ProcessId": 1, "ParentProcessId": 0, "Name": "a.exe", "CommandLine": "a.exe"}]
    )

    def _flaky_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(1)
        if len(calls) == 1:
            raise subprocess.TimeoutExpired(cmd="powershell", timeout=60)
        return _fake_completed(payload)

    monkeypatch.setattr(subprocess, "run", _flaky_run)

    processes, error = list_processes()

    assert error is None
    assert [p.pid for p in processes] == [1]
    assert len(calls) == 2


def test_list_processes_fails_closed_after_repeated_timeouts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _win32_listing_env(monkeypatch)
    calls: list[int] = []

    def _always_timeout(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(1)
        raise subprocess.TimeoutExpired(cmd="powershell", timeout=60)

    monkeypatch.setattr(subprocess, "run", _always_timeout)

    processes, error = list_processes()

    assert processes == ()
    assert error is not None and "timed out" in error
    assert len(calls) == 2


def test_list_processes_does_not_retry_nonzero_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    _win32_listing_env(monkeypatch)
    calls: list[int] = []

    def _failing_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(1)
        return _fake_completed("", returncode=1)

    monkeypatch.setattr(subprocess, "run", _failing_run)

    processes, error = list_processes()

    assert processes == ()
    assert error is not None and "exited 1" in error
    assert len(calls) == 1


@pytest.mark.skipif(sys.platform != "win32", reason="list_processes is win32-only")
def test_check_quiescence_can_report_quiescent_against_the_real_lister() -> None:
    report = check_quiescence(patterns=[r"pattern-that-matches-no-command-line-\d{9}"])

    assert report.ok is True, f"expected quiescent, got: {report.summary}"
    assert report.matched == ()


def test_list_processes_pins_utf8_on_both_sides_of_the_pipe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _win32_listing_env(monkeypatch)
    captured: dict[str, object] = {}
    payload = json.dumps(
        [{"ProcessId": 1, "ParentProcessId": 0, "Name": "a.exe", "CommandLine": "a.exe"}]
    )

    def _capturing_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured["args"] = args
        captured.update(kwargs)
        return _fake_completed(payload)

    monkeypatch.setattr(subprocess, "run", _capturing_run)

    processes, error = list_processes()

    assert error is None
    assert [p.pid for p in processes] == [1]
    assert captured["encoding"] == "utf-8"
    assert captured["errors"] == "replace"
    command = " ".join(str(a) for a in captured["args"])  # type: ignore[union-attr]
    assert "[Console]::OutputEncoding" in command
    assert "UTF8" in command


@pytest.mark.skipif(sys.platform != "win32", reason="list_processes is win32-only")
def test_list_processes_survives_cp437_low_glyph_in_command_line() -> None:
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)", "\u2665"],
        **no_console_window_kwargs(),
    )
    try:
        processes, error = list_processes()
    finally:
        child.kill()
        child.wait()

    assert error is None, f"process listing failed: {error}"
    own = [p for p in processes if p.pid == child.pid]
    assert own, "spawned child did not appear in the process snapshot"
    assert "\u2665" in own[0].command_line

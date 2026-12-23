from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Any

import pytest

import charlie_work.orphan_sweep as _sweep
import charlie_work.process_chain as _pc
import charlie_work.process_utils as _pu
from charlie_work.process_utils import kill_orphan_pid, kill_process_tree
from charlie_work.subprocess_runner import RunResult


def _patch_self_chain(monkeypatch: pytest.MonkeyPatch, chain: frozenset[int]) -> None:
    monkeypatch.setattr(_pu, "_self_ancestor_pids", lambda: chain, raising=False)


def test_kill_process_tree_refuses_ancestor_pid(monkeypatch: pytest.MonkeyPatch) -> None:
    own_pid, ancestor_pid = 424242, 777
    monkeypatch.setattr(_pu.os, "getpid", lambda: own_pid)
    _patch_self_chain(monkeypatch, frozenset({own_pid, ancestor_pid, 1}))
    monkeypatch.setattr(_pu, "_enumerate_child_pids", lambda _pid: [])

    kill_attempts: list[Any] = []

    def fake_run_captured(command: Any, **kwargs: Any) -> RunResult:
        kill_attempts.append(command)
        return RunResult(returncode=0, stdout="", stderr="", error=None)

    monkeypatch.setattr(_pu, "run_captured", fake_run_captured)
    monkeypatch.setattr(_pu.os, "getpgid", lambda pid: 1000 + pid, raising=False)
    monkeypatch.setattr(
        _pu.os,
        "killpg",
        lambda pgid, sig: kill_attempts.append(("killpg", pgid, sig)),
        raising=False,
    )

    killed = kill_process_tree(ancestor_pid)

    assert killed == []
    assert kill_attempts == []


def test_kill_orphan_pid_refuses_ancestor_pid(monkeypatch: pytest.MonkeyPatch) -> None:
    own_pid, ancestor_pid = 424242, 777
    monkeypatch.setattr(_pu.os, "getpid", lambda: own_pid)
    _patch_self_chain(monkeypatch, frozenset({own_pid, ancestor_pid, 1}))

    kill_attempts: list[Any] = []
    monkeypatch.setattr(
        _pu,
        "run_captured",
        lambda command, **kwargs: (
            kill_attempts.append(command)
            or RunResult(returncode=0, stdout="", stderr="", error=None)
        ),
    )
    monkeypatch.setattr(
        _pu.os,
        "kill",
        lambda pid, sig: kill_attempts.append(("os.kill", pid, sig)),
        raising=False,
    )

    kill_orphan_pid(ancestor_pid)

    assert kill_attempts == []


def test_kill_orphan_pid_still_kills_unrelated_pid(monkeypatch: pytest.MonkeyPatch) -> None:
    own_pid, ancestor_pid, orphan_pid = 424242, 777, 31337
    monkeypatch.setattr(_pu.os, "getpid", lambda: own_pid)
    _patch_self_chain(monkeypatch, frozenset({own_pid, ancestor_pid, 1}))

    kill_attempts: list[Any] = []
    monkeypatch.setattr(
        _pu,
        "run_captured",
        lambda command, **kwargs: (
            kill_attempts.append(command)
            or RunResult(returncode=0, stdout="", stderr="", error=None)
        ),
    )
    monkeypatch.setattr(
        _pu.os,
        "kill",
        lambda pid, sig: kill_attempts.append(("os.kill", pid, sig)),
        raising=False,
    )

    kill_orphan_pid(orphan_pid)

    assert len(kill_attempts) == 1


def _self_chain_or_skip(helper: Any, parent_pid: int) -> None:
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if parent_pid in helper():
            return
        time.sleep(0.25)
    pytest.skip("ancestor snapshot cannot see this process's parent on this host")


def test_kill_orphan_pid_refuses_real_parent(monkeypatch: pytest.MonkeyPatch) -> None:
    helper = getattr(_pu, "_self_ancestor_pids", None)
    parent_pid = os.getppid()

    kill_attempts: list[Any] = []
    if os.name == "nt":
        monkeypatch.setattr(
            _pu,
            "run_captured",
            lambda command, **kwargs: (
                kill_attempts.append(command)
                or RunResult(returncode=0, stdout="", stderr="", error=None)
            ),
        )
    else:
        monkeypatch.setattr(
            _pu.os,
            "kill",
            lambda pid, sig: kill_attempts.append(("os.kill", pid, sig)),
            raising=False,
        )

    if helper is not None:
        _self_chain_or_skip(helper, parent_pid)

    for _ in range(5):
        kill_orphan_pid(parent_pid)
        if not kill_attempts:
            return
        kill_attempts.clear()
    pytest.fail(
        f"kill_orphan_pid reached the platform kill primitive for ancestor "
        f"{parent_pid}; the ancestor guard did not fire"
    )


@pytest.mark.skipif(os.name != "nt", reason="Windows-only: real ppid chain via psutil")
def test_kill_process_tree_refuses_real_parent(monkeypatch: pytest.MonkeyPatch) -> None:
    helper = getattr(_pu, "_self_ancestor_pids", None)
    parent_pid = os.getppid()

    kill_attempts: list[Any] = []
    monkeypatch.setattr(
        _pu,
        "run_captured",
        lambda command, **kwargs: (
            kill_attempts.append(command)
            or RunResult(returncode=0, stdout="", stderr="", error=None)
        ),
    )
    monkeypatch.setattr(_pu, "_enumerate_child_pids", lambda _pid: [])

    if helper is not None:
        _self_chain_or_skip(helper, parent_pid)

    for _ in range(5):
        killed = kill_process_tree(parent_pid)
        if not kill_attempts and killed == []:
            return
        kill_attempts.clear()
    pytest.fail(
        f"kill_process_tree reached taskkill for ancestor {parent_pid}; "
        "the ancestor guard did not fire"
    )


def test_self_ancestor_pids_walks_win32_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_sweep.os, "name", "nt")
    monkeypatch.setattr(
        _sweep,
        "_win32_ancestor_rows",
        lambda _pid, **_k: {
            300: _sweep._ProcRow(200),
            200: _sweep._ProcRow(100),
            100: _sweep._ProcRow(1),
            50: _sweep._ProcRow(1),
        },
    )
    monkeypatch.setattr(_sweep.os, "getpid", lambda: 300)

    assert _sweep._self_ancestor_pids() == frozenset({300, 200, 100, 1})


def test_self_ancestor_pids_never_enumerates_the_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_sweep.os, "name", "nt")
    iter_calls: list[Any] = []

    def spy_iter(attrs: Any = None) -> Any:
        iter_calls.append(attrs)
        return iter(())

    monkeypatch.setattr(_pc.psutil, "process_iter", spy_iter)

    result = _sweep._self_ancestor_pids()

    assert os.getpid() in result
    assert iter_calls == []


def test_self_ancestor_pids_scopes_gather_to_own_pid_and_hop_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_sweep.os, "name", "nt")
    calls: list[tuple[int, int]] = []

    def spy(pid: int, *, max_hops: int) -> dict[int, _sweep._ProcRow]:
        calls.append((pid, max_hops))
        return {pid: _sweep._ProcRow(1)}

    monkeypatch.setattr(_sweep, "_win32_ancestor_rows", spy)

    _sweep._self_ancestor_pids()

    assert calls == [(os.getpid(), _sweep._MAX_ANCESTOR_CHAIN_HOPS)]


def test_self_ancestor_pids_rejects_recycled_parent_pid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_sweep.os, "name", "nt")
    monkeypatch.setattr(
        _sweep,
        "_win32_ancestor_rows",
        lambda _pid, **_k: {
            300: _sweep._ProcRow(200, created=5_000),
            200: _sweep._ProcRow(100, created=9_000),
            100: _sweep._ProcRow(1, created=1_000),
        },
    )
    monkeypatch.setattr(_sweep.os, "getpid", lambda: 300)

    assert _sweep._self_ancestor_pids() == frozenset({300})


def test_self_ancestor_pids_keeps_older_parent_with_stamps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_sweep.os, "name", "nt")
    monkeypatch.setattr(
        _sweep,
        "_win32_ancestor_rows",
        lambda _pid, **_k: {
            300: _sweep._ProcRow(200, created=5_000),
            200: _sweep._ProcRow(100, created=3_000),
            100: _sweep._ProcRow(1, created=1_000),
        },
    )
    monkeypatch.setattr(_sweep.os, "getpid", lambda: 300)

    assert _sweep._self_ancestor_pids() == frozenset({300, 200, 100, 1})


def test_kill_process_tree_kills_pid_that_only_recycled_an_ancestor_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    own_pid, recycled_pid = 424242, 777
    monkeypatch.setattr(_sweep.os, "name", "nt")
    monkeypatch.setattr(_sweep.os, "getpid", lambda: own_pid)
    monkeypatch.setattr(
        _sweep,
        "_win32_ancestor_rows",
        lambda _pid, **_k: {
            own_pid: _sweep._ProcRow(recycled_pid, created=100),
            recycled_pid: _sweep._ProcRow(1, created=200),
        },
    )
    monkeypatch.setattr(_pu, "_enumerate_child_pids", lambda _pid: [])
    monkeypatch.setattr(_pu, "is_pid_alive", lambda _pid, *_a, **_k: False)

    commands: list[Any] = []

    def fake_run_captured(command: Any, **kwargs: Any) -> RunResult:
        commands.append(command)
        return RunResult(returncode=0, stdout="", stderr="", error=None)

    monkeypatch.setattr(_pu, "run_captured", fake_run_captured)
    monkeypatch.setattr(_pu.os, "name", "nt")

    killed = kill_process_tree(recycled_pid)

    assert killed == [recycled_pid]
    assert any("taskkill" in c for c in commands)


def test_kill_process_tree_refuses_older_ancestor_with_stamps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    own_pid, parent_pid, grandparent_pid = 424242, 777, 555
    monkeypatch.setattr(_sweep.os, "name", "nt")
    monkeypatch.setattr(_sweep.os, "getpid", lambda: own_pid)
    monkeypatch.setattr(
        _sweep,
        "_win32_ancestor_rows",
        lambda _pid, **_k: {
            own_pid: _sweep._ProcRow(parent_pid, created=200.0),
            parent_pid: _sweep._ProcRow(grandparent_pid, created=100.0),
            grandparent_pid: _sweep._ProcRow(1, created=50.0),
        },
    )
    monkeypatch.setattr(_pu, "_enumerate_child_pids", lambda _pid: [])
    monkeypatch.setattr(_pu, "is_pid_alive", lambda _pid, *_a, **_k: False)

    commands: list[Any] = []
    monkeypatch.setattr(
        _pu,
        "run_captured",
        lambda command, **kwargs: (
            commands.append(command) or RunResult(returncode=0, stdout="", stderr="", error=None)
        ),
    )
    monkeypatch.setattr(_pu.os, "name", "nt")

    assert kill_process_tree(parent_pid) == []
    assert kill_process_tree(grandparent_pid) == []
    assert commands == []


def test_self_ancestor_pids_terminates_on_cycle(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_sweep.os, "name", "nt")
    monkeypatch.setattr(
        _sweep,
        "_win32_ancestor_rows",
        lambda _pid, **_k: {5: _sweep._ProcRow(7), 7: _sweep._ProcRow(5)},
    )
    monkeypatch.setattr(_sweep.os, "getpid", lambda: 5)

    assert _sweep._self_ancestor_pids() == frozenset({5, 7})


def test_self_ancestor_pids_degrades_to_self_when_snapshot_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_sweep.os, "name", "nt")
    monkeypatch.setattr(_sweep, "_win32_ancestor_rows", lambda _pid, **_k: {})
    monkeypatch.setattr(_sweep.os, "getpid", lambda: 424242)

    assert _sweep._self_ancestor_pids() == frozenset({424242})


def test_posix_process_ppid_snapshot_parses_procfs(tmp_path: Path) -> None:
    rows = {100: 50, 200: 100, 50: 1}
    for pid, ppid in rows.items():
        proc_dir = tmp_path / str(pid)
        proc_dir.mkdir()
        comm = "we(rd)name" if pid == 200 else "python"
        (proc_dir / "stat").write_text(f"{pid} ({comm}) S {ppid} 1 2 3", encoding="utf-8")
    (tmp_path / "notapid").mkdir()

    assert _sweep._posix_process_ppid_snapshot(tmp_path) == {
        pid: _sweep._ProcRow(ppid) for pid, ppid in rows.items()
    }


def test_win32_process_ppid_snapshot_normalizes_single_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_pc, "_bulk_ppid_map", lambda: {7: 3, 8: 7})
    monkeypatch.setattr(
        _pc,
        "_bulk_create_time_map",
        lambda: {7: 99.5, 8: None, 4: 1.0},
    )

    assert _sweep._win32_process_ppid_snapshot() == {
        7: _sweep._ProcRow(3, 99.5),
        8: _sweep._ProcRow(7, None),
        4: _sweep._ProcRow(0, 1.0),
    }


def test_win32_process_ppid_snapshot_failure_returns_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom() -> Any:
        raise _pc.psutil.Error("substrate broken")

    monkeypatch.setattr(_pc, "_bulk_ppid_map", boom)
    assert _sweep._win32_process_ppid_snapshot() == {}


@pytest.mark.skipif(os.name != "nt", reason="Windows-only: real psutil snapshot")
def test_win32_process_ppid_snapshot_real_rows_carry_creation_times() -> None:
    snapshot = _sweep._win32_process_ppid_snapshot()
    row = snapshot.get(os.getpid())
    assert row is not None, "own pid missing from the real snapshot"
    assert row.created is not None, "creation time unavailable: recycle guard is inert"
    assert row.ppid == os.getppid(), "ppid table broken or zeroed: ancestor guard is unprotected"
    parent_row = snapshot.get(row.ppid)
    if parent_row is not None and parent_row.created is not None:
        assert parent_row.created <= row.created


@pytest.mark.parametrize("bad_pid", [0, -1])
def test_kill_orphan_pid_refuses_nonpositive_pid(
    monkeypatch: pytest.MonkeyPatch, bad_pid: int
) -> None:
    kill_attempts: list[Any] = []
    monkeypatch.setattr(
        _pu,
        "run_captured",
        lambda command, **kwargs: (
            kill_attempts.append(command)
            or RunResult(returncode=0, stdout="", stderr="", error=None)
        ),
    )
    monkeypatch.setattr(
        _pu.os,
        "kill",
        lambda pid, sig: kill_attempts.append(("os.kill", pid, sig)),
        raising=False,
    )

    kill_orphan_pid(bad_pid)

    assert kill_attempts == []


def test_kill_process_tree_ancestor_guard_precedes_fingerprint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    own_pid, ancestor_pid = 424242, 777
    fingerprint = 1_700_000_000.0
    monkeypatch.setattr(_pu.os, "getpid", lambda: own_pid)
    _patch_self_chain(monkeypatch, frozenset({own_pid, ancestor_pid, 1}))

    fingerprint_calls: list[int] = []
    monkeypatch.setattr(
        _pu,
        "get_process_start_time",
        lambda pid: fingerprint_calls.append(pid) or fingerprint,
    )
    monkeypatch.setattr(_pu, "_enumerate_child_pids", lambda _pid: [])

    kill_attempts: list[Any] = []
    monkeypatch.setattr(
        _pu,
        "run_captured",
        lambda command, **kwargs: (
            kill_attempts.append(command)
            or RunResult(returncode=0, stdout="", stderr="", error=None)
        ),
    )
    monkeypatch.setattr(_pu.os, "getpgid", lambda pid: 1000 + pid, raising=False)
    monkeypatch.setattr(
        _pu.os,
        "killpg",
        lambda pgid, sig: kill_attempts.append(("killpg", pgid, sig)),
        raising=False,
    )

    killed = kill_process_tree(ancestor_pid, expected_start_time=fingerprint)

    assert killed == []
    assert kill_attempts == []
    assert fingerprint_calls == []


def test_ancestor_refusal_logs_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    own_pid, ancestor_pid = 424242, 777
    monkeypatch.setattr(_pu.os, "getpid", lambda: own_pid)
    _patch_self_chain(monkeypatch, frozenset({own_pid, ancestor_pid, 1}))
    monkeypatch.setattr(_pu, "_enumerate_child_pids", lambda _pid: [])
    monkeypatch.setattr(
        _pu,
        "run_captured",
        lambda *a, **k: RunResult(returncode=0, stdout="", stderr="", error=None),
    )
    monkeypatch.setattr(_pu.os, "kill", lambda *a: None, raising=False)

    with caplog.at_level(logging.WARNING, logger="charlie_work.process_utils"):
        assert kill_process_tree(ancestor_pid) == []
        kill_orphan_pid(ancestor_pid)

    messages = [record.getMessage() for record in caplog.records]
    assert any("kill_process_tree" in m and str(ancestor_pid) in m for m in messages)
    assert any("kill_orphan_pid" in m and str(ancestor_pid) in m for m in messages)


@pytest.mark.parametrize("exc_type", [PermissionError, OSError])
def test_snapshot_spawn_oserror_degrades_without_raising(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    exc_type: type[OSError],
) -> None:
    monkeypatch.setattr(_sweep.os, "name", "nt")

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise exc_type("denied")

    monkeypatch.setattr(_pc, "_bulk_ppid_map", boom)

    assert _sweep._win32_process_ppid_snapshot() == {}

    monkeypatch.setattr(_sweep.os, "getpid", lambda: 555)
    with caplog.at_level(logging.WARNING, logger="charlie_work.orphan_sweep"):
        assert _sweep._self_ancestor_pids() == frozenset({555})
    assert any("self-pid" in r.getMessage() for r in caplog.records)

    kill_attempts: list[Any] = []
    monkeypatch.setattr(
        _pu,
        "run_captured",
        lambda command, **kwargs: (
            kill_attempts.append(command)
            or RunResult(returncode=0, stdout="", stderr="", error=None)
        ),
    )
    monkeypatch.setattr(
        _pu.os,
        "kill",
        lambda pid, sig: kill_attempts.append(("os.kill", pid, sig)),
        raising=False,
    )
    monkeypatch.setattr(_pu.os, "getpgid", lambda pid: 1000 + pid, raising=False)
    monkeypatch.setattr(
        _pu.os,
        "killpg",
        lambda pgid, sig: kill_attempts.append(("killpg", pgid, sig)),
        raising=False,
    )
    monkeypatch.setattr(_pu, "_enumerate_child_pids", lambda _pid: [])

    kill_orphan_pid(555)
    assert kill_attempts == []
    assert kill_process_tree(555) == []

    kill_orphan_pid(31337)
    killed = kill_process_tree(31337)

    assert len(kill_attempts) == 2
    assert 31337 in killed


def test_self_ancestor_pids_degrades_when_snapshot_raises(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(_sweep.os, "name", "nt")

    def boom(_pid: int, **_k: Any) -> dict[int, int]:
        raise PermissionError("cwd gone")

    monkeypatch.setattr(_sweep, "_win32_ancestor_rows", boom)
    monkeypatch.setattr(_sweep.os, "getpid", lambda: 555)

    with caplog.at_level(logging.WARNING, logger="charlie_work.orphan_sweep"):
        assert _sweep._self_ancestor_pids() == frozenset({555})
    assert any("self-pid" in r.getMessage() for r in caplog.records)


def test_kill_primitives_survive_ancestor_lookup_raise(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(_pu.os, "getpid", lambda: 555)

    def boom() -> frozenset[int]:
        raise OSError("snapshot substrate exploded")

    monkeypatch.setattr(_pu, "_self_ancestor_pids", boom, raising=False)

    kill_attempts: list[Any] = []
    monkeypatch.setattr(
        _pu,
        "run_captured",
        lambda command, **kwargs: (
            kill_attempts.append(command)
            or RunResult(returncode=0, stdout="", stderr="", error=None)
        ),
    )
    monkeypatch.setattr(
        _pu.os,
        "kill",
        lambda pid, sig: kill_attempts.append(("os.kill", pid, sig)),
        raising=False,
    )
    monkeypatch.setattr(_pu.os, "getpgid", lambda pid: 1000 + pid, raising=False)
    monkeypatch.setattr(
        _pu.os,
        "killpg",
        lambda pgid, sig: kill_attempts.append(("killpg", pgid, sig)),
        raising=False,
    )
    monkeypatch.setattr(_pu, "_enumerate_child_pids", lambda _pid: [])

    with caplog.at_level(logging.WARNING, logger="charlie_work.process_utils"):
        kill_orphan_pid(555)
        kill_orphan_pid(31337)
        killed_self = kill_process_tree(555)
        killed_other = kill_process_tree(31337)

    assert killed_self == []
    assert 31337 in killed_other
    assert len(kill_attempts) == 2
    assert any("degrades to self-pid" in r.getMessage() for r in caplog.records)

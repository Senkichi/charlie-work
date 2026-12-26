from __future__ import annotations

import pathlib
import sys
import time
from pathlib import Path

import pytest

from charlie_work import state as state_module

pytestmark = pytest.mark.skipif(
    sys.platform != "win32", reason="msvcrt byte-range locking is Windows-specific"
)


def test_state_lock_timeout_closes_handle(tmp_path: Path, monkeypatch) -> None:
    import msvcrt

    state_path = tmp_path / "state.json"
    lock_path = state_path.with_suffix(state_path.suffix + ".lock")
    lock_path.write_bytes(b"\x00")

    blocker = lock_path.open("r+b")
    msvcrt.locking(blocker.fileno(), msvcrt.LK_NBLCK, 1)

    opened: list = []
    orig_open = pathlib.Path.open

    def tracking_open(self, *args, **kwargs):
        handle = orig_open(self, *args, **kwargs)
        if self == lock_path:
            opened.append(handle)
        return handle

    monkeypatch.setattr(pathlib.Path, "open", tracking_open)
    monkeypatch.setattr(state_module, "_LOCK_TIMEOUT_SECONDS", 0.05)

    try:
        with pytest.raises(state_module.StateLockBusy):
            with state_module.state_lock(state_path):
                pass
    finally:
        msvcrt.locking(blocker.fileno(), msvcrt.LK_UNLCK, 1)
        blocker.close()

    assert len(opened) == 1, "state_lock should open exactly one handle on the lock file"
    assert opened[0].closed is True, "handle opened on the timeout path was never closed (leak)"


def test_state_lock_zero_byte_existing_file_acquires(tmp_path: Path, caplog) -> None:
    import logging

    state_path = tmp_path / "state.json"
    lock_path = state_path.with_suffix(state_path.suffix + ".lock")
    lock_path.write_bytes(b"")
    assert lock_path.stat().st_size == 0

    with caplog.at_level(logging.WARNING, logger=state_module.__name__):
        with state_module.state_lock(state_path):
            pass

    assert not any("Failed to acquire lock" in record.message for record in caplog.records), (
        "state_lock fell through to the timeout path instead of "
        "genuinely acquiring the 0-byte lock file on the first try"
    )
    assert lock_path.stat().st_size == 0, "lock acquisition should not pad the file"


def test_state_lock_timeout_immune_to_wall_clock_forward_jump(tmp_path: Path, monkeypatch) -> None:
    real_time = time.time
    calls = 0

    def jumping_wall_clock() -> float:
        nonlocal calls
        calls += 1
        offset = 0.0 if calls == 1 else 10 * state_module._LOCK_TIMEOUT_SECONDS
        return real_time() + offset

    monkeypatch.setattr(time, "time", jumping_wall_clock)

    with state_module.state_lock(tmp_path / "state.json"):
        pass


def test_state_lock_timeout_immune_to_wall_clock_backward_jump(
    tmp_path: Path, monkeypatch
) -> None:
    import msvcrt

    state_path = tmp_path / "state.json"
    lock_path = state_path.with_suffix(state_path.suffix + ".lock")
    lock_path.write_bytes(b"\x00")

    blocker = lock_path.open("r+b")
    msvcrt.locking(blocker.fileno(), msvcrt.LK_NBLCK, 1)

    real_time = time.time
    calls = 0

    def backward_jumping_clock() -> float:
        nonlocal calls
        calls += 1
        offset = 0.0 if calls == 1 else -1000.0
        return real_time() + offset

    monkeypatch.setattr(time, "time", backward_jumping_clock)
    monkeypatch.setattr(state_module, "_LOCK_TIMEOUT_SECONDS", 0.3)

    real_sleep = time.sleep
    sleeps = 0

    def bounded_sleep(seconds: float) -> None:
        nonlocal sleeps
        sleeps += 1
        if sleeps > 30:
            raise AssertionError("lock retry loop never timed out — is it using wall-clock time?")
        real_sleep(min(seconds, 0.02))

    monkeypatch.setattr(time, "sleep", bounded_sleep)

    try:
        with pytest.raises(state_module.StateLockBusy):
            with state_module.state_lock(state_path):
                pass
    finally:
        msvcrt.locking(blocker.fileno(), msvcrt.LK_UNLCK, 1)
        blocker.close()


def test_state_lock_timeout_uses_monotonic_on_posix_branch(tmp_path: Path, monkeypatch) -> None:
    import types

    flocked: list[int] = []
    fake_fcntl = types.SimpleNamespace(
        LOCK_EX=2,
        LOCK_NB=4,
        LOCK_UN=8,
        flock=lambda _fd, op: flocked.append(op),
    )
    monkeypatch.setitem(sys.modules, "fcntl", fake_fcntl)
    monkeypatch.setattr(state_module.sys, "platform", "linux")

    real_time = time.time
    calls = 0

    def jumping_wall_clock() -> float:
        nonlocal calls
        calls += 1
        offset = 0.0 if calls == 1 else 10 * state_module._LOCK_TIMEOUT_SECONDS
        return real_time() + offset

    monkeypatch.setattr(time, "time", jumping_wall_clock)

    with state_module.state_lock(tmp_path / "state.json"):
        pass

    assert flocked, "the POSIX branch never attempted the lock"

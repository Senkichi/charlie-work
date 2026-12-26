from __future__ import annotations

import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from _pipe_holder_fixtures import _PYTHON, _SLEEPER, _SPAWN_ORPHAN_ATTEMPTS, _spawn_orphan

pytestmark = pytest.mark.skipif(
    sys.platform != "win32",
    reason="orphans are only parentless on Windows; POSIX reparents them to a live init",
)


@pytest.fixture
def orphans() -> Iterator[list[psutil.Process]]:
    procs: list[psutil.Process] = []
    yield procs
    for proc in procs:
        try:
            proc.kill()
        except psutil.Error:
            pass


_FAKE_ORPHAN_PID = 4_000_003
_FAKE_LAUNCHER_PID = 4_000_004
_FAKE_ORPHAN_CREATED = 1000.0


class _FakeOrphan:
    def is_running(self) -> bool:
        return True

    def cmdline(self) -> list[str]:
        return [_PYTHON, "-c", _SLEEPER]

    def parent(self) -> object | None:
        try:
            holder = psutil.Process(_FAKE_LAUNCHER_PID)
        except psutil.NoSuchProcess:
            return None
        if holder.create_time() > _FAKE_ORPHAN_CREATED:
            return None
        return holder

    def kill(self) -> None:
        pass


class _LingeringLauncherRow:
    def __init__(self) -> None:
        self._created = _FAKE_ORPHAN_CREATED - 100

    def create_time(self) -> float:
        return self._created

    def status(self) -> str:
        raise psutil.NoSuchProcess(_FAKE_LAUNCHER_PID)


def _canned_run(*args: object, **kwargs: object) -> SimpleNamespace:
    return SimpleNamespace(stdout=f"{_FAKE_ORPHAN_PID}\n")


def test_the_orphan_control_waits_out_a_temporarily_readable_dead_parent_row(
    monkeypatch: pytest.MonkeyPatch, orphans: list[psutil.Process]
) -> None:
    real_process = psutil.Process
    seen: list[int] = []
    built: list[object] = []

    def process(pid: int) -> psutil.Process:
        if pid == _FAKE_ORPHAN_PID:
            fake = _FakeOrphan()
            built.append(fake)
            return fake  # type: ignore[return-value]
        if pid == _FAKE_LAUNCHER_PID:
            seen.append(pid)
            if len(seen) <= 2:
                return _LingeringLauncherRow()  # type: ignore[return-value]
            raise psutil.NoSuchProcess(_FAKE_LAUNCHER_PID)
        return real_process(pid)

    monkeypatch.setattr(psutil, "Process", process)
    monkeypatch.setattr(subprocess, "run", _canned_run)

    orphan = _spawn_orphan(orphans, Path("."))
    assert built == [orphan], "the control returned the settled orphan"
    assert len(seen) == 3, "the settle-wait polled through the lingering row to its drop"


def test_the_orphan_control_fails_when_a_dead_parent_row_never_drops(
    monkeypatch: pytest.MonkeyPatch, orphans: list[psutil.Process]
) -> None:
    real_process = psutil.Process
    seen: list[int] = []

    def process(pid: int) -> psutil.Process:
        if pid == _FAKE_ORPHAN_PID:
            return _FakeOrphan()  # type: ignore[return-value]
        if pid == _FAKE_LAUNCHER_PID:
            seen.append(pid)
            return _LingeringLauncherRow()  # type: ignore[return-value]
        return real_process(pid)

    monkeypatch.setattr(psutil, "Process", process)
    monkeypatch.setattr(subprocess, "run", _canned_run)

    with pytest.raises(AssertionError, match="the orphan's parent must be gone"):
        _spawn_orphan(orphans, Path("."))

    assert len(seen) >= 2 * _SPAWN_ORPHAN_ATTEMPTS, (
        "each attempt must poll the parent link, not read it once"
    )

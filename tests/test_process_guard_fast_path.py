"""Tests for the leak guard's Job Object fast path (HS-CW-2).

Each deliberately leaked sleeper is killed inside the test body (by the guard
under test, or by the test itself), so the autouse guard in ``conftest.py``
observes a clean teardown.
"""

from __future__ import annotations

import subprocess
import sys
from types import SimpleNamespace

import psutil
import pytest

import _process_guard
from _process_guard import (
    _THIS_PID,
    FAST_GUARDS_ENV,
    descendant_snapshot,
    job_member_snapshot,
    job_process_ids,
    leak_guard,
    reap_pid,
)

_BASE_EXECUTABLE = getattr(sys, "_base_executable", sys.executable)


class _ConstantCreateTimeProcess:
    """A test's ``psutil.Process`` fake (issue #2918): a constant ``create_time``
    and nothing else -- no ``children``, ``status`` or ``cmdline``."""

    def __init__(self, pid: int | None = None) -> None:
        self.pid = pid

    def create_time(self) -> float:
        return 1_760_000_000.25


def _spawn_sleeper(seconds: int = 60) -> subprocess.Popen:
    # The base interpreter, not the venv launcher: one fully materialized child.
    return subprocess.Popen(
        [_BASE_EXECUTABLE, "-c", f"import time; time.sleep({seconds})"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def test_job_process_ids_lists_this_process_and_a_new_child() -> None:
    if job_process_ids() is None:
        pytest.skip("no kill-on-close job in this process (off Windows, or nesting refused)")
    proc = _spawn_sleeper()
    try:
        ids = job_process_ids()
        assert ids is not None
        assert _THIS_PID in ids
        assert proc.pid in ids
    finally:
        proc.kill()
        proc.wait(timeout=10)


def test_job_process_ids_is_none_without_a_job(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_process_guard, "_job_handle", None)
    assert job_process_ids() is None


def test_fast_guards_switch_is_read_per_call(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(FAST_GUARDS_ENV, "off")
    assert _process_guard.fast_guards_enabled() is False
    monkeypatch.setenv(FAST_GUARDS_ENV, "on")
    assert _process_guard.fast_guards_enabled() is True


@pytest.mark.parametrize("switch", ["on", "off"])
def test_leak_guard_fails_a_leaked_child_naming_its_pid(
    monkeypatch: pytest.MonkeyPatch, switch: str
) -> None:
    """Positive control, on both paths: a real leak fails with the pid in the message."""
    monkeypatch.setenv(FAST_GUARDS_ENV, switch)
    spawned: list[subprocess.Popen] = []
    with pytest.raises(
        pytest.fail.Exception, match=r"test left live child process\(es\) behind:\n  pid=\d+"
    ) as excinfo:
        with leak_guard(grace=0.2):
            spawned.append(_spawn_sleeper())
    [proc] = spawned
    assert f"pid={proc.pid} " in str(excinfo.value)
    proc.wait(timeout=10)  # the guard killed it; reap the Popen handle


def test_unchanged_job_skips_the_psutil_walk(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(FAST_GUARDS_ENV, raising=False)
    calls: list[str] = []
    monkeypatch.setattr(_process_guard, "job_member_snapshot", lambda: {4242: 1.0})
    monkeypatch.setattr(_process_guard, "descendant_snapshot", lambda: calls.append("walk") or {})
    monkeypatch.setattr(
        _process_guard,
        "reap_leaked_descendants",
        lambda before, grace: calls.append("reap") or [],
    )
    with leak_guard():
        pass
    assert calls == []


def test_kill_switch_takes_the_psutil_walk(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(FAST_GUARDS_ENV, "off")
    calls: list[str] = []
    reaped: list[dict[int, float]] = []
    monkeypatch.setattr(_process_guard, "job_member_snapshot", lambda: calls.append("job") or {})
    monkeypatch.setattr(
        _process_guard, "descendant_snapshot", lambda: calls.append("walk") or {7: 1.0}
    )
    monkeypatch.setattr(
        _process_guard,
        "reap_leaked_descendants",
        lambda before, grace: reaped.append(before) or [],
    )
    with leak_guard():
        pass
    assert calls == ["walk"]
    assert reaped == [{7: 1.0}]


def test_changed_job_reaps_against_pre_job_and_setup_members(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(FAST_GUARDS_ENV, raising=False)
    # Third value: the autouse guard's own teardown also sees this patched function
    # (monkeypatch outlives it), so the iterator must not run dry.
    snapshots = iter([{100: 1.0}, {100: 1.0, 200: 2.0}, {100: 1.0, 200: 2.0}])
    reaped: list[dict[int, float]] = []
    monkeypatch.setattr(_process_guard, "job_member_snapshot", lambda: next(snapshots))
    monkeypatch.setattr(_process_guard, "_pre_job_descendants", {7: 0.5})
    monkeypatch.setattr(
        _process_guard,
        "descendant_snapshot",
        lambda: pytest.fail("the fast path must not walk psutil at setup"),
    )
    monkeypatch.setattr(
        _process_guard,
        "reap_leaked_descendants",
        lambda before, grace: reaped.append(before) or [],
    )
    with leak_guard():
        pass
    assert reaped == [{7: 0.5, 100: 1.0}]


def test_no_job_falls_back_to_the_psutil_walk(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(FAST_GUARDS_ENV, raising=False)
    reaped: list[dict[int, float]] = []
    monkeypatch.setattr(_process_guard, "job_member_snapshot", lambda: None)
    monkeypatch.setattr(_process_guard, "descendant_snapshot", lambda: {9: 3.0})
    monkeypatch.setattr(
        _process_guard,
        "reap_leaked_descendants",
        lambda before, grace: reaped.append(before) or [],
    )
    with leak_guard():
        pass
    assert reaped == [{9: 3.0}]


@pytest.mark.parametrize("switch", ["on", "off"])
def test_leak_guard_exits_cleanly_under_a_patched_psutil_process(
    monkeypatch: pytest.MonkeyPatch, switch: str
) -> None:
    """Issue #2918: a fake ``psutil.Process`` still installed at guard exit must
    not crash the guard when another real child was alive at setup and exit.

    The sleeper is created before the guard and outlives it, so nothing leaked;
    the fake's constant ``create_time`` is what used to make it look new.
    """
    monkeypatch.setenv(FAST_GUARDS_ENV, switch)
    bystander = _spawn_sleeper()
    try:
        with pytest.MonkeyPatch.context() as patch:
            with leak_guard(grace=0.2):
                patch.setattr(psutil, "Process", _ConstantCreateTimeProcess)
            # The guard borrowed the real class for its own reads and put the
            # test's fake back: this test's patch is not the guard's to undo.
            assert psutil.Process is _ConstantCreateTimeProcess
    finally:
        bystander.kill()
        bystander.wait(timeout=10)


@pytest.mark.parametrize("switch", ["on", "off"])
def test_leak_guard_still_reports_a_leak_under_a_patched_psutil_process(
    monkeypatch: pytest.MonkeyPatch, switch: str
) -> None:
    """Same patch, a child that really leaks: reported by pid and command line."""
    monkeypatch.setenv(FAST_GUARDS_ENV, switch)
    spawned: list[subprocess.Popen] = []
    try:
        with pytest.MonkeyPatch.context() as patch:
            with pytest.raises(
                pytest.fail.Exception,
                match=r"test left live child process\(es\) behind:\n  pid=\d+",
            ) as excinfo:
                with leak_guard(grace=0.2):
                    patch.setattr(psutil, "Process", _ConstantCreateTimeProcess)
                    spawned.append(_spawn_sleeper())
            assert psutil.Process is _ConstantCreateTimeProcess
    finally:
        for proc in spawned:
            proc.kill()
            proc.wait(timeout=10)
    [proc] = spawned
    report = str(excinfo.value)
    assert f"pid={proc.pid} cmdline=" in report
    # The command line is read off a real process, never off the fake.
    assert "time.sleep" in report


def test_reap_pid_kills_a_real_child_under_a_patched_psutil_process() -> None:
    """Issue #2918: ``reap_pid`` is the guard call that runs while a test's fake
    is still installed -- conftest's teardown offers it every launched worker pid.

    Its descendant check goes through ``Process.children``, which builds
    ``Process`` objects from whatever class psutil's module holds; under the fake
    that raises, and the child would outlive the test. It must be killed, and the
    test's own patch must still be the installed class afterwards.
    """
    child = _spawn_sleeper()
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(psutil, "Process", _ConstantCreateTimeProcess)
            reap_pid(child.pid)
            assert psutil.Process is _ConstantCreateTimeProcess
        try:
            child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pytest.fail("reap_pid left the real child running under a patched psutil.Process")
        assert child.returncode is not None
    finally:
        child.kill()
        child.wait(timeout=10)


def test_descendant_snapshot_reads_real_create_times_under_a_patched_psutil_process() -> None:
    """Issue #2918: the setup snapshot must hold a live child's *real* start time.

    The fake's constant is what a leak check run later under the real class
    would compare against; a snapshot taken under the fake either raises or
    records that constant, and the bystander then looks like a fresh leak.
    """
    constant = _ConstantCreateTimeProcess().create_time()
    child = _spawn_sleeper()
    try:
        real_create_time = _process_guard._REAL_PROCESS(child.pid).create_time()
        assert real_create_time != constant, "positive control: real and fake times differ"
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(psutil, "Process", _ConstantCreateTimeProcess)
            snapshot = descendant_snapshot()
            assert psutil.Process is _ConstantCreateTimeProcess
        assert snapshot.get(child.pid) == real_create_time
        assert constant not in snapshot.values()
    finally:
        child.kill()
        child.wait(timeout=10)


def test_real_process_scope_restores_the_tests_fake_when_the_body_raises() -> None:
    """Every exit of the scope puts the test's own ``psutil.Process`` back."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(psutil, "Process", _ConstantCreateTimeProcess)
        with pytest.raises(RuntimeError, match="boom"):
            with _process_guard._real_process_class():
                assert psutil.Process is _process_guard._REAL_PROCESS
                raise RuntimeError("boom")
        assert psutil.Process is _ConstantCreateTimeProcess


def test_real_process_scope_leaves_an_unpatched_psutil_alone() -> None:
    real = psutil.Process
    assert real is _process_guard._REAL_PROCESS, "positive control: nothing patched it"
    with _process_guard._real_process_class():
        assert psutil.Process is real
    assert psutil.Process is real


@pytest.mark.parametrize("switch", ["on", "off"])
@pytest.mark.parametrize(
    "stand_in",
    [SimpleNamespace(), SimpleNamespace(cext=SimpleNamespace()), None],
    ids=["namespace", "namespace_with_cext", "none"],
)
def test_leak_guard_exits_cleanly_under_a_patched_psplatform(
    monkeypatch: pytest.MonkeyPatch, switch: str, stand_in: object
) -> None:
    """Issue #3228: a ``psutil._psplatform`` stand-in still installed at guard
    exit must not crash the guard's own psutil reads.

    ``Process.__init__`` reads ``_psplatform.cext.check_pid_range`` at call
    time; under a stand-in that is ``AttributeError``, which the
    ``except psutil.Error`` around the job-member read does not catch. The
    bystander keeps a second member in the job — and a live descendant for
    the walk — so the teardown must read psutil at all.
    """
    monkeypatch.setenv(FAST_GUARDS_ENV, switch)
    bystander = _spawn_sleeper()
    try:
        with pytest.MonkeyPatch.context() as patch:
            with leak_guard(grace=0.2):
                patch.setattr(psutil, "_psplatform", stand_in, raising=False)
            # The guard borrowed the real platform module for its own reads
            # and put the test's stand-in back.
            assert psutil._psplatform is stand_in
    finally:
        bystander.kill()
        bystander.wait(timeout=10)


@pytest.mark.parametrize("switch", ["on", "off"])
def test_leak_guard_exits_cleanly_with_psplatform_deleted(
    monkeypatch: pytest.MonkeyPatch, switch: str
) -> None:
    """Same hole through ``delattr``: the guard pins the real module for its
    own reads and restores the absence afterwards."""
    monkeypatch.setenv(FAST_GUARDS_ENV, switch)
    bystander = _spawn_sleeper()
    try:
        with pytest.MonkeyPatch.context() as patch:
            with leak_guard(grace=0.2):
                patch.delattr(psutil, "_psplatform", raising=False)
            assert not hasattr(psutil, "_psplatform")
    finally:
        bystander.kill()
        bystander.wait(timeout=10)


def test_job_member_snapshot_reads_real_create_times_under_a_patched_psplatform(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue #3228, deterministic leg: force the job's member list to name a
    live sibling so ``job_member_snapshot`` constructs a real ``Process``
    while a stand-in platform module is installed."""
    child = _spawn_sleeper()
    try:
        real_create_time = _process_guard._REAL_PROCESS(child.pid).create_time()
        fake_platform = SimpleNamespace()
        monkeypatch.setattr(
            _process_guard,
            "job_process_ids",
            lambda: frozenset({_THIS_PID, child.pid}),
        )
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(psutil, "_psplatform", fake_platform, raising=False)
            assert job_member_snapshot() == {child.pid: real_create_time}
            assert psutil._psplatform is fake_platform
    finally:
        child.kill()
        child.wait(timeout=10)


def test_real_psplatform_scope_restores_the_tests_fake_when_the_body_raises() -> None:
    """Every exit of the scope puts the test's own ``_psplatform`` back."""
    fake_platform = SimpleNamespace()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(psutil, "_psplatform", fake_platform, raising=False)
        with pytest.raises(RuntimeError, match="boom"):
            with _process_guard._real_psplatform():
                assert psutil._psplatform is _process_guard._REAL_PSPLATFORM
                raise RuntimeError("boom")
        assert psutil._psplatform is fake_platform


def test_real_psplatform_scope_restores_a_deleted_psplatform() -> None:
    """A ``delattr`` stand-in: the scope installs the real module inside and
    re-deletes it on exit, rather than leaving a module the test removed."""
    with pytest.MonkeyPatch.context() as patch:
        patch.delattr(psutil, "_psplatform", raising=False)
        with _process_guard._real_psplatform():
            assert psutil._psplatform is _process_guard._REAL_PSPLATFORM
        assert not hasattr(psutil, "_psplatform")
    assert psutil._psplatform is _process_guard._REAL_PSPLATFORM


def test_real_psplatform_scope_leaves_an_unpatched_psutil_alone() -> None:
    assert psutil._psplatform is _process_guard._REAL_PSPLATFORM, (
        "positive control: nothing patched it"
    )
    with _process_guard._real_psplatform():
        assert psutil._psplatform is _process_guard._REAL_PSPLATFORM

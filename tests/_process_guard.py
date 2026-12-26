"""Test-session process containment for the launch-path suite (issue #1851).

Tests that exercise the non-blocking worker launch paths spawn real child
processes — venv ``python.exe`` stand-ins, ``python -c ...`` stubs, fake
``claude`` scripts — and the launch functions return immediately by design
(CLAUDE.md: "Adapters must not block on worker completion"), so nothing ever
waited on them. When a worker's test run was stopped mid-run, every in-flight
child was orphaned, and on Windows the orphaned venv launchers busy-spun for
hours until killed by PID.

This module supplies the machinery ``tests/conftest.py`` wires in:

* ``enter_kill_on_close_job`` — the structural fix. On Windows it places the
  running pytest process in a Job Object with
  ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` so every descendant — present and
  future, at any depth — dies with pytest however it exits. Off Windows, and
  when the process is already inside a job that forbids nesting, it is a
  no-op that only logs.
* Leak detection and reaping — ``descendant_snapshot`` /
  ``reap_leaked_descendants`` power the autouse teardown guard that fails a
  test leaving a live child behind; ``reap_pid`` / ``wrap_launchers`` let the
  suite wait on or kill the pid each returned launch record carries.
"""

from __future__ import annotations

import contextlib
import functools
import logging
import os
import sys
import time
from collections.abc import Callable, Iterator
from typing import Any, ParamSpec, TypeVar

import psutil
import pytest

_P = ParamSpec("_P")
_R = TypeVar("_R")

logger = logging.getLogger(__name__)

# Bound for how long teardown waits for a just-launched child to exit on its
# own before declaring it leaked. Fake worker scripts finish in well under a
# second; the grace exists so a fast child mid-exit at teardown time is not
# misreported as a leak. Only genuinely stuck children pay the full wait.
LEAK_GRACE_S = 5.0

_POLL_INTERVAL_S = 0.05

# Kept so the Job Object handle is never closed early: KILL_ON_JOB_CLOSE fires
# when the LAST handle to the job closes — intended to be process exit, when
# the kernel closes it for us.
_job_handle: int | None = None

# Captured at import: tests may monkeypatch ``os.getpid`` mid-test (the
# self-exemption tests do), and ``psutil.Process()`` with no argument resolves
# the current pid through it — so it must never be consulted at fixture time.
_THIS_PID = os.getpid()

# Captured at import for the same reason: a test may replace ``psutil.Process``
# on the shared module with a fake (a constant ``create_time``, no ``children``),
# and the guard's own teardown then runs under that fake (issue #2918).
_REAL_PROCESS = psutil.Process

# Captured at import for the same reason again: a test may replace
# ``psutil._psplatform`` wholesale (a ``SimpleNamespace``, ``None``, or a
# ``delattr``), and ``Process.__init__`` reads it at call time —
# ``_psplatform.cext.check_pid_range`` — so constructing even a real
# ``_REAL_PROCESS`` under the stand-in raises ``AttributeError``, which the
# guard's ``except psutil.Error`` does not catch (issue #3228).
_REAL_PSPLATFORM = psutil._psplatform

# Sentinel for "``psutil._psplatform`` was absent", so the restore leg can put
# the absence back — a deleted attribute is undone by ``delattr``, not by
# installing the sentinel.
_PSPLATFORM_ABSENT = object()


@contextlib.contextmanager
def _real_process_class() -> Iterator[None]:
    """Hold the real ``psutil.Process`` on the module for the enclosed calls.

    Constructing from ``_REAL_PROCESS`` is not enough: psutil resolves
    ``Process`` through its own module globals, so a real instance's
    ``children()``, ``kill()`` and ``is_running()`` build a ``Process`` of
    whatever class is installed -- ``children`` -> ``_raise_if_pid_reused`` ->
    ``is_running`` -> ``self != Process(self.pid)``. Under a fake that either
    raises inside psutil or hands back fake children, which the guard would
    then misreport or crash on. So the guard reads under the real class and puts
    the test's own back afterwards (the finally covers a raising body). When
    the real class is already installed -- every test but the ones that patch
    it -- nothing is touched.

    Held per psutil operation, never across the grace-period sleeps, so the
    window in which the test's fake is absent is a few milliseconds.
    """
    installed = psutil.Process
    if installed is _REAL_PROCESS:
        yield
        return
    setattr(psutil, "Process", _REAL_PROCESS)
    try:
        yield
    finally:
        setattr(psutil, "Process", installed)


@contextlib.contextmanager
def _real_psplatform() -> Iterator[None]:
    """Hold the real ``psutil._psplatform`` on the module for the enclosed calls.

    Pinning the class alone is not enough: ``Process.__init__`` resolves the
    platform module through ``psutil._psplatform`` at call time —
    ``_psplatform.cext.check_pid_range`` on Windows, ``_psplatform.Process``
    on POSIX — so a test that replaced the attribute wholesale (a
    ``SimpleNamespace``, ``None``, or a ``delattr``) turns the guard's own
    construction into an ``AttributeError`` that ``except psutil.Error`` does
    not catch (issue #3228). The guard reads under the real platform module
    and puts the test's own back afterwards — deleting when the test had it
    absent, since a deleted attribute is restored by ``delattr``. When the
    real module is already installed — every test but the ones that patch it
    — nothing is touched.
    """
    installed = getattr(psutil, "_psplatform", _PSPLATFORM_ABSENT)
    if installed is _REAL_PSPLATFORM:
        yield
        return
    setattr(psutil, "_psplatform", _REAL_PSPLATFORM)
    try:
        yield
    finally:
        if installed is _PSPLATFORM_ABSENT:
            delattr(psutil, "_psplatform")
        else:
            setattr(psutil, "_psplatform", installed)


def _on_real_process(fn: Callable[_P, _R]) -> Callable[_P, _R]:
    """Run ``fn`` inside ``_real_process_class`` and ``_real_psplatform``.

    The class pin keeps psutil's internal ``Process(...)`` resolution real;
    the platform pin keeps ``Process.__init__``'s own ``_psplatform`` lookup
    real. A guard call needs both — either stand-in alone still breaks it.
    """

    @functools.wraps(fn)
    def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        with _real_process_class(), _real_psplatform():
            return fn(*args, **kwargs)

    return wrapper


def _this_process() -> psutil.Process:
    return _REAL_PROCESS(_THIS_PID)


@_on_real_process
def descendant_snapshot() -> dict[int, float]:
    """Map ``pid -> create_time`` for every live descendant of this process.

    Recursive: a grandchild (e.g. the real interpreter under a venv launcher)
    is covered just like a direct child. The create_time value distinguishes
    a recycled pid from the process that was alive at snapshot time.

    Identity-based, deliberately: a cheaper ``create_time >= time.time()``
    cutoff variant was tried and rejected — on hosts where ``time.time()``
    uses the coarse ``GetSystemTimeAsFileTime`` tick (Python ≤3.12 on some
    Windows VMs) the cutoff can lag a just-created child's kernel timestamp,
    and a backward clock step makes a pre-existing child look new. Comparing
    a snapshot of what was alive at setup is immune to both.
    """
    snapshot: dict[int, float] = {}
    for child in _this_process().children(recursive=True):
        try:
            snapshot[child.pid] = child.create_time()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return snapshot


@_on_real_process
def leaked_descendants(before: dict[int, float]) -> list[psutil.Process]:
    """Live descendants of this process that are not in ``before``.

    Zombies are excluded: an exited-but-unreaped child is already dead and
    cannot outlive the session.
    """
    leaked: list[psutil.Process] = []
    for child in _this_process().children(recursive=True):
        try:
            if before.get(child.pid) == child.create_time():
                continue
            if child.status() == psutil.STATUS_ZOMBIE:
                continue
            leaked.append(child)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return leaked


def _describe(proc: psutil.Process) -> str:
    try:
        cmdline = proc.cmdline()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        cmdline = []
    if not cmdline:
        try:
            cmdline = [proc.name()]
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            cmdline = ["<unknown>"]
    return f"pid={proc.pid} cmdline={' '.join(cmdline)!r}"


@_on_real_process
def _kill_tree(proc: psutil.Process) -> None:
    """Kill ``proc`` and every descendant it still has, then reap them all."""
    try:
        tree = proc.children(recursive=True)
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        tree = []
    tree.append(proc)
    for member in tree:
        try:
            member.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    for member in tree:
        try:
            member.wait(timeout=5)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.TimeoutExpired):
            continue


@_on_real_process
def reap_pid(pid: int | None) -> None:
    """Kill ``pid`` and its descendants — but only while ``pid`` is a live
    descendant of this process.

    Launch records in delegation tests carry fabricated pids (``pid=4242`` on
    a stubbed record is just a number, and could collide with a real,
    unrelated host process). The descendant check is what makes it safe to
    offer every returned pid here unconditionally.
    """
    if not pid or pid <= 0:
        return
    try:
        proc = _REAL_PROCESS(pid)
        ours = any(child.pid == pid for child in _this_process().children(recursive=True))
    except psutil.NoSuchProcess:
        return
    if ours:
        _kill_tree(proc)


def reap_leaked_descendants(before: dict[int, float], grace: float = LEAK_GRACE_S) -> list[str]:
    """Give new descendants ``grace`` seconds to exit, then kill survivors.

    Returns one report line (``pid=... cmdline=...``) per survivor; an empty
    list means nothing was left running.
    """
    deadline = time.monotonic() + grace
    leaked = leaked_descendants(before)
    while leaked and time.monotonic() < deadline:
        time.sleep(_POLL_INTERVAL_S)
        leaked = leaked_descendants(before)
    report = [_describe(proc) for proc in leaked]
    for proc in leaked:
        _kill_tree(proc)
    return report


FAST_GUARDS_ENV = "CI_FLEET_FAST_GUARDS"

# Descendants alive before ``enter_kill_on_close_job`` assigned this process to
# its job are not job members. The fast path folds them back into the
# ``before`` snapshot so its psutil fallback never reports one as new.
_pre_job_descendants: dict[int, float] = {}

_JOB_OBJECT_BASIC_PROCESS_ID_LIST = 3  # JOBOBJECTINFOCLASS
_ERROR_MORE_DATA = 234
_PID_LIST_INITIAL_CAPACITY = 64
_PID_LIST_MAX_ATTEMPTS = 8


def fast_guards_enabled() -> bool:
    """``CI_FLEET_FAST_GUARDS=off`` turns the job fast path off; read on every call."""
    return os.environ.get(FAST_GUARDS_ENV, "").strip().lower() != "off"


@functools.cache
def _query_information_job_object() -> Any:
    import ctypes
    from ctypes import wintypes

    # use_last_error: ctypes.get_last_error() then reports the error THIS call
    # set, not one a later interpreter-internal call overwrote.
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    query = kernel32.QueryInformationJobObject
    query.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    query.restype = wintypes.BOOL
    return query


@functools.cache
def _pid_list_type(capacity: int) -> Any:
    import ctypes
    from ctypes import wintypes

    class _JOBOBJECT_BASIC_PROCESS_ID_LIST(ctypes.Structure):  # noqa: N801
        _fields_ = [
            ("NumberOfAssignedProcesses", wintypes.DWORD),
            ("NumberOfProcessIdsInList", wintypes.DWORD),
            ("ProcessIdList", ctypes.c_size_t * capacity),  # ULONG_PTR[]
        ]

    return _JOBOBJECT_BASIC_PROCESS_ID_LIST


def job_process_ids() -> frozenset[int] | None:
    """Pids of every live member of this process's kill-on-close job.

    One ``QueryInformationJobObject(JobObjectBasicProcessIdList)`` call
    (microseconds) instead of a psutil walk of the system process table. The
    buffer grows when the kernel reports ``ERROR_MORE_DATA`` or lists fewer ids
    than are assigned. ``None`` off Windows, when no job was entered, or when
    the query fails -- callers then take the psutil path.
    """
    if os.name != "nt" or _job_handle is None:
        return None
    import ctypes

    query = _query_information_job_object()
    capacity = _PID_LIST_INITIAL_CAPACITY
    for _ in range(_PID_LIST_MAX_ATTEMPTS):
        info = _pid_list_type(capacity)()
        ok = query(
            _job_handle,
            _JOB_OBJECT_BASIC_PROCESS_ID_LIST,
            ctypes.byref(info),
            ctypes.sizeof(info),
            None,
        )
        if ok:
            listed = int(info.NumberOfProcessIdsInList)
            if listed >= int(info.NumberOfAssignedProcesses):
                return frozenset(int(pid) for pid in info.ProcessIdList[:listed])
        else:
            err = ctypes.get_last_error()
            if err != _ERROR_MORE_DATA:
                logger.warning(
                    "QueryInformationJobObject failed (error %s); using the psutil leak walk",
                    err,
                )
                return None
        capacity = max(capacity * 2, int(info.NumberOfAssignedProcesses) + 16)
    return None


@_on_real_process
def job_member_snapshot() -> dict[int, float] | None:
    """``{pid: create_time}`` for job members other than this process, or ``None``."""
    pids = job_process_ids()
    if pids is None:
        return None
    snapshot: dict[int, float] = {}
    for pid in pids - {_THIS_PID}:
        try:
            snapshot[pid] = _REAL_PROCESS(pid).create_time()
        except psutil.Error:
            continue
    return snapshot


@contextlib.contextmanager
def leak_guard(grace: float = LEAK_GRACE_S) -> Iterator[None]:
    """Fail the enclosed block if it leaves a live descendant behind.

    Fast path (Windows, job entered, ``CI_FLEET_FAST_GUARDS`` not ``off``):
    the job's member list at entry and exit, one syscall each. When the exit
    list holds nothing new, nothing leaked. When it gained a member -- or on
    any other path -- today's ``reap_leaked_descendants`` runs unchanged:
    same grace, same report, same kill. Its ``before`` is the entry job list
    plus ``_pre_job_descendants``, so a child that predates the job is never
    reported as new.
    """
    setup = job_member_snapshot() if fast_guards_enabled() else None
    before = descendant_snapshot() if setup is None else {**_pre_job_descendants, **setup}
    yield
    if setup is not None:
        after = job_member_snapshot()
        if after is not None and after.items() <= setup.items():
            return
    report = reap_leaked_descendants(before, grace=grace)
    if report:
        pytest.fail("test left live child process(es) behind:\n  " + "\n  ".join(report))


def wrap_launchers(
    monkeypatch: pytest.MonkeyPatch,
    pids: list[int],
    real_launchers: dict[str, Any] | None = None,
) -> int:
    """Rebind every visible binding of each real launch function so every
    returned record's pid lands in ``pids``.

    Launch functions return ``SessionRecord``/``ClaudeWorkerRecord`` values
    whose ``pid`` is the only handle the non-blocking API hands back; the
    caller's teardown can then kill each one via ``reap_pid``.

    The scan covers ``sys.modules`` — not just the test module — because
    dispatch tests reach the launchers through production bindings
    (``workflow.launch_devin_session`` and friends are ``from``-imported
    there). Modules imported mid-test ``from``-bind through the already-
    patched source attribute, so they pick up the wrapper too. Bindings that
    do not point at the real function (a test's own fake, ``None``) are left
    alone. Returns the number of bindings wrapped.
    """
    if real_launchers is None:
        from charlie_work.api_worker import launch_api_worker
        from charlie_work.claude_code import launch_claude_worker
        from charlie_work.devin_shell import launch_devin_session
        from charlie_work.opencode_worker import launch_opencode_worker

        real_launchers = {
            "launch_api_worker": launch_api_worker,
            "launch_claude_worker": launch_claude_worker,
            "launch_devin_session": launch_devin_session,
            "launch_opencode_worker": launch_opencode_worker,
        }
    wrapped = 0
    for module in list(sys.modules.values()):
        if module is None:
            continue
        try:
            namespace = vars(module)
        except TypeError:
            continue
        # vars(), not getattr: a plain dict lookup cannot trip a module-level
        # __getattr__ (PEP 562), so scanning ~every loaded module per test
        # never executes arbitrary lazy-binding code at fixture-setup time.
        for name, real in real_launchers.items():
            if namespace.get(name) is not real:
                continue
            monkeypatch.setattr(module, name, _pid_collecting_wrapper(real, pids))
            wrapped += 1
    return wrapped


def _pid_collecting_wrapper(real: Any, pids: list[int]) -> Any:
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        record = real(*args, **kwargs)
        pid = getattr(record, "pid", None)
        if pid is not None:
            pids.append(pid)
        return record

    return wrapper


def enter_kill_on_close_job() -> bool:
    """Place this process in a kill-on-close Job Object. Windows only.

    Returns True when the process was assigned to a fresh job. Returns False —
    logging a warning — off Windows, or when creation/assignment fails (the
    usual failure is ERROR_ACCESS_DENIED because the process is already inside
    a job that forbids nesting, e.g. a second call, or a CI runner that jobs
    its test step). A failed setup leaves the suite's other two mechanisms
    (per-test reaping, the teardown guard) in place, so it is tolerated
    rather than raised.
    """
    if os.name != "nt":
        return False

    import ctypes
    from ctypes import wintypes

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
            ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
    _JobObjectExtendedLimitInformation = 9

    kernel32 = ctypes.windll.kernel32
    # Signatures are mandatory, not decoration: ctypes defaults to c_int for
    # every return/argument, which truncates 64-bit HANDLEs. In particular
    # GetCurrentProcess() yields the -1 pseudo-handle; passed without a HANDLE
    # restype it arrives as 0x00000000FFFFFFFF and AssignProcessToJobObject
    # fails with ERROR_INVALID_HANDLE.
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        logger.warning(
            "CreateJobObjectW failed (error %s); kill-on-close containment is off",
            ctypes.GetLastError(),
        )
        return False

    info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not kernel32.SetInformationJobObject(
        job, _JobObjectExtendedLimitInformation, ctypes.byref(info), ctypes.sizeof(info)
    ):
        err = ctypes.GetLastError()
        kernel32.CloseHandle(job)
        logger.warning(
            "SetInformationJobObject failed (error %s); kill-on-close containment is off",
            err,
        )
        return False

    # Taken before assignment: anything alive now never becomes a job member,
    # so the leak guard's fast path must remember it (``_pre_job_descendants``).
    pre_job = descendant_snapshot()
    if not kernel32.AssignProcessToJobObject(job, kernel32.GetCurrentProcess()):
        err = ctypes.GetLastError()
        kernel32.CloseHandle(job)
        logger.warning(
            "AssignProcessToJobObject failed (error %s); the process is likely "
            "already inside a job that forbids nesting — continuing without "
            "kill-on-close containment",
            err,
        )
        return False

    global _job_handle, _pre_job_descendants
    _job_handle = job
    _pre_job_descendants = pre_job
    return True

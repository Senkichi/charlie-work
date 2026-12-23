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

LEAK_GRACE_S = 5.0

_POLL_INTERVAL_S = 0.05

_job_handle: int | None = None

_THIS_PID = os.getpid()

_REAL_PROCESS = psutil.Process

_REAL_PSPLATFORM = psutil._psplatform

_PSPLATFORM_ABSENT = object()


@contextlib.contextmanager
def _real_process_class() -> Iterator[None]:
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
    @functools.wraps(fn)
    def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        with _real_process_class(), _real_psplatform():
            return fn(*args, **kwargs)

    return wrapper


def _this_process() -> psutil.Process:
    return _REAL_PROCESS(_THIS_PID)


@_on_real_process
def descendant_snapshot() -> dict[int, float]:
    snapshot: dict[int, float] = {}
    for child in _this_process().children(recursive=True):
        try:
            snapshot[child.pid] = child.create_time()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return snapshot


@_on_real_process
def leaked_descendants(before: dict[int, float]) -> list[psutil.Process]:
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

_pre_job_descendants: dict[int, float] = {}

_JOB_OBJECT_BASIC_PROCESS_ID_LIST = 3
_ERROR_MORE_DATA = 234
_PID_LIST_INITIAL_CAPACITY = 64
_PID_LIST_MAX_ATTEMPTS = 8


def fast_guards_enabled() -> bool:
    return os.environ.get(FAST_GUARDS_ENV, "").strip().lower() != "off"


@functools.cache
def _query_information_job_object() -> Any:
    import ctypes
    from ctypes import wintypes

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
            ("ProcessIdList", ctypes.c_size_t * capacity),
        ]

    return _JOBOBJECT_BASIC_PROCESS_ID_LIST


def job_process_ids() -> frozenset[int] | None:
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

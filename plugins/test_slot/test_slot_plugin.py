from __future__ import annotations

import atexit
import json
import os
import sys
import time
from pathlib import Path

import pytest

ENV_DIR = "CHARLIE_TEST_SLOT_DIR"
ENV_COUNT = "CHARLIE_TEST_SLOT_COUNT"
ENV_MIN_ITEMS = "CHARLIE_TEST_SLOT_MIN_ITEMS"
ENV_TIMEOUT = "CHARLIE_TEST_SLOT_WAIT_TIMEOUT_SECONDS"
ENV_ROLE = "CHARLIE_TEST_SLOT_ROLE"
ENV_POLL = "CHARLIE_TEST_SLOT_POLL_SECONDS"
ENV_LOG_INTERVAL = "CHARLIE_TEST_SLOT_LOG_INTERVAL_SECONDS"

ROLE_AGENT = "agent"
ROLE_GATE = "gate"
GATE_SLOT = 0

HOST_BUSY_EXIT_CODE = 75
HOST_BUSY_MESSAGE = "test-slot: host busy; retry or run targeted tests"

TIMEOUT_RECORD_DIR = "timeouts"
_MAX_WAITERS = 64


def _try_lock(path: Path):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        handle = path.open("r+b")
    except OSError:
        return None
    try:
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def _unlock(handle) -> None:
    try:
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        handle.close()
    except OSError:
        pass


def _env_number(name: str, default: float) -> float:
    try:
        return float(os.environ[name])
    except (KeyError, ValueError):
        return default


def _write_timeout_record(slot_dir: Path, payload: dict) -> None:
    try:
        out_dir = slot_dir / TIMEOUT_RECORD_DIR
        out_dir.mkdir(parents=True, exist_ok=True)
        final = out_dir / f"{time.time_ns()}-{os.getpid()}.json"
        tmp = final.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
        tmp.replace(final)
    except OSError:
        pass


class SlotPool:
    def __init__(self, slot_dir: Path, count: int, role: str) -> None:
        self.slot_dir = slot_dir
        self.count = count
        self.role = role
        self._held = None
        self.slot: int | None = None

    @property
    def candidates(self) -> range:
        return range(GATE_SLOT, GATE_SLOT + 1) if self.role == ROLE_GATE else range(1, self.count)

    def _slot_path(self, k: int) -> Path:
        return self.slot_dir / f"slot-{k}.lock"

    def try_acquire(self) -> tuple[bool, int]:
        held = 0
        for k in self.candidates:
            handle = _try_lock(self._slot_path(k))
            if handle is not None:
                self._held, self.slot = handle, k
                return True, held
            held += 1
        return False, held

    def register_waiter(self):
        for k in range(_MAX_WAITERS):
            handle = _try_lock(self.slot_dir / f"waiter-{k}.lock")
            if handle is not None:
                return handle
        return None

    def queued(self) -> int:
        n = 0
        for k in range(_MAX_WAITERS):
            path = self.slot_dir / f"waiter-{k}.lock"
            if not path.exists():
                break
            handle = _try_lock(path)
            if handle is None:
                n += 1
            else:
                _unlock(handle)
        return n

    def release(self) -> None:
        handle, self._held, self.slot = self._held, None, None
        if handle is not None:
            _unlock(handle)


class _Controller:
    def __init__(self, config) -> None:
        self.config = config
        self.pool = SlotPool(
            Path(os.environ.get(ENV_DIR) or _default_dir()),
            int(_env_number(ENV_COUNT, 0)),
            os.environ.get(ENV_ROLE, ROLE_AGENT),
        )
        self.min_items = int(_env_number(ENV_MIN_ITEMS, 300))
        self.timeout = _env_number(ENV_TIMEOUT, 480.0)
        self.poll = max(0.01, _env_number(ENV_POLL, 1.0))
        self.log_interval = _env_number(ENV_LOG_INTERVAL, 30.0)
        self._decided = False

    def _say(self, text: str) -> None:
        capman = self.config.pluginmanager.get_plugin("capturemanager")
        if capman is not None:
            with capman.global_and_fixture_disabled():
                print(text, file=sys.stderr, flush=True)
        else:
            print(text, file=sys.stderr, flush=True)

    def maybe_acquire(self, n_items: int) -> None:
        if self._decided:
            return
        self._decided = True
        if self.config.option.collectonly or n_items < self.min_items:
            return
        acquired, held = self.pool.try_acquire()
        if acquired:
            return
        waiter = self.pool.register_waiter()
        started = time.monotonic()
        next_log = started
        try:
            while True:
                now = time.monotonic()
                if now - started >= self.timeout:
                    self._timeout(n_items, held, now - started)
                if now >= next_log:
                    self._say(
                        f"test-slot: waiting ({held} held, {max(1, self.pool.queued())} queued)"
                    )
                    next_log = now + self.log_interval
                time.sleep(min(self.poll, max(0.0, self.timeout - (now - started))))
                acquired, held = self.pool.try_acquire()
                if acquired:
                    return
        finally:
            if waiter is not None:
                _unlock(waiter)

    def _timeout(self, n_items: int, held: int, waited: float) -> None:
        _write_timeout_record(
            self.pool.slot_dir,
            {
                "role": self.pool.role,
                "waited_seconds": round(waited, 1),
                "held": held,
                "slots": self.pool.count,
                "items": n_items,
                "cwd": os.getcwd(),
                "pid": os.getpid(),
            },
        )
        self._say(HOST_BUSY_MESSAGE)
        pytest.exit(HOST_BUSY_MESSAGE, returncode=HOST_BUSY_EXIT_CODE)

    def pytest_collection_finish(self, session) -> None:
        if session.items:
            self.maybe_acquire(len(session.items))

    @pytest.hookimpl(optionalhook=True)
    def pytest_xdist_node_collection_finished(self, node, ids) -> None:
        self.maybe_acquire(len(ids))

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session) -> None:
        self.pool.release()


def _default_dir() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.join(
        os.path.expanduser("~"), ".local", "state"
    )
    return os.path.join(base, "charlie-work", "test-slots")


def pytest_configure(config) -> None:
    if not os.environ.get(ENV_COUNT):
        return
    if os.environ.get("PYTEST_XDIST_WORKER") or hasattr(config, "workerinput"):
        return
    controller = _Controller(config)
    config.pluginmanager.register(controller, "charlie-test-slot-controller")
    atexit.register(controller.pool.release)

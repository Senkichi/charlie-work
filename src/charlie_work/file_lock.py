from __future__ import annotations

import sys
import time
from pathlib import Path

LOCK_ACQUIRE_RETRIES = 50
LOCK_ACQUIRE_RETRY_DELAY_SECONDS = 0.02


class ByteRangeFileLock:
    def __init__(self, path: Path, handle: object) -> None:
        self._path = path
        self._handle = handle
        self._released = False

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        try:
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
            else:
                import fcntl

                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)  # type: ignore[attr-defined]
        except OSError:
            pass
        try:
            self._handle.close()  # type: ignore[attr-defined]
        except OSError:
            pass

    def __del__(self) -> None:
        self.release()


def try_acquire_byte_range_lock(lock_path: Path) -> ByteRangeFileLock | None:
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path.touch()
        handle = lock_path.open("r+b", encoding=None)
        if sys.platform == "win32":
            import msvcrt

            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                handle.close()
                return None
        else:
            import fcntl

            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (IOError, BlockingIOError):
                handle.close()
                return None
        return ByteRangeFileLock(lock_path, handle)
    except OSError:
        return None


def acquire_byte_range_lock(
    lock_path: Path,
    *,
    retries: int = LOCK_ACQUIRE_RETRIES,
    retry_delay_seconds: float = LOCK_ACQUIRE_RETRY_DELAY_SECONDS,
) -> ByteRangeFileLock | None:
    for _ in range(retries):
        lock = try_acquire_byte_range_lock(lock_path)
        if lock is not None:
            return lock
        time.sleep(retry_delay_seconds)
    return None

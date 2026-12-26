from __future__ import annotations

from pathlib import Path

from charlie_work.file_lock import try_acquire_byte_range_lock


def test_byte_range_lock_acquires_zero_byte_file(tmp_path: Path) -> None:
    lock_path = tmp_path / "lock.lock"
    lock_path.write_bytes(b"")
    assert lock_path.stat().st_size == 0

    lock = try_acquire_byte_range_lock(lock_path)
    assert lock is not None, "0-byte pre-existing lock file should be acquirable"
    assert lock_path.stat().st_size == 0, "lock acquisition should not pad the file"

    lock.release()

    lock2 = try_acquire_byte_range_lock(lock_path)
    assert lock2 is not None, "lock should be released after first release"
    lock2.release()

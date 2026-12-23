from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import IO, Any, Callable

REPLACE_ATTEMPTS = 3
REPLACE_DELAY_SECONDS = 0.1


def _replace_with_retry(tmp_path: Path, path: Path) -> None:
    for attempt in range(REPLACE_ATTEMPTS):
        try:
            tmp_path.replace(path)
            return
        except PermissionError:
            if attempt == REPLACE_ATTEMPTS - 1:
                raise
            time.sleep(REPLACE_DELAY_SECONDS)


def _write_atomic(
    path: Path,
    mode: str,
    write: Callable[[IO[Any]], None],
    *,
    encoding: str | None = None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent, prefix=path.stem + ".", suffix=path.suffix + ".tmp"
    )
    tmp_path = Path(tmp_name)
    try:
        try:
            if "b" in mode:
                handle = os.fdopen(fd, mode)
            else:
                handle = os.fdopen(fd, mode, encoding=encoding)
        except OSError:
            os.close(fd)
            raise
        with handle:
            write(handle)
        _replace_with_retry(tmp_path, path)
    finally:
        try:
            tmp_path.unlink()
        except OSError:
            pass


def write_bytes_atomic(path: Path, data: bytes) -> None:
    _write_atomic(path, "wb", lambda handle: handle.write(data))


def write_text_atomic(path: Path, text: str, *, encoding: str = "utf-8") -> None:
    _write_atomic(path, "w", lambda handle: handle.write(text), encoding=encoding)


def write_json_atomic(path: Path, value: Any) -> None:
    def _dump(handle: IO[Any]) -> None:
        json.dump(value, handle, indent=2, sort_keys=True)
        handle.write("\n")

    _write_atomic(path, "w", _dump, encoding="utf-8")


__all__ = ["write_bytes_atomic", "write_json_atomic", "write_text_atomic"]

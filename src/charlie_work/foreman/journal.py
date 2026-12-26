from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..file_lock import (
    LOCK_ACQUIRE_RETRIES,
    LOCK_ACQUIRE_RETRY_DELAY_SECONDS,
    acquire_byte_range_lock,
)
from . import Result
from .paths import inbox_path, journal_path, signals_path

SIGNAL_MAX_PAYLOAD_BYTES = 16 * 1024


def utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class JournalEntry:
    id: int
    ts: str
    text: str
    turn_id: str | None = None


@dataclass(frozen=True)
class InboxMessage:
    id: int
    ts: str
    text: str


@dataclass(frozen=True)
class SignalEntry:
    id: int
    ts: str
    source: str
    data: dict[str, Any] = field(default_factory=dict)


def _append(path: Path, record: dict[str, Any]) -> Result[None]:
    line = json.dumps(record, sort_keys=True).encode("utf-8") + b"\n"
    try:
        with path.open("a+b") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            if size:
                handle.seek(size - 1)
                if handle.read(1) != b"\n":
                    handle.write(b"\n")
            handle.write(line)
    except OSError as exc:
        return Result(error=f"{path.name}: unwritable: {exc}")
    return Result()


_LOCK_RETRIES = LOCK_ACQUIRE_RETRIES
_LOCK_RETRY_DELAY_SECONDS = LOCK_ACQUIRE_RETRY_DELAY_SECONDS


def _append_entry(path: Path, record: dict[str, Any]) -> Result[int]:
    if not path.parent.is_dir():
        return Result(error=f"{path.name}: parent directory {path.parent} does not exist")
    lock_path = path.with_name(path.name + ".lock")
    lock = acquire_byte_range_lock(
        lock_path, retries=_LOCK_RETRIES, retry_delay_seconds=_LOCK_RETRY_DELAY_SECONDS
    )
    if lock is None:
        return Result(error=f"{path.name}: append lock busy after {_LOCK_RETRIES} retries")
    try:
        allocated = _next_id(path)
        if not allocated.ok:
            return Result(error=allocated.error)
        record["id"] = allocated.value
        written = _append(path, record)
        if not written.ok:
            return Result(error=written.error)
        return Result(value=record["id"])
    finally:
        lock.release()


def _read_lines(path: Path) -> Result[tuple[bytes, ...]]:
    try:
        return Result(value=tuple(path.read_bytes().split(b"\n")))
    except FileNotFoundError:
        return Result(value=())
    except OSError as exc:
        return Result(error=f"{path.name}: unreadable: {exc}")


def _decode_entries(lines: Iterable[bytes]) -> Iterator[dict[str, Any]]:
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        try:
            text = line.decode("utf-8")
        except UnicodeDecodeError:
            continue
        try:
            record = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            yield record


def _iter_entries(path: Path) -> Iterator[dict[str, Any]]:
    lines = _read_lines(path)
    if not lines.ok:
        return
    yield from _decode_entries(lines.value)


def _next_id(path: Path) -> Result[int]:
    lines = _read_lines(path)
    if not lines.ok:
        return Result(error=lines.error)
    last = 0
    for record in _decode_entries(lines.value):
        entry_id = record.get("id")
        if isinstance(entry_id, int) and entry_id > last:
            last = entry_id
    return Result(value=last + 1)


def append_journal(
    foreman_root: Path, text: str, *, turn_id: str | None = None, ts: str | None = None
) -> Result[JournalEntry]:
    try:
        path = journal_path(foreman_root)
    except ValueError as exc:
        return Result(error=str(exc))
    stamp = ts or utc_now()
    record: dict[str, Any] = {"ts": stamp, "text": text}
    if turn_id is not None:
        record["turn_id"] = turn_id
    written = _append_entry(path, record)
    if not written.ok:
        return Result(error=written.error)
    return Result(value=JournalEntry(id=written.value, ts=stamp, text=text, turn_id=turn_id))


def read_journal(foreman_root: Path, *, limit: int | None = None) -> tuple[JournalEntry, ...]:
    try:
        path = journal_path(foreman_root)
    except ValueError:
        return ()
    entries = [
        JournalEntry(
            id=record.get("id", 0),
            ts=record.get("ts", ""),
            text=record.get("text", ""),
            turn_id=record.get("turn_id"),
        )
        for record in _iter_entries(path)
    ]
    if limit is not None and limit >= 0:
        entries = entries[-limit:] if limit else []
    return tuple(entries)


def append_inbox(foreman_root: Path, text: str, *, ts: str | None = None) -> Result[InboxMessage]:
    try:
        path = inbox_path(foreman_root)
    except ValueError as exc:
        return Result(error=str(exc))
    stamp = ts or utc_now()
    written = _append_entry(path, {"ts": stamp, "text": text})
    if not written.ok:
        return Result(error=written.error)
    return Result(value=InboxMessage(id=written.value, ts=stamp, text=text))


def read_inbox(foreman_root: Path, *, after_id: int = 0) -> tuple[InboxMessage, ...]:
    try:
        path = inbox_path(foreman_root)
    except ValueError:
        return ()
    return tuple(
        InboxMessage(id=record.get("id", 0), ts=record.get("ts", ""), text=record.get("text", ""))
        for record in _iter_entries(path)
        if isinstance(record.get("id"), int) and record["id"] > after_id
    )


def append_signal(
    foreman_root: Path,
    source: str,
    data: dict[str, Any] | None = None,
    *,
    ts: str | None = None,
) -> Result[SignalEntry]:
    try:
        path = signals_path(foreman_root)
    except ValueError as exc:
        return Result(error=str(exc))
    stamp = ts or utc_now()
    payload = data or {}
    try:
        encoded = json.dumps(payload).encode("utf-8")
    except (TypeError, ValueError) as exc:
        return Result(error=f"signal payload: not JSON-serializable: {exc}")
    size = len(encoded)
    if size > SIGNAL_MAX_PAYLOAD_BYTES:
        return Result(
            error=f"signal payload: at most {SIGNAL_MAX_PAYLOAD_BYTES} bytes encoded, got {size}"
        )
    written = _append_entry(path, {"ts": stamp, "source": source, "data": payload})
    if not written.ok:
        return Result(error=written.error)
    return Result(value=SignalEntry(id=written.value, ts=stamp, source=source, data=payload))


def read_signals(foreman_root: Path, *, after_id: int = 0) -> tuple[SignalEntry, ...]:
    try:
        path = signals_path(foreman_root)
    except ValueError:
        return ()
    return tuple(
        SignalEntry(
            id=record.get("id", 0),
            ts=record.get("ts", ""),
            source=record.get("source", ""),
            data=record.get("data") if isinstance(record.get("data"), dict) else {},
        )
        for record in _iter_entries(path)
        if isinstance(record.get("id"), int) and record["id"] > after_id
    )

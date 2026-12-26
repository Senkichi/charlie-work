from __future__ import annotations

import json
from collections.abc import Callable
import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..atomic_write import write_json_atomic
from ..file_lock import LOCK_ACQUIRE_RETRIES, acquire_byte_range_lock
from . import Result
from .journal import utc_now
from .paths import items_path

ITEM_DECISION = "decision"
ITEM_PERMISSION = "permission"
ITEM_REPORT = "report"
ITEM_KINDS = frozenset({ITEM_DECISION, ITEM_PERMISSION, ITEM_REPORT})

STATUS_OPEN = "open"
STATUS_ANSWERED = "answered"
STATUS_SNOOZED = "snoozed"
STATUS_DISMISSED = "dismissed"
ITEM_STATUSES = frozenset({STATUS_OPEN, STATUS_ANSWERED, STATUS_SNOOZED, STATUS_DISMISSED})

_ITEM_ID_RE = re.compile(r"it-(\d+)")


@dataclass(frozen=True)
class Item:
    id: str
    kind: str
    status: str = STATUS_OPEN
    question: str | None = None
    text: str | None = None
    options: tuple[str, ...] = ()
    recommended: int | None = None
    command: str | None = None
    created_at: str = ""
    answered_at: str | None = None
    answer: int | None = None
    answer_note: str | None = None
    snoozed_until: str | None = None
    notified_at: str | None = None


def _to_record(item: Item) -> dict[str, Any]:
    return {
        "id": item.id,
        "kind": item.kind,
        "status": item.status,
        "question": item.question,
        "text": item.text,
        "options": list(item.options),
        "recommended": item.recommended,
        "command": item.command,
        "created_at": item.created_at,
        "answered_at": item.answered_at,
        "answer": item.answer,
        "answer_note": item.answer_note,
        "snoozed_until": item.snoozed_until,
        "notified_at": item.notified_at,
    }


def _from_record(raw: Any) -> Item | None:
    if not isinstance(raw, dict) or not isinstance(raw.get("id"), str):
        return None
    kind = raw.get("kind")
    if kind not in ITEM_KINDS:
        return None
    options_raw = raw.get("options")
    options = (
        tuple(o for o in options_raw if isinstance(o, str))
        if isinstance(options_raw, list)
        else ()
    )
    status = raw.get("status")
    return Item(
        id=raw["id"],
        kind=kind,
        status=status if status in ITEM_STATUSES else STATUS_OPEN,
        question=raw.get("question") if isinstance(raw.get("question"), str) else None,
        text=raw.get("text") if isinstance(raw.get("text"), str) else None,
        options=options,
        recommended=raw.get("recommended") if isinstance(raw.get("recommended"), int) else None,
        command=raw.get("command") if isinstance(raw.get("command"), str) else None,
        created_at=raw.get("created_at") if isinstance(raw.get("created_at"), str) else "",
        answered_at=raw.get("answered_at") if isinstance(raw.get("answered_at"), str) else None,
        answer=raw.get("answer") if isinstance(raw.get("answer"), int) else None,
        answer_note=raw.get("answer_note") if isinstance(raw.get("answer_note"), str) else None,
        snoozed_until=(
            raw.get("snoozed_until") if isinstance(raw.get("snoozed_until"), str) else None
        ),
        notified_at=raw.get("notified_at") if isinstance(raw.get("notified_at"), str) else None,
    )


def _raw_records(raw: Any) -> list[Any] | None:
    records = raw.get("items") if isinstance(raw, dict) else raw if isinstance(raw, list) else ()
    return records if isinstance(records, list) else None


def _decode_items(raw: Any) -> tuple[Item, ...]:
    records = _raw_records(raw)
    if records is None:
        return ()
    return tuple(item for item in (_from_record(r) for r in records) if item is not None)


def load_items(foreman_root: Path) -> tuple[Item, ...]:
    try:
        path = items_path(foreman_root)
    except ValueError:
        return ()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    return _decode_items(raw)


def _load_items_strict(foreman_root: Path) -> Result[tuple[Item, ...]]:
    try:
        path = items_path(foreman_root)
    except ValueError as exc:
        return Result(error=str(exc))
    if not path.exists():
        return Result(value=())
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return Result(error=f"items.json: unreadable or corrupt: {exc}")
    records = _raw_records(raw)
    if records is None:
        return Result(error="items.json: unreadable or corrupt: 'items' is not a list")
    decoded = [_from_record(record) for record in records]
    undecodable = sum(1 for item in decoded if item is None)
    if undecodable:
        return Result(
            error=f"items.json: unreadable or corrupt: {undecodable} record(s) failed to decode"
        )
    return Result(value=tuple(item for item in decoded if item is not None))


def _parse_utc(value: str) -> datetime | None:
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None or parsed.tzinfo.utcoffset(parsed) is None:
            return None
        return parsed.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def _format_utc(moment: datetime) -> str:
    return moment.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _save_items(path: Path, items: tuple[Item, ...]) -> Result[None]:
    try:
        write_json_atomic(path, {"version": 1, "items": [_to_record(i) for i in items]})
    except OSError as exc:
        return Result(error=f"items.json: unwritable: {exc}")
    return Result()


def _next_item_id(items: tuple[Item, ...]) -> str:
    highest = 0
    for item in items:
        match = _ITEM_ID_RE.fullmatch(item.id)
        if match:
            highest = max(highest, int(match.group(1)))
    return f"it-{highest + 1}"


def _mutate_items(
    foreman_root: Path,
    mutate: Callable[[tuple[Item, ...]], Result[tuple[tuple[Item, ...], Item]]],
) -> Result[Item]:
    try:
        path = items_path(foreman_root)
    except ValueError as exc:
        return Result(error=str(exc))
    if not path.parent.is_dir():
        return Result(error=f"{path.name}: parent directory {path.parent} does not exist")
    lock = acquire_byte_range_lock(path.with_name(path.name + ".lock"))
    if lock is None:
        return Result(error=f"{path.name}: lock busy after {LOCK_ACQUIRE_RETRIES} retries")
    try:
        loaded = _load_items_strict(foreman_root)
        if not loaded.ok:
            return Result(error=loaded.error)
        mutated = mutate(loaded.value)
        if not mutated.ok:
            return Result(error=mutated.error)
        new_items, result_item = mutated.value
        saved = _save_items(path, new_items)
        if not saved.ok:
            return Result(error=saved.error)
        return Result(value=result_item)
    finally:
        lock.release()


def open_items(items: tuple[Item, ...], *, now: str | None = None) -> tuple[Item, ...]:
    moment = _parse_utc(now if now is not None else utc_now())
    open_list: list[Item] = []
    for item in items:
        if item.status == STATUS_OPEN:
            open_list.append(item)
            continue
        if item.status != STATUS_SNOOZED:
            continue
        until = _parse_utc(item.snoozed_until) if item.snoozed_until else None
        if until is None or (moment is not None and until <= moment):
            open_list.append(item)
    return tuple(open_list)


def create_item(
    foreman_root: Path,
    *,
    kind: str,
    question: str | None = None,
    text: str | None = None,
    options: tuple[str, ...] | list[str] = (),
    recommended: int | None = None,
    command: str | None = None,
    item_id: str | None = None,
    created_at: str | None = None,
) -> Result[Item]:
    if kind not in ITEM_KINDS:
        return Result(error=f"item.kind {kind!r}: must be one of {sorted(ITEM_KINDS)}")
    options = tuple(options)
    if kind == ITEM_REPORT:
        if not text or not text.strip():
            return Result(error="item.text: a non-empty report body")
        if options:
            return Result(error="item.options: a report item takes no options")
    else:
        if not question or not question.strip():
            return Result(error=f"item.question: a non-empty question for a {kind} item")
        if len(options) < 2:
            return Result(
                error=f"item.options: at least 2 options for a {kind} item, got {len(options)}"
            )
        if recommended is not None and not 0 <= recommended < len(options):
            return Result(
                error=f"item.recommended {recommended}: index into {len(options)} options"
            )

    def step(items: tuple[Item, ...]) -> Result[tuple[tuple[Item, ...], Item]]:
        resolved_id = item_id or _next_item_id(items)
        if any(i.id == resolved_id for i in items):
            return Result(error=f"item.id {resolved_id!r}: already exists")
        item = Item(
            id=resolved_id,
            kind=kind,
            question=question,
            text=text,
            options=options,
            recommended=recommended if kind != ITEM_REPORT else None,
            command=command,
            created_at=created_at or utc_now(),
        )
        return Result(value=((*items, item), item))

    return _mutate_items(foreman_root, step)


def _update(
    foreman_root: Path, item_id: str, update: Callable[[Item], Result[Item]], *, verb: str
) -> Result[Item]:
    def step(items: tuple[Item, ...]) -> Result[tuple[tuple[Item, ...], Item]]:
        index = next((i for i, item in enumerate(items) if item.id == item_id), None)
        if index is None:
            return Result(error=f"item {item_id!r}: not found (cannot {verb})")
        updated = update(items[index])
        if not updated.ok:
            return Result(error=updated.error)
        return Result(value=((*items[:index], updated.value, *items[index + 1 :]), updated.value))

    return _mutate_items(foreman_root, step)


def answer_item(
    foreman_root: Path,
    item_id: str,
    *,
    choice: int | str,
    note: str | None = None,
    answered_at: str | None = None,
) -> Result[Item]:
    def step(item: Item) -> Result[Item]:
        if item.status != STATUS_OPEN and item.status != STATUS_SNOOZED:
            return Result(error=f"item {item_id!r}: already {item.status}")
        if isinstance(choice, str):
            if choice not in item.options:
                return Result(error=f"item.answer {choice!r}: not one of {list(item.options)}")
            index = item.options.index(choice)
        else:
            index = choice
            if not 0 <= index < len(item.options):
                return Result(error=f"item.answer {index}: index into {len(item.options)} options")
        return Result(
            value=replace(
                item,
                status=STATUS_ANSWERED,
                answer=index,
                answer_note=note,
                answered_at=answered_at or utc_now(),
                snoozed_until=None,
            )
        )

    return _update(foreman_root, item_id, step, verb="answer")


def snooze_item(
    foreman_root: Path, item_id: str, *, until: str, snoozed_at: str | None = None
) -> Result[Item]:
    deadline = _parse_utc(until) if until and until.strip() else None
    if deadline is None:
        return Result(
            error=f"item.snoozed_until {until!r}: an aware ISO-8601 timestamp "
            "(e.g. 2026-11-26T09:00:00Z or ...+02:00)"
        )
    normalized = _format_utc(deadline)

    def step(item: Item) -> Result[Item]:
        if item.status in (STATUS_ANSWERED, STATUS_DISMISSED):
            return Result(error=f"item {item_id!r}: already {item.status}")
        return Result(value=replace(item, status=STATUS_SNOOZED, snoozed_until=normalized))

    return _update(foreman_root, item_id, step, verb="snooze")


def dismiss_item(
    foreman_root: Path, item_id: str, *, dismissed_at: str | None = None
) -> Result[Item]:
    def step(item: Item) -> Result[Item]:
        if item.status in (STATUS_ANSWERED, STATUS_DISMISSED):
            return Result(error=f"item {item_id!r}: already {item.status}")
        return Result(
            value=replace(
                item,
                status=STATUS_DISMISSED,
                answered_at=dismissed_at or utc_now(),
                snoozed_until=None,
            )
        )

    return _update(foreman_root, item_id, step, verb="dismiss")


def mark_notified(foreman_root: Path, item_id: str, *, at: str | None = None) -> Result[Item]:
    return _update(
        foreman_root,
        item_id,
        lambda item: Result(value=replace(item, notified_at=at or utc_now())),
        verb="mark notified",
    )

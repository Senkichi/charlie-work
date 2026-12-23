from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..notify import NotifyMessage, emit_message
from . import Result
from .items import (
    ITEM_REPORT,
    Item,
    _load_items_strict,
    mark_notified,
    open_items,
)


@dataclass(frozen=True)
class ItemNotifyOutcome:
    sent: tuple[str, ...] = ()
    failed: tuple[tuple[str, str], ...] = ()


def _message(foreman_root: Path, item: Item) -> NotifyMessage:
    name = foreman_root.name
    if item.kind == ITEM_REPORT:
        body = item.text or ""
    else:
        lines = [item.question or ""]
        for index, option in enumerate(item.options):
            marker = " (recommended)" if index == item.recommended else ""
            lines.append(f"{index}. {option}{marker}")
        body = "\n".join(line for line in lines if line)
    command = item.command
    if command is None and item.kind != ITEM_REPORT:
        choice = item.recommended if item.recommended is not None else "<index>"
        command = f"charlie gang intervene {name} {item.id} --choose {choice}"
    return NotifyMessage(
        title=f"foreman {name}: {item.kind} {item.id}", body=body, command=command
    )


def notify_unnotified_items(
    foreman_root: Path, config: Any, *, at: str | None = None
) -> Result[ItemNotifyOutcome]:
    loaded = _load_items_strict(foreman_root)
    if not loaded.ok:
        return Result(error=loaded.error)
    if not getattr(config, "enabled", False):
        return Result(value=ItemNotifyOutcome())
    sent: list[str] = []
    failed: list[tuple[str, str]] = []
    for item in open_items(loaded.value):
        if item.notified_at:
            continue
        delivered = emit_message(config, _message(foreman_root, item))
        if not delivered.ok:
            failed.append((item.id, delivered.error or "sink failed"))
            continue
        stamped = mark_notified(foreman_root, item.id, at=at)
        if not stamped.ok:
            failed.append((item.id, f"sent but not stamped: {stamped.error}"))
            continue
        sent.append(item.id)
    return Result(value=ItemNotifyOutcome(sent=tuple(sent), failed=tuple(failed)))


__all__ = ["ItemNotifyOutcome", "notify_unnotified_items"]

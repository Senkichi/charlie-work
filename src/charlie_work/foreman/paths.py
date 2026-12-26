from __future__ import annotations

import re
from pathlib import Path

from .. import layout
from ..safe_path import contains, require_contained

FOREMEN_DIRNAME = layout.FOREMEN_DIRNAME
SHARED_DIRNAME = "_shared"

CHARTER_FILENAME = "charter.yaml"
INSTRUCTIONS_FILENAME = "instructions.md"
ITEMS_FILENAME = "items.json"
JOURNAL_FILENAME = "journal.jsonl"
INBOX_FILENAME = "inbox.jsonl"
SIGNALS_FILENAME = "signals.jsonl"
MEMORY_DIRNAME = "memory"
TURNS_DIRNAME = "turns"
TREE_DIRNAME = "tree"
CHECK_DIRNAME = "check"

ACTIONS_FILENAME = "actions.json"
APPLIED_FILENAME = "applied.jsonl"
BRIEFING_FILENAME = "briefing.md"
TURN_META_FILENAME = "turn.json"
COMPLETE_FILENAME = "complete.json"
PASS_LOCK_FILENAME = "pass.lock"
TURN_LOCK_FILENAME = "turn.lock"
TURN_DIR_PREFIX = "turn-"
DRY_TURN_DIR_PREFIX = "dry-"

FOREMAN_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]*")


def is_foreman_name(name: str) -> bool:
    return FOREMAN_NAME_RE.fullmatch(name) is not None


def foremen_root(fleet_dir: Path) -> Path:
    return Path(fleet_dir) / FOREMEN_DIRNAME


def shared_dir(fleet_dir: Path) -> Path:
    return foremen_root(fleet_dir) / SHARED_DIRNAME


def foreman_dir(fleet_dir: Path, name: str) -> Path:
    if not is_foreman_name(name):
        raise ValueError(f"invalid foreman name {name!r}: must match {FOREMAN_NAME_RE.pattern!r}")
    return require_contained(
        foremen_root(fleet_dir), foremen_root(fleet_dir) / name, context="foreman_dir"
    )


def list_foreman_dirs(fleet_dir: Path) -> list[Path]:
    root = foremen_root(fleet_dir)
    if not root.is_dir():
        return []
    found: list[Path] = []
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if not entry.is_dir() or not is_foreman_name(entry.name):
            continue
        if not contains(root, entry):
            continue
        found.append(entry.resolve())
    return found


def _sub(foreman_root: Path, name: str) -> Path:
    return require_contained(foreman_root, foreman_root / name, context=f"foreman/{name}")


def memory_dir(foreman_root: Path) -> Path:
    return _sub(foreman_root, MEMORY_DIRNAME)


def memory_file(foreman_root: Path, name: str) -> Path:
    stem = name[: -len(".md")] if name.endswith(".md") else name
    if not stem or stem in (".", "..") or "/" in stem or "\\" in stem:
        raise ValueError(f"invalid memory name {name!r}: a bare file stem, no separators")
    root = memory_dir(foreman_root)
    return require_contained(root, root / f"{stem}.md", context="memory_file")


def turns_root(foreman_root: Path) -> Path:
    return _sub(foreman_root, TURNS_DIRNAME)


def turn_dir(foreman_root: Path, turn_id: str) -> Path:
    root = _sub(foreman_root, TURNS_DIRNAME)
    return require_contained(root, root / turn_id, context="turn_dir")


def actions_path(foreman_root: Path, turn_id: str) -> Path:
    return _sub(turn_dir(foreman_root, turn_id), ACTIONS_FILENAME)


def applied_path(foreman_root: Path, turn_id: str) -> Path:
    return _sub(turn_dir(foreman_root, turn_id), APPLIED_FILENAME)


def briefing_path(foreman_root: Path, turn_id: str) -> Path:
    return _sub(turn_dir(foreman_root, turn_id), BRIEFING_FILENAME)


def turn_meta_path(foreman_root: Path, turn_id: str) -> Path:
    return _sub(turn_dir(foreman_root, turn_id), TURN_META_FILENAME)


def complete_path(foreman_root: Path, turn_id: str) -> Path:
    return _sub(turn_dir(foreman_root, turn_id), COMPLETE_FILENAME)


def pass_lock_path(fleet_dir: Path) -> Path:
    return foremen_root(fleet_dir) / PASS_LOCK_FILENAME


def turn_lock_path(foreman_root: Path) -> Path:
    return _sub(foreman_root, TURN_LOCK_FILENAME)


def charter_path(foreman_root: Path) -> Path:
    return _sub(foreman_root, CHARTER_FILENAME)


def instructions_path(foreman_root: Path) -> Path:
    return _sub(foreman_root, INSTRUCTIONS_FILENAME)


def state_path(foreman_root: Path) -> Path:
    return _sub(foreman_root, layout.STATE_FILENAME)


def items_path(foreman_root: Path) -> Path:
    return _sub(foreman_root, ITEMS_FILENAME)


def journal_path(foreman_root: Path) -> Path:
    return _sub(foreman_root, JOURNAL_FILENAME)


def inbox_path(foreman_root: Path) -> Path:
    return _sub(foreman_root, INBOX_FILENAME)


def signals_path(foreman_root: Path) -> Path:
    return _sub(foreman_root, SIGNALS_FILENAME)


def tree_path(foreman_root: Path) -> Path:
    return _sub(foreman_root, TREE_DIRNAME)


def done_check_path(foreman_root: Path) -> Path:
    return _sub(foreman_root, CHECK_DIRNAME)

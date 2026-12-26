from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import quote

from charlie_work.attachment_contracts import baseline
from charlie_work.attachment_contracts.baseline import (
    BASELINE_DIRNAME,
    BASELINE_FILENAME,
    TamperError,
)
from charlie_work.attachment_contracts.model import BaselineEntry

META_FILENAME = "meta.json"
ENTRIES_DIRNAME = "entries"
ENTRY_SUFFIX = ".json"


def _escape_leaf(identity: str) -> str:
    return quote(identity, safe="")


def _validate_entry_file(file: str) -> str:
    parts = file.split("/")
    if (
        not file
        or file.startswith("/")
        or "\\" in file
        or ":" in file
        or any(part in ("", ".", "..") for part in parts)
    ):
        raise TamperError(
            f"invalid baseline entry file {file!r}: must be a relative POSIX "
            "path with no '.', '..', empty, backslash, or colon segments"
        )
    return file


def entry_relpath(entry: BaselineEntry) -> str:
    _validate_entry_file(entry.file)
    identity = entry.identity
    prefix = entry.file + "::"
    leaf_identity = identity[len(prefix) :] if identity.startswith(prefix) else identity
    leaf = f"{entry.kind}--{_escape_leaf(leaf_identity)}{ENTRY_SUFFIX}"
    return f"{ENTRIES_DIRNAME}/{entry.file}/{leaf}"


def _canonical_json(payload: object) -> str:
    return json.dumps(payload, indent=1, sort_keys=True) + "\n"


def _parse_json(text: str, *, name: str) -> object:
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise TamperError(f"baseline file {name!r} is not valid JSON: {exc}") from exc


def document_files(document: dict[str, object]) -> dict[str, str]:
    meta = {key: value for key, value in document.items() if key != "entries"}
    files: dict[str, str] = {META_FILENAME: _canonical_json(meta)}
    entries_raw = document.get("entries", [])
    if not isinstance(entries_raw, list):
        raise TamperError("baseline 'entries' must be a list")
    for raw in entries_raw:
        if not isinstance(raw, dict):
            raise TamperError(f"baseline entry must be an object, got {type(raw)!r}")
        rel = entry_relpath(baseline._entry_from_dict(raw))
        if rel in files:
            raise TamperError(f"duplicate baseline entry path {rel!r}")
        files[rel] = _canonical_json(raw)
    return files


def _write_entry_file(path: Path, payload: str) -> None:
    if path.is_file():
        try:
            if path.read_text(encoding="utf-8") == payload:
                return
        except (OSError, UnicodeDecodeError):
            pass
    baseline._write_text_atomic(path, payload)


def _prune_empty_dirs(directory: Path) -> None:
    for path in sorted(
        (p for p in directory.rglob("*") if p.is_dir()),
        key=lambda p: len(p.parts),
        reverse=True,
    ):
        try:
            path.rmdir()
        except OSError:
            pass


def dump_dir(document: dict[str, object], directory: Path) -> None:
    wanted = document_files(document)
    for rel in sorted(wanted):
        _write_entry_file(directory / Path(rel), wanted[rel])
    entries_root = directory / ENTRIES_DIRNAME
    if entries_root.is_dir():
        for path in sorted(p for p in entries_root.rglob("*") if p.is_file()):
            rel = path.relative_to(directory).as_posix()
            if rel not in wanted:
                path.unlink()
        _prune_empty_dirs(entries_root)
        if entries_root.is_dir() and not any(entries_root.iterdir()):
            entries_root.rmdir()


def read_files(directory: Path) -> dict[str, str]:
    if not directory.is_dir():
        raise TamperError(f"baseline directory not found: {directory}")
    files: dict[str, str] = {}
    for path in sorted(directory.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(directory).as_posix()
        try:
            files[rel] = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise TamperError(f"unreadable baseline file {rel!r} in {directory}: {exc}") from exc
    return files


def load_files(files: Mapping[str, str]) -> dict[str, object]:
    meta_text = files.get(META_FILENAME)
    if meta_text is None:
        raise TamperError(f"baseline directory is missing {META_FILENAME}")
    meta = _parse_json(meta_text, name=META_FILENAME)
    if not isinstance(meta, dict):
        raise TamperError(f"{META_FILENAME} must be a JSON object, got {type(meta)!r}")
    if "entries" in meta:
        raise TamperError(
            f"{META_FILENAME} must not carry an 'entries' key -- entries live in "
            f"per-entry files under {ENTRIES_DIRNAME}/"
        )
    entries_prefix = ENTRIES_DIRNAME + "/"
    raw_entries: list[dict[str, object]] = []
    for rel in sorted(files):
        if not rel.startswith(entries_prefix):
            continue
        if not rel.endswith(ENTRY_SUFFIX):
            raise TamperError(
                f"unexpected file {rel!r} in baseline entries: "
                f"entries must end with {ENTRY_SUFFIX}"
            )
        raw = _parse_json(files[rel], name=rel)
        if not isinstance(raw, dict):
            raise TamperError(
                f"baseline entry file {rel!r} must contain a JSON object, got {type(raw)!r}"
            )
        try:
            entry = baseline._entry_from_dict(raw)
        except TamperError as exc:
            raise TamperError(f"{rel}: {exc}") from exc
        expected = entry_relpath(entry)
        if rel != expected:
            raise TamperError(
                f"entry file {rel!r} does not match its own key -- expected "
                f"{expected!r} for (kind, file, identity) = "
                f"({entry.kind!r}, {entry.file!r}, {entry.identity!r})"
            )
        raw_entries.append(raw)
    return baseline._validate_document({**meta, "entries": raw_entries})


def load_dir(directory: Path) -> dict[str, object]:
    return load_files(read_files(directory))


def find_baseline(root: Path) -> Path | None:
    directory = root / BASELINE_DIRNAME
    if directory.is_dir():
        return directory
    legacy = root / BASELINE_FILENAME
    if legacy.is_file():
        return legacy
    return None


def load(path: Path) -> dict[str, object]:
    if path.name == BASELINE_DIRNAME:
        return load_dir(path)
    return baseline.load(path)


def dump(document: dict[str, object], path: Path) -> None:
    if path.name == BASELINE_DIRNAME:
        dump_dir(document, path)
    else:
        baseline.dump(document, path)

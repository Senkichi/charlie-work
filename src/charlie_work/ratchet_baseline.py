from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from pathlib import Path

from .atomic_write import write_text_atomic

COUNT_SUFFIX = ".count"

_COUNT_LINE = re.compile(r"[0-9]+")


class BaselineFormatError(ValueError): ...


def _validate_key(key: str, *, owner: str) -> str:
    parts = key.split("/")
    if (
        not key
        or key.startswith("/")
        or "\\" in key
        or any(part in ("", ".", "..") for part in parts)
    ):
        raise BaselineFormatError(
            f"invalid baseline entry key {key!r} for {owner}: keys are "
            "relative POSIX paths with no '.', '..', empty, or backslash segments"
        )
    return key


def _entry_files(directory: Path) -> list[Path]:
    if not directory.is_dir():
        raise BaselineFormatError(f"baseline directory not found: {directory}")
    return sorted(p for p in directory.rglob("*") if p.is_file())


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


def parse_count_text(text: str, *, name: str) -> int:
    lines = text.splitlines()
    if not lines or not _COUNT_LINE.fullmatch(lines[0]):
        raise BaselineFormatError(
            f"malformed count entry {name!r}: first line must be a non-negative integer"
        )
    for line in lines[1:]:
        if line and not line.startswith("#"):
            raise BaselineFormatError(
                f"malformed count entry {name!r}: line {line!r} is neither blank nor a '#' comment"
            )
    return int(lines[0])


def load_count_baseline(directory: Path) -> dict[str, int]:
    counts: dict[str, int] = {}
    for entry in _entry_files(directory):
        rel = entry.relative_to(directory).as_posix()
        if not rel.endswith(COUNT_SUFFIX):
            raise BaselineFormatError(
                f"unexpected file {rel!r} in count baseline {directory}: "
                f"entries must end with {COUNT_SUFFIX}"
            )
        try:
            text = entry.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise BaselineFormatError(
                f"unreadable count entry {rel!r} in {directory}: {exc}"
            ) from exc
        counts[rel[: -len(COUNT_SUFFIX)]] = parse_count_text(text, name=rel)
    return counts


def load_set_baseline(directory: Path) -> frozenset[str]:
    return frozenset(entry.relative_to(directory).as_posix() for entry in _entry_files(directory))


def _write_entry_file(path: Path, payload: str) -> None:
    write_text_atomic(path, payload)


def write_count_baseline(directory: Path, counts: Mapping[str, int]) -> None:
    wanted = {_validate_key(k, owner=str(directory)): int(v) for k, v in counts.items()}
    for key, value in wanted.items():
        path = directory / (key + COUNT_SUFFIX)
        comments: list[str] = []
        if path.is_file():
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except (OSError, UnicodeDecodeError):
                lines = []
            if lines and lines[0] == str(value):
                continue
            comments = [line for line in lines[1:] if not line or line.startswith("#")]
        payload = f"{value}\n" + ("\n".join(comments) + "\n" if comments else "")
        _write_entry_file(path, payload)

    if directory.is_dir():
        for entry in _entry_files(directory):
            rel = entry.relative_to(directory).as_posix()
            if rel.endswith(COUNT_SUFFIX) and rel[: -len(COUNT_SUFFIX)] not in wanted:
                entry.unlink()
        _prune_empty_dirs(directory)


def write_set_baseline(directory: Path, members: Iterable[str]) -> None:
    wanted = {_validate_key(m, owner=str(directory)) for m in members}
    for member in wanted:
        path = directory / member
        if not path.exists():
            _write_entry_file(path, "")
    if directory.is_dir():
        for entry in _entry_files(directory):
            rel = entry.relative_to(directory).as_posix()
            if rel not in wanted:
                entry.unlink()
        _prune_empty_dirs(directory)


def count_delta_in_diff(diff_text: str, directory_prefix: str) -> int:
    prefix = directory_prefix.rstrip("/") + "/"
    old_path = ""
    new_path = ""
    delta = 0

    def _under(path: str) -> bool:
        return path.startswith(prefix) and path.endswith(COUNT_SUFFIX)

    for line in diff_text.splitlines():
        if line.startswith("--- "):
            rest = line[4:]
            if rest == "/dev/null":
                old_path = ""
            elif rest.startswith("a/"):
                old_path = rest[2:]
            else:
                old_path = rest
            continue
        if line.startswith("+++ "):
            rest = line[4:]
            if rest == "/dev/null":
                new_path = ""
            elif rest.startswith("b/"):
                new_path = rest[2:]
            else:
                new_path = rest
            continue
        if line.startswith("+"):
            if _under(new_path) and _COUNT_LINE.fullmatch(line[1:] or ""):
                delta += int(line[1:])
            continue
        if line.startswith("-"):
            if _under(old_path) and _COUNT_LINE.fullmatch(line[1:] or ""):
                delta -= int(line[1:])
            continue
    return delta

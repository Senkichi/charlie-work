from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

from charlie_work.attachment_contracts.baseline import (
    bump_ack_is_external,
    entries_of,
    new_bumps,
)
from charlie_work.attachment_contracts.model import (
    AdvisoryRecord,
    AttachmentPoint,
    BaselineEntry,
    Bump,
    Kind,
)

_HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def reconstruct_baseline_head_text(base_text: str | None, file_diff: str) -> str | None:
    diff_lines = file_diff.splitlines()

    if base_text is None:
        added = [
            line[1:] for line in diff_lines if line.startswith("+") and not line.startswith("+++")
        ]
        return "\n".join(added) + ("\n" if added else "")

    base_lines = base_text.splitlines()
    result: list[str] = []
    base_index = 0
    hunk_index = 0
    n = len(diff_lines)

    while hunk_index < n:
        line = diff_lines[hunk_index]
        match = _HUNK_HEADER.match(line)
        if match is None:
            hunk_index += 1
            continue
        old_start = int(match.group(1))
        target_index = old_start - 1
        if target_index < base_index or target_index > len(base_lines):
            return None
        result.extend(base_lines[base_index:target_index])
        base_index = target_index

        hunk_index += 1
        while hunk_index < n and not _HUNK_HEADER.match(diff_lines[hunk_index]):
            body_line = diff_lines[hunk_index]
            if body_line.startswith(" "):
                if base_index >= len(base_lines) or base_lines[base_index] != body_line[1:]:
                    return None
                result.append(base_lines[base_index])
                base_index += 1
            elif body_line.startswith("-"):
                if base_index >= len(base_lines) or base_lines[base_index] != body_line[1:]:
                    return None
                base_index += 1
            elif body_line.startswith("+"):
                result.append(body_line[1:])
            elif body_line == "" or body_line.startswith("\\"):
                pass
            else:
                return None
            hunk_index += 1

    result.extend(base_lines[base_index:])
    return "\n".join(result) + "\n"


def _split_diff_sections(diff_text: str) -> list[list[str]]:
    sections: list[list[str]] = []
    current: list[str] = []
    for line in diff_text.splitlines():
        if line.startswith("diff --git ") and current:
            sections.append(current)
            current = [line]
        else:
            current.append(line)
    if current:
        sections.append(current)
    return sections


def _section_path(line_value: str) -> str | None:
    if line_value == "/dev/null":
        return None
    if line_value.startswith(("a/", "b/")):
        return line_value[2:]
    return line_value


def reconstruct_baseline_dir_head(
    base_files: Mapping[str, str] | None,
    diff_text: str,
    *,
    dir_prefix: str,
) -> dict[str, str] | None:
    if base_files is None:
        return None
    files = dict(base_files)
    prefix = dir_prefix.rstrip("/") + "/"

    for section in _split_diff_sections(diff_text):
        old_path: str | None = None
        new_path: str | None = None
        is_new = is_deleted = False
        saw_destination = False
        hunk_start: int | None = None
        for i, line in enumerate(section):
            if line.startswith("new file mode"):
                is_new = True
            elif line.startswith("deleted file mode"):
                is_deleted = True
            elif line.startswith("rename from "):
                old_path = line[len("rename from ") :]
            elif line.startswith("rename to "):
                saw_destination = True
                new_path = line[len("rename to ") :]
            elif line.startswith("--- "):
                old_path = _section_path(line[4:])
            elif line.startswith("+++ "):
                saw_destination = True
                new_path = _section_path(line[4:])
            elif line.startswith("@@"):
                hunk_start = i
                break
        hunks = "\n".join(section[hunk_start:]) if hunk_start is not None else ""

        old_rel = (
            old_path[len(prefix) :]
            if old_path is not None and old_path.startswith(prefix)
            else None
        )
        new_rel = (
            new_path[len(prefix) :]
            if new_path is not None and new_path.startswith(prefix)
            else None
        )
        if old_rel is None and new_rel is None:
            continue
        if is_deleted:
            if old_rel is not None:
                files.pop(old_rel, None)
            continue
        if not saw_destination:
            continue
        if new_rel is None:
            if old_rel is not None:
                files.pop(old_rel, None)
            continue
        if is_new:
            base_text: str | None = None
        else:
            source_rel = old_rel if old_rel is not None else new_rel
            base_text = files.get(source_rel)
            if base_text is None:
                return None
            if old_rel is not None and old_rel != new_rel:
                files.pop(old_rel)
        head_text = reconstruct_baseline_head_text(base_text, hunks)
        if head_text is None:
            return None
        files[new_rel] = head_text
    return files


@dataclass(frozen=True)
class RatchetablePoint:
    kind: Kind
    identity: str
    file: str
    baseline_members: int
    live_count: int


@dataclass(frozen=True)
class BudgetSection:
    bumps: tuple[tuple[BaselineEntry, Bump], ...]
    blocking_bumps: tuple[tuple[BaselineEntry, Bump], ...]
    saturated_touched: tuple[BaselineEntry, ...]
    redirects_not_taken: tuple[AdvisoryRecord, ...]
    ratchetable: tuple[RatchetablePoint, ...] = ()
    head_unreadable: bool = False
    advisories_unavailable: bool = False


def build_budget_findings(
    *,
    base_document: dict[str, object] | None,
    head_document: dict[str, object] | None,
    changed_files: frozenset[str],
    baseline_touched: bool,
    advisories: tuple[AdvisoryRecord, ...] | None = None,
    ratchetable: tuple[RatchetablePoint, ...] = (),
) -> BudgetSection:
    def _document_or_empty(document: dict[str, object] | None) -> dict[str, object]:
        return document if document is not None else {"version": 1, "entries": []}

    base_document = _document_or_empty(base_document)
    head_document = _document_or_empty(head_document)

    bumps = new_bumps(base_document, head_document)
    blocking_bumps = tuple(
        (entry, bump)
        for entry, bump in bumps
        if bump.actor == "worker" and not bump_ack_is_external(bump)
    )

    g4_valid_bumped_identities = {
        entry.identity
        for entry, bump in bumps
        if not (bump.actor == "worker" and not bump_ack_is_external(bump))
    }

    saturated_touched = tuple(
        entry
        for entry in sorted(entries_of(head_document), key=lambda e: (e.kind, e.file, e.identity))
        if entry.file in changed_files and entry.identity not in g4_valid_bumped_identities
    )

    if advisories is None:
        redirects_not_taken: tuple[AdvisoryRecord, ...] = ()
        advisories_unavailable = True
    else:
        redirects_not_taken = tuple(
            record
            for record in advisories
            if record.redirect and record.redirect not in changed_files
        )
        advisories_unavailable = False

    return BudgetSection(
        bumps=bumps,
        blocking_bumps=blocking_bumps,
        saturated_touched=saturated_touched,
        redirects_not_taken=redirects_not_taken,
        ratchetable=ratchetable,
        head_unreadable=False,
        advisories_unavailable=advisories_unavailable,
    )


def compute_ratchetable(
    scan_points: tuple[AttachmentPoint, ...],
    head_document: dict[str, object],
    changed_files: frozenset[str],
) -> tuple[RatchetablePoint, ...]:
    baseline_by_key: dict[tuple[str, str, str], BaselineEntry] = {
        (e.kind, e.file, e.identity): e for e in entries_of(head_document)
    }
    result: list[RatchetablePoint] = []
    for point in scan_points:
        entry = baseline_by_key.get((point.kind, point.file, point.identity))
        if entry is None:
            continue
        if point.file not in changed_files:
            continue
        if point.member_count < entry.member_count:
            result.append(
                RatchetablePoint(
                    kind=point.kind,
                    identity=point.identity,
                    file=point.file,
                    baseline_members=entry.member_count,
                    live_count=point.member_count,
                )
            )
    return tuple(sorted(result, key=lambda r: (r.kind, r.file, r.identity)))

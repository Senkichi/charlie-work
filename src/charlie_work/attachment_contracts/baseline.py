from __future__ import annotations

import json
import os
import re
import tempfile
import time
from pathlib import Path

from charlie_work.attachment_contracts.model import (
    BaselineEntry,
    Bump,
    Finding,
    Kind,
    KindStats,
    SaturationVerdict,
)

SCHEMA_VERSION = 1
BASELINE_FILENAME = ".attachment-budgets.json"
BASELINE_DIRNAME = ".attachment-budgets"
KIND_STATS_KEY = "kind_stats"


class TamperError(ValueError): ...


def _bump_to_dict(bump: Bump) -> dict[str, object]:
    return {"to": bump.to, "reason": bump.reason, "actor": bump.actor, "ack": bump.ack}


def _bump_from_dict(raw: dict[str, object]) -> Bump:
    try:
        return Bump(
            to=int(raw["to"]),  # type: ignore[arg-type]
            reason=str(raw["reason"]),
            actor=str(raw["actor"]),  # type: ignore[arg-type]
            ack=str(raw.get("ack", "")),
        )
    except (KeyError, ValueError, TypeError) as exc:
        raise TamperError(f"malformed bump entry: {exc}") from exc


def _entry_to_dict(entry: BaselineEntry) -> dict[str, object]:
    data: dict[str, object] = {
        "kind": entry.kind,
        "identity": entry.identity,
        "file": entry.file,
        "member_count": entry.member_count,
        "boundary": entry.boundary,
        "bumps": [_bump_to_dict(b) for b in entry.bumps],
    }
    if entry.pinned:
        data["pinned"] = True
    return data


def _entry_from_dict(raw: dict[str, object]) -> BaselineEntry:
    bumps_raw = raw.get("bumps", [])
    if not isinstance(bumps_raw, list):
        raise TamperError(f"entries[].bumps must be a list, got {type(bumps_raw)!r}")
    pinned = raw.get("pinned", False)
    if not isinstance(pinned, bool):
        raise TamperError(f"entries[].pinned must be a bool, got {type(pinned)!r}")
    try:
        return BaselineEntry(
            kind=str(raw["kind"]),  # type: ignore[arg-type]
            identity=str(raw["identity"]),
            file=str(raw["file"]),
            member_count=int(raw["member_count"]),  # type: ignore[arg-type]
            boundary=float(raw["boundary"]),  # type: ignore[arg-type]
            bumps=tuple(_bump_from_dict(b) for b in bumps_raw),
            pinned=pinned,
        )
    except (KeyError, ValueError, TypeError) as exc:
        raise TamperError(f"malformed baseline entry: {exc}") from exc


def _entry_sort_key(entry: BaselineEntry) -> tuple[str, str, str]:
    return (entry.kind, entry.file, entry.identity)


def _kind_stats_to_dict(stats: KindStats) -> dict[str, object]:
    return {
        "q3": stats.q3,
        "iqr": stats.iqr,
        "boundary": stats.boundary,
        "population": stats.population,
    }


def _kind_stats_from_dict(kind: str, raw: dict[str, object]) -> KindStats:
    try:
        return KindStats(
            kind=kind,  # type: ignore[arg-type]
            q3=float(raw["q3"]),  # type: ignore[arg-type]
            iqr=float(raw["iqr"]),  # type: ignore[arg-type]
            boundary=float(raw["boundary"]),  # type: ignore[arg-type]
            population=int(raw["population"]),  # type: ignore[arg-type]
        )
    except (KeyError, ValueError, TypeError) as exc:
        raise TamperError(f"malformed kind_stats entry for {kind!r}: {exc}") from exc


def kind_stats_of(document: dict[str, object]) -> dict[Kind, KindStats]:
    raw = document.get(KIND_STATS_KEY)
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise TamperError(f"baseline {KIND_STATS_KEY!r} must be an object, got {type(raw)!r}")
    result: dict[Kind, KindStats] = {}
    for kind, stats_raw in raw.items():
        if not isinstance(stats_raw, dict):
            raise TamperError(f"kind_stats[{kind!r}] must be an object, got {type(stats_raw)!r}")
        result[kind] = _kind_stats_from_dict(kind, stats_raw)  # type: ignore[index]
    return result


def _kind_stats_from_verdicts(
    verdicts: tuple[SaturationVerdict, ...],
) -> dict[Kind, KindStats]:
    stats: dict[Kind, KindStats] = {}
    for v in verdicts:
        if v.point.kind in stats:
            continue
        stats[v.point.kind] = KindStats(
            kind=v.point.kind,
            q3=v.q3,
            iqr=v.iqr,
            boundary=v.boundary,
            population=v.population,
        )
    return stats


def generate(
    verdicts: tuple[SaturationVerdict, ...],
    *,
    generated_by: str,
    generated_at: str,
    floor: int,
) -> dict[str, object]:
    entries = [
        BaselineEntry(
            kind=v.point.kind,
            identity=v.point.identity,
            file=v.point.file,
            member_count=v.point.member_count,
            boundary=v.boundary,
        )
        for v in verdicts
        if v.saturated
    ]
    entries.sort(key=_entry_sort_key)
    kind_stats = _kind_stats_from_verdicts(verdicts)
    return {
        "version": SCHEMA_VERSION,
        "generated_by": generated_by,
        "generated_at": generated_at,
        "floor": floor,
        "entries": [_entry_to_dict(e) for e in entries],
        KIND_STATS_KEY: {
            kind: _kind_stats_to_dict(stats) for kind, stats in sorted(kind_stats.items())
        },
    }


def dumps(document: dict[str, object]) -> str:
    entries_raw = document.get("entries", [])
    ordered_entries = sorted(
        entries_raw,  # type: ignore[arg-type]
        key=lambda e: (e["kind"], e["file"], e["identity"]),
    )
    normalized: dict[str, object] = {**document, "entries": ordered_entries}
    kind_stats_raw = document.get(KIND_STATS_KEY)
    if isinstance(kind_stats_raw, dict):
        normalized[KIND_STATS_KEY] = {k: kind_stats_raw[k] for k in sorted(kind_stats_raw)}
    return json.dumps(normalized, indent=1, sort_keys=True) + "\n"


def with_kind_stats(
    document: dict[str, object],
    verdicts: tuple[SaturationVerdict, ...],
    *,
    generated_at: str,
) -> dict[str, object]:
    kind_stats = _kind_stats_from_verdicts(verdicts)
    return {
        **document,
        "generated_at": generated_at,
        KIND_STATS_KEY: {
            kind: _kind_stats_to_dict(stats) for kind, stats in sorted(kind_stats.items())
        },
    }


def _write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent, prefix=path.stem + ".", suffix=path.suffix + ".tmp"
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        for attempt in range(3):
            try:
                tmp.replace(path)
                break
            except PermissionError:
                if attempt == 2:
                    raise
                time.sleep(0.1)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def dump(document: dict[str, object], path: Path) -> None:
    _write_text_atomic(path, dumps(document))


def loads(text: str) -> dict[str, object]:
    try:
        document = json.loads(text)
    except json.JSONDecodeError as exc:
        raise TamperError(f"baseline is not valid JSON: {exc}") from exc
    return _validate_document(document)


def _validate_document(document: object) -> dict[str, object]:
    if not isinstance(document, dict):
        raise TamperError("baseline root must be a JSON object")
    if document.get("version") != SCHEMA_VERSION:
        raise TamperError(f"unsupported baseline version: {document.get('version')!r}")
    entries_raw = document.get("entries")
    if not isinstance(entries_raw, list):
        raise TamperError("baseline 'entries' must be a list")
    seen_keys: set[tuple[str, str, str]] = set()
    for raw in entries_raw:
        if not isinstance(raw, dict):
            raise TamperError(f"baseline entry must be an object, got {type(raw)!r}")
        entry = _entry_from_dict(raw)
        key = _entry_key(entry)
        if key in seen_keys:
            raise TamperError(
                f"duplicate baseline entry for kind={key[0]!r} file={key[1]!r} identity={key[2]!r}"
            )
        seen_keys.add(key)
    kind_stats_of(document)
    return document


def load(path: Path) -> dict[str, object]:
    return loads(path.read_text(encoding="utf-8"))


def entries_of(document: dict[str, object]) -> tuple[BaselineEntry, ...]:
    return tuple(_entry_from_dict(raw) for raw in document["entries"])  # type: ignore[union-attr,arg-type]


_ACK_SHAPE = re.compile(r"^(?:https?://\S+|[\w./-]*#\d+|(?P<source_id>[A-Za-z][\w.-]*:[\w./-]+))$")


def validate_bump(bump: Bump) -> str | None:
    if not bump.reason.strip():
        return "bump.reason must be non-empty"
    if bump.actor not in ("interactive", "worker"):
        return f"bump.actor must be 'interactive' or 'worker', got {bump.actor!r}"
    ack = bump.ack.strip()
    if not ack:
        return (
            "G4: bump requires a non-empty ack "
            "(issue URL / dispatch-prompt id / human handle) regardless of actor"
        )
    if not _ACK_SHAPE.match(ack):
        return (
            f"G4: bump ack {ack!r} does not look like an external reference "
            "(expected an issue URL, '#123' / 'owner/repo#123', or 'source:id')"
        )
    return None


def _entry_key(entry: BaselineEntry) -> tuple[str, str, str]:
    return (entry.kind, entry.file, entry.identity)


def _verdict_key(verdict: SaturationVerdict) -> tuple[str, str, str]:
    return (verdict.point.kind, verdict.point.file, verdict.point.identity)


def effective_ceiling(entry: BaselineEntry) -> int:
    if not entry.bumps:
        return entry.member_count
    return max(entry.member_count, max(b.to for b in entry.bumps))


def bump_ack_is_external(bump: Bump) -> bool:
    ack = bump.ack.strip()
    if not ack:
        return False
    match = _ACK_SHAPE.match(ack)
    if match is None:
        return False
    return match.group("source_id") is None


def new_bumps(
    base_document: dict[str, object],
    head_document: dict[str, object],
) -> tuple[tuple[BaselineEntry, Bump], ...]:
    base_keys: set[tuple[str, int, str, str]] = set()
    for entry in entries_of(base_document):
        for bump in entry.bumps:
            base_keys.add((entry.identity, bump.to, bump.actor, bump.ack))

    result: list[tuple[BaselineEntry, Bump]] = []
    for entry in sorted(entries_of(head_document), key=_entry_sort_key):
        for bump in entry.bumps:
            key = (entry.identity, bump.to, bump.actor, bump.ack)
            if key not in base_keys:
                result.append((entry, bump))
    return tuple(result)


def compare(
    current: tuple[SaturationVerdict, ...],
    baseline_document: dict[str, object],
) -> tuple[list[Finding], dict[str, object]]:
    baseline_entries = {_entry_key(e): e for e in entries_of(baseline_document)}
    current_by_key = {_verdict_key(v): v for v in current if v.saturated}
    all_verdicts = {_verdict_key(v): v for v in current}

    findings: list[Finding] = []
    new_entries: list[BaselineEntry] = []

    for key, verdict in current_by_key.items():
        point = verdict.point
        baseline_entry = baseline_entries.get(key)
        if baseline_entry is None:
            findings.append(
                Finding(
                    severity="block",
                    file=point.file,
                    identity=point.identity,
                    message=(
                        f"{point.identity} ({point.kind}) is a new attachment point, "
                        f"already saturated at {point.member_count} members, with no "
                        "baseline entry. Add a bump or move new members to a redirect "
                        "destination, or run `baseline --ratchet` after review."
                    ),
                    redirect=None,
                )
            )
            new_entries.append(
                BaselineEntry(
                    kind=point.kind,
                    identity=point.identity,
                    file=point.file,
                    member_count=point.member_count,
                    boundary=verdict.boundary,
                )
            )
            continue

        ceiling = effective_ceiling(baseline_entry)
        if baseline_entry.pinned:
            ceiling = min(ceiling, verdict.boundary)
        if point.member_count > ceiling:
            qualifier = "pinned ceiling" if baseline_entry.pinned else "baselined ceiling"
            findings.append(
                Finding(
                    severity="block",
                    file=point.file,
                    identity=point.identity,
                    message=(
                        f"{point.identity} ({point.kind}) has {point.member_count} "
                        f"members, exceeding {qualifier} {ceiling}. Add a bump "
                        "or move new members to a redirect destination."
                    ),
                    redirect=None,
                )
            )
            new_entries.append(baseline_entry)
        elif point.member_count < baseline_entry.member_count:
            new_entries.append(
                BaselineEntry(
                    kind=point.kind,
                    identity=point.identity,
                    file=point.file,
                    member_count=point.member_count,
                    boundary=verdict.boundary,
                    pinned=baseline_entry.pinned,
                )
            )
        else:
            new_entries.append(baseline_entry)

    for key, entry in baseline_entries.items():
        if not entry.pinned or key in current_by_key:
            continue
        verdict = all_verdicts.get(key)
        if verdict is None:
            new_entries.append(entry)
            continue
        point = verdict.point
        ceiling = min(effective_ceiling(entry), verdict.boundary)
        if point.member_count > ceiling:
            findings.append(
                Finding(
                    severity="block",
                    file=point.file,
                    identity=point.identity,
                    message=(
                        f"{point.identity} ({point.kind}) has {point.member_count} "
                        f"members, exceeding pinned ceiling {ceiling} below the "
                        "saturation fence. The row is an explicit sub-saturation "
                        "contract on a de-godded point (issue #1620) -- add a "
                        "bump or move new members to a redirect destination."
                    ),
                    redirect=None,
                )
            )
            new_entries.append(entry)
        elif point.member_count < entry.member_count:
            new_entries.append(
                BaselineEntry(
                    kind=point.kind,
                    identity=point.identity,
                    file=point.file,
                    member_count=point.member_count,
                    boundary=verdict.boundary,
                    pinned=True,
                )
            )
        else:
            new_entries.append(entry)
    sorted_entries = sorted(new_entries, key=_entry_sort_key)
    ratcheted = {
        **baseline_document,
        "version": SCHEMA_VERSION,
        "entries": [_entry_to_dict(e) for e in sorted_entries],
    }
    return findings, ratcheted

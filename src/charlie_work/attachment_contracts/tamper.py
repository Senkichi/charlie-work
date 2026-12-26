from __future__ import annotations

from charlie_work.attachment_contracts import baseline
from charlie_work.attachment_contracts.baseline import BASELINE_FILENAME, KIND_STATS_KEY
from charlie_work.attachment_contracts.model import (
    Finding,
    KindStats,
    SaturationVerdict,
)


def _kind_stats_delta(prev: KindStats, current: KindStats) -> str:
    if current.boundary != prev.boundary:
        direction = "rose" if current.boundary > prev.boundary else "lowered"
        return f"boundary {direction} {prev.boundary} -> {current.boundary}"
    return (
        "boundary unchanged but stats modified "
        f"(q3 {prev.q3} -> {current.q3}, iqr {prev.iqr} -> {current.iqr}, "
        f"population {prev.population} -> {current.population})"
    )


def check_ratchet_tamper(
    previous_document: dict[str, object] | None,
    current_document: dict[str, object],
    *,
    live_verdicts: tuple[SaturationVerdict, ...] | None,
    baseline_file: str = BASELINE_FILENAME,
) -> list[Finding]:
    if previous_document is None:
        return []
    previous_entries = {baseline._entry_key(e): e for e in baseline.entries_of(previous_document)}
    findings: list[Finding] = []
    for entry in baseline.entries_of(current_document):
        prev = previous_entries.get(baseline._entry_key(entry))
        if prev is None or entry.member_count <= prev.member_count:
            continue
        findings.append(
            Finding(
                severity="error",
                file=entry.file,
                identity=entry.identity,
                message=(
                    f"tamper: baseline member_count for {entry.identity} rose "
                    f"{prev.member_count} -> {entry.member_count} since the previous "
                    "committed baseline. member_count is immutable-once-frozen except "
                    "via a strictly-lower ratchet; a rise can only be a hand-edit "
                    "(raise legitimate growth via a validly-acked bump instead)."
                ),
                redirect=None,
            )
        )
    previous_stats = baseline.kind_stats_of(previous_document)
    current_stats = baseline.kind_stats_of(current_document)
    regenerated = (
        current_document.get("generated_at") is not None
        and current_document.get("generated_at") != previous_document.get("generated_at")
        and live_verdicts is not None
        and current_stats == baseline._kind_stats_from_verdicts(live_verdicts)
    )

    if KIND_STATS_KEY in previous_document and KIND_STATS_KEY not in current_document:
        findings.append(
            Finding(
                severity="error",
                file=baseline_file,
                identity=KIND_STATS_KEY,
                message=(
                    f"tamper: baseline {KIND_STATS_KEY!r} was removed since the "
                    "previous committed baseline. Removing the frozen per-kind "
                    "fence silently reverts saturation to live recomputation; "
                    "restore it via `baseline --refreeze` or a full `baseline` "
                    "run."
                ),
                redirect=None,
            )
        )
    elif not regenerated:
        for kind, prev in previous_stats.items():
            current = current_stats.get(kind)
            if current is None:
                findings.append(
                    Finding(
                        severity="error",
                        file=baseline_file,
                        identity=f"kind_stats:{kind}",
                        message=(
                            f"tamper: frozen {kind} fence was removed since the "
                            "previous committed baseline. A kind with no frozen "
                            "fence gets no verdicts at all, silently exempting "
                            "the whole kind; restore it via `baseline --refreeze` "
                            "or a full `baseline` run."
                        ),
                        redirect=None,
                    )
                )
            elif current != prev:
                findings.append(
                    Finding(
                        severity="error",
                        file=baseline_file,
                        identity=f"kind_stats:{kind}",
                        message=(
                            f"tamper: frozen {kind} fence was modified since the "
                            "previous committed baseline "
                            f"({_kind_stats_delta(prev, current)}) with no "
                            "verifiable re-baseline. A ratchet preserves "
                            "kind_stats verbatim; it may only change through a "
                            "generation event (`baseline --refreeze` or a full "
                            "`baseline` run) that re-stamps generated_at AND "
                            "writes the exact statistics a live recompute of "
                            "the current tree produces."
                        ),
                        redirect=None,
                    )
                )
        for kind in current_stats:
            if kind in previous_stats:
                continue
            findings.append(
                Finding(
                    severity="error",
                    file=baseline_file,
                    identity=f"kind_stats:{kind}",
                    message=(
                        f"tamper: frozen {kind} fence appeared since the "
                        "previous committed baseline with no verifiable "
                        "re-baseline. kind_stats may only change through a "
                        "generation event (`baseline --refreeze` or a full "
                        "`baseline` run) that re-stamps generated_at AND "
                        "writes the exact statistics a live recompute of "
                        "the current tree produces."
                    ),
                    redirect=None,
                )
            )

    if not regenerated:
        current_entries = {
            baseline._entry_key(e): e for e in baseline.entries_of(current_document)
        }
        for prev in previous_entries.values():
            if not prev.pinned:
                continue
            current_entry = current_entries.get(baseline._entry_key(prev))
            if current_entry is not None and current_entry.pinned:
                continue
            findings.append(
                Finding(
                    severity="error",
                    file=prev.file,
                    identity=prev.identity,
                    message=(
                        f"tamper: pinned baseline entry for {prev.identity} was "
                        "removed or unpinned since the previous committed "
                        "baseline. Tooling never drops a pinned row; retire it "
                        "through a full `baseline` regeneration or restore the "
                        "entry."
                    ),
                    redirect=None,
                )
            )
    return findings


def check_tamper(
    current: tuple[SaturationVerdict, ...],
    baseline_document: dict[str, object],
) -> list[Finding]:
    current_by_key = {baseline._verdict_key(v): v for v in current}
    findings: list[Finding] = []

    for entry in baseline.entries_of(baseline_document):
        key = (entry.kind, entry.file, entry.identity)
        verdict = current_by_key.get(key)
        actual_count = verdict.point.member_count if verdict is not None else None

        for bump in entry.bumps:
            error = baseline.validate_bump(bump)
            if error is not None:
                findings.append(
                    Finding(
                        severity="error",
                        file=entry.file,
                        identity=entry.identity,
                        message=f"invalid bump on {entry.identity}: {error}",
                        redirect=None,
                    )
                )

        if actual_count is not None and entry.member_count > actual_count and not entry.pinned:
            covered = any(b.to == entry.member_count for b in entry.bumps)
            if not covered:
                findings.append(
                    Finding(
                        severity="error",
                        file=entry.file,
                        identity=entry.identity,
                        message=(
                            f"tamper: baseline member_count {entry.member_count} for "
                            f"{entry.identity} exceeds actual {actual_count} with no "
                            "covering bump"
                        ),
                        redirect=None,
                    )
                )
    return findings

from __future__ import annotations

from charlie_work.attachment_contracts.baseline import (
    KIND_STATS_KEY,
    compare,
    generate,
    kind_stats_of,
    with_kind_stats,
)
from charlie_work.attachment_contracts.tamper import check_ratchet_tamper
from charlie_work.attachment_contracts.model import (
    AttachmentPoint,
    BaselineEntry,
    Bump,
    SaturationVerdict,
)


def _doc_with_entries(*entries: BaselineEntry) -> dict[str, object]:
    return {
        "version": 1,
        "generated_by": "x",
        "generated_at": "t",
        "floor": 4,
        "entries": [
            {
                "kind": e.kind,
                "identity": e.identity,
                "file": e.file,
                "member_count": e.member_count,
                "boundary": e.boundary,
                "bumps": [
                    {"to": b.to, "reason": b.reason, "actor": b.actor, "ack": b.ack}
                    for b in e.bumps
                ],
            }
            for e in entries
        ],
    }


def _verdict_kind(
    identity: str, count: int, kind: str, boundary: float, saturated: bool = True
) -> SaturationVerdict:
    return SaturationVerdict(
        point=AttachmentPoint(
            kind=kind,  # type: ignore[arg-type]
            identity=identity,
            file=f"src/{identity}.py",
            members=tuple(f"m{i}" for i in range(count)),
        ),
        saturated=saturated,
        q3=boundary - 3.0,
        iqr=2.0,
        boundary=boundary,
        population=4,
    )


def test_ratchet_tamper_detects_raise_to_match_laundering() -> None:
    previous = _doc_with_entries(
        BaselineEntry(
            kind="class",
            identity="OrchestratorApp",
            file="src/x.py",
            member_count=134,
            boundary=5.0,
        )
    )
    current = _doc_with_entries(
        BaselineEntry(
            kind="class",
            identity="OrchestratorApp",
            file="src/x.py",
            member_count=135,
            boundary=5.0,
        )
    )

    findings = check_ratchet_tamper(previous, current, live_verdicts=None)

    assert len(findings) == 1
    assert findings[0].severity == "error"
    assert "tamper" in findings[0].message
    assert "134" in findings[0].message and "135" in findings[0].message


def test_ratchet_tamper_clean_when_unchanged() -> None:
    entry = BaselineEntry(
        kind="class", identity="a", file="src/a.py", member_count=10, boundary=6.0
    )
    previous = _doc_with_entries(entry)
    current = _doc_with_entries(entry)

    assert check_ratchet_tamper(previous, current, live_verdicts=None) == []


def test_ratchet_tamper_clean_on_legitimate_ratchet_down() -> None:
    previous = _doc_with_entries(
        BaselineEntry(kind="class", identity="a", file="src/a.py", member_count=10, boundary=6.0)
    )
    current = _doc_with_entries(
        BaselineEntry(kind="class", identity="a", file="src/a.py", member_count=5, boundary=6.0)
    )

    assert check_ratchet_tamper(previous, current, live_verdicts=None) == []


def test_ratchet_tamper_clean_for_a_brand_new_entry() -> None:
    previous = _doc_with_entries()
    current = _doc_with_entries(
        BaselineEntry(kind="class", identity="new", file="src/n.py", member_count=10, boundary=6.0)
    )

    assert check_ratchet_tamper(previous, current, live_verdicts=None) == []


def test_ratchet_tamper_no_findings_when_no_previous_document() -> None:
    current = _doc_with_entries(
        BaselineEntry(kind="class", identity="a", file="src/a.py", member_count=999, boundary=6.0)
    )

    assert check_ratchet_tamper(None, current, live_verdicts=None) == []


def test_ratchet_tamper_bump_does_not_excuse_a_member_count_raise() -> None:
    bump = Bump(to=20, reason="reviewed", actor="interactive", ack="handle:senkichi")
    previous = _doc_with_entries(
        BaselineEntry(kind="class", identity="a", file="src/a.py", member_count=10, boundary=6.0)
    )
    current = _doc_with_entries(
        BaselineEntry(
            kind="class",
            identity="a",
            file="src/a.py",
            member_count=15,
            boundary=6.0,
            bumps=(bump,),
        )
    )

    findings = check_ratchet_tamper(previous, current, live_verdicts=None)

    assert len(findings) == 1


def test_check_ratchet_tamper_detects_raised_frozen_boundary() -> None:
    previous = {
        **_doc_with_entries(),
        KIND_STATS_KEY: {"class": {"q3": 14.0, "iqr": 2.0, "boundary": 17.0, "population": 8}},
    }
    current = {
        **_doc_with_entries(),
        KIND_STATS_KEY: {"class": {"q3": 20.0, "iqr": 2.0, "boundary": 23.0, "population": 8}},
    }
    findings = check_ratchet_tamper(previous, current, live_verdicts=None)
    assert len(findings) == 1
    assert findings[0].severity == "error"
    assert "frozen" in findings[0].message and "class" in findings[0].message
    assert "17.0" in findings[0].message and "23.0" in findings[0].message


def test_check_ratchet_tamper_clean_when_frozen_boundary_unchanged() -> None:
    base = {
        **_doc_with_entries(),
        KIND_STATS_KEY: {"class": {"q3": 14.0, "iqr": 2.0, "boundary": 17.0, "population": 8}},
    }
    unchanged = {
        **_doc_with_entries(),
        KIND_STATS_KEY: {"class": {"q3": 14.0, "iqr": 2.0, "boundary": 17.0, "population": 8}},
    }
    assert check_ratchet_tamper(base, unchanged, live_verdicts=None) == []


def test_check_ratchet_tamper_flags_lowered_frozen_boundary() -> None:
    base = {
        **_doc_with_entries(),
        KIND_STATS_KEY: {"class": {"q3": 14.0, "iqr": 2.0, "boundary": 17.0, "population": 8}},
    }
    lowered = {
        **_doc_with_entries(),
        KIND_STATS_KEY: {"class": {"q3": 12.0, "iqr": 2.0, "boundary": 15.0, "population": 8}},
    }
    findings = check_ratchet_tamper(base, lowered, live_verdicts=None)
    assert len(findings) == 1
    assert findings[0].severity == "error"
    assert "lowered" in findings[0].message


def test_check_ratchet_tamper_flags_same_boundary_stats_tweak() -> None:
    base = {
        **_doc_with_entries(),
        KIND_STATS_KEY: {"class": {"q3": 14.0, "iqr": 2.0, "boundary": 17.0, "population": 8}},
    }
    tweaked = {
        **_doc_with_entries(),
        KIND_STATS_KEY: {"class": {"q3": 14.0, "iqr": 0.0, "boundary": 17.0, "population": 8}},
    }
    findings = check_ratchet_tamper(base, tweaked, live_verdicts=None)
    assert len(findings) == 1
    assert findings[0].severity == "error"
    assert "modified" in findings[0].message


def test_check_ratchet_tamper_clean_when_neither_document_has_kind_stats() -> None:
    previous = _doc_with_entries(
        BaselineEntry(kind="class", identity="a", file="src/a.py", member_count=10, boundary=6.0)
    )
    current = _doc_with_entries(
        BaselineEntry(kind="class", identity="a", file="src/a.py", member_count=10, boundary=6.0)
    )
    assert check_ratchet_tamper(previous, current, live_verdicts=None) == []


def test_check_ratchet_tamper_clean_on_refreeze_raised_boundary() -> None:
    previous = generate(
        (_verdict_kind("big", 20, "class", boundary=17.0, saturated=True),),
        generated_by="x",
        generated_at="t1",
        floor=4,
    )
    live_verdicts = (_verdict_kind("big", 20, "class", boundary=23.0, saturated=True),)
    _findings, ratcheted = compare(live_verdicts, previous)
    refrozen = with_kind_stats(ratcheted, live_verdicts, generated_at="t2")

    assert kind_stats_of(refrozen)["class"].boundary == 23.0
    assert check_ratchet_tamper(previous, refrozen, live_verdicts=live_verdicts) == []


def test_check_ratchet_tamper_clean_on_full_regen() -> None:
    previous = generate(
        (_verdict_kind("big", 20, "class", boundary=17.0, saturated=True),),
        generated_by="x",
        generated_at="t1",
        floor=4,
    )
    live_verdicts = (_verdict_kind("big", 20, "class", boundary=23.0, saturated=True),)
    regenerated = generate(
        live_verdicts,
        generated_by="x",
        generated_at="t2",
        floor=4,
    )
    assert check_ratchet_tamper(previous, regenerated, live_verdicts=live_verdicts) == []


def test_check_ratchet_tamper_flags_stripped_kind_stats_key() -> None:
    previous = generate(
        (_verdict_kind("big", 20, "class", boundary=17.0, saturated=True),),
        generated_by="x",
        generated_at="t1",
        floor=4,
    )
    stripped = {k: v for k, v in previous.items() if k != KIND_STATS_KEY}
    assert KIND_STATS_KEY in previous and KIND_STATS_KEY not in stripped

    findings = check_ratchet_tamper(previous, stripped, live_verdicts=None)
    assert len(findings) == 1
    assert findings[0].severity == "error"
    assert findings[0].identity == KIND_STATS_KEY
    assert "tamper" in findings[0].message


def test_check_ratchet_tamper_flags_stripped_key_even_with_fresh_generated_at() -> None:
    previous = generate(
        (_verdict_kind("big", 20, "class", boundary=17.0, saturated=True),),
        generated_by="x",
        generated_at="t1",
        floor=4,
    )
    stripped = {
        **{k: v for k, v in previous.items() if k != KIND_STATS_KEY},
        "generated_at": "t2",
    }
    findings = check_ratchet_tamper(
        previous,
        stripped,
        live_verdicts=(_verdict_kind("big", 20, "class", boundary=23.0, saturated=True),),
    )
    assert len(findings) == 1
    assert findings[0].identity == KIND_STATS_KEY


def test_check_ratchet_tamper_flags_removed_kind() -> None:
    previous = generate(
        (
            _verdict_kind("big", 20, "class", boundary=17.0, saturated=True),
            _verdict_kind("bigmod", 50, "test_module", boundary=40.0, saturated=True),
        ),
        generated_by="x",
        generated_at="t1",
        floor=4,
    )
    shrunk = {
        **previous,
        KIND_STATS_KEY: {"class": {"q3": 14.0, "iqr": 2.0, "boundary": 17.0, "population": 4}},
    }
    findings = check_ratchet_tamper(previous, shrunk, live_verdicts=None)
    assert len(findings) == 1
    assert findings[0].severity == "error"
    assert findings[0].identity == "kind_stats:test_module"
    assert "removed" in findings[0].message


def test_check_ratchet_tamper_flags_added_kind() -> None:
    previous = {
        **_doc_with_entries(),
        KIND_STATS_KEY: {"class": {"q3": 14.0, "iqr": 2.0, "boundary": 17.0, "population": 8}},
    }
    added = {
        **_doc_with_entries(),
        KIND_STATS_KEY: {
            "class": {"q3": 14.0, "iqr": 2.0, "boundary": 17.0, "population": 8},
            "test_module": {"q3": 30.0, "iqr": 5.0, "boundary": 1000.0, "population": 8},
        },
    }
    findings = check_ratchet_tamper(previous, added, live_verdicts=None)
    assert len(findings) == 1
    assert findings[0].severity == "error"
    assert findings[0].identity == "kind_stats:test_module"
    assert "appeared" in findings[0].message


def test_check_ratchet_tamper_flags_raised_boundary_even_with_fresh_generated_at() -> None:
    honest_verdicts = (_verdict_kind("big", 20, "class", boundary=17.0, saturated=True),)
    previous = generate(
        honest_verdicts,
        generated_by="x",
        generated_at="t1",
        floor=4,
    )
    forged = {
        **previous,
        "generated_at": "t2",
        KIND_STATS_KEY: {"class": {"q3": 14.0, "iqr": 2.0, "boundary": 1000.0, "population": 4}},
    }
    findings = check_ratchet_tamper(previous, forged, live_verdicts=honest_verdicts)
    assert len(findings) == 1
    assert findings[0].severity == "error"
    assert findings[0].identity == "kind_stats:class"
    assert "tamper" in findings[0].message
    assert "17.0" in findings[0].message and "1000.0" in findings[0].message


def test_check_ratchet_tamper_flags_stats_change_when_live_verdicts_unavailable() -> None:
    previous = generate(
        (_verdict_kind("big", 20, "class", boundary=17.0, saturated=True),),
        generated_by="x",
        generated_at="t1",
        floor=4,
    )
    forged = {
        **previous,
        "generated_at": "t2",
        KIND_STATS_KEY: {"class": {"q3": 14.0, "iqr": 2.0, "boundary": 1000.0, "population": 4}},
    }
    findings = check_ratchet_tamper(previous, forged, live_verdicts=None)
    assert len(findings) == 1
    assert findings[0].severity == "error"
    assert findings[0].identity == "kind_stats:class"


def test_check_ratchet_tamper_flags_live_matching_stats_without_restamp() -> None:
    previous = generate(
        (_verdict_kind("big", 20, "class", boundary=17.0, saturated=True),),
        generated_by="x",
        generated_at="t1",
        floor=4,
    )
    live_verdicts = (_verdict_kind("big", 20, "class", boundary=23.0, saturated=True),)
    rewritten = {
        **previous,
        KIND_STATS_KEY: {"class": {"q3": 20.0, "iqr": 2.0, "boundary": 23.0, "population": 4}},
    }
    assert kind_stats_of(rewritten) == kind_stats_of(
        generate(live_verdicts, generated_by="x", generated_at="t2", floor=4)
    )
    findings = check_ratchet_tamper(previous, rewritten, live_verdicts=live_verdicts)
    assert len(findings) == 1
    assert findings[0].severity == "error"
    assert findings[0].identity == "kind_stats:class"

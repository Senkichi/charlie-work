from __future__ import annotations

import json
from pathlib import Path

import pytest

from charlie_work.attachment_contracts import baseline_dir
from charlie_work.attachment_contracts.__main__ import main
from charlie_work.attachment_contracts.baseline import (
    BASELINE_DIRNAME,
    TamperError,
    compare,
    dumps,
    entries_of,
    generate,
    loads,
)
from charlie_work.attachment_contracts.check import check_file, check_tree
from charlie_work.attachment_contracts.excludes import load_excludes
from charlie_work.attachment_contracts.archetypes import scan_tree
from charlie_work.attachment_contracts.model import (
    AttachmentPoint,
    BaselineEntry,
    Bump,
    SaturationVerdict,
)
from charlie_work.attachment_contracts.outliers import saturate_all
from charlie_work.attachment_contracts.tamper import (
    check_ratchet_tamper,
    check_tamper,
)


def _point(identity: str, count: int, file: str | None = None) -> AttachmentPoint:
    return AttachmentPoint(
        kind="class",
        identity=identity,
        file=file or f"src/{identity}.py",
        members=tuple(f"m{i}x" for i in range(count)),
    )


def _verdict(
    identity: str, count: int, boundary: float = 6.0, saturated: bool = True
) -> SaturationVerdict:
    return SaturationVerdict(
        point=_point(identity, count),
        saturated=saturated,
        q3=3.0,
        iqr=2.0,
        boundary=boundary,
        population=4,
    )


def _doc_with_entries(*entries: BaselineEntry) -> dict[str, object]:
    doc_entries: list[dict[str, object]] = []
    for e in entries:
        raw: dict[str, object] = {
            "kind": e.kind,
            "identity": e.identity,
            "file": e.file,
            "member_count": e.member_count,
            "boundary": e.boundary,
            "bumps": [
                {"to": b.to, "reason": b.reason, "actor": b.actor, "ack": b.ack} for b in e.bumps
            ],
        }
        if e.pinned:
            raw["pinned"] = True
        doc_entries.append(raw)
    return {
        "version": 1,
        "generated_by": "x",
        "generated_at": "t",
        "floor": 4,
        "entries": doc_entries,
    }


def test_compare_pinned_unsaturated_point_over_ceiling_blocks() -> None:
    pin = BaselineEntry(
        kind="class",
        identity="a",
        file="src/a.py",
        member_count=5,
        boundary=6.0,
        pinned=True,
    )
    findings, ratcheted = compare(
        (_verdict("a", 6, boundary=6.0, saturated=False),),
        _doc_with_entries(pin),
    )
    assert len(findings) == 1
    assert findings[0].severity == "block"
    assert findings[0].identity == "a"
    assert "pinned ceiling" in findings[0].message
    ratcheted_entries = entries_of(ratcheted)
    assert ratcheted_entries == (pin,)


def test_compare_pinned_unsaturated_point_within_ceiling_clean() -> None:
    pin = BaselineEntry(
        kind="class",
        identity="a",
        file="src/a.py",
        member_count=5,
        boundary=6.0,
        pinned=True,
    )
    findings, ratcheted = compare(
        (_verdict("a", 5, boundary=6.0, saturated=False),),
        _doc_with_entries(pin),
    )
    assert findings == []
    assert entries_of(ratcheted) == (pin,)


def test_compare_pinned_row_survives_desaturation() -> None:
    pin = BaselineEntry(
        kind="class",
        identity="a",
        file="src/a.py",
        member_count=5,
        boundary=6.0,
        pinned=True,
    )
    findings, ratcheted = compare(
        (_verdict("a", 3, boundary=6.0, saturated=False),),
        _doc_with_entries(pin),
    )
    assert findings == []
    ratcheted_entries = entries_of(ratcheted)
    assert len(ratcheted_entries) == 1
    assert ratcheted_entries[0].member_count == 3
    assert ratcheted_entries[0].pinned is True


def test_compare_pinned_row_carried_when_point_ineligible() -> None:
    pin = BaselineEntry(
        kind="class",
        identity="a",
        file="src/a.py",
        member_count=5,
        boundary=6.0,
        pinned=True,
    )
    findings, ratcheted = compare(
        (_verdict("unrelated", 10, boundary=6.0, saturated=True),),
        _doc_with_entries(pin),
    )
    assert len(findings) == 1
    assert findings[0].identity == "unrelated"
    keys = {(e.kind, e.file, e.identity) for e in entries_of(ratcheted)}
    assert ("class", "src/a.py", "a") in keys


def test_compare_pinned_bump_raises_ceiling_below_fence() -> None:
    bump = Bump(to=5, reason="temporary regrowth", actor="interactive", ack="handle:senkichi")
    pin = BaselineEntry(
        kind="class",
        identity="a",
        file="src/a.py",
        member_count=3,
        boundary=6.0,
        bumps=(bump,),
        pinned=True,
    )
    findings, ratcheted = compare(
        (_verdict("a", 5, boundary=6.0, saturated=False),),
        _doc_with_entries(pin),
    )
    assert findings == []
    assert entries_of(ratcheted)[0].bumps == (bump,)


def test_compare_pinned_ceiling_capped_at_fence() -> None:
    pin = BaselineEntry(
        kind="class",
        identity="a",
        file="src/a.py",
        member_count=50,
        boundary=6.0,
        pinned=True,
    )
    findings, _ratcheted = compare(
        (_verdict("a", 15, boundary=6.0, saturated=True),),
        _doc_with_entries(pin),
    )
    assert len(findings) == 1
    assert findings[0].severity == "block"
    assert "pinned ceiling" in findings[0].message


def test_compare_ratchet_never_creates_pinned_rows() -> None:
    entry = BaselineEntry(
        kind="class", identity="a", file="src/a.py", member_count=10, boundary=6.0
    )
    doc = _doc_with_entries(entry)
    _findings, ratcheted = compare((_verdict("a", 10, boundary=6.0, saturated=True),), doc)
    assert all(not e.pinned for e in entries_of(ratcheted))


def test_pinned_flag_round_trips_dumps_loads() -> None:
    pin = BaselineEntry(
        kind="class",
        identity="a",
        file="src/a.py",
        member_count=5,
        boundary=6.0,
        pinned=True,
    )
    plain = BaselineEntry(
        kind="class", identity="b", file="src/b.py", member_count=10, boundary=6.0
    )
    reloaded = loads(dumps(_doc_with_entries(pin, plain)))
    by_identity = {e.identity: e for e in entries_of(reloaded)}
    assert by_identity["a"].pinned is True
    assert by_identity["b"].pinned is False
    parsed = json.loads(dumps(_doc_with_entries(plain)))
    assert "pinned" not in parsed["entries"][0]


def test_loads_rejects_non_bool_pinned() -> None:
    doc = _doc_with_entries(
        BaselineEntry(kind="class", identity="a", file="src/a.py", member_count=5, boundary=6.0)
    )
    doc["entries"][0]["pinned"] = "yes"  # type: ignore[index]
    with pytest.raises(TamperError):
        loads(json.dumps(doc))


def test_tamper_clean_for_pinned_ceiling_above_actual() -> None:
    pin = BaselineEntry(
        kind="class",
        identity="a",
        file="src/a.py",
        member_count=5,
        boundary=6.0,
        pinned=True,
    )
    findings = check_tamper(
        (_verdict("a", 3, boundary=6.0, saturated=False),),
        _doc_with_entries(pin),
    )
    assert findings == []


def test_tamper_still_flags_invalid_bump_on_pinned_entry() -> None:
    bump = Bump(to=8, reason="spike", actor="worker", ack="")
    pin = BaselineEntry(
        kind="class",
        identity="a",
        file="src/a.py",
        member_count=5,
        boundary=6.0,
        bumps=(bump,),
        pinned=True,
    )
    findings = check_tamper(
        (_verdict("a", 3, boundary=6.0, saturated=False),),
        _doc_with_entries(pin),
    )
    assert len(findings) == 1
    assert findings[0].severity == "error"
    assert "G4" in findings[0].message


def test_ratchet_tamper_flags_removed_pinned_entry() -> None:
    pin = BaselineEntry(
        kind="class",
        identity="a",
        file="src/a.py",
        member_count=5,
        boundary=6.0,
        pinned=True,
    )
    previous = _doc_with_entries(pin)
    current = _doc_with_entries()

    findings = check_ratchet_tamper(previous, current, live_verdicts=None)

    assert len(findings) == 1
    assert findings[0].severity == "error"
    assert "pinned" in findings[0].message
    assert findings[0].identity == "a"


def test_ratchet_tamper_flags_unpinned_entry() -> None:
    previous = _doc_with_entries(
        BaselineEntry(
            kind="class",
            identity="a",
            file="src/a.py",
            member_count=5,
            boundary=6.0,
            pinned=True,
        )
    )
    current = _doc_with_entries(
        BaselineEntry(kind="class", identity="a", file="src/a.py", member_count=5, boundary=6.0)
    )

    findings = check_ratchet_tamper(previous, current, live_verdicts=None)

    assert len(findings) == 1
    assert "pinned" in findings[0].message


def test_ratchet_tamper_flags_member_count_rise_on_pinned_entry() -> None:
    previous = _doc_with_entries(
        BaselineEntry(
            kind="class",
            identity="a",
            file="src/a.py",
            member_count=5,
            boundary=6.0,
            pinned=True,
        )
    )
    current = _doc_with_entries(
        BaselineEntry(
            kind="class",
            identity="a",
            file="src/a.py",
            member_count=8,
            boundary=6.0,
            pinned=True,
        )
    )
    findings = check_ratchet_tamper(previous, current, live_verdicts=None)
    assert len(findings) == 1
    assert "rose" in findings[0].message


def test_ratchet_tamper_clean_when_pinned_entry_unchanged() -> None:
    pin = BaselineEntry(
        kind="class",
        identity="a",
        file="src/a.py",
        member_count=5,
        boundary=6.0,
        pinned=True,
    )
    doc = _doc_with_entries(pin)
    assert check_ratchet_tamper(doc, doc, live_verdicts=None) == []


def test_ratchet_tamper_pin_removal_sanctioned_on_regen() -> None:
    live_verdicts = (_verdict("big", 20, boundary=17.0, saturated=True),)
    previous = generate(live_verdicts, generated_by="x", generated_at="t1", floor=4)
    previous["entries"].append(  # type: ignore[union-attr]
        {
            "kind": "class",
            "identity": "a",
            "file": "src/a.py",
            "member_count": 5,
            "boundary": 6.0,
            "bumps": [],
            "pinned": True,
        }
    )
    regenerated = generate(live_verdicts, generated_by="x", generated_at="t2", floor=4)
    assert entries_of(regenerated) != entries_of(previous)

    assert check_ratchet_tamper(previous, regenerated, live_verdicts=live_verdicts) == []


def _class_source(name: str, count: int) -> str:
    methods = "\n".join(f"    def m{i}x(self): pass" for i in range(count))
    return f"\nclass {name}:\n{methods}\n"


def _build_repo(root: Path) -> None:
    (root / "src" / "pkg").mkdir(parents=True)
    for name, count in (("A", 2), ("B", 3), ("C", 4), ("Big", 20)):
        (root / "src" / "pkg" / f"{name.lower()}.py").write_text(
            _class_source(name, count), encoding="utf-8"
        )


def _freeze_baseline(root: Path) -> None:
    excludes = load_excludes(root)
    scan = scan_tree(root, excludes)
    kinds = sorted({p.kind for p in scan.points})
    verdicts = saturate_all(scan.points, kinds)
    document = generate(verdicts, generated_by="test", generated_at="t", floor=4)
    baseline_dir.dump(document, root / BASELINE_DIRNAME)


def _pin_entry(root: Path, *, identity: str, file: str, member_count: int) -> None:
    document = baseline_dir.load(root / BASELINE_DIRNAME)
    document["entries"].append(  # type: ignore[union-attr]
        {
            "kind": "class",
            "identity": identity,
            "file": file,
            "member_count": member_count,
            "boundary": 7.0,
            "bumps": [],
            "pinned": True,
        }
    )
    baseline_dir.dump(document, root / BASELINE_DIRNAME)


def test_check_tree_blocks_pinned_class_growth_below_fence(tmp_path: Path) -> None:
    _build_repo(tmp_path)
    _freeze_baseline(tmp_path)
    _pin_entry(tmp_path, identity="A", file="src/pkg/a.py", member_count=2)

    (tmp_path / "src" / "pkg" / "a.py").write_text(_class_source("A", 3), encoding="utf-8")

    findings = check_tree(tmp_path)

    block_findings = [f for f in findings if f.severity == "block"]
    assert len(block_findings) == 1
    assert block_findings[0].identity == "A"
    assert block_findings[0].file == "src/pkg/a.py"
    assert "pinned ceiling 2" in block_findings[0].message
    assert check_file("src/pkg/a.py", tmp_path)[0].severity == "block"


def test_check_tree_same_growth_without_pin_reports_nothing(tmp_path: Path) -> None:
    _build_repo(tmp_path)
    _freeze_baseline(tmp_path)

    (tmp_path / "src" / "pkg" / "a.py").write_text(_class_source("A", 3), encoding="utf-8")

    assert check_tree(tmp_path) == []


def test_check_tree_pin_with_headroom_allows_growth_up_to_ceiling(tmp_path: Path) -> None:
    _build_repo(tmp_path)
    _freeze_baseline(tmp_path)
    _pin_entry(tmp_path, identity="A", file="src/pkg/a.py", member_count=4)

    (tmp_path / "src" / "pkg" / "a.py").write_text(_class_source("A", 4), encoding="utf-8")
    assert check_tree(tmp_path) == []

    (tmp_path / "src" / "pkg" / "a.py").write_text(_class_source("A", 5), encoding="utf-8")
    findings = check_tree(tmp_path)
    assert [f.identity for f in findings if f.severity == "block"] == ["A"]


def test_baseline_ratchet_cli_lowers_pinned_row_and_never_deletes_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _build_repo(tmp_path)
    _freeze_baseline(tmp_path)
    _pin_entry(tmp_path, identity="A", file="src/pkg/a.py", member_count=2)

    (tmp_path / "src" / "pkg" / "a.py").write_text(_class_source("A", 1), encoding="utf-8")
    (tmp_path / "src" / "pkg" / "b.py").write_text(_class_source("B", 2), encoding="utf-8")

    rc = main(["baseline", "--ratchet", "--root", str(tmp_path)])

    assert rc == 0
    document = baseline_dir.load(tmp_path / BASELINE_DIRNAME)
    entries = {(e.identity): e for e in entries_of(document)}
    assert entries["A"].pinned is True
    assert entries["A"].member_count == 1
    assert "B" not in entries
    assert "Big" in entries

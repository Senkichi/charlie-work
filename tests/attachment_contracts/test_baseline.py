from __future__ import annotations

import json

from charlie_work.attachment_contracts.baseline import (
    KIND_STATS_KEY,
    TamperError,
    compare,
    dumps,
    entries_of,
    generate,
    kind_stats_of,
    load,
    loads,
    validate_bump,
    with_kind_stats,
)
from charlie_work.attachment_contracts.tamper import check_tamper
from charlie_work.attachment_contracts.model import (
    AttachmentPoint,
    BaselineEntry,
    Bump,
    KindStats,
    SaturationVerdict,
)


def _point(identity: str, count: int, file: str | None = None) -> AttachmentPoint:
    return AttachmentPoint(
        kind="class",
        identity=identity,
        file=file or f"src/{identity}.py",
        members=tuple(f"m{i}" for i in range(count)),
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


def test_generate_includes_only_saturated_points() -> None:
    verdicts = (
        _verdict("a", 10, saturated=True),
        _verdict("b", 2, saturated=False),
    )
    doc = generate(
        verdicts,
        generated_by="charlie_work.attachment_contracts 0.1.0",
        generated_at="2026-08-24T00:00:00Z",
        floor=4,
    )
    assert len(doc["entries"]) == 1
    assert doc["entries"][0]["identity"] == "a"
    assert doc["version"] == 1
    assert doc["floor"] == 4


def test_generate_entries_sorted_by_kind_file_identity() -> None:
    v_b = _verdict("b_point", 10, saturated=True)
    v_a = _verdict("a_point", 10, saturated=True)
    doc = generate((v_b, v_a), generated_by="x", generated_at="t", floor=4)
    idents = [e["identity"] for e in doc["entries"]]
    assert idents == ["a_point", "b_point"]


def test_dumps_is_deterministic() -> None:
    verdicts = (_verdict("z", 10), _verdict("a", 10))
    doc = generate(verdicts, generated_by="x", generated_at="t", floor=4)
    text1 = dumps(doc)
    text2 = dumps(doc)
    assert text1 == text2
    assert text1.endswith("\n")
    parsed = json.loads(text1)
    assert list(parsed.keys()) == sorted(parsed.keys())
    assert [e["identity"] for e in parsed["entries"]] == ["a", "z"]


def test_round_trip_generate_dumps_loads_entries_of() -> None:
    verdicts = (_verdict("a", 10, boundary=6.0),)
    doc = generate(verdicts, generated_by="x", generated_at="t", floor=4)
    text = dumps(doc)
    reloaded = loads(text)
    entries = entries_of(reloaded)
    assert len(entries) == 1
    assert entries[0] == BaselineEntry(
        kind="class", identity="a", file="src/a.py", member_count=10, boundary=6.0, bumps=()
    )


def test_round_trip_preserves_bumps() -> None:
    bump = Bump(to=20, reason="temporary spike", actor="worker", ack="issue#999")
    entry = BaselineEntry(
        kind="class", identity="a", file="src/a.py", member_count=10, boundary=6.0, bumps=(bump,)
    )
    doc = {
        "version": 1,
        "generated_by": "x",
        "generated_at": "t",
        "floor": 4,
        "entries": [
            {
                "kind": entry.kind,
                "identity": entry.identity,
                "file": entry.file,
                "member_count": entry.member_count,
                "boundary": entry.boundary,
                "bumps": [
                    {"to": bump.to, "reason": bump.reason, "actor": bump.actor, "ack": bump.ack}
                ],
            }
        ],
    }
    reloaded = loads(dumps(doc))
    entries = entries_of(reloaded)
    assert entries[0].bumps == (bump,)


def test_load_rejects_wrong_version() -> None:
    text = json.dumps(
        {"version": 2, "generated_by": "x", "generated_at": "t", "floor": 4, "entries": []}
    )
    import pytest

    with pytest.raises(Exception):
        loads(text)


def test_load_from_path(tmp_path) -> None:
    verdicts = (_verdict("a", 10),)
    doc = generate(verdicts, generated_by="x", generated_at="t", floor=4)
    path = tmp_path / ".attachment-budgets.json"
    path.write_text(dumps(doc), encoding="utf-8")
    reloaded = load(path)
    assert entries_of(reloaded)[0].identity == "a"


def test_worker_bump_without_ack_rejected() -> None:
    bump = Bump(to=20, reason="spike", actor="worker", ack="")
    error = validate_bump(bump)
    assert error is not None
    assert "G4" in error


def test_worker_bump_with_ack_accepted() -> None:
    bump = Bump(to=20, reason="spike", actor="worker", ack="issue#42")
    assert validate_bump(bump) is None


def test_interactive_bump_without_ack_rejected() -> None:
    bump = Bump(to=20, reason="reviewed and approved", actor="interactive", ack="")
    error = validate_bump(bump)
    assert error is not None
    assert "G4" in error


def test_interactive_bump_with_shaped_ack_accepted() -> None:
    bump = Bump(to=20, reason="reviewed and approved", actor="interactive", ack="handle:senkichi")
    assert validate_bump(bump) is None


def test_interactive_bump_with_junk_ack_rejected() -> None:
    bump = Bump(to=20, reason="reviewed and approved", actor="interactive", ack="x")
    error = validate_bump(bump)
    assert error is not None
    assert "G4" in error


def test_worker_bump_with_junk_ack_rejected() -> None:
    bump = Bump(to=20, reason="spike", actor="worker", ack="x")
    error = validate_bump(bump)
    assert error is not None
    assert "G4" in error


def test_worker_bump_with_issue_number_ack_accepted() -> None:
    bump = Bump(to=20, reason="spike", actor="worker", ack="#42")
    assert validate_bump(bump) is None


def test_worker_bump_with_owner_repo_issue_ack_accepted() -> None:
    bump = Bump(to=20, reason="spike", actor="worker", ack="owner/repo#42")
    assert validate_bump(bump) is None


def test_worker_bump_with_url_ack_accepted() -> None:
    bump = Bump(to=20, reason="spike", actor="worker", ack="https://example.com/issues/1")
    assert validate_bump(bump) is None


def test_worker_bump_with_dispatch_handle_ack_accepted() -> None:
    bump = Bump(to=20, reason="spike", actor="worker", ack="dispatch:abc123")
    assert validate_bump(bump) is None


def test_bump_without_reason_rejected() -> None:
    bump = Bump(to=20, reason="   ", actor="interactive", ack="")
    error = validate_bump(bump)
    assert error is not None
    assert "reason" in error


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


def test_compare_blocks_point_above_baseline_with_no_bump() -> None:
    baseline_entry = BaselineEntry(
        kind="class", identity="a", file="src/a.py", member_count=10, boundary=6.0
    )
    doc = _doc_with_entries(baseline_entry)
    current = (_verdict("a", 15, saturated=True),)

    findings, ratcheted = compare(current, doc)

    assert len(findings) == 1
    assert findings[0].severity == "block"
    assert findings[0].identity == "a"
    ratcheted_entries = entries_of(ratcheted)
    assert ratcheted_entries[0].member_count == 10


def test_compare_ratchets_down_when_point_shrinks() -> None:
    baseline_entry = BaselineEntry(
        kind="class", identity="a", file="src/a.py", member_count=10, boundary=6.0
    )
    doc = _doc_with_entries(baseline_entry)
    current = (_verdict("a", 5, boundary=6.0, saturated=True),)

    findings, ratcheted = compare(current, doc)

    assert findings == []
    ratcheted_entries = entries_of(ratcheted)
    assert len(ratcheted_entries) == 1
    assert ratcheted_entries[0].member_count == 5


def test_compare_no_longer_saturated_drops_from_baseline() -> None:
    baseline_entry = BaselineEntry(
        kind="class", identity="a", file="src/a.py", member_count=10, boundary=6.0
    )
    doc = _doc_with_entries(baseline_entry)
    current = (_verdict("a", 3, boundary=6.0, saturated=False),)

    findings, ratcheted = compare(current, doc)

    assert findings == []
    assert entries_of(ratcheted) == ()


def test_compare_bump_raises_effective_ceiling() -> None:
    bump = Bump(to=20, reason="reviewed", actor="interactive", ack="handle:senkichi")
    baseline_entry = BaselineEntry(
        kind="class", identity="a", file="src/a.py", member_count=10, boundary=6.0, bumps=(bump,)
    )
    doc = _doc_with_entries(baseline_entry)
    current = (_verdict("a", 15, boundary=6.0, saturated=True),)

    findings, ratcheted = compare(current, doc)

    assert findings == []
    ratcheted_entries = entries_of(ratcheted)
    assert ratcheted_entries[0].member_count == 10
    assert ratcheted_entries[0].bumps == (bump,)


def test_compare_preserves_unknown_top_level_keys() -> None:
    baseline_entry = BaselineEntry(
        kind="class", identity="a", file="src/a.py", member_count=10, boundary=6.0
    )
    doc = {**_doc_with_entries(baseline_entry), "mode": "enforce"}
    current = (_verdict("a", 5, boundary=6.0, saturated=True),)

    _findings, ratcheted = compare(current, doc)

    assert ratcheted["mode"] == "enforce"


def test_compare_new_saturated_point_with_no_baseline_entry_blocks() -> None:
    doc = _doc_with_entries()
    current = (_verdict("new_point", 10, boundary=6.0, saturated=True),)

    findings, ratcheted = compare(current, doc)

    assert len(findings) == 1
    assert findings[0].severity == "block"
    assert findings[0].identity == "new_point"
    ratcheted_entries = entries_of(ratcheted)
    assert len(ratcheted_entries) == 1
    assert ratcheted_entries[0].identity == "new_point"


def test_tamper_detects_hand_raised_member_count() -> None:
    baseline_entry = BaselineEntry(
        kind="class", identity="a", file="src/a.py", member_count=50, boundary=6.0
    )
    doc = _doc_with_entries(baseline_entry)
    current = (_verdict("a", 10, boundary=6.0, saturated=True),)

    findings = check_tamper(current, doc)

    assert len(findings) == 1
    assert findings[0].severity == "error"
    assert "tamper" in findings[0].message


def test_tamper_clean_when_covered_by_matching_bump() -> None:
    bump = Bump(to=50, reason="reviewed spike", actor="interactive", ack="handle:senkichi")
    baseline_entry = BaselineEntry(
        kind="class", identity="a", file="src/a.py", member_count=50, boundary=6.0, bumps=(bump,)
    )
    doc = _doc_with_entries(baseline_entry)
    current = (_verdict("a", 10, boundary=6.0, saturated=True),)

    findings = check_tamper(current, doc)

    assert findings == []


def test_tamper_flags_invalid_worker_bump_even_if_count_consistent() -> None:
    bump = Bump(to=10, reason="spike", actor="worker", ack="")
    baseline_entry = BaselineEntry(
        kind="class", identity="a", file="src/a.py", member_count=10, boundary=6.0, bumps=(bump,)
    )
    doc = _doc_with_entries(baseline_entry)
    current = (_verdict("a", 10, boundary=6.0, saturated=True),)

    findings = check_tamper(current, doc)

    assert len(findings) == 1
    assert findings[0].severity == "error"
    assert "G4" in findings[0].message


def test_tamper_no_finding_when_matches_and_no_bumps() -> None:
    baseline_entry = BaselineEntry(
        kind="class", identity="a", file="src/a.py", member_count=10, boundary=6.0
    )
    doc = _doc_with_entries(baseline_entry)
    current = (_verdict("a", 10, boundary=6.0, saturated=True),)

    findings = check_tamper(current, doc)

    assert findings == []


def test_loads_rejects_duplicate_identity_entries() -> None:
    doc = _doc_with_entries(
        BaselineEntry(
            kind="class",
            identity="FakeGitHub",
            file="tests/test_worker.py",
            member_count=6,
            boundary=5.0,
        ),
        BaselineEntry(
            kind="class",
            identity="FakeGitHub",
            file="tests/test_worker.py",
            member_count=6,
            boundary=5.0,
        ),
    )
    text = dumps(doc)

    import pytest

    with pytest.raises(TamperError):
        loads(text)


def test_loads_rejects_entry_missing_required_key() -> None:
    doc = {
        "version": 1,
        "generated_by": "x",
        "generated_at": "t",
        "floor": 4,
        "entries": [{"kind": "class", "identity": "a", "file": "src/a.py", "boundary": 6.0}],
    }
    text = json.dumps(doc)

    import pytest

    with pytest.raises(TamperError):
        loads(text)


def test_loads_rejects_entry_with_non_numeric_member_count() -> None:
    doc = {
        "version": 1,
        "generated_by": "x",
        "generated_at": "t",
        "floor": 4,
        "entries": [
            {
                "kind": "class",
                "identity": "a",
                "file": "src/a.py",
                "member_count": "not-a-number",
                "boundary": 6.0,
                "bumps": [],
            }
        ],
    }
    text = json.dumps(doc)

    import pytest

    with pytest.raises(TamperError):
        loads(text)


def test_loads_rejects_bump_missing_required_key() -> None:
    doc = {
        "version": 1,
        "generated_by": "x",
        "generated_at": "t",
        "floor": 4,
        "entries": [
            {
                "kind": "class",
                "identity": "a",
                "file": "src/a.py",
                "member_count": 10,
                "boundary": 6.0,
                "bumps": [{"to": 20, "actor": "worker"}],
            }
        ],
    }
    text = json.dumps(doc)

    import pytest

    with pytest.raises(TamperError):
        loads(text)


def test_loads_allows_same_identity_in_different_files() -> None:
    doc = _doc_with_entries(
        BaselineEntry(
            kind="class",
            identity="FakeGitHub",
            file="tests/_fakes_github.py",
            member_count=45,
            boundary=5.0,
        ),
        BaselineEntry(
            kind="class",
            identity="FakeGitHub",
            file="tests/_reconcile_fixtures.py",
            member_count=10,
            boundary=5.0,
        ),
    )
    text = dumps(doc)

    reloaded = loads(text)
    assert len(entries_of(reloaded)) == 2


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


def test_generate_persists_kind_stats_derived_from_verdicts() -> None:
    verdicts = (
        _verdict_kind("big", 20, "class", boundary=17.0, saturated=True),
        _verdict_kind("bigmod", 50, "test_module", boundary=40.0, saturated=True),
        _verdict_kind("small", 2, "class", boundary=17.0, saturated=False),
    )
    doc = generate(verdicts, generated_by="x", generated_at="t", floor=4)
    stats = kind_stats_of(doc)
    assert set(stats) == {"class", "test_module"}
    assert stats["class"] == KindStats(kind="class", q3=14.0, iqr=2.0, boundary=17.0, population=4)
    assert stats["test_module"].boundary == 40.0


def test_kind_stats_of_empty_when_absent() -> None:
    doc = _doc_with_entries()
    assert kind_stats_of(doc) == {}


def test_kind_stats_round_trips_through_dumps_loads() -> None:
    verdicts = (_verdict_kind("big", 20, "class", boundary=17.0, saturated=True),)
    doc = generate(verdicts, generated_by="x", generated_at="t", floor=4)
    reloaded = loads(dumps(doc))
    assert kind_stats_of(reloaded)["class"].boundary == 17.0


def test_dumps_does_not_add_kind_stats_null_for_old_baseline() -> None:
    old = _doc_with_entries(
        BaselineEntry(kind="class", identity="a", file="src/a.py", member_count=10, boundary=6.0)
    )
    text = dumps(old)
    assert KIND_STATS_KEY not in json.loads(text)
    assert kind_stats_of(loads(text)) == {}


def test_loads_rejects_malformed_kind_stats_missing_field() -> None:
    doc = _doc_with_entries()
    doc[KIND_STATS_KEY] = {"class": {"q3": 8.0, "iqr": 6.0}}
    import pytest

    with pytest.raises(TamperError):
        loads(dumps(doc))


def test_loads_rejects_kind_stats_not_object() -> None:
    doc = _doc_with_entries()
    doc[KIND_STATS_KEY] = "not-an-object"
    import pytest

    with pytest.raises(TamperError):
        loads(json.dumps(doc))


def test_compare_preserves_kind_stats_verbatim_on_ratchet() -> None:
    baseline_entry = BaselineEntry(
        kind="class", identity="a", file="src/a.py", member_count=10, boundary=17.0
    )
    doc = {
        **_doc_with_entries(baseline_entry),
        KIND_STATS_KEY: {"class": {"q3": 14.0, "iqr": 2.0, "boundary": 17.0, "population": 8}},
    }
    current = (_verdict_kind("a", 5, "class", boundary=17.0, saturated=True),)
    _findings, ratcheted = compare(current, doc)
    assert kind_stats_of(ratcheted)["class"].boundary == 17.0
    assert ratcheted[KIND_STATS_KEY] == doc[KIND_STATS_KEY]


def test_with_kind_stats_recomputes_from_verdicts() -> None:
    doc = {
        **_doc_with_entries(),
        KIND_STATS_KEY: {"class": {"q3": 14.0, "iqr": 2.0, "boundary": 17.0, "population": 8}},
    }
    verdicts = (_verdict_kind("big", 20, "class", boundary=15.5, saturated=True),)
    refrozen = with_kind_stats(doc, verdicts, generated_at="t2")
    assert kind_stats_of(refrozen)["class"].boundary == 15.5
    assert refrozen["generated_at"] == "t2"
    assert kind_stats_of(doc)["class"].boundary == 17.0
    assert doc["generated_at"] == "t"

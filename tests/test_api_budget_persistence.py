from __future__ import annotations

import json
from pathlib import Path

import pytest

from charlie_work import api_budget
from charlie_work.api_budget import (
    DayBucket,
    Ledger,
    Usage,
    ledger_path,
    load_ledger,
    save_ledger,
    settle_session,
)

from _api_budget_unit_fixtures import _entry


def test_save_then_load_roundtrip(tmp_path: Path) -> None:
    entry = _entry()
    ledger = settle_session(Ledger(), entry)
    path = ledger_path(tmp_path)
    save_ledger(path, ledger)
    loaded = load_ledger(path)
    assert loaded.lifetime_usd == pytest.approx(ledger.lifetime_usd)
    assert dict(loaded.days) == dict(ledger.days)
    assert len(loaded.sessions) == 1
    assert loaded.sessions[0] == entry


def test_load_ledger_missing_file_returns_empty(tmp_path: Path) -> None:
    ledger = load_ledger(ledger_path(tmp_path))
    assert ledger == Ledger()


def test_load_ledger_corrupt_file_preserves_original_and_recovers_empty(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = ledger_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not valid json", encoding="utf-8")
    with caplog.at_level("ERROR", logger="charlie_work.api_budget"):
        ledger = load_ledger(path)
    assert ledger == Ledger()
    remaining = list(tmp_path.glob("api-budget.json.corrupt-*"))
    assert len(remaining) == 1
    assert remaining[0].read_text(encoding="utf-8") == "{not valid json"
    assert not path.exists()
    assert any("unrecoverable" in rec.message for rec in caplog.records)


def test_load_ledger_partial_json_preserves_original(tmp_path: Path) -> None:
    path = ledger_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"days": {"2026-07-22": {', encoding="utf-8")
    ledger = load_ledger(path)
    assert ledger == Ledger()
    assert list(tmp_path.glob("api-budget.json.corrupt-*"))


def test_load_ledger_wrong_typed_lifetime_usd_quarantines(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = ledger_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    original = '{"lifetime_usd": "not-a-number", "days": {}, "sessions": []}'
    path.write_text(original, encoding="utf-8")
    with caplog.at_level("ERROR", logger="charlie_work.api_budget"):
        ledger = load_ledger(path)
    assert ledger == Ledger()
    remaining = list(tmp_path.glob("api-budget.json.corrupt-*"))
    assert len(remaining) == 1
    assert remaining[0].read_text(encoding="utf-8") == original
    assert not path.exists()
    assert any("unrecoverable" in rec.message for rec in caplog.records)


def test_load_ledger_wrong_typed_day_bucket_usd_quarantines(tmp_path: Path) -> None:
    path = ledger_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '{"lifetime_usd": 1.0, "days": {"2026-07-22": {"usd": ["bad"]}}, "sessions": []}',
        encoding="utf-8",
    )
    ledger = load_ledger(path)
    assert ledger == Ledger()
    assert list(tmp_path.glob("api-budget.json.corrupt-*"))


def test_load_ledger_wrong_typed_session_usd_drops_entry_leniently(tmp_path: Path) -> None:
    path = ledger_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '{"lifetime_usd": 0.0, "days": {}, "sessions": ['
        '{"issue": 1, "session_id": "s", "usd": {"x": 1}}]}',
        encoding="utf-8",
    )
    ledger = load_ledger(path)
    assert ledger == Ledger()
    assert not list(tmp_path.glob("api-budget.json.corrupt-*"))


def test_load_ledger_lenient_on_missing_keys(tmp_path: Path) -> None:
    path = ledger_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"version": 1}', encoding="utf-8")
    ledger = load_ledger(path)
    assert ledger == Ledger()


def test_save_ledger_uses_atomic_temp_replace(tmp_path: Path) -> None:
    path = ledger_path(tmp_path)
    save_ledger(path, settle_session(Ledger(), _entry()))
    assert not list(tmp_path.glob("*.tmp"))
    data = json.loads(path.read_text(encoding="utf-8"))
    assert "days" in data
    assert "lifetime_usd" in data
    assert "sessions" in data


def test_save_ledger_no_plain_open_write_on_ledger_path(tmp_path: Path) -> None:
    src = Path(api_budget.__file__).read_text(encoding="utf-8")
    assert "write_json_atomic" in src
    assert 'with_suffix(path.suffix + ".tmp")' not in src
    assert 'open(path, "w")' not in src
    assert "open(path, 'w')" not in src


def test_ledger_to_dict_and_schema(tmp_path: Path) -> None:
    entry = _entry()
    ledger = settle_session(Ledger(), entry)
    data = api_budget.ledger_to_dict(ledger)
    assert isinstance(data["days"], dict)
    day = data["days"]["2026-07-22"]
    assert set(day.keys()) == {"input_tokens", "output_tokens", "cached_tokens", "usd"}
    assert isinstance(data["sessions"], list)
    sess = data["sessions"][0]
    assert set(sess.keys()) == {
        "issue",
        "session_id",
        "provider",
        "model",
        "started_at",
        "ended_at",
        "input_tokens",
        "output_tokens",
        "cached_tokens",
        "usd",
        "duration_s",
        "outcome",
    }


def test_value_types_are_frozen() -> None:
    for obj in (Usage(), DayBucket(), _entry(), Ledger()):
        with pytest.raises(AttributeError):
            obj.input_tokens = 999  # type: ignore[misc]
            obj.usd = 999.0  # type: ignore[misc]

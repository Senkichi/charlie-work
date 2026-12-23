from __future__ import annotations

from pathlib import Path

import pytest

from charlie_work import api_budget
from charlie_work.api_budget import SessionEntry, ledger_path, load_ledger

from _api_budget_unit_fixtures import (
    _api_worker_view,
    _provider,
    _result_event,
    _write_api_sidecar,
    _write_events,
)


def test_reap_sidecar_settles_api_session_into_ledger(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    state_dir = tmp_path / "state"
    _write_api_sidecar(sessions_dir, 42, "example")
    _write_events(
        sessions_dir,
        42,
        [_result_event(input_tokens=1_000_000, output_tokens=200_000, cache_read=500_000)],
    )
    provider = _provider()
    api_config = type("C", (), {"providers": {"example": provider}})()
    view = _api_worker_view(sessions_dir, 42, "example")

    view.reap_sidecar(sessions_dir, api_config=api_config, state_dir=state_dir)

    ledger = load_ledger(ledger_path(state_dir))
    assert len(ledger.sessions) == 1
    entry = ledger.sessions[0]
    assert entry.issue == 42
    assert entry.provider == "example"
    assert entry.model == "example-model"
    assert entry.input_tokens == 1_000_000
    assert entry.output_tokens == 200_000
    assert entry.cached_tokens == 500_000
    assert entry.usd == pytest.approx(6.15)
    assert ledger.lifetime_usd == pytest.approx(6.15)
    from charlie_work.claude_code import _sidecar_path

    assert not _sidecar_path(sessions_dir, 42, "api").exists()


def test_reap_sidecar_settlement_is_idempotent_across_reaps(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    state_dir = tmp_path / "state"
    _write_api_sidecar(sessions_dir, 42, "example")
    _write_events(sessions_dir, 42, [_result_event(input_tokens=1_000_000, output_tokens=0)])
    provider = _provider()
    api_config = type("C", (), {"providers": {"example": provider}})()
    view = _api_worker_view(sessions_dir, 42, "example")
    view.reap_sidecar(sessions_dir, api_config=api_config, state_dir=state_dir)
    _write_api_sidecar(sessions_dir, 42, "example")
    view.reap_sidecar(sessions_dir, api_config=api_config, state_dir=state_dir)

    ledger = load_ledger(ledger_path(state_dir))
    assert len(ledger.sessions) == 1
    assert ledger.lifetime_usd == pytest.approx(3.0)


def test_reap_sidecar_without_api_config_skips_settlement(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    state_dir = tmp_path / "state"
    _write_api_sidecar(sessions_dir, 42, "example")
    _write_events(sessions_dir, 42, [_result_event(input_tokens=1_000_000, output_tokens=0)])
    view = _api_worker_view(sessions_dir, 42, "example")

    view.reap_sidecar(sessions_dir)

    assert not ledger_path(state_dir).exists()
    from charlie_work.claude_code import _sidecar_path

    assert not _sidecar_path(sessions_dir, 42, "api").exists()


def test_reap_sidecar_unknown_provider_skips_settlement(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    state_dir = tmp_path / "state"
    _write_api_sidecar(sessions_dir, 42, "ghost")
    _write_events(sessions_dir, 42, [_result_event(input_tokens=1_000_000, output_tokens=0)])
    provider = _provider()
    api_config = type("C", (), {"providers": {"example": provider}})()
    view = _api_worker_view(sessions_dir, 42, "ghost")

    view.reap_sidecar(sessions_dir, api_config=api_config, state_dir=state_dir)

    assert not ledger_path(state_dir).exists()
    from charlie_work.claude_code import _sidecar_path

    assert not _sidecar_path(sessions_dir, 42, "api").exists()


def test_reap_sidecar_settlement_failure_does_not_break_reap(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    sessions_dir = tmp_path / "sessions"
    _write_api_sidecar(sessions_dir, 42, "example")
    _write_events(sessions_dir, 42, [_result_event(input_tokens=1_000_000, output_tokens=0)])
    provider = _provider()
    api_config = type("C", (), {"providers": {"example": provider}})()
    view = _api_worker_view(sessions_dir, 42, "example")
    state_dir_bad = tmp_path / "blocker"
    state_dir_bad.write_text("i am a file, not a dir", encoding="utf-8")

    with caplog.at_level("WARNING", logger="charlie_work.worker"):
        view.reap_sidecar(sessions_dir, api_config=api_config, state_dir=state_dir_bad)

    from charlie_work.claude_code import _sidecar_path

    assert not _sidecar_path(sessions_dir, 42, "api").exists()
    assert any("settlement failed" in rec.message for rec in caplog.records)


def test_reap_sidecar_settlement_uses_locked_settle_to_disk(tmp_path: Path, monkeypatch) -> None:
    sessions_dir = tmp_path / "sessions"
    state_dir = tmp_path / "state"
    _write_api_sidecar(sessions_dir, 42, "example")
    _write_events(sessions_dir, 42, [_result_event(input_tokens=1_000_000, output_tokens=0)])
    provider = _provider()
    api_config = type("C", (), {"providers": {"example": provider}})()
    view = _api_worker_view(sessions_dir, 42, "example")

    captured: list = []
    real = api_budget.settle_session_to_disk

    def spy(path: Path, entry: SessionEntry) -> bool:
        captured.append((path, entry))
        return real(path, entry)

    monkeypatch.setattr(api_budget, "settle_session_to_disk", spy)

    view.reap_sidecar(sessions_dir, api_config=api_config, state_dir=state_dir)

    assert len(captured) == 1
    assert captured[0][0] == ledger_path(state_dir)
    assert captured[0][1].issue == 42

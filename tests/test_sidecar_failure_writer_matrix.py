"""Pin the four harnesses' Sidecar failure-classification writers as one matrix."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from charlie_work import adapter_fate_profile, claude_code, role_quota_ledger
from charlie_work.config import OrchestratorConfig

NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
CONFIG = OrchestratorConfig()
THROTTLED_UNTIL = "2026-01-02T03:20:35Z"
PLAIN_LOG = "all good\n"
THROTTLE_LOG = "Error: 429 Too Many Requests: rate limit exceeded\n"
OPENCODE_THROTTLE_LOG = (
    '{"type":"error","error":{"name":"APIError","data":{"message":"Rate limit exceeded",'
    '"statusCode":429,"isRetryable":true}}}\n'
)
HARNESS_AUTH_LOG = "Error: Not logged in. Run `devin auth login` to authenticate.\n"

KIND_ROWS = (
    ("devin", "issue-9.json", "devin", "devin_failure_classification"),
    ("claude-code", "issue-9.claude.json", "claude", "worker_failure_classification"),
    ("api", "issue-9.api.json", "api", "worker_failure_classification"),
    ("opencode", "issue-9.opencode.json", "opencode", "worker_failure_classification"),
)


def _matrix_rows(
    *cases: str, kinds: tuple[tuple[str, str, str, str], ...] = KIND_ROWS
) -> list[pytest.ParameterSet]:
    return [
        pytest.param(*kind_row, case, id=f"{case}-{kind_row[0]}")
        for case in cases
        for kind_row in kinds
    ]


def _throttle_log(kind: str) -> str:
    return OPENCODE_THROTTLE_LOG if kind == "opencode" else THROTTLE_LOG


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")


def _seed_sidecar(
    sessions_dir: Path,
    sidecar_name: str,
    log_text: str | None,
    *,
    include_log_path: bool = True,
    failure_kind: str | None = None,
) -> tuple[Path, dict[str, Any]]:
    log_path = sessions_dir / "issue-9.log"
    if log_text is not None:
        log_path.write_text(log_text, encoding="utf-8")
    payload: dict[str, Any] = {"issue_number": 9, "pid": 123}
    if include_log_path:
        payload["log_path"] = str(log_path)
    payload["failure_kind"] = failure_kind
    sidecar = sessions_dir / sidecar_name
    _write_json(sidecar, payload)
    return sidecar, payload


def _write_terminal(sessions_dir: Path, terminal_suffix: str, payload: dict[str, Any]) -> None:
    _write_json(sessions_dir / f"issue-9.{terminal_suffix}.terminal.json", payload)


def _record_failure(
    kind: str,
    sessions_dir: Path,
    *,
    fallback_kind: str | None,
    config: OrchestratorConfig = CONFIG,
    session_completed: bool = False,
) -> tuple[str | None, str | None]:
    profile = adapter_fate_profile.profile_for(kind)
    assert profile is not None and profile.record_failure is not None
    return profile.record_failure(
        sessions_dir,
        9,
        fallback_kind=fallback_kind,
        config=config,
        session_completed=session_completed,
        now=NOW,
    )


def _sidecar_payload(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    return payload


def _assert_failure_kind_written(sidecar: Path, seeded: dict[str, Any], failure_kind: str) -> None:
    expected = dict(seeded)
    expected["failure_kind"] = failure_kind
    assert _sidecar_payload(sidecar) == expected


@pytest.fixture
def ledger_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[str | None, str | None, dict[str, Any]]]:
    calls: list[tuple[str | None, str | None, dict[str, Any]]] = []

    def record(
        _payload: dict[str, Any],
        failure_kind: str | None,
        until: str | None,
        **kwargs: Any,
    ) -> bool:
        calls.append((failure_kind, until, kwargs))
        return True

    monkeypatch.setattr(role_quota_ledger, "record_classified_death", record)
    return calls


@pytest.mark.parametrize(
    ("kind", "sidecar_name", "terminal_suffix", "_source", "case"),
    _matrix_rows("missing", "unreadable", "not_a_dict", "completion_proven", "nothing_classified"),
)
def test_failure_writer_matrix_rows_that_classify_nothing(
    tmp_path: Path,
    ledger_calls: list[tuple[str | None, str | None, dict[str, Any]]],
    kind: str,
    sidecar_name: str,
    terminal_suffix: str,
    _source: str,
    case: str,
) -> None:
    sidecar = tmp_path / sidecar_name
    seeded: dict[str, Any] | None = None
    before = b""
    if case == "unreadable":
        sidecar.write_text("{not json", encoding="utf-8")
    elif case == "not_a_dict":
        sidecar.write_text("[]", encoding="utf-8")
    elif case == "completion_proven":
        sidecar, seeded = _seed_sidecar(tmp_path, sidecar_name, _throttle_log(kind))
        _write_terminal(
            tmp_path,
            terminal_suffix,
            {"pid": 123, "exit_code": 0, "worker_outcome": {"status": "done"}},
        )
    elif case == "nothing_classified":
        sidecar, seeded = _seed_sidecar(tmp_path, sidecar_name, PLAIN_LOG)

    if case != "missing":
        before = sidecar.read_bytes()

    assert _record_failure(kind, tmp_path, fallback_kind=None) == (None, None)

    if case == "missing":
        assert not sidecar.exists()
    else:
        assert sidecar.read_bytes() == before
        if seeded is not None:
            assert json.loads(sidecar.read_text(encoding="utf-8")) == seeded
    assert ledger_calls == []


@pytest.mark.parametrize(
    ("kind", "sidecar_name", "_terminal_suffix", "_source", "_case"),
    _matrix_rows("already_classified"),
)
def test_failure_writer_matrix_already_classified(
    tmp_path: Path,
    ledger_calls: list[tuple[str | None, str | None, dict[str, Any]]],
    kind: str,
    sidecar_name: str,
    _terminal_suffix: str,
    _source: str,
    _case: str,
) -> None:
    sidecar, _seeded = _seed_sidecar(
        tmp_path, sidecar_name, _throttle_log(kind), failure_kind="stalled"
    )
    before = sidecar.read_bytes()

    assert _record_failure(kind, tmp_path, fallback_kind=None) == ("stalled", None)
    assert sidecar.read_bytes() == before
    assert ledger_calls == []


@pytest.mark.parametrize(
    ("kind", "sidecar_name", "_terminal_suffix", "source", "case"),
    _matrix_rows("throttle", "throttle_beats_fallback"),
)
def test_failure_writer_matrix_throttle_rows(
    tmp_path: Path,
    ledger_calls: list[tuple[str | None, str | None, dict[str, Any]]],
    kind: str,
    sidecar_name: str,
    _terminal_suffix: str,
    source: str,
    case: str,
) -> None:
    sidecar, seeded = _seed_sidecar(tmp_path, sidecar_name, _throttle_log(kind))
    fallback_kind = "stalled" if case == "throttle_beats_fallback" else None

    assert _record_failure(kind, tmp_path, fallback_kind=fallback_kind) == (
        "rate_limited",
        THROTTLED_UNTIL,
    )
    _assert_failure_kind_written(sidecar, seeded, "rate_limited")
    assert ledger_calls == [("rate_limited", THROTTLED_UNTIL, {"source": source})]


@pytest.mark.parametrize(
    ("kind", "sidecar_name", "terminal_suffix", "source", "case"),
    _matrix_rows(
        "completion_proven_with_fallback", "fallback_only", "session_completed", "no_log_path"
    ),
)
def test_failure_writer_matrix_fallback_rows(
    tmp_path: Path,
    ledger_calls: list[tuple[str | None, str | None, dict[str, Any]]],
    kind: str,
    sidecar_name: str,
    terminal_suffix: str,
    source: str,
    case: str,
) -> None:
    include_log_path = case != "no_log_path"
    log_text = PLAIN_LOG if case == "fallback_only" else _throttle_log(kind)
    sidecar, seeded = _seed_sidecar(
        tmp_path, sidecar_name, log_text, include_log_path=include_log_path
    )
    if case == "completion_proven_with_fallback":
        _write_terminal(
            tmp_path,
            terminal_suffix,
            {"pid": 123, "exit_code": 0, "worker_outcome": {"status": "done"}},
        )

    assert _record_failure(
        kind,
        tmp_path,
        fallback_kind="stalled",
        session_completed=case == "session_completed",
    ) == ("stalled", None)
    _assert_failure_kind_written(sidecar, seeded, "stalled")
    assert ledger_calls == [("stalled", None, {"source": source})]


@pytest.mark.parametrize(
    "case",
    [
        pytest.param("harness_auth_allowed", id="harness_auth_allowed"),
        pytest.param("harness_auth_kill_switch_off", id="harness_auth_kill_switch_off"),
        pytest.param("harness_auth_exit_zero", id="harness_auth_exit_zero"),
        pytest.param("harness_auth_exit_unknown", id="harness_auth_exit_unknown"),
        pytest.param("harness_auth_exit_nonzero", id="harness_auth_exit_nonzero"),
    ],
)
def test_devin_failure_writer_matrix_harness_auth_rows(
    tmp_path: Path,
    ledger_calls: list[tuple[str | None, str | None, dict[str, Any]]],
    case: str,
) -> None:
    sidecar, seeded = _seed_sidecar(tmp_path, "issue-9.json", HARNESS_AUTH_LOG)
    before = sidecar.read_bytes()
    config = CONFIG
    if case == "harness_auth_kill_switch_off":
        config = replace(CONFIG, fleet=replace(CONFIG.fleet, harness_auth_block_enabled=False))
    terminal_by_case = {
        "harness_auth_exit_zero": {"pid": 123, "exit_code": 0},
        "harness_auth_exit_unknown": {"pid": 123, "exit_code": None},
        "harness_auth_exit_nonzero": {"pid": 123, "exit_code": 1},
    }
    if case in terminal_by_case:
        _write_terminal(tmp_path, "devin", terminal_by_case[case])

    result = _record_failure("devin", tmp_path, fallback_kind=None, config=config)

    if case in {"harness_auth_allowed", "harness_auth_exit_nonzero"}:
        assert result == ("harness_auth_failed", None)
        _assert_failure_kind_written(sidecar, seeded, "harness_auth_failed")
        assert ledger_calls == [
            (
                "harness_auth_failed",
                None,
                {
                    "source": "devin_failure_classification",
                    "harness": "devin-shell",
                    "evidence": HARNESS_AUTH_LOG.removesuffix("\n"),
                    "repo": None,
                },
            )
        ]
    else:
        assert result == (None, None)
        assert sidecar.read_bytes() == before
        assert ledger_calls == []


@pytest.mark.parametrize(
    ("kind", "sidecar_name", "_terminal_suffix", "_source", "_case"),
    _matrix_rows(
        "harness_auth_text_ignored",
        kinds=tuple(row for row in KIND_ROWS if row[0] != "devin"),
    ),
)
def test_failure_writer_matrix_harness_auth_text_ignored(
    tmp_path: Path,
    ledger_calls: list[tuple[str | None, str | None, dict[str, Any]]],
    kind: str,
    sidecar_name: str,
    _terminal_suffix: str,
    _source: str,
    _case: str,
) -> None:
    sidecar, seeded = _seed_sidecar(tmp_path, sidecar_name, HARNESS_AUTH_LOG)

    assert _record_failure(kind, tmp_path, fallback_kind=None) == (None, None)
    assert _sidecar_payload(sidecar) == seeded
    assert ledger_calls == []


def test_claude_record_writer_rejects_unknown_kind(tmp_path: Path) -> None:
    with pytest.raises(ValueError) as excinfo:
        claude_code.update_worker_record_with_failure_classification(
            tmp_path, 9, adapter_kind="not-a-harness"
        )

    assert str(excinfo.value) == "unknown adapter_kind 'not-a-harness'"

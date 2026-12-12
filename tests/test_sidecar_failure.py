"""Real-file coverage for the shared Sidecar failure writer."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from charlie_work import adapter_fate_profile, sidecar_failure
from charlie_work.config import OrchestratorConfig
from charlie_work.process_utils import worker_terminal_status_path

NOW = datetime.now(UTC).replace(microsecond=0)
SIDECAR_KINDS = ("devin", "claude-code", "api", "opencode")
THROTTLE_KINDS = ("devin", "claude-code", "api")
PLAIN_THROTTLE_LOG = (
    "Error: Reached overall message rate limit. Please try again later. "
    "Your limit will reset in 10 minutes.\n"
)
OPENCODE_THROTTLE_LOG = (
    '{"type":"error","error":{"name":"APIError","data":{"message":"Rate limit exceeded",'
    '"statusCode":429,"isRetryable":true}}}\n'
)


def _access(kind: str) -> adapter_fate_profile.SidecarAccess:
    profile = adapter_fate_profile.profile_for(kind)
    assert profile is not None
    assert profile.sidecar is not None
    return profile.sidecar


def _write_payload(path: Path, payload: dict[str, Any]) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")


def _throttle_log(kind: str) -> str:
    return OPENCODE_THROTTLE_LOG if kind == "opencode" else PLAIN_THROTTLE_LOG


def _seed_sidecar(
    sessions_dir: Path,
    kind: str,
    log_text: str,
    *,
    failure_kind: str | None = None,
) -> tuple[Path, dict[str, Any], Path]:
    log_path = sessions_dir / "issue-9.log"
    log_path.write_text(log_text, encoding="utf-8")
    payload: dict[str, Any] = {
        "issue_number": 9,
        "pid": 123,
        "log_path": str(log_path),
        "failure_kind": failure_kind,
    }
    sidecar_path = _access(kind).path(sessions_dir, 9)
    _write_payload(sidecar_path, payload)
    return sidecar_path, payload, log_path


def _write_terminal(sessions_dir: Path, kind: str, payload: dict[str, Any]) -> None:
    terminal_path = worker_terminal_status_path(sessions_dir, 9, _access(kind).terminal_suffix)
    _write_payload(terminal_path, payload)


def _sidecar_payload(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    return payload


@pytest.mark.parametrize("kind", SIDECAR_KINDS)
def test_missing_sidecar_returns_none(tmp_path: Path, kind: str) -> None:
    assert sidecar_failure.record_sidecar_failure(
        kind, tmp_path, 9, fallback_kind="stalled", now=NOW
    ) == (None, None)


@pytest.mark.parametrize("kind", THROTTLE_KINDS)
def test_throttle_tail_rewrites_failure_kind(tmp_path: Path, kind: str) -> None:
    sidecar_path, _seeded, log_path = _seed_sidecar(tmp_path, kind, PLAIN_THROTTLE_LOG)
    timestamp = NOW.timestamp()
    os.utime(log_path, (timestamp, timestamp))

    result = sidecar_failure.record_sidecar_failure(kind, tmp_path, 9, now=NOW)

    expected_until = (NOW + timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
    assert result == ("rate_limited", expected_until)
    assert _sidecar_payload(sidecar_path)["failure_kind"] == "rate_limited"


@pytest.mark.parametrize("kind", SIDECAR_KINDS)
def test_unknown_tail_uses_fallback(tmp_path: Path, kind: str) -> None:
    sidecar_path, _seeded, _log_path = _seed_sidecar(tmp_path, kind, "all good\n")

    result = sidecar_failure.record_sidecar_failure(
        kind, tmp_path, 9, fallback_kind="stalled", now=NOW
    )

    assert result == ("stalled", None)
    assert _sidecar_payload(sidecar_path)["failure_kind"] == "stalled"


@pytest.mark.parametrize("kind", SIDECAR_KINDS)
def test_already_classified_is_left_alone(tmp_path: Path, kind: str) -> None:
    sidecar_path, _seeded, _log_path = _seed_sidecar(
        tmp_path, kind, _throttle_log(kind), failure_kind="quota_exhausted"
    )
    before = sidecar_path.read_bytes()

    result = sidecar_failure.record_sidecar_failure(kind, tmp_path, 9, now=NOW)

    assert result == ("quota_exhausted", None)
    assert sidecar_path.read_bytes() == before


@pytest.mark.parametrize("kind", SIDECAR_KINDS)
def test_completed_terminal_record_skips_log_tail(tmp_path: Path, kind: str) -> None:
    sidecar_path, _seeded, _log_path = _seed_sidecar(tmp_path, kind, _throttle_log(kind))
    _write_terminal(
        tmp_path,
        kind,
        {"pid": 123, "exit_code": 0, "worker_outcome": {"status": "done"}},
    )

    result = sidecar_failure.record_sidecar_failure(
        kind, tmp_path, 9, fallback_kind="stalled", now=NOW
    )

    assert result == ("stalled", None)
    assert _sidecar_payload(sidecar_path)["failure_kind"] == "stalled"


@pytest.mark.parametrize("kind", ("command", "manual"))
def test_view_kind_without_sidecar_returns_none(tmp_path: Path, kind: str) -> None:
    assert sidecar_failure.record_sidecar_failure(
        kind, tmp_path, 9, fallback_kind="stalled", now=NOW
    ) == (None, None)


def test_unknown_view_kind_raises_value_error(tmp_path: Path) -> None:
    with pytest.raises(ValueError) as excinfo:
        sidecar_failure.record_sidecar_failure("not-a-harness", tmp_path, 9, now=NOW)

    assert str(excinfo.value) == "unknown adapter_kind 'not-a-harness'"


def _harness_auth_config(enabled: bool) -> OrchestratorConfig:
    config = OrchestratorConfig()
    return replace(config, fleet=replace(config.fleet, harness_auth_block_enabled=enabled))


@pytest.mark.parametrize(
    ("terminal", "config", "expected"),
    [
        pytest.param(
            None,
            _harness_auth_config(False),
            False,
            id="kill_switch_off",
        ),
        pytest.param(None, None, True, id="no_terminal_record"),
        pytest.param(
            {"pid": 999, "exit_code": 2},
            None,
            True,
            id="record_for_another_pid",
        ),
        pytest.param({"pid": 123, "exit_code": 0}, None, False, id="exit_zero"),
        pytest.param({"pid": 123, "exit_code": 2}, None, True, id="exit_two"),
        pytest.param({"pid": 123}, None, False, id="exit_missing"),
        pytest.param({"pid": 123, "exit_code": None}, None, False, id="exit_none"),
        pytest.param({"pid": 123, "exit_code": True}, None, False, id="exit_true"),
    ],
)
def test_harness_auth_allowed(
    tmp_path: Path,
    terminal: dict[str, Any] | None,
    config: OrchestratorConfig | None,
    expected: bool,
) -> None:
    if terminal is not None:
        _write_payload(tmp_path / "issue-9.devin.terminal.json", terminal)

    assert sidecar_failure._harness_auth_allowed(tmp_path, 9, "devin", 123, config) is expected

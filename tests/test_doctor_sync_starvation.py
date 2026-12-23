from __future__ import annotations

from pathlib import Path
from typing import Any

from charlie_work.doctor import DoctorCheck
from charlie_work.doctor_sync_starvation import _check_sync_starvation
from charlie_work.instrumentation import log_event


def _collect() -> tuple[list[DoctorCheck], Any]:
    checks: list[DoctorCheck] = []

    def add(name: str, ok: bool, detail: str, *, severity: str = "error") -> None:
        checks.append(DoctorCheck(name=name, ok=ok, detail=detail, severity=severity))

    return checks, add


def test_check_sync_starvation_surfaces_recent_event(tmp_path: Path) -> None:
    state_path = tmp_path / "self-deploy-state.json"
    log_event(
        state_path,
        "self_deploy_sync_starved",
        {
            "pending_seconds": 15000,
            "starvation_seconds": 14400,
            "live_count": 3,
            "from_sha": "abc123",
            "to_sha": "def456",
        },
    )

    checks, add = _collect()
    _check_sync_starvation(add, state_path)

    assert len(checks) == 1
    check = checks[0]
    assert check.name == "dependency sync starvation"
    assert check.ok is False
    assert check.severity == "warning"
    assert "1 self_deploy_sync_starved event(s)" in check.detail
    assert "15000s" in check.detail
    assert "14400s" in check.detail


def test_check_sync_starvation_counts_multiple_events(tmp_path: Path) -> None:
    state_path = tmp_path / "self-deploy-state.json"
    for pending in (14500, 16000):
        log_event(
            state_path,
            "self_deploy_sync_starved",
            {
                "pending_seconds": pending,
                "starvation_seconds": 14400,
                "live_count": 1,
            },
        )

    checks, add = _collect()
    _check_sync_starvation(add, state_path)

    assert len(checks) == 1
    assert "2 self_deploy_sync_starved event(s)" in checks[0].detail


def test_check_sync_starvation_silent_when_no_events(tmp_path: Path) -> None:
    checks, add = _collect()
    _check_sync_starvation(add, tmp_path / "self-deploy-state.json")

    assert checks == []

from __future__ import annotations

import datetime
import json
from pathlib import Path

from ci_fleet.provenance import (
    PROVENANCE_ESCALATION_THRESHOLD,
    REFUSAL_STATE_FILENAME,
    UNVERIFIED_ESCALATION_SECONDS,
)

from charlie_work.doctor import run_doctor
from charlie_work.paths import runtime_paths
from _doctor_fixtures import FakeDoctorGitHub, _config


def _collect_provenance_checks(fleet_dir: Path) -> list[tuple[str, bool, str, str]]:
    from charlie_work.doctor import _check_provenance_refusal_streak

    collected: list[tuple[str, bool, str, str]] = []

    def add(name: str, ok: bool, detail: str, *, severity: str = "error") -> None:
        collected.append((name, ok, detail, severity))

    _check_provenance_refusal_streak(add, fleet_dir_override=str(fleet_dir))
    return collected


def _write_refusal_streak(
    fleet_dir: Path,
    *,
    status: str,
    consecutive: int,
    span_seconds: float,
    detail: str = "test refusal detail",
) -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    payload = {
        "consecutive": consecutive,
        "first_seen": (now - datetime.timedelta(seconds=span_seconds)).isoformat(),
        "last_seen": now.isoformat(),
        "detail": detail,
        "status": status,
    }
    (fleet_dir / REFUSAL_STATE_FILENAME).write_text(json.dumps(payload), encoding="utf-8")


def test_provenance_probe_reports_ok_when_no_streak_file_exists(tmp_path: Path) -> None:
    checks = _collect_provenance_checks(tmp_path)
    assert len(checks) == 1
    name, ok, detail, _severity = checks[0]
    assert name == "ci_fleet provenance"
    assert ok is True
    assert "absent" in detail


def test_provenance_probe_flags_an_escalated_no_anchor_streak(tmp_path: Path) -> None:
    _write_refusal_streak(
        tmp_path,
        status="no_anchor",
        consecutive=4405,
        span_seconds=UNVERIFIED_ESCALATION_SECONDS + 3600,
        detail="provenance anchor is installed but could not determine an expected root",
    )
    checks = _collect_provenance_checks(tmp_path)
    assert len(checks) == 1
    name, ok, detail, severity = checks[0]
    assert name == "ci_fleet provenance"
    assert ok is False
    assert severity == "warning"
    assert "no_anchor" in detail
    assert "4405" in detail
    assert "could not determine an expected root" in detail


def test_provenance_probe_passes_a_sub_threshold_no_anchor_streak(tmp_path: Path) -> None:
    _write_refusal_streak(
        tmp_path,
        status="no_anchor",
        consecutive=5000,
        span_seconds=UNVERIFIED_ESCALATION_SECONDS - 3600,
    )
    checks = _collect_provenance_checks(tmp_path)
    assert len(checks) == 1
    _, ok, detail, _severity = checks[0]
    assert ok is True
    assert "below the escalation threshold" in detail


def test_provenance_probe_flags_an_escalated_mismatch_streak(tmp_path: Path) -> None:
    _write_refusal_streak(
        tmp_path,
        status="mismatch",
        consecutive=PROVENANCE_ESCALATION_THRESHOLD,
        span_seconds=60,
        detail="ci_fleet is imported from X but the provider declares Y",
    )
    checks = _collect_provenance_checks(tmp_path)
    assert len(checks) == 1
    _, ok, detail, severity = checks[0]
    assert ok is False
    assert severity == "warning"
    assert "mismatch" in detail


def test_provenance_probe_passes_a_sub_threshold_mismatch_streak(tmp_path: Path) -> None:
    _write_refusal_streak(
        tmp_path,
        status="mismatch",
        consecutive=PROVENANCE_ESCALATION_THRESHOLD - 1,
        span_seconds=UNVERIFIED_ESCALATION_SECONDS + 3600,
    )
    checks = _collect_provenance_checks(tmp_path)
    assert len(checks) == 1
    _, ok, detail, _severity = checks[0]
    assert ok is True
    assert "below the escalation threshold" in detail


def test_provenance_probe_notes_a_present_but_unparseable_file(tmp_path: Path) -> None:
    (tmp_path / REFUSAL_STATE_FILENAME).write_text("{not json", encoding="utf-8")
    checks = _collect_provenance_checks(tmp_path)
    assert len(checks) == 1
    _, ok, detail, _severity = checks[0]
    assert ok is True
    assert "did not parse" in detail


def test_run_doctor_wires_the_provenance_probe(tmp_path: Path) -> None:
    config = _config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeDoctorGitHub(labels=config.labels.all)
    _write_refusal_streak(
        tmp_path,
        status="no_anchor",
        consecutive=10,
        span_seconds=UNVERIFIED_ESCALATION_SECONDS + 60,
    )

    _, checks = run_doctor(
        tmp_path, paths, config, tmp_path / "c.yaml", gh, fleet_dir_override=str(tmp_path)
    )

    provenance_checks = [c for c in checks if c.name == "ci_fleet provenance"]
    assert len(provenance_checks) == 1
    assert provenance_checks[0].ok is False
    assert "escalated" in provenance_checks[0].detail
    assert provenance_checks[0].severity == "warning"

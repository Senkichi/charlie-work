from __future__ import annotations

import json
from pathlib import Path
from charlie_work.doctor import run_doctor
from charlie_work.paths import runtime_paths
from _doctor_fixtures import (
    FakeDoctorGitHub,
    _collect_allocation_checks,
    _doctor_allocation_config,
    _write_allocation_stamp,
    _write_supervisor_heartbeat,
)


def test_allocation_probe_is_silent_when_the_feature_is_disabled(tmp_path: Path) -> None:
    checks = _collect_allocation_checks(_doctor_allocation_config(enabled=False), tmp_path)
    assert checks == []


def test_allocation_probe_reports_enabled_but_never_run(tmp_path: Path) -> None:
    checks = _collect_allocation_checks(_doctor_allocation_config(), tmp_path)
    assert len(checks) == 1
    name, ok, detail = checks[0]
    assert name == "runner allocation"
    assert ok is False
    assert "never run" in detail


def test_allocation_probe_passes_on_a_fresh_pass(tmp_path: Path) -> None:
    import datetime

    from ci_fleet.charlie_work_adapter import ALLOCATION_STATE_FILENAME

    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    (tmp_path / ALLOCATION_STATE_FILENAME).write_text(
        json.dumps({"version": 1, "updated_at": now, "source": "prologue", "repos": {}}),
        encoding="utf-8",
    )
    checks = _collect_allocation_checks(_doctor_allocation_config(), tmp_path)
    assert len(checks) == 1
    _, ok, detail = checks[0]
    assert ok is True
    assert "budget 8" in detail
    assert "unattended" in detail


def test_allocation_probe_flags_a_stale_pass(tmp_path: Path) -> None:
    import datetime

    from ci_fleet.charlie_work_adapter import ALLOCATION_STATE_FILENAME

    config = _doctor_allocation_config()
    stale_by = (
        config.fleet_supervisor.max_pass_runtime_seconds
        + config.supervisor.full_pass_interval_seconds * 3
        + 60
    )
    old = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=stale_by)
    (tmp_path / ALLOCATION_STATE_FILENAME).write_text(
        json.dumps(
            {"version": 1, "updated_at": old.isoformat(), "source": "prologue", "repos": {}}
        ),
        encoding="utf-8",
    )
    checks = _collect_allocation_checks(config, tmp_path)
    assert len(checks) == 1
    _, ok, detail = checks[0]
    assert ok is False
    assert "not running unattended" in detail


def test_allocation_probe_survives_a_corrupt_state_file(tmp_path: Path) -> None:
    from ci_fleet.charlie_work_adapter import ALLOCATION_STATE_FILENAME

    (tmp_path / ALLOCATION_STATE_FILENAME).write_text("{not json", encoding="utf-8")
    checks = _collect_allocation_checks(_doctor_allocation_config(), tmp_path)
    assert len(checks) == 1
    _, ok, detail = checks[0]
    assert ok is False
    assert "updated_at" in detail


def test_allocation_probe_does_not_accept_a_manual_pass_as_evidence(tmp_path: Path) -> None:
    _write_allocation_stamp(tmp_path, age_seconds=5, source="cli")
    checks = _collect_allocation_checks(_doctor_allocation_config(), tmp_path)
    assert len(checks) == 1
    _, ok, detail = checks[0]
    assert ok is False
    assert "manual" in detail
    assert "cannot confirm" in detail


def test_allocation_probe_reports_unrecorded_provenance_rather_than_assuming(
    tmp_path: Path,
) -> None:
    _write_allocation_stamp(tmp_path, age_seconds=5, source=None)
    checks = _collect_allocation_checks(_doctor_allocation_config(), tmp_path)
    assert len(checks) == 1
    _, ok, detail = checks[0]
    assert ok is False
    assert "unrecorded" in detail


def test_allocation_probe_names_an_unrecognised_writer(tmp_path: Path) -> None:
    _write_allocation_stamp(tmp_path, age_seconds=5, source="some-new-path")
    checks = _collect_allocation_checks(_doctor_allocation_config(), tmp_path)
    _, ok, detail = checks[0]
    assert ok is False
    assert "some-new-path" in detail


def test_allocation_probe_clamps_a_future_dated_stamp(tmp_path: Path) -> None:
    import datetime

    frozen_now = datetime.datetime(2026, 7, 29, 12, 0, 0, tzinfo=datetime.timezone.utc)
    _write_allocation_stamp(tmp_path, age_seconds=-600, source="prologue", now=frozen_now)
    checks = _collect_allocation_checks(_doctor_allocation_config(), tmp_path, now=frozen_now)
    _, ok, detail = checks[0]
    assert ok is True
    assert "-" not in detail
    assert "0s ago" in detail


def test_allocation_probe_measures_staleness_against_the_recorded_interval(
    tmp_path: Path,
) -> None:
    _write_allocation_stamp(
        tmp_path,
        age_seconds=90,
        source="prologue",
        full_pass_interval_seconds=10,
    )
    _write_supervisor_heartbeat(tmp_path, {"max_pass_runtime_seconds": 30})
    checks = _collect_allocation_checks(_doctor_allocation_config(), tmp_path)
    _, ok, detail = checks[0]
    assert ok is False
    assert "60s staleness bound" in detail
    assert "not running unattended" in detail


def test_allocation_probe_falls_back_to_config_interval_when_none_recorded(
    tmp_path: Path,
) -> None:
    config = _doctor_allocation_config()
    _write_allocation_stamp(
        tmp_path,
        age_seconds=(
            config.fleet_supervisor.max_pass_runtime_seconds
            + config.supervisor.full_pass_interval_seconds * 3
            + 60
        ),
        source="prologue",
    )
    checks = _collect_allocation_checks(config, tmp_path)
    _, ok, detail = checks[0]
    assert ok is False
    assert "2700s staleness bound" in detail
    assert "not running unattended" in detail


def test_allocation_probe_tolerates_a_stamp_inside_the_pass_runtime_cap(
    tmp_path: Path,
) -> None:
    _write_allocation_stamp(
        tmp_path,
        age_seconds=2132,
        source="prologue",
        full_pass_interval_seconds=300,
    )
    _write_supervisor_heartbeat(tmp_path, {"max_pass_runtime_seconds": 1800})
    checks = _collect_allocation_checks(_doctor_allocation_config(), tmp_path)
    _, ok, detail = checks[0]
    assert ok is True
    assert "unattended" in detail


def test_allocation_probe_flags_a_stamp_beyond_cap_plus_intervals(
    tmp_path: Path,
) -> None:
    _write_allocation_stamp(
        tmp_path,
        age_seconds=3000,
        source="prologue",
        full_pass_interval_seconds=300,
    )
    _write_supervisor_heartbeat(tmp_path, {"max_pass_runtime_seconds": 1800})
    checks = _collect_allocation_checks(_doctor_allocation_config(), tmp_path)
    _, ok, detail = checks[0]
    assert ok is False
    assert "2700s staleness bound" in detail
    assert "supervisor-heartbeat.json" in detail
    assert "not running unattended" in detail


def test_allocation_probe_uses_the_heartbeat_cap_over_config(tmp_path: Path) -> None:
    _write_allocation_stamp(
        tmp_path,
        age_seconds=3000,
        source="prologue",
        full_pass_interval_seconds=300,
    )
    _write_supervisor_heartbeat(tmp_path, {"max_pass_runtime_seconds": 3600})
    checks = _collect_allocation_checks(_doctor_allocation_config(), tmp_path)
    _, ok, _detail = checks[0]
    assert ok is True


def test_allocation_probe_falls_back_to_config_cap_when_heartbeat_absent(
    tmp_path: Path,
) -> None:
    _write_allocation_stamp(
        tmp_path,
        age_seconds=960,
        source="prologue",
        full_pass_interval_seconds=300,
    )
    checks = _collect_allocation_checks(_doctor_allocation_config(), tmp_path)
    _, ok, _detail = checks[0]
    assert ok is True

    _write_allocation_stamp(
        tmp_path,
        age_seconds=3000,
        source="prologue",
        full_pass_interval_seconds=300,
    )
    checks = _collect_allocation_checks(_doctor_allocation_config(), tmp_path)
    _, ok, detail = checks[0]
    assert ok is False
    assert "2700s staleness bound" in detail
    assert "config fleet_supervisor.max_pass_runtime_seconds" in detail


def test_allocation_probe_falls_back_to_config_cap_when_heartbeat_lacks_field(
    tmp_path: Path,
) -> None:
    _write_allocation_stamp(
        tmp_path,
        age_seconds=960,
        source="prologue",
        full_pass_interval_seconds=300,
    )
    _write_supervisor_heartbeat(tmp_path, {"pid": 1, "pass_number": 4})
    checks = _collect_allocation_checks(_doctor_allocation_config(), tmp_path)
    _, ok, _detail = checks[0]
    assert ok is True


def test_allocation_probe_falls_back_to_bare_interval_bound_when_no_cap(
    tmp_path: Path,
) -> None:
    import dataclasses
    from types import SimpleNamespace

    config = dataclasses.replace(
        _doctor_allocation_config(),
        fleet_supervisor=SimpleNamespace(),
    )
    _write_allocation_stamp(
        tmp_path,
        age_seconds=960,
        source="prologue",
        full_pass_interval_seconds=300,
    )
    _write_supervisor_heartbeat(tmp_path, {"pid": 1, "pass_number": 4})
    checks = _collect_allocation_checks(config, tmp_path)
    _, ok, detail = checks[0]
    assert ok is False
    assert "900s staleness bound" in detail
    assert "not running unattended" in detail


def test_allocation_probe_reports_a_recorded_skip_reason(tmp_path: Path) -> None:
    _write_allocation_stamp(
        tmp_path,
        age_seconds=5,
        source="prologue",
        full_pass_interval_seconds=300,
        skip_reason="no configured runners found under /actions-runners",
    )
    checks = _collect_allocation_checks(_doctor_allocation_config(), tmp_path)
    _, ok, detail = checks[0]
    assert ok is False
    assert "declined to act" in detail
    assert "no configured runners found under /actions-runners" in detail
    assert "#590" not in detail


def test_allocation_probe_joins_skip_reason_and_staleness_when_stale(
    tmp_path: Path,
) -> None:
    _write_allocation_stamp(
        tmp_path,
        age_seconds=3000,
        source="prologue",
        full_pass_interval_seconds=300,
        skip_reason="no configured runners found under /actions-runners",
    )
    checks = _collect_allocation_checks(_doctor_allocation_config(), tmp_path)
    _, ok, detail = checks[0]
    assert ok is False
    assert "declined to act" in detail
    assert "no configured runners found under /actions-runners" in detail
    assert "not running unattended" in detail
    assert "#590" in detail


def test_allocation_probe_does_not_flag_a_mid_pass_skip_as_stale(
    tmp_path: Path,
) -> None:
    _write_allocation_stamp(
        tmp_path,
        age_seconds=2132,
        source="prologue",
        full_pass_interval_seconds=300,
        skip_reason="no configured runners found under /actions-runners",
    )
    checks = _collect_allocation_checks(_doctor_allocation_config(), tmp_path)
    _, ok, detail = checks[0]
    assert ok is False
    assert "declined to act" in detail
    assert "no configured runners found under /actions-runners" in detail
    assert "not running unattended" not in detail
    assert "#590" not in detail


def test_allocation_probe_skip_branch_names_the_cap_aware_staleness_bound(
    tmp_path: Path,
) -> None:
    _write_allocation_stamp(
        tmp_path,
        age_seconds=3000,
        source="prologue",
        full_pass_interval_seconds=300,
        skip_reason="no configured runners found under /actions-runners",
    )
    _write_supervisor_heartbeat(tmp_path, {"max_pass_runtime_seconds": 1800})
    checks = _collect_allocation_checks(_doctor_allocation_config(), tmp_path)
    _, ok, detail = checks[0]
    assert ok is False
    assert "declined to act" in detail
    assert "no configured runners found under /actions-runners" in detail
    assert "2700s staleness bound" in detail
    assert "supervisor-heartbeat.json" in detail
    assert "not running unattended" in detail


def test_allocation_probe_reports_a_manual_skip_with_the_recorded_reason(
    tmp_path: Path,
) -> None:
    _write_allocation_stamp(
        tmp_path,
        age_seconds=5,
        source="cli",
        full_pass_interval_seconds=300,
        skip_reason="no configured runners found under /actions-runners",
    )
    checks = _collect_allocation_checks(_doctor_allocation_config(), tmp_path)
    _, ok, detail = checks[0]
    assert ok is False
    assert "declined to act" in detail
    assert "no configured runners found under /actions-runners" in detail
    assert "manual" in detail
    assert "cannot confirm" in detail
    assert "#590" in detail


def test_allocation_probe_cannot_confirm_clause_for_a_fresh_manual_skip(
    tmp_path: Path,
) -> None:
    _write_allocation_stamp(
        tmp_path,
        age_seconds=5,
        source="cli",
        full_pass_interval_seconds=300,
        skip_reason="no configured runners found under /actions-runners",
    )
    checks = _collect_allocation_checks(_doctor_allocation_config(), tmp_path)
    _, ok, detail = checks[0]
    assert ok is False
    assert "cannot confirm the daemon is rebalancing" in detail
    assert "issue #590" in detail
    assert "not running unattended" not in detail


def test_allocation_probe_joins_source_and_staleness_for_a_stale_manual_skip(
    tmp_path: Path,
) -> None:
    _write_allocation_stamp(
        tmp_path,
        age_seconds=3000,
        source="cli",
        full_pass_interval_seconds=300,
        skip_reason="no configured runners found under /actions-runners",
    )
    checks = _collect_allocation_checks(_doctor_allocation_config(), tmp_path)
    _, ok, detail = checks[0]
    assert ok is False
    assert "declined to act" in detail
    assert "cannot confirm the daemon is rebalancing" in detail
    assert "not running unattended" in detail
    assert detail.count("#590") == 1


def test_run_doctor_wires_the_allocation_probe(tmp_path: Path) -> None:
    config = _doctor_allocation_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeDoctorGitHub(labels=config.labels.all)

    _, checks = run_doctor(
        tmp_path, paths, config, tmp_path / "c.yaml", gh, fleet_dir_override=str(tmp_path)
    )

    allocation_checks = [c for c in checks if c.name == "runner allocation"]
    assert len(allocation_checks) == 1
    assert allocation_checks[0].ok is False
    assert "never run" in allocation_checks[0].detail
    assert allocation_checks[0].severity == "warning"

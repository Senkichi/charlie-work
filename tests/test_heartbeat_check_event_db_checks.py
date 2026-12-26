from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType

import pytest

from _heartbeat_check_fixtures import (
    _iso,
    _load_heartbeat_check,
    _make_repo,
    _write_events_db,
)


@pytest.fixture(scope="module")
def hb() -> ModuleType:
    return _load_heartbeat_check()


def test_check_error_events_surfaces_seeded_self_deploy_alarm(
    hb: ModuleType, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    _write_events_db(repo.state_dir, [(_iso(2), "self_deploy_alarm", "error")])
    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)
    report = hb.Report()
    hb.check_error_events(report, repo, baseline)
    assert report.anomaly
    assert "self_deploy_alarm" in report.lines[-1]


def test_check_error_events_ok_when_only_info_and_warning_events(
    hb: ModuleType, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    _write_events_db(
        repo.state_dir,
        [
            (_iso(1), "dispatch_started", "info"),
            (_iso(1), "review_claim_stale", "warning"),
        ],
    )
    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)
    report = hb.Report()
    hb.check_error_events(report, repo, baseline)
    assert not report.anomaly, report.lines
    assert "error_rows=0" in report.lines[0]


def test_check_error_events_covers_synthetic_kind_not_hardcoded(
    hb: ModuleType, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    _write_events_db(repo.state_dir, [(_iso(1), "totally_novel_alarm_kind_xyz", "error")])
    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)
    report = hb.Report()
    hb.check_error_events(report, repo, baseline)
    assert report.anomaly
    assert "totally_novel_alarm_kind_xyz" in report.lines[-1]


def test_check_error_events_excludes_old_row_despite_sql_trap_shape(
    hb: ModuleType, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    baseline = datetime.now(timezone.utc) - timedelta(minutes=5)
    _write_events_db(repo.state_dir, [(_iso(60), "self_deploy_alarm", "error")])
    report = hb.Report()
    hb.check_error_events(report, repo, baseline)
    assert not report.anomaly, report.lines
    assert "error_rows=1" in report.lines[0]
    assert "new_since_last_beat=0" in report.lines[0]


def test_check_error_events_excludes_row_older_than_cold_start_fallback(
    hb: ModuleType, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    now = datetime.now(timezone.utc)
    fallback_baseline = now - timedelta(minutes=hb.LOG_FRESHNESS_STALE_MINUTES)
    _write_events_db(repo.state_dir, [(_iso(40, base=now), "self_deploy_alarm", "error")])
    report = hb.Report()
    hb.check_error_events(report, repo, fallback_baseline)
    assert not report.anomaly, report.lines


def test_check_error_events_anomaly_when_db_missing(hb: ModuleType, tmp_path: Path) -> None:
    repo = _make_repo(hb, tmp_path)
    repo.state_dir.mkdir(parents=True, exist_ok=True)
    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)
    report = hb.Report()
    hb.check_error_events(report, repo, baseline)
    assert report.anomaly
    assert "no events.db" in report.lines[-1]


def test_check_error_events_anomaly_when_table_missing(hb: ModuleType, tmp_path: Path) -> None:
    repo = _make_repo(hb, tmp_path)
    repo.state_dir.mkdir(parents=True, exist_ok=True)
    db_path = repo.state_dir / "events.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE unrelated (id INTEGER)")
        conn.commit()
    finally:
        conn.close()

    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)
    report = hb.Report()
    hb.check_error_events(report, repo, baseline)
    assert report.anomaly
    assert "no events table" in report.lines[-1]


def test_check_error_events_anomaly_when_db_unreadable(hb: ModuleType, tmp_path: Path) -> None:
    repo = _make_repo(hb, tmp_path)
    repo.state_dir.mkdir(parents=True, exist_ok=True)
    (repo.state_dir / "events.db").write_bytes(b"not a sqlite database at all")

    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)
    report = hb.Report()
    hb.check_error_events(report, repo, baseline)
    assert report.anomaly


def test_check_warning_events_surfaces_seeded_dispatch_stale(
    hb: ModuleType, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    _write_events_db(repo.state_dir, [(_iso(2), "dispatch_stale", "warning")])
    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)
    report = hb.Report()
    hb.check_warning_events(report, repo, baseline)
    assert not report.anomaly, report.lines
    assert "dispatch_stale" in report.lines[-1]
    assert report.lines[-1].startswith("WARN ")


def test_check_warning_events_ok_when_only_info_and_error_events(
    hb: ModuleType, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    _write_events_db(
        repo.state_dir,
        [
            (_iso(1), "dispatch_started", "info"),
            (_iso(1), "self_deploy_alarm", "error"),
        ],
    )
    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)
    report = hb.Report()
    hb.check_warning_events(report, repo, baseline)
    assert not report.anomaly, report.lines
    assert "warning_rows=0" in report.lines[0]


def test_check_warning_events_covers_synthetic_kind_not_hardcoded(
    hb: ModuleType, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    _write_events_db(repo.state_dir, [(_iso(1), "totally_novel_warning_kind_xyz", "warning")])
    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)
    report = hb.Report()
    hb.check_warning_events(report, repo, baseline)
    assert not report.anomaly, report.lines
    assert "totally_novel_warning_kind_xyz" in report.lines[-1]


def test_check_warning_events_buckets_expected_operational_separately_from_rare(
    hb: ModuleType, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    rows = (
        [(_iso(1), "session_exited", "warning") for _ in range(5)]
        + [(_iso(1), "dispatch_stale", "warning") for _ in range(3)]
        + [(_iso(1), "worktree_foreign_writer", "warning")]
    )
    _write_events_db(repo.state_dir, rows)
    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)
    report = hb.Report()
    hb.check_warning_events(report, repo, baseline)
    assert not report.anomaly, report.lines

    detail_lines = [line for line in report.lines if "new warning-level event(s)" in line]
    summary_lines = [line for line in report.lines if "routine operational warnings" in line]
    assert len(detail_lines) == 1, report.lines
    assert len(summary_lines) == 1, report.lines

    assert "worktree_foreign_writer" in detail_lines[0]
    assert "worktree_foreign_writer" not in summary_lines[0]

    assert "session_exited" in summary_lines[0]
    assert "dispatch_stale" in summary_lines[0]
    assert "session_exited" not in detail_lines[0]
    assert "dispatch_stale" not in detail_lines[0]

    assert "dispatch_stale=3" in summary_lines[0]
    assert "session_exited=5" in summary_lines[0]
    assert summary_lines[0].index("dispatch_stale=3") < summary_lines[0].index("session_exited=5")
    assert "8 routine operational warnings" in summary_lines[0]


def test_check_warning_events_all_expected_operational_omits_detail_line(
    hb: ModuleType, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    rows = [(_iso(1), "runner_capacity_starved", "warning") for _ in range(2)] + [
        (_iso(1), "draft_pr_ready_held", "warning")
    ]
    _write_events_db(repo.state_dir, rows)
    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)
    report = hb.Report()
    hb.check_warning_events(report, repo, baseline)
    assert not report.anomaly, report.lines
    assert not any("new warning-level event(s)" in line for line in report.lines)
    assert any("routine operational warnings" in line for line in report.lines)
    assert any("warning_rows=" in line for line in report.lines)
    assert any("new_since_last_beat=3" in line for line in report.lines)


def test_check_warning_events_deterministic_across_runs(hb: ModuleType, tmp_path: Path) -> None:
    repo = _make_repo(hb, tmp_path)
    rows = (
        [(_iso(1), "session_exited", "warning") for _ in range(5)]
        + [(_iso(1), "dispatch_stale", "warning") for _ in range(3)]
        + [(_iso(1), "runner_capacity_starved", "warning") for _ in range(2)]
        + [(_iso(1), "draft_pr_ready_held", "warning")]
        + [(_iso(1), "worktree_foreign_writer", "warning")]
    )
    _write_events_db(repo.state_dir, rows)
    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)

    report1 = hb.Report()
    hb.check_warning_events(report1, repo, baseline)
    report2 = hb.Report()
    hb.check_warning_events(report2, repo, baseline)

    assert report1.lines == report2.lines
    assert not report1.anomaly


def test_heartbeat_check_source_has_no_hardcoded_expected_operational_kind_literals() -> None:
    from charlie_work.instrumentation import EXPECTED_OPERATIONAL_KINDS

    scripts_dir = Path(__file__).parent.parent / "scripts"
    sources = {
        name: (scripts_dir / name).read_text(encoding="utf-8")
        for name in ("heartbeat_check.py", "heartbeat_event_alarms.py")
    }

    assert EXPECTED_OPERATIONAL_KINDS, "the set must not be empty for this test to mean anything"
    for name, source in sources.items():
        for kind in EXPECTED_OPERATIONAL_KINDS:
            assert kind not in source, (
                f"{kind!r} appears as a literal in {name} -- it must be "
                "reached only via the imported EXPECTED_OPERATIONAL_KINDS frozenset"
            )


def test_check_warning_events_excludes_old_row(hb: ModuleType, tmp_path: Path) -> None:
    repo = _make_repo(hb, tmp_path)
    baseline = datetime.now(timezone.utc) - timedelta(minutes=5)
    _write_events_db(repo.state_dir, [(_iso(60), "dispatch_stale", "warning")])
    report = hb.Report()
    hb.check_warning_events(report, repo, baseline)
    assert not report.anomaly, report.lines
    assert "warning_rows=1" in report.lines[0]
    assert "new_since_last_beat=0" in report.lines[0]


def test_check_warning_events_anomaly_when_db_missing(hb: ModuleType, tmp_path: Path) -> None:
    repo = _make_repo(hb, tmp_path)
    repo.state_dir.mkdir(parents=True, exist_ok=True)
    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)
    report = hb.Report()
    hb.check_warning_events(report, repo, baseline)
    assert report.anomaly
    assert "no events.db" in report.lines[-1]


def test_report_warn_does_not_set_anomaly(hb: ModuleType) -> None:
    report = hb.Report()
    report.warn("some-check", "some non-fatal detail")
    assert report.anomaly is False
    assert report.lines == ["WARN some-check: some non-fatal detail"]


def test_check_infra_blocked_events_anomaly_when_db_missing(
    hb: ModuleType, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    repo.state_dir.mkdir(parents=True, exist_ok=True)
    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)
    report = hb.Report()
    hb.check_infra_blocked_events(report, repo, baseline)
    assert report.anomaly
    assert "no events.db" in report.lines[-1]


def test_check_infra_blocked_events_anomaly_when_table_missing(
    hb: ModuleType, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    repo.state_dir.mkdir(parents=True, exist_ok=True)
    db_path = repo.state_dir / "events.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE unrelated (id INTEGER)")
        conn.commit()
    finally:
        conn.close()

    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)
    report = hb.Report()
    hb.check_infra_blocked_events(report, repo, baseline)
    assert report.anomaly
    assert "no events table" in report.lines[-1]


def test_check_infra_blocked_events_anomaly_when_db_unreadable(
    hb: ModuleType, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    repo.state_dir.mkdir(parents=True, exist_ok=True)
    (repo.state_dir / "events.db").write_bytes(b"not a sqlite database at all")

    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)
    report = hb.Report()
    hb.check_infra_blocked_events(report, repo, baseline)
    assert report.anomaly


def test_check_infra_blocked_events_ok_when_no_relevant_events(
    hb: ModuleType, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    _write_events_db(
        repo.state_dir,
        [(_iso(1), "dispatch_started", "info"), (_iso(1), "self_deploy_alarm", "error")],
    )
    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)
    report = hb.Report()
    hb.check_infra_blocked_events(report, repo, baseline)
    assert not report.anomaly, report.lines
    assert "blocked_rows=0" in report.lines[-1]
    assert "escalated_rows=0" in report.lines[-1]
    assert report.lines[-1].startswith("OK ")


def test_check_infra_blocked_events_warn_when_blocked_since_baseline(
    hb: ModuleType, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    _write_events_db(repo.state_dir, [(_iso(1), "check_infra_blocked", "warning")])
    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)
    report = hb.Report()
    hb.check_infra_blocked_events(report, repo, baseline)
    assert not report.anomaly, report.lines
    assert "check_infra_blocked since last beat" in report.lines[-1]
    assert report.lines[-1].startswith("WARN ")


def test_check_infra_blocked_events_anom_when_escalated_since_baseline(
    hb: ModuleType, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    _write_events_db(
        repo.state_dir,
        [
            (_iso(1), "check_infra_blocked", "warning"),
            (_iso(1), "infra_blocked_escalated", "error"),
        ],
    )
    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)
    report = hb.Report()
    hb.check_infra_blocked_events(report, repo, baseline)
    assert report.anomaly, report.lines
    assert "infra_blocked_escalated since last beat" in report.lines[-1]
    assert report.lines[-1].startswith("ANOMALY ")


def test_check_infra_blocked_events_excludes_old_rows(hb: ModuleType, tmp_path: Path) -> None:
    repo = _make_repo(hb, tmp_path)
    _write_events_db(
        repo.state_dir,
        [
            (_iso(60), "check_infra_blocked", "warning"),
            (_iso(60), "infra_blocked_escalated", "error"),
        ],
    )
    baseline = datetime.now(timezone.utc) - timedelta(minutes=5)
    report = hb.Report()
    hb.check_infra_blocked_events(report, repo, baseline)
    assert not report.anomaly, report.lines
    assert "blocked_rows=1" in report.lines[-1]
    assert "escalated_rows=1" in report.lines[-1]
    assert report.lines[-1].startswith("OK ")

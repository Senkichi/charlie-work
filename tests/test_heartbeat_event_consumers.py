from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType

import pytest

from _script_loader import load_script_module


def _load_heartbeat_check() -> ModuleType:
    path = Path(__file__).parent.parent / "scripts" / "heartbeat_check.py"
    return load_script_module(path, "heartbeat_check")


@pytest.fixture(scope="module")
def hb() -> ModuleType:
    return _load_heartbeat_check()


def _iso(minutes_ago: float = 0.0, *, base: datetime | None = None) -> str:
    reference = base if base is not None else datetime.now(timezone.utc)
    ts = reference - timedelta(minutes=minutes_ago)
    return ts.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _make_repo(hb: ModuleType, tmp_path: Path) -> object:
    return hb.RepoInfo(
        slug="owner/repo",
        repo_root=tmp_path,
        state_dir=tmp_path / "state",
        config_path=tmp_path / "orchestrator.config.yaml",
    )


def _write_events_db(
    state_dir: Path,
    rows: list[tuple[str, str] | tuple[str, str, str]] | None = None,
) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    db_path = state_dir / "events.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE events (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                ts              TEXT    NOT NULL,
                kind            TEXT    NOT NULL,
                payload         TEXT    NOT NULL,
                repo            TEXT,
                correlation_id  TEXT,
                pr_number       INTEGER,
                issue_number    INTEGER,
                level           TEXT DEFAULT 'info'
            )
            """
        )
        for row in rows or []:
            ts, kind = row[0], row[1]
            level = row[2] if len(row) > 2 else "info"
            conn.execute(
                "INSERT INTO events (ts, kind, payload, level) VALUES (?, ?, '{}', ?)",
                (ts, kind, level),
            )
        conn.commit()
    finally:
        conn.close()
    return db_path


def test_check_draft_pr_blocked_events_anomaly_when_db_missing(
    hb: ModuleType, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    repo.state_dir.mkdir(parents=True, exist_ok=True)
    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)
    report = hb.Report()
    hb.check_draft_pr_blocked_events(report, repo, baseline)
    assert report.anomaly
    assert "no events.db" in report.lines[-1]


def test_check_draft_pr_blocked_events_anomaly_when_table_missing(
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
    hb.check_draft_pr_blocked_events(report, repo, baseline)
    assert report.anomaly
    assert "no events table" in report.lines[-1]


def test_check_draft_pr_blocked_events_anomaly_when_db_unreadable(
    hb: ModuleType, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    repo.state_dir.mkdir(parents=True, exist_ok=True)
    (repo.state_dir / "events.db").write_bytes(b"not a sqlite database at all")

    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)
    report = hb.Report()
    hb.check_draft_pr_blocked_events(report, repo, baseline)
    assert report.anomaly


def test_check_draft_pr_blocked_events_ok_when_no_relevant_events(
    hb: ModuleType, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    _write_events_db(
        repo.state_dir,
        [(_iso(1), "dispatch_started", "info"), (_iso(1), "self_deploy_alarm", "error")],
    )
    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)
    report = hb.Report()
    hb.check_draft_pr_blocked_events(report, repo, baseline)
    assert not report.anomaly, report.lines
    assert "blocked_rows=0" in report.lines[-1]
    assert "new_since_last_beat=0" in report.lines[-1]
    assert report.lines[-1].startswith("OK ")


def test_check_draft_pr_blocked_events_warn_when_blocked_since_baseline(
    hb: ModuleType, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    _write_events_db(repo.state_dir, [(_iso(1), "draft_pr_blocked", "warning")])
    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)
    report = hb.Report()
    hb.check_draft_pr_blocked_events(report, repo, baseline)
    assert not report.anomaly, report.lines
    assert "draft_pr_blocked since last beat" in report.lines[-1]
    assert report.lines[-1].startswith("WARN ")


def test_check_draft_pr_blocked_events_excludes_old_rows(hb: ModuleType, tmp_path: Path) -> None:
    repo = _make_repo(hb, tmp_path)
    _write_events_db(repo.state_dir, [(_iso(60), "draft_pr_blocked", "warning")])
    baseline = datetime.now(timezone.utc) - timedelta(minutes=5)
    report = hb.Report()
    hb.check_draft_pr_blocked_events(report, repo, baseline)
    assert not report.anomaly, report.lines
    assert "blocked_rows=1" in report.lines[-1]
    assert "new_since_last_beat=0" in report.lines[-1]
    assert report.lines[-1].startswith("OK ")


def test_check_supervisor_venv_refusal_ok_when_no_relevant_events(
    hb: ModuleType, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    _write_events_db(
        repo.state_dir,
        [(_iso(1), "dispatch_started", "info"), (_iso(1), "self_deploy_alarm", "error")],
    )
    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)
    report = hb.Report()
    hb.check_supervisor_venv_refusal(report, [repo], baseline)
    assert not report.anomaly, report.lines
    assert "refusals_since_last_beat=0" in report.lines[-1]
    assert "repos_scanned=1" in report.lines[-1]
    assert report.lines[-1].startswith("OK ")


def test_check_supervisor_venv_refusal_ok_when_no_repos(hb: ModuleType) -> None:
    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)
    report = hb.Report()
    hb.check_supervisor_venv_refusal(report, [], baseline)
    assert not report.anomaly, report.lines
    assert "repos_scanned=0" in report.lines[-1]


def test_check_supervisor_venv_refusal_skips_repo_with_no_db(
    hb: ModuleType, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)
    report = hb.Report()
    hb.check_supervisor_venv_refusal(report, [repo], baseline)
    assert not report.anomaly, report.lines
    assert report.lines[-1].startswith("OK ")


def test_check_supervisor_venv_refusal_anomaly_when_violation_since_baseline(
    hb: ModuleType, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    _write_events_db(repo.state_dir, [(_iso(1), "venv_editable_anchor_violation", "error")])
    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)
    report = hb.Report()
    hb.check_supervisor_venv_refusal(report, [repo], baseline)
    assert report.anomaly, report.lines
    assert "venv_editable_anchor_violation since last beat" in report.lines[-1]
    assert report.lines[-1].startswith("ANOMALY ")


def test_check_supervisor_venv_refusal_aggregates_across_repos(
    hb: ModuleType, tmp_path: Path
) -> None:
    repo_a = hb.RepoInfo(
        slug="owner/repo-a",
        repo_root=tmp_path / "a",
        state_dir=tmp_path / "a" / "state",
        config_path=tmp_path / "a" / "orchestrator.config.yaml",
    )
    repo_b = hb.RepoInfo(
        slug="owner/repo-b",
        repo_root=tmp_path / "b",
        state_dir=tmp_path / "b" / "state",
        config_path=tmp_path / "b" / "orchestrator.config.yaml",
    )
    _write_events_db(repo_a.state_dir, [(_iso(1), "venv_editable_anchor_violation", "error")])
    _write_events_db(repo_b.state_dir, [(_iso(1), "dispatch_started", "info")])
    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)
    report = hb.Report()
    hb.check_supervisor_venv_refusal(report, [repo_a, repo_b], baseline)
    assert report.anomaly, report.lines
    assert "owner/repo-a@" in report.lines[-1]
    assert "owner/repo-b@" not in report.lines[-1]


def test_check_supervisor_venv_refusal_excludes_old_rows(hb: ModuleType, tmp_path: Path) -> None:
    repo = _make_repo(hb, tmp_path)
    _write_events_db(repo.state_dir, [(_iso(60), "venv_editable_anchor_violation", "error")])
    baseline = datetime.now(timezone.utc) - timedelta(minutes=5)
    report = hb.Report()
    hb.check_supervisor_venv_refusal(report, [repo], baseline)
    assert not report.anomaly, report.lines
    assert report.lines[-1].startswith("OK ")

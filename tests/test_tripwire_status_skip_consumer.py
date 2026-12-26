from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from charlie_work.config import OrchestratorConfig
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state
from charlie_work.workflow import OrchestratorApp, UNAUTHORIZED_MERGE_BASELINE_KEY

from _fakes_github import FakeGitHub
from _merge_tripwire_fixtures import _arm_unauthorized_merge_tripwire, _merged_worker_pr

_ARMED_AT = "2026-07-26T00:00:00Z"


def _make_app(tmp_path: Path, fake_gh: FakeGitHub, **kwargs) -> tuple[OrchestratorApp, object]:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.ensure()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, **kwargs)
    return app, paths


def _arm_without_armed_at(paths) -> None:
    state = load_state(paths.state_file)
    state[UNAUTHORIZED_MERGE_BASELINE_KEY] = {"pre_existing_prs": []}
    save_state(paths.state_file, state)


def _write_skip_event(paths, ts: str, reason: str, *, error_type: str = "GitHubError") -> None:
    db_path = paths.state_file.parent / "events.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS events (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                ts              TEXT    NOT NULL,
                kind            TEXT    NOT NULL,
                payload         TEXT    NOT NULL,
                repo            TEXT,
                correlation_id  TEXT,
                pr_number       INTEGER,
                issue_number    INTEGER,
                level           TEXT DEFAULT 'info'
            );
            """
        )
        payload = json.dumps({"reason": reason, "error_type": error_type}, sort_keys=True)
        conn.execute(
            """INSERT INTO events
               (ts, kind, payload, repo, correlation_id, pr_number, issue_number, level)
               VALUES (?, 'unauthorized_merge_check_skipped', ?, NULL, NULL, NULL, NULL, 'warning')""",
            (ts, payload),
        )
        conn.commit()
    finally:
        conn.close()


def test_tripwire_status_no_skips_reports_zero_and_omits_warning_clause(tmp_path: Path) -> None:
    fake_gh = FakeGitHub()
    app, paths = _make_app(tmp_path, fake_gh)
    _arm_unauthorized_merge_tripwire(paths)

    result = app.tripwire_status()

    assert result.data["skipped_count"] == 0
    assert result.data["last_skipped_at"] is None
    assert result.data["last_skipped_reason"] is None
    assert "did not run" not in result.message
    assert "no pending unauthorized-merge findings" in result.message


def test_tripwire_status_counts_skips_and_reports_most_recent_not_first(tmp_path: Path) -> None:
    fake_gh = FakeGitHub()
    app, paths = _make_app(tmp_path, fake_gh)
    _arm_unauthorized_merge_tripwire(paths)

    _write_skip_event(paths, "2026-07-27T00:00:00Z", "gh: command not found")
    _write_skip_event(paths, "2026-07-28T00:00:00Z", "gh: rate limited")
    _write_skip_event(paths, "2026-07-29T00:00:00Z", "gh: timeout")

    result = app.tripwire_status()

    assert result.data["skipped_count"] == 3
    assert result.data["last_skipped_at"] == "2026-07-29T00:00:00Z", (
        "must report the MOST RECENT skip, not the first one written"
    )
    assert result.data["last_skipped_reason"] == "gh: timeout"


def test_tripwire_status_window_excludes_skips_before_arming(tmp_path: Path) -> None:
    fake_gh = FakeGitHub()
    app, paths = _make_app(tmp_path, fake_gh)
    _arm_unauthorized_merge_tripwire(paths)

    _write_skip_event(paths, "2026-07-20T00:00:00Z", "pre-arming outage 1")
    _write_skip_event(paths, "2026-07-24T00:00:00Z", "pre-arming outage 2")
    _write_skip_event(paths, _ARMED_AT, "boundary outage")
    _write_skip_event(paths, "2026-07-27T00:00:00Z", "post-arming outage 1")
    _write_skip_event(paths, "2026-07-28T00:00:00Z", "post-arming outage 2")

    result = app.tripwire_status()

    assert result.data["skipped_count"] == 3, (
        "only the boundary + 2 post-arming skips should count; the 2 "
        "pre-arming skips must be excluded"
    )
    assert result.data["last_skipped_at"] == "2026-07-28T00:00:00Z"
    assert result.data["last_skipped_reason"] == "post-arming outage 2"


def test_tripwire_status_window_start_echoes_armed_at(tmp_path: Path) -> None:
    fake_gh = FakeGitHub()
    app, paths = _make_app(tmp_path, fake_gh)
    _arm_unauthorized_merge_tripwire(paths)

    result = app.tripwire_status()

    assert result.data["skipped_window_start"] == _ARMED_AT


def test_tripwire_status_no_armed_at_falls_back_to_all_time_not_zero(tmp_path: Path) -> None:
    fake_gh = FakeGitHub()
    app, paths = _make_app(tmp_path, fake_gh)
    _arm_without_armed_at(paths)

    _write_skip_event(paths, "2020-01-01T00:00:00Z", "ancient outage 1")
    _write_skip_event(paths, "2020-01-02T00:00:00Z", "ancient outage 2")

    result = app.tripwire_status()

    assert result.data["skipped_window_start"] is None
    assert result.data["skipped_count"] == 2, (
        "no usable armed_at must mean an ALL-TIME count, not zero"
    )


def test_tripwire_status_message_appends_warning_when_no_pending_findings(tmp_path: Path) -> None:
    fake_gh = FakeGitHub()
    app, paths = _make_app(tmp_path, fake_gh)
    _arm_unauthorized_merge_tripwire(paths)
    _write_skip_event(paths, "2026-07-27T00:00:00Z", "gh: command not found")

    result = app.tripwire_status()

    assert "no pending unauthorized-merge findings" in result.message, (
        "the pre-existing no-findings text must survive -- the clause is appended, not substituted"
    )
    assert "warning: the check did not run on 1 pass(es)" in result.message
    assert "2026-07-27T00:00:00Z" in result.message
    assert _ARMED_AT in result.message


def test_tripwire_status_message_appends_warning_alongside_pending_findings(
    tmp_path: Path,
) -> None:
    fake_gh = FakeGitHub()
    fake_gh.issues = []
    fake_gh.prs = [_merged_worker_pr(1408, 1404, "sha-1408")]
    app, paths = _make_app(tmp_path, fake_gh)
    _arm_unauthorized_merge_tripwire(paths)
    app._detect_unauthorized_merges(fake_gh.prs)
    _write_skip_event(paths, "2026-07-27T00:00:00Z", "gh: rate limited")
    _write_skip_event(paths, "2026-07-28T00:00:00Z", "gh: rate limited again")

    result = app.tripwire_status()

    assert "pending unauthorized-merge finding(s) pinning ok=False" in result.message
    assert "#1408" in result.message
    assert "warning: the check did not run on 2 pass(es)" in result.message
    assert "2026-07-28T00:00:00Z" in result.message


def test_tripwire_status_not_armed_does_not_raise(tmp_path: Path) -> None:
    fake_gh = FakeGitHub()
    app, paths = _make_app(tmp_path, fake_gh)

    result = app.tripwire_status()

    assert result.ok is True
    assert "NOT ARMED" in result.message
    assert result.data["skipped_count"] == 0
    assert result.data["skipped_window_start"] is None
    assert result.data["last_skipped_at"] is None
    assert result.data["last_skipped_reason"] is None


def test_tripwire_status_not_armed_with_skip_events_does_not_raise(tmp_path: Path) -> None:
    fake_gh = FakeGitHub()
    app, paths = _make_app(tmp_path, fake_gh)
    _write_skip_event(paths, "2026-07-15T00:00:00Z", "gh unavailable on first pass")

    result = app.tripwire_status()

    assert result.ok is True
    assert "NOT ARMED" in result.message
    assert result.data["skipped_window_start"] is None
    assert result.data["skipped_count"] == 1

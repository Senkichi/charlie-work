from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

from charlie_work.config import PostMortemConfig, WatchdogConfig
from charlie_work.post_mortem import (
    ActivitySource,
    RealActivityProbe,
    real_activity_for_worker,
)
from charlie_work.worker import _log_is_stalled_at_shim


def test_log_is_stalled_at_shim_with_marker(tmp_path: Path) -> None:
    log_path = tmp_path / "issue-1.log"
    log_path.write_text("[shim] .devin infra materialized\n", encoding="utf-8")

    old_time = datetime.now(UTC) - timedelta(minutes=10)
    import os

    os.utime(log_path, (old_time.timestamp(), old_time.timestamp()))

    now = datetime.now(UTC)
    assert _log_is_stalled_at_shim(log_path, grace_minutes=5, now=now)


def test_log_is_stalled_at_shim_without_marker(tmp_path: Path) -> None:
    log_path = tmp_path / "issue-1.log"
    log_path.write_text("Some other log content\n", encoding="utf-8")

    old_time = datetime.now(UTC) - timedelta(minutes=10)
    import os

    os.utime(log_path, (old_time.timestamp(), old_time.timestamp()))

    now = datetime.now(UTC)
    assert not _log_is_stalled_at_shim(log_path, grace_minutes=5, now=now)


def test_log_is_stalled_at_shim_within_grace_period(tmp_path: Path) -> None:
    log_path = tmp_path / "issue-1.log"
    log_path.write_text("[shim] .devin infra materialized\n", encoding="utf-8")

    old_time = datetime.now(UTC) - timedelta(minutes=2)
    import os

    os.utime(log_path, (old_time.timestamp(), old_time.timestamp()))

    now = datetime.now(UTC)
    assert not _log_is_stalled_at_shim(log_path, grace_minutes=5, now=now)


def test_log_is_stalled_at_shim_large_log(tmp_path: Path) -> None:
    log_path = tmp_path / "issue-1.log"
    large_content = "[shim] .devin infra materialized\n" + "x" * 2000
    log_path.write_text(large_content, encoding="utf-8")

    old_time = datetime.now(UTC) - timedelta(minutes=10)
    import os

    os.utime(log_path, (old_time.timestamp(), old_time.timestamp()))

    now = datetime.now(UTC)
    assert not _log_is_stalled_at_shim(log_path, grace_minutes=5, now=now)


def test_log_is_stalled_at_shim_nonexistent_log(tmp_path: Path) -> None:
    log_path = tmp_path / "issue-1.log"
    now = datetime.now(UTC)
    assert not _log_is_stalled_at_shim(log_path, grace_minutes=5, now=now)


def test_log_is_stalled_at_shim_with_fresh_real_activity(tmp_path: Path) -> None:
    log_path = tmp_path / "issue-1.log"
    log_path.write_text("[shim] .devin infra materialized\n", encoding="utf-8")

    old_time = datetime.now(UTC) - timedelta(minutes=10)
    os.utime(log_path, (old_time.timestamp(), old_time.timestamp()))

    now = datetime.now(UTC)
    fresh_timestamp = now - timedelta(minutes=1)
    probe = RealActivityProbe(
        sources=(
            ActivitySource(
                name="sessions.db",
                timestamp=fresh_timestamp,
                staleness_seconds=(now - fresh_timestamp).total_seconds(),
                error=None,
            ),
        )
    )

    assert not _log_is_stalled_at_shim(
        log_path, grace_minutes=5, now=now, real_activity_probe=probe
    )


def test_log_is_stalled_at_shim_with_stale_real_activity(tmp_path: Path) -> None:
    log_path = tmp_path / "issue-1.log"
    log_path.write_text("[shim] .devin infra materialized\n", encoding="utf-8")

    old_time = datetime.now(UTC) - timedelta(minutes=10)
    os.utime(log_path, (old_time.timestamp(), old_time.timestamp()))

    now = datetime.now(UTC)
    stale_timestamp = now - timedelta(minutes=10)
    probe = RealActivityProbe(
        sources=(
            ActivitySource(
                name="sessions.db",
                timestamp=stale_timestamp,
                staleness_seconds=(now - stale_timestamp).total_seconds(),
                error=None,
            ),
        )
    )

    assert _log_is_stalled_at_shim(log_path, grace_minutes=5, now=now, real_activity_probe=probe)


def test_log_is_stalled_at_shim_with_all_errored_probe_deferred(tmp_path: Path) -> None:
    log_path = tmp_path / "issue-1.log"
    log_path.write_text("[shim] .devin infra materialized\n", encoding="utf-8")

    old_time = datetime.now(UTC) - timedelta(minutes=10)
    os.utime(log_path, (old_time.timestamp(), old_time.timestamp()))

    now = datetime.now(UTC)
    probe = RealActivityProbe(
        sources=(
            ActivitySource(
                name="sessions.db",
                timestamp=None,
                staleness_seconds=None,
                error="message_nodes query failed (schema drift?): no such column: id",
            ),
            ActivitySource(
                name="devin_per_pid_log",
                timestamp=None,
                staleness_seconds=None,
                error="no per-PID log found",
            ),
        )
    )

    assert not _log_is_stalled_at_shim(
        log_path, grace_minutes=5, now=now, real_activity_probe=probe
    )


def test_log_is_stalled_at_shim_with_no_match_yet_probe_deferred(tmp_path: Path) -> None:
    log_path = tmp_path / "issue-1.log"
    log_path.write_text("[shim] .devin infra materialized\n", encoding="utf-8")

    old_time = datetime.now(UTC) - timedelta(minutes=10)
    os.utime(log_path, (old_time.timestamp(), old_time.timestamp()))

    now = datetime.now(UTC)
    probe = RealActivityProbe(
        sources=(
            ActivitySource(
                name="sessions.db",
                timestamp=None,
                staleness_seconds=None,
                error=None,
            ),
            ActivitySource(
                name="devin_per_pid_log",
                timestamp=None,
                staleness_seconds=None,
                error=None,
            ),
        )
    )

    assert not _log_is_stalled_at_shim(
        log_path, grace_minutes=5, now=now, real_activity_probe=probe
    )


def test_log_is_stalled_at_shim_worktree_files_mtime_fresh_beyond_grace(
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "issue-1.log"
    log_path.write_text("[shim] .devin infra materialized\n", encoding="utf-8")

    now = datetime.now(UTC)
    old_time = now - timedelta(minutes=10)
    os.utime(log_path, (old_time.timestamp(), old_time.timestamp()))

    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()
    source_file = worktree_path / "foo.py"
    source_file.write_text("# change", encoding="utf-8")
    worktree_mtime = now - timedelta(minutes=8)
    os.utime(source_file, (worktree_mtime.timestamp(), worktree_mtime.timestamp()))

    watchdog = WatchdogConfig(
        worktree_mtime_enabled=True,
        worktree_mtime_threshold_minutes=45,
    )
    probe = real_activity_for_worker(
        PostMortemConfig(),
        str(worktree_path),
        (now - timedelta(minutes=10)).isoformat(),
        None,
        now,
        watchdog_config=watchdog,
    )

    assert not _log_is_stalled_at_shim(
        log_path, grace_minutes=5, now=now, real_activity_probe=probe
    )


def test_log_is_stalled_at_shim_worktree_files_mtime_checkout_noise_stalls(
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "issue-1.log"
    log_path.write_text("[shim] .devin infra materialized\n", encoding="utf-8")

    now = datetime.now(UTC)
    old_time = now - timedelta(minutes=10)
    os.utime(log_path, (old_time.timestamp(), old_time.timestamp()))

    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()
    source_file = worktree_path / "foo.py"
    source_file.write_text("# change", encoding="utf-8")
    started_at = now - timedelta(minutes=30)
    os.utime(source_file, (started_at.timestamp(), started_at.timestamp()))

    watchdog = WatchdogConfig(
        worktree_mtime_enabled=True,
        worktree_mtime_threshold_minutes=45,
    )
    probe = real_activity_for_worker(
        PostMortemConfig(),
        str(worktree_path),
        started_at.isoformat(),
        None,
        now,
        watchdog_config=watchdog,
    )

    assert _log_is_stalled_at_shim(log_path, grace_minutes=5, now=now, real_activity_probe=probe)

from __future__ import annotations

import json
import os
from functools import partial
from pathlib import Path

from _devin_shell_fixtures import _make_session_sidecar

from charlie_work import worker_fate
from charlie_work.config import OrchestratorConfig, RuntimeConfig
from charlie_work.devin_shell import get_rate_limit_defer_until
from charlie_work.sidecar_failure import record_sidecar_failure
from charlie_work.state import set_throttled_until

_classify_session_failure = partial(worker_fate.classify_for, "devin")


def test_classify_session_failure_rate_limit_with_reset_time(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    log_path = tmp_path / "session.log"
    log_path.write_text(
        "Some work done...\n"
        "Error: Reached overall message rate limit. Please try again later. "
        "Your limit will reset in 10 minutes.\n",
        encoding="utf-8",
    )

    now = datetime.now(UTC).replace(microsecond=0)
    os.utime(log_path, (now.timestamp(), now.timestamp()))
    failure_kind, throttled_until = _classify_session_failure(log_path, now=now)

    assert failure_kind == "rate_limited"
    assert throttled_until is not None
    assert "T" in throttled_until
    assert "Z" in throttled_until
    throttle_time = datetime.fromisoformat(throttled_until.replace("Z", "+00:00"))
    expected_time = (now + timedelta(minutes=10)).replace(microsecond=0)
    assert throttle_time == expected_time


def test_classify_session_failure_rate_limit_without_reset_time(tmp_path: Path) -> None:
    log_path = tmp_path / "session.log"
    log_path.write_text(
        "Some work done...\nError: Reached overall message rate limit. Please try again later.\n",
        encoding="utf-8",
    )

    failure_kind, throttled_until = _classify_session_failure(log_path)

    assert failure_kind == "rate_limited"
    assert throttled_until is not None
    assert "T" in throttled_until
    assert "Z" in throttled_until


def test_classify_session_failure_quota_exhausted(tmp_path: Path) -> None:
    log_path = tmp_path / "session.log"
    log_path.write_text(
        "Some work done...\n"
        "Error: daily usage quota has been exhausted. Please try again tomorrow.\n",
        encoding="utf-8",
    )

    failure_kind, throttled_until = _classify_session_failure(log_path)

    assert failure_kind == "quota_exhausted"
    assert throttled_until is not None
    assert "T" in throttled_until
    assert "Z" in throttled_until


def test_classify_session_failure_no_throttle(tmp_path: Path) -> None:
    log_path = tmp_path / "session.log"
    log_path.write_text(
        "Some work done...\nError: something went wrong with the task\n",
        encoding="utf-8",
    )

    failure_kind, throttled_until = _classify_session_failure(log_path)

    assert failure_kind is None
    assert throttled_until is None


def test_classify_session_failure_missing_log(tmp_path: Path) -> None:
    log_path = tmp_path / "nonexistent.log"

    failure_kind, throttled_until = _classify_session_failure(log_path)

    assert failure_kind is None
    assert throttled_until is None


def test_classify_session_failure_includes_resume_margin(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    log_path = tmp_path / "session.log"
    log_path.write_text(
        "Error: Reached overall message rate limit. Your limit will reset in 3 minutes.\n",
        encoding="utf-8",
    )

    now = datetime.now(UTC).replace(microsecond=0)
    os.utime(log_path, (now.timestamp(), now.timestamp()))
    failure_kind, throttled_until = _classify_session_failure(
        log_path, resume_margin_seconds=90, now=now
    )

    assert failure_kind == "rate_limited"
    assert throttled_until is not None
    parsed = datetime.fromisoformat(throttled_until.replace("Z", "+00:00"))
    expected = (now + timedelta(minutes=3, seconds=90)).replace(microsecond=0)
    assert parsed == expected


def test_get_rate_limit_defer_until_with_reset_time(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    log_path = tmp_path / "session.log"
    log_path.write_text(
        "Error: Reached overall message rate limit. Please try again later. "
        "Your limit will reset in 10 minutes.\n",
        encoding="utf-8",
    )

    now = datetime.now(UTC).replace(microsecond=0)
    os.utime(log_path, (now.timestamp(), now.timestamp()))
    defer_until = get_rate_limit_defer_until(log_path, slack_minutes=2, now=now)

    assert defer_until is not None
    assert "T" in defer_until
    assert "Z" in defer_until
    expected = (now + timedelta(minutes=10 + 2)).replace(microsecond=0)
    parsed = datetime.fromisoformat(defer_until.replace("Z", "+00:00"))
    assert parsed == expected


def test_get_rate_limit_defer_until_without_reset_time(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    log_path = tmp_path / "session.log"
    log_path.write_text(
        "Error: Reached overall message rate limit. Please try again later.\n",
        encoding="utf-8",
    )

    now = datetime.now(UTC).replace(microsecond=0)
    os.utime(log_path, (now.timestamp(), now.timestamp()))
    defer_until = get_rate_limit_defer_until(log_path, slack_minutes=2, now=now)

    assert defer_until is not None
    expected = (now + timedelta(minutes=15 + 2)).replace(microsecond=0)
    parsed = datetime.fromisoformat(defer_until.replace("Z", "+00:00"))
    assert parsed == expected


def test_get_rate_limit_defer_until_no_match(tmp_path: Path) -> None:
    log_path = tmp_path / "session.log"
    log_path.write_text("Working on task...\n", encoding="utf-8")

    assert get_rate_limit_defer_until(log_path, slack_minutes=2) is None


def test_get_rate_limit_defer_until_includes_resume_margin(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    log_path = tmp_path / "session.log"
    log_path.write_text(
        "Error: Reached overall message rate limit. Your limit will reset in 3 minutes.\n",
        encoding="utf-8",
    )

    now = datetime.now(UTC).replace(microsecond=0)
    os.utime(log_path, (now.timestamp(), now.timestamp()))
    defer_until = get_rate_limit_defer_until(
        log_path,
        slack_minutes=2,
        now=now,
        resume_margin_seconds=90,
    )

    assert defer_until is not None
    parsed = datetime.fromisoformat(defer_until.replace("Z", "+00:00"))
    expected = (now + timedelta(minutes=3 + 2, seconds=90)).replace(microsecond=0)
    assert parsed == expected


def test_set_throttled_until_overwrites_no_accumulation() -> None:
    from datetime import UTC, datetime, timedelta

    first = (datetime.now(UTC) + timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
    second = (datetime.now(UTC) + timedelta(minutes=10)).isoformat().replace("+00:00", "Z")

    original = {}
    state = set_throttled_until(original, first, source="test")
    state = set_throttled_until(state, second, source="test")

    assert state["throttled_until"] == second
    assert original.get("throttled_until") is None


def test_update_session_record_with_failure_classification_includes_resume_margin(
    tmp_path: Path,
) -> None:
    from datetime import UTC, datetime, timedelta

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()

    sidecar_path = sessions_dir / "issue-42.json"
    sidecar_path.write_text(
        json.dumps(
            {
                "issue_number": 42,
                "branch": "agent/issue-42",
                "worktree_path": "/tmp/wt/issue-42",
                "prompt_path": "p.md",
                "command": ["devin", "--print"],
                "pid": 1234,
                "started_at": "2026-01-01T00:00:00Z",
                "log_path": str(sessions_dir / "issue-42.log"),
                "error": None,
            }
        ),
        encoding="utf-8",
    )

    log_path = sessions_dir / "issue-42.log"
    log_path.write_text(
        "Error: Reached overall message rate limit. Your limit will reset in 5 minutes.\n",
        encoding="utf-8",
    )

    config = OrchestratorConfig(runtime=RuntimeConfig(throttle_resume_margin_s=90))
    now = datetime.now(UTC).replace(microsecond=0)
    os.utime(log_path, (now.timestamp(), now.timestamp()))
    failure_kind, throttled_until = record_sidecar_failure(
        "devin", sessions_dir, 42, config=config, now=now
    )

    assert failure_kind == "rate_limited"
    assert throttled_until is not None
    parsed = datetime.fromisoformat(throttled_until.replace("Z", "+00:00"))
    expected = (now + timedelta(minutes=5, seconds=90)).replace(microsecond=0)
    assert parsed == expected


def test_classify_session_failure_tool_rejected_is_not_throttle(tmp_path: Path) -> None:
    log_path = tmp_path / "session.log"
    log_path.write_text(
        "Error: A tool was rejected by the user.\n",
        encoding="utf-8",
    )

    failure_kind, throttled_until = _classify_session_failure(log_path)

    assert failure_kind is None
    assert throttled_until is None


def test_update_session_record_tool_rejected_is_not_rate_limited(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()

    log_path = sessions_dir / "issue-42.log"
    log_path.write_text(
        "Error: A tool was rejected by the user.\n",
        encoding="utf-8",
    )
    sidecar_path = _make_session_sidecar(sessions_dir, 42, log_path)

    failure_kind, throttled_until = record_sidecar_failure(
        "devin", sessions_dir, 42, fallback_kind="stalled"
    )

    assert failure_kind == "stalled"
    assert throttled_until is None
    updated_sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert updated_sidecar["failure_kind"] == "stalled"


def test_update_session_record_custom_throttle_markers(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()

    log_path = sessions_dir / "issue-42.log"
    log_path.write_text(
        "Error: provider-specific frobnicate limit exceeded\n",
        encoding="utf-8",
    )
    sidecar_path = _make_session_sidecar(sessions_dir, 42, log_path)

    config = OrchestratorConfig(
        runtime=RuntimeConfig(throttle_error_markers=("frobnicate limit exceeded",))
    )
    failure_kind, throttled_until = record_sidecar_failure(
        "devin", sessions_dir, 42, config=config
    )

    assert failure_kind == "rate_limited"
    assert throttled_until is not None
    updated_sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert updated_sidecar["failure_kind"] == "rate_limited"


def test_classify_session_failure_anchors_window_to_log_mtime(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC).replace(microsecond=0)
    emitted_at = now - timedelta(minutes=45)
    log_path = tmp_path / "session.log"
    log_path.write_text(
        "Some work done...\n"
        "Error: Reached free model rate limit. Please try again later. "
        "Your limit will reset in 37 minutes.\n",
        encoding="utf-8",
    )
    os.utime(log_path, (emitted_at.timestamp(), emitted_at.timestamp()))

    failure_kind, throttled_until = _classify_session_failure(
        log_path, resume_margin_seconds=90, now=now
    )

    assert failure_kind == "rate_limited"
    parsed = datetime.fromisoformat(throttled_until.replace("Z", "+00:00"))
    assert parsed == now
    assert parsed != (now + timedelta(minutes=37, seconds=90)).replace(microsecond=0)
    assert parsed > emitted_at + timedelta(minutes=37, seconds=90)


def test_classify_session_failure_anchored_window_still_future(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC).replace(microsecond=0)
    emitted_at = now - timedelta(minutes=45)
    log_path = tmp_path / "session.log"
    log_path.write_text(
        "Error: Reached free model rate limit. Your limit will reset in 60 minutes.\n",
        encoding="utf-8",
    )
    os.utime(log_path, (emitted_at.timestamp(), emitted_at.timestamp()))

    failure_kind, throttled_until = _classify_session_failure(log_path, now=now)

    assert failure_kind == "rate_limited"
    parsed = datetime.fromisoformat(throttled_until.replace("Z", "+00:00"))
    expected = (emitted_at + timedelta(minutes=60)).replace(microsecond=0)
    assert parsed == expected
    assert parsed > now


def test_classify_session_failure_expired_window_clamps_to_now(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC).replace(microsecond=0)
    emitted_at = now - timedelta(minutes=45)
    log_path = tmp_path / "session.log"
    log_path.write_text(
        "Error: Reached free model rate limit. Your limit will reset in 37 minutes.\n",
        encoding="utf-8",
    )
    os.utime(log_path, (emitted_at.timestamp(), emitted_at.timestamp()))

    failure_kind, throttled_until = _classify_session_failure(log_path, now=now)

    assert failure_kind == "rate_limited"
    parsed = datetime.fromisoformat(throttled_until.replace("Z", "+00:00"))
    assert parsed == now
    assert parsed > emitted_at + timedelta(minutes=37)


def test_classify_session_failure_prefers_tail_line_timestamp(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC).replace(microsecond=0)
    emitted_at = now - timedelta(minutes=10)
    ts_line = emitted_at.isoformat().replace("+00:00", "Z")
    log_path = tmp_path / "session.log"
    log_path.write_text(
        f"{ts_line} Error: Reached free model rate limit. Your limit will reset in 37 minutes.\n",
        encoding="utf-8",
    )
    later = now - timedelta(minutes=5)
    os.utime(log_path, (later.timestamp(), later.timestamp()))

    failure_kind, throttled_until = _classify_session_failure(log_path, now=now)

    assert failure_kind == "rate_limited"
    parsed = datetime.fromisoformat(throttled_until.replace("Z", "+00:00"))
    expected = (emitted_at + timedelta(minutes=37)).replace(microsecond=0)
    assert parsed == expected
    assert parsed != (later + timedelta(minutes=37)).replace(microsecond=0)


def test_classify_session_failure_naive_tail_timestamp_uses_mtime(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC).replace(microsecond=0)
    emitted_at = now - timedelta(minutes=45)
    naive_ts = emitted_at.strftime("%Y-%m-%d %H:%M:%S")
    log_path = tmp_path / "session.log"
    log_path.write_text(
        f"{naive_ts} Error: Reached free model rate limit. Your limit will reset in 37 minutes.\n",
        encoding="utf-8",
    )
    mtime = now - timedelta(minutes=10)
    os.utime(log_path, (mtime.timestamp(), mtime.timestamp()))

    failure_kind, throttled_until = _classify_session_failure(log_path, now=now)

    assert failure_kind == "rate_limited"
    parsed = datetime.fromisoformat(throttled_until.replace("Z", "+00:00"))
    expected = (mtime + timedelta(minutes=37)).replace(microsecond=0)
    assert parsed == expected


def test_classify_session_failure_falls_back_to_now_when_stat_fails(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta
    from unittest.mock import patch

    log_path = tmp_path / "session.log"
    log_path.write_text(
        "Error: Reached free model rate limit. Your limit will reset in 10 minutes.\n",
        encoding="utf-8",
    )

    now = datetime.now(UTC).replace(microsecond=0)
    real_stat = Path.stat
    stat_calls = 0

    def flaky_stat(self: Path, *args: object, **kwargs: object) -> object:
        nonlocal stat_calls
        stat_calls += 1
        if stat_calls > 1:
            raise OSError("simulated stat failure")
        return real_stat(self, *args, **kwargs)

    with patch.object(Path, "stat", flaky_stat):
        failure_kind, throttled_until = _classify_session_failure(log_path, now=now)

    assert failure_kind == "rate_limited"
    parsed = datetime.fromisoformat(throttled_until.replace("Z", "+00:00"))
    expected = (now + timedelta(minutes=10)).replace(microsecond=0)
    assert parsed == expected


def test_get_rate_limit_defer_until_anchors_to_log_mtime(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC).replace(microsecond=0)
    emitted_at = now - timedelta(minutes=10)
    log_path = tmp_path / "session.log"
    log_path.write_text(
        "Error: Reached free model rate limit. Your limit will reset in 37 minutes.\n",
        encoding="utf-8",
    )
    os.utime(log_path, (emitted_at.timestamp(), emitted_at.timestamp()))

    defer_until = get_rate_limit_defer_until(
        log_path, slack_minutes=2, now=now, resume_margin_seconds=30
    )

    assert defer_until is not None
    parsed = datetime.fromisoformat(defer_until.replace("Z", "+00:00"))
    expected = (emitted_at + timedelta(minutes=37 + 2, seconds=30)).replace(microsecond=0)
    assert parsed == expected
    assert parsed != (now + timedelta(minutes=37 + 2, seconds=30)).replace(microsecond=0)


def test_get_rate_limit_defer_until_expired_window_clamps_to_now(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC).replace(microsecond=0)
    emitted_at = now - timedelta(minutes=45)
    log_path = tmp_path / "session.log"
    log_path.write_text(
        "Error: Reached free model rate limit. Your limit will reset in 37 minutes.\n",
        encoding="utf-8",
    )
    os.utime(log_path, (emitted_at.timestamp(), emitted_at.timestamp()))

    defer_until = get_rate_limit_defer_until(log_path, slack_minutes=2, now=now)

    assert defer_until is not None
    parsed = datetime.fromisoformat(defer_until.replace("Z", "+00:00"))
    assert parsed == now
    assert parsed > emitted_at + timedelta(minutes=37 + 2)

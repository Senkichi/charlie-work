from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from charlie_work.claude_code import ClaudeWorkerRecord
from charlie_work.config import OrchestratorConfig, ReviewDispatchConfig
from charlie_work.state import load_state, save_state, state_lock
from charlie_work.throttle_signatures import parse_reset_clock_time
from charlie_work.workflow import (
    _detect_and_handle_stalled_reviews,
    _set_reviewer_quota_exhausted_with_backoff,
)
from charlie_work.write_gate import WriteGate

from _helpers import _init_git_repo
from _review_fixtures import _dispatch_reviews_app, _write_review_packet


def _wg(state_file: Path, *, dry_run: bool = False) -> WriteGate:
    return WriteGate(dry_run=dry_run, state_path=state_file, repo="charlie-work")


_SESSION_LIMIT_NOTICE = "You've hit your session limit \u00b7 resets 4:40pm (America/Los_Angeles)"


def test_parse_reset_clock_time_future_today() -> None:
    now = datetime(2026, 7, 28, 22, 40, 0, tzinfo=UTC)
    reset = parse_reset_clock_time("resets 4:40pm (America/Los_Angeles)", now)
    assert reset == datetime(2026, 7, 28, 23, 40, 0, tzinfo=UTC)


def test_parse_reset_clock_time_already_passed_wraps_to_tomorrow() -> None:
    now = datetime(2026, 7, 28, 22, 40, 0, tzinfo=UTC)
    reset = parse_reset_clock_time("resets 1:20am (America/Los_Angeles)", now)
    assert reset == datetime(2026, 7, 29, 8, 20, 0, tzinfo=UTC)


def test_parse_reset_clock_time_12am_midnight() -> None:
    now = datetime(2026, 7, 28, 22, 40, 0, tzinfo=UTC)
    reset = parse_reset_clock_time("resets 12:00am (America/Los_Angeles)", now)
    assert reset == datetime(2026, 7, 29, 7, 0, 0, tzinfo=UTC)


def test_parse_reset_clock_time_12pm_noon() -> None:
    now = datetime(2026, 7, 28, 22, 40, 0, tzinfo=UTC)
    reset = parse_reset_clock_time("resets 12:00pm (America/Los_Angeles)", now)
    assert reset == datetime(2026, 7, 29, 19, 0, 0, tzinfo=UTC)


def test_parse_reset_clock_time_handles_full_notice() -> None:
    now = datetime(2026, 7, 28, 22, 40, 0, tzinfo=UTC)
    reset = parse_reset_clock_time(_SESSION_LIMIT_NOTICE, now)
    assert reset == datetime(2026, 7, 28, 23, 40, 0, tzinfo=UTC)


def test_parse_reset_clock_time_no_clock_form_returns_none() -> None:
    now = datetime(2026, 7, 28, 22, 40, 0, tzinfo=UTC)
    assert parse_reset_clock_time("resets in 30 minutes", now) is None
    assert parse_reset_clock_time("usage limit exceeded", now) is None
    assert parse_reset_clock_time("", now) is None


def test_parse_reset_clock_time_unknown_zone_returns_none() -> None:
    now = datetime(2026, 7, 28, 22, 40, 0, tzinfo=UTC)
    assert parse_reset_clock_time("resets 1:20am (Mars/Olympus)", now) is None


def test_parse_reset_clock_time_resolves_in_named_zone() -> None:
    now = datetime(2026, 7, 28, 22, 40, 0, tzinfo=UTC)
    reset = parse_reset_clock_time("resets 11:00pm (America/Los_Angeles)", now)
    assert reset is not None
    assert reset.astimezone(ZoneInfo("America/Los_Angeles")).strftime("%I:%M%p") == "11:00PM"


def _iso_to_dt(raw: str) -> datetime:
    return datetime.fromisoformat(raw.replace("Z", "+00:00"))


def test_backoff_uses_parsed_reset_as_throttled_until() -> None:
    config = OrchestratorConfig()
    now = datetime(2026, 7, 28, 22, 40, 0, tzinfo=UTC)
    reset_at = datetime(2026, 7, 29, 8, 20, 0, tzinfo=UTC)

    state, record = _set_reviewer_quota_exhausted_with_backoff({}, config, now, reset_at=reset_at)

    margin = timedelta(seconds=config.runtime.throttle_resume_margin_s)
    assert _iso_to_dt(record["throttled_until"]) == reset_at + margin
    assert record["reset_at"] == reset_at.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    assert _iso_to_dt(record["throttled_until"]) != now + timedelta(
        hours=config.review_dispatch.quota_reset_hours
    )
    assert _iso_to_dt(record["probe_after"]) == now + timedelta(minutes=15)


def test_backoff_falls_back_to_fixed_window_without_reset_at() -> None:
    config = OrchestratorConfig()
    now = datetime(2026, 7, 28, 22, 40, 0, tzinfo=UTC)

    state, record = _set_reviewer_quota_exhausted_with_backoff({}, config, now)

    assert _iso_to_dt(record["throttled_until"]) == now + timedelta(
        hours=config.review_dispatch.quota_reset_hours
    )
    assert record["reset_at"] is None


def test_backoff_reset_at_overrides_shorter_fixed_window() -> None:
    config = OrchestratorConfig()
    now = datetime(2026, 7, 28, 22, 40, 0, tzinfo=UTC)
    reset_at = now + timedelta(minutes=30)

    _state, record = _set_reviewer_quota_exhausted_with_backoff({}, config, now, reset_at=reset_at)

    margin = timedelta(seconds=config.runtime.throttle_resume_margin_s)
    assert _iso_to_dt(record["throttled_until"]) == reset_at + margin
    assert _iso_to_dt(record["throttled_until"]) < now + timedelta(
        hours=config.review_dispatch.quota_reset_hours
    )


def _seed_stalled(tmp_path: Path, pr_numbers: list[int]):
    repo_root = tmp_path / "repo"
    _init_git_repo(repo_root)
    reviews_dir = tmp_path / "reviews"
    reviews_dir.mkdir(parents=True, exist_ok=True)
    config = OrchestratorConfig(review_dispatch=ReviewDispatchConfig(enabled=True))
    state_file = tmp_path / "state.json"
    state_file.write_text(
        json.dumps({"version": 1, "issues": {}, "prs": {}, "events": []}),
        encoding="utf-8",
    )
    started = (datetime.now(UTC) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    with state_lock(state_file):
        state = load_state(state_file)
        for pr in pr_numbers:
            state["prs"][str(pr)] = {
                "number": pr,
                "review_dispatch_status": "review_dispatch_dispatched",
                "review_dispatched_at": started,
                "reviewer_pid": 999999999,
                "reviewer_process_start_time": 1.0,
            }
        save_state(state_file, state)
    return repo_root, reviews_dir, config, state_file


def _write_session_limit_reviewer(reviews_dir: Path, pr_number: int, tmp_path: Path) -> Path:
    log_path = reviews_dir / f"issue-{pr_number}-review.claude.log"
    log_path.write_text(_SESSION_LIMIT_NOTICE + "\n", encoding="utf-8")
    started = (datetime.now(UTC) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    sidecar = {
        "issue_number": pr_number,
        "branch": f"agent/issue-{pr_number}-fix",
        "worktree_path": str(tmp_path / "worktrees" / f"issue-{pr_number}"),
        "prompt_path": str(tmp_path / "prompt.md"),
        "command": ["claude", "-p"],
        "pid": 999999999,
        "started_at": started,
        "log_path": str(log_path),
        "error": None,
        "process_start_time": 1.0,
    }
    sidecar_path = reviews_dir / f"issue-{pr_number}.claude.json"
    sidecar_path.write_text(json.dumps(sidecar), encoding="utf-8")
    return sidecar_path


def test_stalled_sweep_emits_review_quota_exhausted_with_parsed_reset(
    tmp_path: Path,
) -> None:
    repo_root, reviews_dir, config, state_file = _seed_stalled(tmp_path, [100])
    _write_session_limit_reviewer(reviews_dir, 100, tmp_path)

    _detect_and_handle_stalled_reviews(
        reviews_dir, state_file, config, repo_root, write_gate=_wg(state_file)
    )

    state = load_state(state_file)
    quota = state.get("reviewer_quota", {})
    assert quota.get("consecutive_probe_failures") == 1

    qe_events = [e for e in state.get("events", []) if e.get("kind") == "review_quota_exhausted"]
    assert len(qe_events) == 1
    payload = qe_events[0]["payload"]
    assert payload["source"] == "stalled_review_sweep"
    assert payload["consecutive_probe_failures"] == 1
    assert payload["reset_at"] is not None
    reset_at = _iso_to_dt(payload["reset_at"])
    assert reset_at.astimezone(ZoneInfo("America/Los_Angeles")).strftime("%I:%M%p") == "04:40PM"
    margin = timedelta(seconds=config.runtime.throttle_resume_margin_s)
    assert _iso_to_dt(payload["throttled_until"]) == reset_at + margin
    assert quota.get("throttled_until") == payload["throttled_until"]


def test_stalled_sweep_falls_back_when_no_clock_reset(tmp_path: Path) -> None:
    repo_root, reviews_dir, config, state_file = _seed_stalled(tmp_path, [100])
    log_path = reviews_dir / "issue-100-review.claude.log"
    log_path.write_text("usage limit exceeded\n", encoding="utf-8")
    started = (datetime.now(UTC) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    sidecar_path = reviews_dir / "issue-100.claude.json"
    sidecar_path.write_text(
        json.dumps(
            {
                "issue_number": 100,
                "branch": "agent/issue-100-fix",
                "worktree_path": str(tmp_path / "wt"),
                "prompt_path": str(tmp_path / "prompt.md"),
                "command": ["claude", "-p"],
                "pid": 999999999,
                "started_at": started,
                "log_path": str(log_path),
                "error": None,
                "process_start_time": 1.0,
            }
        ),
        encoding="utf-8",
    )

    frozen_now = datetime.now(UTC)
    _detect_and_handle_stalled_reviews(
        reviews_dir, state_file, config, repo_root, write_gate=_wg(state_file), now=frozen_now
    )

    state = load_state(state_file)
    qe_events = [e for e in state.get("events", []) if e.get("kind") == "review_quota_exhausted"]
    assert len(qe_events) == 1
    payload = qe_events[0]["payload"]
    assert payload["reset_at"] is None
    throttled = _iso_to_dt(payload["throttled_until"])
    expected = (frozen_now + timedelta(hours=config.review_dispatch.quota_reset_hours)).replace(
        microsecond=0
    )
    assert throttled == expected


_PR = {
    "number": 100,
    "title": "Fix #10",
    "url": "https://example.test/pull/100",
    "headRefName": "agent/issue-10-fix",
    "baseRefName": "main",
    "headRefOid": "sha-100",
    "mergeStateStatus": "CLEAN",
    "body": "Closes #10",
    "labels": [],
    "isCrossRepository": False,
    "state": "OPEN",
}


def test_launch_quota_hit_emits_review_quota_exhausted_with_parsed_reset(
    monkeypatch, tmp_path: Path
) -> None:
    app = _dispatch_reviews_app(tmp_path, prs=[_PR])
    _write_review_packet(tmp_path, 100, "sha-100")

    def fake_launch(*args: Any, **kwargs: Any) -> ClaudeWorkerRecord:
        return ClaudeWorkerRecord(
            issue_number=kwargs.get("issue_number") or args[0],
            branch=kwargs.get("branch") or args[1],
            worktree_path="/fake/worktree",
            prompt_path="/fake/prompt.md",
            command=("claude", "-p", "--permission-mode", "plan"),
            pid=None,
            started_at="2026-07-28T22:00:00Z",
            log_path="/fake/log.log",
            error=_SESSION_LIMIT_NOTICE,
            process_start_time=1.0,
        )

    monkeypatch.setattr("charlie_work.workflow.launch_claude_worker", fake_launch)

    result = app.dispatch_reviews()
    state = load_state(app.paths.state_file)

    assert result.data.get("quota_hit") is True
    qe_events = [e for e in state.get("events", []) if e.get("kind") == "review_quota_exhausted"]
    assert len(qe_events) == 1
    payload = qe_events[0]["payload"]
    assert payload["source"] == "launch_quota_hit"
    assert payload["reset_at"] is not None
    reset_at = _iso_to_dt(payload["reset_at"])
    assert reset_at.astimezone(ZoneInfo("America/Los_Angeles")).strftime("%I:%M%p") == "04:40PM"
    margin = timedelta(seconds=app.config.runtime.throttle_resume_margin_s)
    assert _iso_to_dt(payload["throttled_until"]) == reset_at + margin
    assert state["reviewer_quota"]["throttled_until"] == payload["throttled_until"]
    assert state["reviewer_quota"]["reset_at"] == payload["reset_at"]


def test_clear_reviewer_quota_clears_reset_at(tmp_path: Path) -> None:
    from charlie_work.state import clear_reviewer_quota

    state = {
        "reviewer_quota": {
            "throttled_until": "2026-07-29T08:21:30Z",
            "probe_after": "2026-07-28T22:55:00Z",
            "alerted_at": "2026-07-28T22:40:00Z",
            "consecutive_probe_failures": 2,
            "reset_at": "2026-07-29T08:20:00Z",
        }
    }
    cleared = clear_reviewer_quota(state)
    quota = cleared["reviewer_quota"]
    assert "throttled_until" not in quota
    assert "probe_after" not in quota
    assert "alerted_at" not in quota
    assert "reset_at" not in quota
    assert quota.get("consecutive_probe_failures") == 2

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from _heartbeat_check_fixtures import (
    _iso,
    _load_heartbeat_check,
    _make_repo,
)


@pytest.fixture(scope="module")
def hb() -> ModuleType:
    return _load_heartbeat_check()


class FakePsutil:
    class Error(Exception):
        pass

    class NoSuchProcess(Error):
        pass

    class AccessDenied(Error):
        pass

    def __init__(self, mapping: dict[int, tuple[bool, float | None]]) -> None:
        self.mapping = mapping

    def pid_exists(self, pid: int) -> bool:
        return self.mapping.get(pid, (False, None))[0]

    def Process(self, pid: int) -> "FakeProcess":
        exists, create_time = self.mapping.get(pid, (False, None))
        if not exists:
            raise self.NoSuchProcess(pid)
        return FakeProcess(create_time, self.NoSuchProcess, pid)


class FakeProcess:
    def __init__(
        self,
        create_time_value: float | None,
        no_such_process_cls: type[Exception],
        pid: int,
    ) -> None:
        self._create_time_value = create_time_value
        self._no_such_process_cls = no_such_process_cls
        self.pid = pid

    def create_time(self) -> float:
        if self._create_time_value is None:
            raise self._no_such_process_cls(self.pid)
        return self._create_time_value


def _write_state(state_dir: Path, pr_number: int, pr_state: dict[str, Any]) -> None:
    state = {"version": 1, "prs": {str(pr_number): pr_state}}
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")


def _make_pr_dirs(state_dir: Path, pr_number: int, *, pr_mtime: float | None = None) -> Path:
    pr_dir = state_dir / "prs" / f"pr-{pr_number}"
    pr_dir.mkdir(parents=True, exist_ok=True)
    (pr_dir / "pr.json").write_text("{}", encoding="utf-8")
    (pr_dir / "review-decision.json").write_text(
        json.dumps({"decision": "pending"}), encoding="utf-8"
    )
    if pr_mtime is not None:
        os.utime(pr_dir, (pr_mtime, pr_mtime))
    return pr_dir


def _patch_gh(monkeypatch: Any, hb: ModuleType, numbers: list[int]) -> None:
    def fake_run_gh_json(args: list[str], cwd: Path) -> tuple[bool, Any, str]:
        return True, [{"number": n} for n in numbers], ""

    monkeypatch.setattr(hb, "run_gh_json", fake_run_gh_json)


def test_review_claim_timestamp_dispatched(hb: ModuleType) -> None:
    pr_state = {
        "review_dispatch_status": "review_dispatch_dispatched",
        "review_dispatched_at": "2026-07-20T22:00:00Z",
        "review_dispatch_pending_at": "2026-07-20T21:00:00Z",
        "review_dispatch_failed_at": "2026-07-20T20:00:00Z",
    }
    assert hb._review_claim_timestamp(pr_state) == "2026-07-20T22:00:00Z"


def test_review_claim_timestamp_pending(hb: ModuleType) -> None:
    pr_state = {
        "review_dispatch_status": "review_dispatch_pending",
        "review_dispatch_pending_at": "2026-07-20T21:05:00Z",
    }
    assert hb._review_claim_timestamp(pr_state) == "2026-07-20T21:05:00Z"


def test_review_claim_timestamp_failed(hb: ModuleType) -> None:
    pr_state = {
        "review_dispatch_status": "review_dispatch_failed",
        "review_dispatch_failed_at": "2026-07-20T20:15:00Z",
    }
    assert hb._review_claim_timestamp(pr_state) == "2026-07-20T20:15:00Z"


def test_review_claim_timestamp_unknown_uses_newest(hb: ModuleType) -> None:
    pr_state = {
        "review_dispatch_status": None,
        "review_dispatched_at": "2026-07-20T22:00:00Z",
        "review_dispatch_pending_at": "2026-07-20T23:00:00Z",
    }
    assert hb._review_claim_timestamp(pr_state) == "2026-07-20T23:00:00Z"


def test_reviewer_pid_alive_none_without_pid(hb: ModuleType, monkeypatch: Any) -> None:
    monkeypatch.setattr(hb, "psutil", FakePsutil({}))
    assert hb._reviewer_pid_alive({}) is None


def test_reviewer_pid_alive_false_for_dead_pid(hb: ModuleType, monkeypatch: Any) -> None:
    monkeypatch.setattr(hb, "psutil", FakePsutil({12345: (False, None)}))
    assert hb._reviewer_pid_alive({"reviewer_pid": 12345}) is False


def test_reviewer_pid_alive_true_when_alive(hb: ModuleType, monkeypatch: Any) -> None:
    monkeypatch.setattr(hb, "psutil", FakePsutil({12345: (True, 1000.0)}))
    assert (
        hb._reviewer_pid_alive({"reviewer_pid": 12345, "reviewer_process_start_time": 1000.0})
        is True
    )


def test_reviewer_pid_alive_false_when_recycled(hb: ModuleType, monkeypatch: Any) -> None:
    monkeypatch.setattr(hb, "psutil", FakePsutil({12345: (True, 2000.0)}))
    assert (
        hb._reviewer_pid_alive({"reviewer_pid": 12345, "reviewer_process_start_time": 1000.0})
        is False
    )


def test_reviewer_pid_alive_true_on_indeterminate_start_time(
    hb: ModuleType, monkeypatch: Any
) -> None:
    monkeypatch.setattr(hb, "psutil", FakePsutil({12345: (True, None)}))
    assert (
        hb._reviewer_pid_alive({"reviewer_pid": 12345, "reviewer_process_start_time": 1000.0})
        is True
    )


def test_check_review_liveness_uses_state_timestamp_not_packet_mtime(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    _patch_gh(monkeypatch, hb, [513])
    _make_pr_dirs(
        repo.state_dir,
        513,
        pr_mtime=(datetime(2020, 1, 1, tzinfo=timezone.utc)).timestamp(),
    )
    _write_state(
        repo.state_dir,
        513,
        {
            "review_dispatch_status": "review_dispatch_dispatched",
            "review_dispatched_at": _iso(10),
            "reviewer_pid": 12345,
            "reviewer_process_start_time": 1000.0,
        },
    )
    monkeypatch.setattr(hb, "psutil", FakePsutil({12345: (True, 1000.0)}))

    report = hb.Report()
    hb.check_review_liveness(report, repo)

    assert not report.anomaly
    assert report.lines and "review-liveness" in report.lines[0]
    assert "pid=12345 alive" in report.lines[0]
    assert "open_claims=1" in report.lines[0]


def test_check_review_liveness_flags_dead_pid_past_threshold(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    _patch_gh(monkeypatch, hb, [516])
    _make_pr_dirs(repo.state_dir, 516)
    _write_state(
        repo.state_dir,
        516,
        {
            "review_dispatch_status": "review_dispatch_dispatched",
            "review_dispatched_at": _iso(60),
            "reviewer_pid": 24616,
            "reviewer_process_start_time": 1000.0,
        },
    )
    monkeypatch.setattr(hb, "psutil", FakePsutil({24616: (False, None)}))

    report = hb.Report()
    hb.check_review_liveness(report, repo)

    assert report.anomaly
    assert "pid=24616 dead" in report.lines[0]
    assert "threshold=45m" in report.lines[0]


def test_check_review_liveness_ok_for_dead_pid_inside_grace_window(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    _patch_gh(monkeypatch, hb, [516])
    _make_pr_dirs(repo.state_dir, 516)
    _write_state(
        repo.state_dir,
        516,
        {
            "review_dispatch_status": "review_dispatch_dispatched",
            "review_dispatched_at": _iso(20),
            "reviewer_pid": 24616,
            "reviewer_process_start_time": 1000.0,
        },
    )
    monkeypatch.setattr(hb, "psutil", FakePsutil({24616: (False, None)}))

    report = hb.Report()
    hb.check_review_liveness(report, repo)

    assert not report.anomaly
    assert "pid=24616 dead" in report.lines[0]


def test_check_review_liveness_uses_pending_timestamp(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    frozen_now = datetime(2026, 7, 29, 12, 0, 0, tzinfo=timezone.utc)
    repo = _make_repo(hb, tmp_path)
    _patch_gh(monkeypatch, hb, [100])
    _make_pr_dirs(repo.state_dir, 100)
    _write_state(
        repo.state_dir,
        100,
        {
            "review_dispatch_status": "review_dispatch_pending",
            "review_dispatch_pending_at": _iso(5, base=frozen_now),
        },
    )

    report = hb.Report()
    hb.check_review_liveness(report, repo, now=frozen_now)

    assert not report.anomaly
    assert "pid=None" in report.lines[0]
    assert "oldest_min=5" in report.lines[0]


def test_check_review_liveness_falls_back_to_packet_mtime_when_state_timestamp_missing(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    _patch_gh(monkeypatch, hb, [200])
    _make_pr_dirs(
        repo.state_dir,
        200,
        pr_mtime=(datetime(2020, 1, 1, tzinfo=timezone.utc)).timestamp(),
    )
    _write_state(repo.state_dir, 200, {"review_dispatch_status": None})

    report = hb.Report()
    hb.check_review_liveness(report, repo)

    assert report.anomaly
    assert "pr-200" in report.lines[0]


def _write_state_multi(state_dir: Path, prs: dict[int, dict[str, Any]]) -> None:
    state = {"version": 1, "prs": {str(n): pr_state for n, pr_state in prs.items()}}
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")


def test_check_review_liveness_escalated_pr_not_anomaly(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    frozen_now = datetime(2026, 8, 19, 5, 13, 0, tzinfo=timezone.utc)
    repo = _make_repo(hb, tmp_path)
    _patch_gh(monkeypatch, hb, [1736])
    _make_pr_dirs(
        repo.state_dir,
        1736,
        pr_mtime=(frozen_now - timedelta(hours=14)).timestamp(),
    )
    _write_state(
        repo.state_dir,
        1736,
        {
            "status": "escalated",
            "review_dispatch_status": "review_dispatch_dispatched",
            "review_dispatched_at": _iso(871, base=frozen_now),
            "reviewer_pid": None,
        },
    )

    report = hb.Report()
    hb.check_review_liveness(report, repo, now=frozen_now)

    assert not report.anomaly
    assert report.lines and "review-liveness" in report.lines[0]
    assert "open_claims=0" in report.lines[0]
    assert "escalated=1" in report.lines[0]
    assert "pr-1736" not in report.lines[0]


def test_check_review_liveness_escalated_mixed_with_still_stale_open_claim(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    frozen_now = datetime(2026, 8, 19, 5, 13, 0, tzinfo=timezone.utc)
    repo = _make_repo(hb, tmp_path)
    _patch_gh(monkeypatch, hb, [1736, 2000])
    _make_pr_dirs(
        repo.state_dir,
        1736,
        pr_mtime=(frozen_now - timedelta(hours=14)).timestamp(),
    )
    _make_pr_dirs(repo.state_dir, 2000)
    _write_state_multi(
        repo.state_dir,
        {
            1736: {
                "status": "escalated",
                "review_dispatch_status": "review_dispatch_dispatched",
                "review_dispatched_at": _iso(871, base=frozen_now),
                "reviewer_pid": None,
            },
            2000: {
                "review_dispatch_status": "review_dispatch_dispatched",
                "review_dispatched_at": _iso(60, base=frozen_now),
                "reviewer_pid": 24616,
                "reviewer_process_start_time": 1000.0,
            },
        },
    )
    monkeypatch.setattr(hb, "psutil", FakePsutil({24616: (False, None)}))

    report = hb.Report()
    hb.check_review_liveness(report, repo, now=frozen_now)

    assert report.anomaly
    assert "pr-2000" in report.lines[0]
    assert "threshold=45m" in report.lines[0]
    assert "escalated=1" in report.lines[0]
    assert "open_claims=1" in report.lines[0]
    assert "pr-1736" not in report.lines[0]


def test_check_review_liveness_non_escalated_pending_status_still_counts(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    frozen_now = datetime(2026, 8, 19, 5, 13, 0, tzinfo=timezone.utc)
    repo = _make_repo(hb, tmp_path)
    _patch_gh(monkeypatch, hb, [3000])
    _make_pr_dirs(repo.state_dir, 3000)
    _write_state(
        repo.state_dir,
        3000,
        {
            "review_dispatch_status": "review_dispatch_dispatched",
            "review_dispatched_at": _iso(60, base=frozen_now),
            "reviewer_pid": 24616,
            "reviewer_process_start_time": 1000.0,
        },
    )
    monkeypatch.setattr(hb, "psutil", FakePsutil({24616: (False, None)}))

    report = hb.Report()
    hb.check_review_liveness(report, repo, now=frozen_now)

    assert report.anomaly
    assert "pr-3000" in report.lines[0]
    assert "open_claims=1" in report.lines[0]
    assert "escalated=" not in report.lines[0]


def test_review_claim_timestamp_completed_rebuilt_uses_prompt_mtime(
    hb: ModuleType, tmp_path: Path
) -> None:
    pr_dir = tmp_path / "prs" / "pr-1395"
    pr_dir.mkdir(parents=True)
    rebuild_time = datetime(2026, 8, 23, 0, 52, 19, tzinfo=timezone.utc)
    (pr_dir / "review-prompt.md").write_text("prompt", encoding="utf-8")
    os.utime(pr_dir / "review-prompt.md", (rebuild_time.timestamp(),) * 2)

    pr_state = {
        "review_dispatch_status": "review_dispatch_completed",
        "review_dispatched_at": "2026-08-22T22:49:27Z",
        "reviewed_head_sha": "prior-cycle-head-sha",
    }
    decision = {"decision": "pending", "reviewed_head_sha": "new-head-sha"}

    timestamp = hb._review_claim_timestamp(pr_state, pr_dir=pr_dir, decision=decision)
    assert timestamp is not None
    parsed = hb.parse_iso(timestamp)
    assert parsed == rebuild_time


def test_review_claim_timestamp_completed_same_head_rebuilt_uses_prompt_mtime(
    hb: ModuleType, tmp_path: Path
) -> None:
    pr_dir = tmp_path / "prs" / "pr-1432"
    pr_dir.mkdir(parents=True)
    rebuild_time = datetime(2026, 8, 24, 9, 17, 38, tzinfo=timezone.utc)
    (pr_dir / "review-prompt.md").write_text("prompt", encoding="utf-8")
    os.utime(pr_dir / "review-prompt.md", (rebuild_time.timestamp(),) * 2)

    pr_state = {
        "review_dispatch_status": "review_dispatch_completed",
        "review_dispatched_at": "2026-08-24T02:07:25Z",
        "reviewed_head_sha": "93bf8ed",
    }
    decision = {"decision": "pending", "reviewed_head_sha": "93bf8ed"}

    timestamp = hb._review_claim_timestamp(pr_state, pr_dir=pr_dir, decision=decision)
    assert timestamp is not None
    parsed = hb.parse_iso(timestamp)
    assert parsed == rebuild_time


def test_review_claim_timestamp_completed_prompt_older_than_dispatch_uses_dispatch(
    hb: ModuleType, tmp_path: Path
) -> None:
    pr_dir = tmp_path / "prs" / "pr-43"
    pr_dir.mkdir(parents=True)
    stale_prompt_time = datetime(2026, 8, 22, 20, 0, 0, tzinfo=timezone.utc)
    (pr_dir / "review-prompt.md").write_text("prompt", encoding="utf-8")
    os.utime(pr_dir / "review-prompt.md", (stale_prompt_time.timestamp(),) * 2)

    pr_state = {
        "review_dispatch_status": "review_dispatch_completed",
        "review_dispatched_at": "2026-08-22T22:49:27Z",
        "reviewed_head_sha": "same-head-sha",
    }
    decision = {"decision": "pending", "reviewed_head_sha": "same-head-sha"}

    assert (
        hb._review_claim_timestamp(pr_state, pr_dir=pr_dir, decision=decision)
        == "2026-08-22T22:49:27Z"
    )


def test_review_claim_timestamp_completed_missing_prompt_falls_back_to_state(
    hb: ModuleType, tmp_path: Path
) -> None:
    pr_dir = tmp_path / "prs" / "pr-44"
    pr_dir.mkdir(parents=True)

    pr_state = {
        "review_dispatch_status": "review_dispatch_completed",
        "review_dispatched_at": "2026-08-22T22:49:27Z",
        "reviewed_head_sha": "same-head-sha",
    }
    decision = {"decision": "pending", "reviewed_head_sha": "same-head-sha"}

    assert (
        hb._review_claim_timestamp(pr_state, pr_dir=pr_dir, decision=decision)
        == "2026-08-22T22:49:27Z"
    )


def test_check_review_liveness_completed_rebuilt_no_false_anomaly(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    frozen_now = datetime(2026, 8, 23, 1, 7, 0, tzinfo=timezone.utc)
    rebuild_time = datetime(2026, 8, 23, 0, 52, 19, tzinfo=timezone.utc)
    repo = _make_repo(hb, tmp_path)
    _patch_gh(monkeypatch, hb, [1395])
    pr_dir = repo.state_dir / "prs" / "pr-1395"
    pr_dir.mkdir(parents=True)
    (pr_dir / "pr.json").write_text("{}", encoding="utf-8")
    (pr_dir / "review-decision.json").write_text(
        json.dumps({"decision": "pending", "reviewed_head_sha": "new-head-sha"}),
        encoding="utf-8",
    )
    (pr_dir / "review-prompt.md").write_text("prompt", encoding="utf-8")
    os.utime(pr_dir / "review-prompt.md", (rebuild_time.timestamp(),) * 2)
    _write_state(
        repo.state_dir,
        1395,
        {
            "review_dispatch_status": "review_dispatch_completed",
            "review_dispatched_at": "2026-08-22T22:49:27Z",
            "reviewed_head_sha": "prior-cycle-head-sha",
            "reviewer_pid": None,
        },
    )

    report = hb.Report()
    hb.check_review_liveness(report, repo, now=frozen_now)

    assert not report.anomaly
    assert report.lines and "review-liveness" in report.lines[0]
    assert "open_claims=1" in report.lines[0]
    assert "oldest_min=15" in report.lines[0]
    assert "138" not in report.lines[0]


def test_check_review_liveness_completed_same_head_rebuilt_no_false_anomaly(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    frozen_now = datetime(2026, 8, 24, 9, 55, 0, tzinfo=timezone.utc)
    rebuild_time = datetime(2026, 8, 24, 9, 17, 38, tzinfo=timezone.utc)
    repo = _make_repo(hb, tmp_path)
    _patch_gh(monkeypatch, hb, [1432])
    pr_dir = repo.state_dir / "prs" / "pr-1432"
    pr_dir.mkdir(parents=True)
    (pr_dir / "pr.json").write_text("{}", encoding="utf-8")
    (pr_dir / "review-decision.json").write_text(
        json.dumps({"decision": "pending", "reviewed_head_sha": "93bf8ed"}),
        encoding="utf-8",
    )
    (pr_dir / "review-prompt.md").write_text("prompt", encoding="utf-8")
    os.utime(pr_dir / "review-prompt.md", (rebuild_time.timestamp(),) * 2)
    _write_state(
        repo.state_dir,
        1432,
        {
            "review_dispatch_status": "review_dispatch_completed",
            "review_dispatched_at": "2026-08-24T02:07:25Z",
            "reviewed_head_sha": "93bf8ed",
            "reviewer_pid": None,
        },
    )

    report = hb.Report()
    hb.check_review_liveness(report, repo, now=frozen_now)

    assert not report.anomaly
    assert report.lines and "review-liveness" in report.lines[0]
    assert "open_claims=1" in report.lines[0]
    assert "oldest_min=37" in report.lines[0]
    assert "467" not in report.lines[0]

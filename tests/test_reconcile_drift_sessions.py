from __future__ import annotations

import json
import logging
import pytest
from datetime import (
    UTC,
    datetime,
    timedelta,
)
from pathlib import Path
from _reconcile_fixtures import (
    FakeGitHub,
    _issue,
    _pr,
)
from _sessions_db_fixtures import make_sessions_db
from charlie_work.config import (
    OrchestratorConfig,
    PostMortemConfig,
)
from charlie_work.paths import (
    resolved_layout,
    runtime_paths,
)
from charlie_work.reconcile import (
    DriftItem,
    apply_fixes,
    detect_drift,
)
from charlie_work.state import empty_state


def test_detect_drift_provider_throttle_detected_with_repo_root(tmp_path: Path) -> None:
    from charlie_work.devin_shell import SessionRecord
    from datetime import UTC, datetime

    config = OrchestratorConfig()
    gh = FakeGitHub(prs=[], issues=[])
    state = empty_state()

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    log_path = sessions_dir / "issue-42.log"
    log_path.write_text(
        "Some work done...\n"
        "Error: Reached overall message rate limit. Please try again later. "
        "Your limit will reset in 10 minutes.\n",
        encoding="utf-8",
    )

    sidecar_path = sessions_dir / "issue-42.json"
    record = SessionRecord(
        issue_number=42,
        branch="agent/issue-42-x",
        worktree_path="/tmp/worktree",
        prompt_path="/tmp/prompt.md",
        command=("devin", "--prompt-file", "/tmp/prompt.md"),
        pid=None,
        started_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        log_path=str(log_path),
        error=None,
    )
    import json

    sidecar_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")

    claude_sidecar = sessions_dir / "issue-42.claude.json"
    if claude_sidecar.exists():
        claude_sidecar.unlink()

    drift = detect_drift(gh, state, config, repo_root=tmp_path)

    throttle_drift = [d for d in drift if d.kind == "provider_throttle_detected"]
    assert len(throttle_drift) == 1
    assert throttle_drift[0].issue_number == 42
    assert "rate_limited" in throttle_drift[0].detail
    assert "throttled_until" in throttle_drift[0].fix_actions[0]
    assert throttle_drift[0].throttle_reason == "rate_limited"
    assert throttle_drift[0].throttle_adapter_kind == "devin"


def test_detect_drift_defers_dead_session_on_inconclusive_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work.config import WatchdogConfig
    from charlie_work.devin_shell import SessionRecord, _sidecar_path as devin_sidecar_path
    from charlie_work.post_mortem import ActivitySource, RealActivityProbe

    config = OrchestratorConfig(
        watchdog=WatchdogConfig(max_inconclusive_probe_deferrals=1),
    )
    gh = FakeGitHub(prs=[], issues=[])
    state = empty_state()

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    log_path = sessions_dir / "issue-42.log"
    log_path.write_text("Session log\n", encoding="utf-8")

    sidecar_path = devin_sidecar_path(sessions_dir, 42)
    record = SessionRecord(
        issue_number=42,
        branch="agent/issue-42-x",
        worktree_path="/tmp/worktree",
        prompt_path="/tmp/prompt.md",
        command=("devin", "--prompt-file", "/tmp/prompt.md"),
        pid=99999,
        started_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        log_path=str(log_path),
        error=None,
    )
    sidecar_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")

    def _inconclusive_probe(*_args: object, **_kwargs: object) -> RealActivityProbe:
        return RealActivityProbe(
            sources=(
                ActivitySource(
                    name="sessions.db",
                    timestamp=None,
                    staleness_seconds=None,
                    error="no session found matching working_directory",
                ),
                ActivitySource(
                    name="devin_per_pid_log",
                    timestamp=None,
                    staleness_seconds=None,
                    error="no per-PID log found",
                ),
            )
        )

    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: False)
    monkeypatch.setattr("charlie_work.worker.real_activity_probe_for", _inconclusive_probe)

    drift = detect_drift(gh, state, config, repo_root=tmp_path)

    assert sidecar_path.exists(), "detect_drift should defer, not reap, on an inconclusive probe"
    sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert sidecar.get("inconclusive_probe_deferred_count") == 1

    assert not any(d.issue_number == 42 for d in drift)
    assert gh.labels_added == []
    assert gh.labels_removed == []


def test_apply_fixes_provider_throttle_sets_throttled_until() -> None:
    from datetime import UTC, datetime, timedelta

    config = OrchestratorConfig()
    gh = FakeGitHub(prs=[], issues=[])
    state = empty_state()

    throttled_until = (
        (datetime.now(UTC) + timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
    )
    drift = [
        DriftItem(
            kind="provider_throttle_detected",
            issue_number=42,
            pr_number=None,
            detail="issue #42 session died with rate_limited",
            fix_actions=(f"set throttled_until={throttled_until}",),
        )
    ]

    new_state = apply_fixes(gh, state, drift, config)

    assert new_state.get("throttled_until") == throttled_until
    assert state.get("throttled_until") is None


def test_apply_fixes_provider_throttle_threads_reason_and_adapter_kind() -> None:
    from datetime import UTC, datetime, timedelta

    config = OrchestratorConfig()
    gh = FakeGitHub(prs=[], issues=[])
    state = empty_state()

    throttled_until = (datetime.now(UTC) + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    drift = [
        DriftItem(
            kind="provider_throttle_detected",
            issue_number=42,
            pr_number=None,
            detail="issue #42 session died with provider_auth",
            fix_actions=(f"set throttled_until={throttled_until}",),
            throttle_reason="provider_auth",
            throttle_adapter_kind="devin",
        )
    ]

    new_state = apply_fixes(gh, state, drift, config)

    assert new_state.get("throttled_until") == throttled_until
    assert new_state.get("throttle_reason") == "provider_auth"
    assert new_state.get("throttle_adapter_kind") == "devin"


def test_detect_drift_provider_throttle_detected_stamps_the_sessions_role_key(
    tmp_path: Path,
) -> None:
    from charlie_work import role_quota_ledger
    from charlie_work.devin_shell import SessionRecord

    config = OrchestratorConfig()
    gh = FakeGitHub(prs=[], issues=[])
    state = empty_state()

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    log_path = sessions_dir / "issue-42.log"
    log_path.write_text(
        "Some work done...\n"
        "Error: Reached overall message rate limit. Please try again later. "
        "Your limit will reset in 10 minutes.\n",
        encoding="utf-8",
    )
    sidecar_path = sessions_dir / "issue-42.json"
    record = SessionRecord(
        issue_number=42,
        branch="agent/issue-42-x",
        worktree_path="/tmp/worktree",
        prompt_path="/tmp/prompt.md",
        command=("devin", "--prompt-file", "/tmp/prompt.md"),
        pid=None,
        started_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        log_path=str(log_path),
        error=None,
    )
    sidecar_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")
    assert role_quota_ledger.stamp_session(
        sidecar_path,
        role_quota_ledger.session_stamp("worker", "devin-shell", "swe-2-high", 0),
    )

    drift = detect_drift(gh, state, config, repo_root=tmp_path)

    throttle_drift = [d for d in drift if d.kind == "provider_throttle_detected"]
    assert len(throttle_drift) == 1
    assert throttle_drift[0].throttle_harness == "devin-shell"
    assert throttle_drift[0].throttle_model == "swe-2-high"


def test_apply_fixes_provider_throttle_threads_the_role_key() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(prs=[], issues=[])
    state = empty_state()

    throttled_until = (datetime.now(UTC) + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    drift = [
        DriftItem(
            kind="provider_throttle_detected",
            issue_number=42,
            pr_number=None,
            detail="issue #42 session died with rate_limited",
            fix_actions=(f"set throttled_until={throttled_until}",),
            throttle_reason="rate_limited",
            throttle_adapter_kind="devin",
            throttle_harness="devin-shell",
            throttle_model="swe-2-high",
        )
    ]

    new_state = apply_fixes(gh, state, drift, config)

    assert new_state.get("throttled_until") == throttled_until
    assert new_state.get("throttle_harness") == "devin-shell"
    assert new_state.get("throttle_model") == "swe-2-high"


def test_detect_drift_without_repo_root_skips_session_check() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(prs=[], issues=[])
    state = empty_state()

    drift = detect_drift(gh, state, config)

    assert [d for d in drift if d.kind == "provider_throttle_detected"] == []
    assert [d for d in drift if d.kind == "session_failed_relabeled"] == []


def test_detect_drift_claude_code_session_collision_with_unrelated_open_pr(tmp_path: Path) -> None:
    from charlie_work.claude_code import ClaudeWorkerRecord
    from datetime import UTC, datetime

    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(42, "OPEN", head_ref="some-unrelated-branch")],
        issues=[_issue(42, [config.labels.in_progress])],
    )
    state = empty_state()

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    log_path = sessions_dir / "issue-42.log"
    log_path.write_text(
        "Some work done...\n"
        "Error: Reached overall message rate limit. Please try again later. "
        "Your limit will reset in 10 minutes.\n",
        encoding="utf-8",
    )

    sidecar_path = sessions_dir / "issue-42.claude.json"
    record = ClaudeWorkerRecord(
        issue_number=42,
        branch="agent/issue-42-x",
        worktree_path="/tmp/worktree",
        prompt_path="/tmp/prompt.md",
        command=("claude", "--prompt-file", "/tmp/prompt.md"),
        pid=None,
        started_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        log_path=str(log_path),
        error=None,
    )
    import json

    sidecar_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")

    drift = detect_drift(gh, state, config, repo_root=tmp_path)

    relabel_drift = [d for d in drift if d.kind == "session_failed_relabeled"]
    assert len(relabel_drift) >= 1
    assert all(d.issue_number == 42 for d in relabel_drift)
    assert config.labels.in_progress in relabel_drift[0].remove_labels


def test_detect_drift_live_session_no_pr_no_issue_active_drift(tmp_path: Path) -> None:
    import os
    from charlie_work.devin_shell import SessionRecord, _get_process_start_time
    from datetime import UTC, datetime

    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[],
        issues=[_issue(42, [config.labels.in_progress])],
    )
    state = empty_state()

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    log_path = sessions_dir / "issue-42.log"
    log_path.write_text("Worker is running...\n", encoding="utf-8")

    current_pid = os.getpid()
    current_start_time = _get_process_start_time(current_pid)
    sidecar_path = sessions_dir / "issue-42.json"
    record = SessionRecord(
        issue_number=42,
        branch="agent/issue-42-x",
        worktree_path="/tmp/worktree",
        prompt_path="/tmp/prompt.md",
        command=("devin", "--prompt-file", "/tmp/prompt.md"),
        pid=current_pid,
        started_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        log_path=str(log_path),
        error=None,
        process_start_time=current_start_time,
    )
    import json

    sidecar_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")

    claude_sidecar = sessions_dir / "issue-42.claude.json"
    if claude_sidecar.exists():
        claude_sidecar.unlink()

    drift = detect_drift(gh, state, config, repo_root=tmp_path)

    issue_active_drift = [d for d in drift if d.kind == "issue_active_label_no_open_pr"]
    assert len(issue_active_drift) == 0, (
        "Should not emit issue_active_label_no_open_pr when session is still alive"
    )

    relabel_drift = [d for d in drift if d.kind == "session_failed_relabeled"]
    assert len(relabel_drift) == 0, "Should not emit session_failed_relabeled for live session"


def test_detect_drift_dead_session_no_pr_still_triggers_issue_active_drift(tmp_path: Path) -> None:
    from charlie_work.devin_shell import SessionRecord
    from datetime import UTC, datetime

    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[],
        issues=[_issue(42, [config.labels.in_progress])],
    )
    state = empty_state()

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    log_path = sessions_dir / "issue-42.log"
    log_path.write_text("Worker died...\n", encoding="utf-8")

    sidecar_path = sessions_dir / "issue-42.json"
    record = SessionRecord(
        issue_number=42,
        branch="agent/issue-42-x",
        worktree_path="/tmp/worktree",
        prompt_path="/tmp/prompt.md",
        command=("devin", "--prompt-file", "/tmp/prompt.md"),
        pid=None,
        started_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        log_path=str(log_path),
        error=None,
    )
    import json

    sidecar_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")

    claude_sidecar = sessions_dir / "issue-42.claude.json"
    if claude_sidecar.exists():
        claude_sidecar.unlink()

    drift = detect_drift(gh, state, config, repo_root=tmp_path)

    relabel_drift = [d for d in drift if d.kind == "session_failed_relabeled"]
    assert len(relabel_drift) >= 1, "Should emit session_failed_relabeled for dead session"

    issue_active_drift = [d for d in drift if d.kind == "issue_active_label_no_open_pr"]
    assert len(issue_active_drift) == 0, (
        "Should not emit issue_active_label_no_open_pr when session_failed_relabeled handles it"
    )


def test_detect_drift_launch_stalled_session(tmp_path: Path) -> None:
    from charlie_work.devin_shell import SessionRecord
    from charlie_work.worker import _log_is_stalled_at_shim

    config = OrchestratorConfig()
    gh = FakeGitHub(prs=[], issues=[])
    state = empty_state()

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()

    log_path = sessions_dir / "issue-42.log"
    log_path.write_text("[shim] .devin infra materialized\n", encoding="utf-8")

    old_time = datetime.now(UTC) - timedelta(minutes=10)
    import os

    os.utime(log_path, (old_time.timestamp(), old_time.timestamp()))

    now = datetime.now(UTC)
    assert _log_is_stalled_at_shim(log_path, config.watchdog.launch_stall_grace_minutes, now)

    issue_number = 42
    from charlie_work.devin_shell import _sidecar_path as devin_sidecar_path

    sidecar_path = devin_sidecar_path(sessions_dir, issue_number)
    record = SessionRecord(
        issue_number=issue_number,
        branch="agent/issue-42",
        worktree_path="/tmp/worktree-42",
        prompt_path="/tmp/prompt-42.md",
        command=("devin", "prompt.md"),
        pid=None,
        started_at="2026-07-09T00:00:00Z",
        log_path=str(log_path),
        error=None,
        process_start_time=None,
    )
    import json

    sidecar_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")

    drift = detect_drift(gh, state, config, repo_root=tmp_path)

    assert len(drift) == 0


def test_detect_drift_launch_stalled_calls_kill_process_tree(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import json
    import os
    from unittest.mock import patch

    from charlie_work.devin_shell import SessionRecord

    worktree_path = "/tmp/worktree-55"
    now = datetime.now(UTC)

    db_path = tmp_path / "sessions.db"
    make_sessions_db(
        db_path,
        session_id="sess-55",
        working_directory=worktree_path,
        created_at=now.isoformat(),
        rows=[
            {
                "role": "assistant",
                "content": "still working",
                "created_at": (now - timedelta(minutes=20)).isoformat(),
            }
        ],
    )

    config = OrchestratorConfig(post_mortem=PostMortemConfig(db_path=str(db_path)))
    gh = FakeGitHub(prs=[], issues=[_issue(55, [config.labels.in_progress])])
    state = empty_state()

    sessions_dir = resolved_layout(config, tmp_path).sessions_dir
    sessions_dir.mkdir(parents=True, exist_ok=True)

    log_path = sessions_dir / "issue-55.log"
    log_path.write_text("[shim] .devin infra materialized\n", encoding="utf-8")
    old_time = now - timedelta(minutes=20)
    os.utime(log_path, (old_time.timestamp(), old_time.timestamp()))

    fake_pid = 99999
    fake_start_time = 1700000000.0

    from charlie_work.devin_shell import _sidecar_path as devin_sidecar_path

    sidecar_path = devin_sidecar_path(sessions_dir, 55)
    record = SessionRecord(
        issue_number=55,
        branch="agent/issue-55",
        worktree_path=worktree_path,
        prompt_path="/tmp/prompt-55.md",
        command=("devin", "prompt.md"),
        pid=fake_pid,
        started_at="2026-07-09T00:00:00Z",
        log_path=str(log_path),
        error=None,
        process_start_time=fake_start_time,
    )
    sidecar_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")

    (sessions_dir / "issue-55.claude.json").unlink(missing_ok=True)

    kill_calls: list[tuple[int, float | None]] = []

    def fake_kill(pid: int, expected_start_time: float | None = None) -> list[int]:
        kill_calls.append((pid, expected_start_time))
        return [pid]

    with (
        patch("charlie_work.worker_fate.is_alive", return_value=True),
        patch("charlie_work.reconcile_worker_sweep.kill_process_tree", fake_kill),
    ):
        detect_drift(gh, state, config, repo_root=tmp_path)

    assert len(kill_calls) == 1, (
        f"Expected kill_process_tree to be called exactly once, got {kill_calls}"
    )
    warning_records = [
        record
        for record in caplog.records
        if record.name == "charlie_work.reconcile_worker_sweep"
        and record.levelno == logging.WARNING
    ]
    assert len(warning_records) == 1
    assert warning_records[0].getMessage().startswith("reconcile_launch_stall_kill issue=55")


def test_detect_drift_dead_api_session_settles_budget_ledger(tmp_path: Path) -> None:
    from _api_budget_fixtures import (
        api_worker_config,
        ledger_entries,
        write_api_events,
        write_api_sidecar,
    )

    config = OrchestratorConfig(
        api_worker=api_worker_config(),
        post_mortem=PostMortemConfig(enabled=False),
    )
    gh = FakeGitHub(
        prs=[],
        issues=[_issue(42, [config.labels.in_progress])],
    )
    state = empty_state()

    sessions_dir = resolved_layout(config, tmp_path).sessions_dir
    sessions_dir.mkdir(parents=True, exist_ok=True)
    write_api_sidecar(sessions_dir, 42, provider="example")
    write_api_events(sessions_dir, 42)

    state_dir_root = runtime_paths(tmp_path, config.runtime.state_dir).root

    detect_drift(gh, state, config, repo_root=tmp_path)

    sessions = ledger_entries(state_dir_root)
    assert len(sessions) == 1, "dead api session must settle into the ledger"
    entry = sessions[0]
    assert entry.issue == 42
    assert entry.provider == "example"
    assert entry.model == "example-model"
    assert entry.usd == pytest.approx(6.15)


def test_detect_drift_launch_stalled_api_session_settles_budget_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os as _os

    from _api_budget_fixtures import (
        api_worker_config,
        ledger_entries,
        write_api_events,
        write_api_sidecar,
    )
    from charlie_work.post_mortem import ActivitySource, RealActivityProbe

    config = OrchestratorConfig(
        api_worker=api_worker_config(),
        post_mortem=PostMortemConfig(enabled=False),
    )
    gh = FakeGitHub(
        prs=[],
        issues=[_issue(55, [config.labels.in_progress])],
    )
    state = empty_state()

    sessions_dir = resolved_layout(config, tmp_path).sessions_dir
    sessions_dir.mkdir(parents=True, exist_ok=True)
    write_api_sidecar(sessions_dir, 55, provider="example")
    write_api_events(sessions_dir, 55)

    log_path = sessions_dir / "issue-55.claude.log"
    log_path.write_text("[shim] .devin infra materialized\n", encoding="utf-8")
    old_time = datetime.now(UTC) - timedelta(minutes=20)
    _os.utime(log_path, (old_time.timestamp(), old_time.timestamp()))

    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: True)
    stale_source = ActivitySource(
        name="test",
        timestamp=old_time,
        staleness_seconds=20 * 60,
        error=None,
    )
    monkeypatch.setattr(
        "charlie_work.worker.real_activity_probe_for",
        lambda w, cfg, now: RealActivityProbe(sources=(stale_source,)),
    )

    state_dir_root = runtime_paths(tmp_path, config.runtime.state_dir).root

    detect_drift(gh, state, config, repo_root=tmp_path)

    sessions = ledger_entries(state_dir_root)
    assert len(sessions) == 1, "launch_stalled api session must settle into the ledger"
    entry = sessions[0]
    assert entry.issue == 55
    assert entry.provider == "example"
    assert entry.usd == pytest.approx(6.15)


def test_detect_drift_dead_session_emits_dead_worker_failure_kind_item(
    tmp_path: Path,
) -> None:
    from charlie_work.devin_shell import SessionRecord
    from datetime import UTC, datetime

    config = OrchestratorConfig()
    gh = FakeGitHub(prs=[], issues=[])
    state = empty_state()

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    log_path = sessions_dir / "issue-42.log"
    log_path.write_text(
        "Some work done...\n"
        "Error: Reached overall message rate limit. Please try again later. "
        "Your limit will reset in 10 minutes.\n",
        encoding="utf-8",
    )

    sidecar_path = sessions_dir / "issue-42.json"
    record = SessionRecord(
        issue_number=42,
        branch="agent/issue-42-x",
        worktree_path="/tmp/worktree",
        prompt_path="/tmp/prompt.md",
        command=("devin", "--prompt-file", "/tmp/prompt.md"),
        pid=None,
        started_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        log_path=str(log_path),
        error=None,
    )
    sidecar_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")

    claude_sidecar = sessions_dir / "issue-42.claude.json"
    if claude_sidecar.exists():
        claude_sidecar.unlink()

    drift = detect_drift(gh, state, config, repo_root=tmp_path)

    kind_drift = [d for d in drift if d.kind == "dead_worker_failure_kind"]
    assert len(kind_drift) == 1
    assert kind_drift[0].issue_number == 42
    assert kind_drift[0].failure_kind == "rate_limited"
    assert kind_drift[0].fix_actions == ("stamp dead_worker_failure_kind=rate_limited",)


def test_apply_fixes_dead_worker_failure_kind_stamps_issue_entry() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(prs=[], issues=[])
    state = empty_state()
    state["issues"]["42"] = {"status": "dispatched"}

    drift = [
        DriftItem(
            kind="dead_worker_failure_kind",
            issue_number=42,
            pr_number=None,
            detail="issue #42 dead worker classified failure_kind=rate_limited",
            fix_actions=("stamp dead_worker_failure_kind=rate_limited",),
            failure_kind="rate_limited",
        )
    ]

    new_state = apply_fixes(gh, state, drift, config)

    assert new_state["issues"]["42"]["dead_worker_failure_kind"] == "rate_limited"
    assert "dead_worker_failure_kind" not in state["issues"]["42"]


def test_apply_fixes_dead_worker_failure_kind_goes_through_persist_failure() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(prs=[], issues=[])
    state = empty_state()
    state["issues"]["42"] = {"status": "dispatched"}
    state["issues"]["43"] = {"status": "dispatched"}

    drift = [
        DriftItem(
            kind="dead_worker_failure_kind",
            issue_number=42,
            pr_number=None,
            detail="issue #42 dead worker classified failure_kind=rate_limited",
            fix_actions=("stamp dead_worker_failure_kind=rate_limited",),
            failure_kind="rate_limited",
        ),
        DriftItem(
            kind="dead_worker_failure_kind",
            issue_number=43,
            pr_number=None,
            detail="issue #43 dead worker classified failure_kind=stalled",
            fix_actions=("stamp dead_worker_failure_kind=stalled",),
            failure_kind="stalled",
        ),
    ]

    new_state = apply_fixes(gh, state, drift, config)

    assert new_state["issues"]["42"]["dead_worker_failure_kind"] == "rate_limited"
    assert new_state["issues"]["42"]["dead_worker_failure_classified_at"].endswith("Z")
    assert new_state["issues"]["43"]["dead_worker_failure_kind"] == "stalled"
    assert not new_state.get("throttled_until")


def test_apply_fixes_dead_worker_failure_kind_noop_for_untracked_issue() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(prs=[], issues=[])
    state = empty_state()

    drift = [
        DriftItem(
            kind="dead_worker_failure_kind",
            issue_number=99,
            pr_number=None,
            detail="issue #99 dead worker classified failure_kind=stalled",
            fix_actions=("stamp dead_worker_failure_kind=stalled",),
            failure_kind="stalled",
        )
    ]

    new_state = apply_fixes(gh, state, drift, config)

    assert "99" not in new_state["issues"]

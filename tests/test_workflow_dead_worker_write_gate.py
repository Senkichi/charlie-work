from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from _fakes_github import FakeGitHub
from _run_captured_fakes import patch_run_captured
from _sessions_db_fixtures import make_sessions_db
from _host_fixtures import host_probe
from charlie_work.config import (
    AutoMergeConfig,
    DeescalationConfig,
    DevinConfig,
    OrchestratorConfig,
    PostMortemConfig,
    WorkerRoleConfig,
    WorktreeReclamationConfig,
)
from charlie_work.devin_shell import SessionRecord
from charlie_work.instrumentation import event_counts_by_kind
from charlie_work.paths import runtime_paths
from charlie_work.state import empty_state, load_state, save_state
from charlie_work.workflow import (
    OrchestratorApp,
    _classify_dead_sessions_and_update_throttle_state,
    _detect_and_handle_orphaned_workers,
    _sweep_orphan_processes_for_dead_sessions,
)
from charlie_work.write_gate import WriteGate


def _wg(state_file: Path, *, dry_run: bool = False) -> WriteGate:
    return WriteGate(dry_run=dry_run, state_path=state_file, repo="charlie-work")


def _seed_orphan_sweep_scenario(root: Path) -> tuple[Path, Path, str]:
    sessions_dir = root / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    state_file = root / "state.json"
    save_state(state_file, empty_state())
    worktree_path = str(root / "dead-worktree")
    record = SessionRecord(
        issue_number=900,
        branch="agent/issue-900",
        worktree_path=worktree_path,
        prompt_path="/fake/prompt.md",
        command=("devin", "--print"),
        pid=54321,
        started_at=datetime.now(UTC).isoformat(),
        log_path="/fake/log",
        error=None,
        process_start_time=1.0,
    )
    (sessions_dir / "issue-900.json").write_text(json.dumps(record.to_dict()), encoding="utf-8")
    return sessions_dir, state_file, worktree_path


def _run_recorder(real_run):
    calls: list[list[str]] = []

    def _runner(*args, **kwargs):
        if args and args[0] and args[0][0] == "taskkill":
            calls.append(list(args[0]))
            return MagicMock(returncode=0, stdout="", stderr="")
        return real_run(*args, **kwargs)

    return _runner, calls


def test_sweep_orphan_processes_for_dead_sessions_dry_run_true_kills_nothing(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(), worker=WorkerRoleConfig(harness="devin-shell")
    )
    real_run = subprocess.run

    control_root = tmp_path / "control"
    control_sessions_dir, control_state_file, control_worktree = _seed_orphan_sweep_scenario(
        control_root
    )

    def _control_sweep(worktree_path: str) -> list[dict[str, Any]]:
        if worktree_path == control_worktree:
            return [{"pid": 77777, "name": "python.exe", "command_line": "orphan"}]
        return []

    control_runner, control_calls = _run_recorder(real_run)
    with (
        patch(
            "charlie_work.dead_worker_sweep.effects_sessions.sweep_orphan_processes",
            side_effect=_control_sweep,
        ),
        patch("os.name", "nt"),
        patch("charlie_work.worker_fate.is_alive", return_value=False),
        patch("subprocess.run", side_effect=control_runner),
        patch_run_captured(control_runner),
    ):
        _sweep_orphan_processes_for_dead_sessions(
            control_sessions_dir,
            control_state_file,
            config,
            write_gate=_wg(control_state_file, dry_run=False),
        )
    assert control_calls, "positive control: dry_run=False must really invoke taskkill"
    control_counts = event_counts_by_kind(control_state_file)
    assert control_counts.get("orphan_processes_killed", 0) >= 1, (
        "positive control: the events.db query itself must be decisive"
    )

    sessions_dir, state_file, worktree_path = _seed_orphan_sweep_scenario(tmp_path)
    before_bytes = state_file.read_bytes()

    def _dry_sweep(wt: str) -> list[dict[str, Any]]:
        if wt == worktree_path:
            return [{"pid": 88888, "name": "python.exe", "command_line": "orphan"}]
        return []

    dry_runner, dry_calls = _run_recorder(real_run)
    with (
        patch(
            "charlie_work.dead_worker_sweep.effects_sessions.sweep_orphan_processes",
            side_effect=_dry_sweep,
        ),
        patch("os.name", "nt"),
        patch("charlie_work.worker_fate.is_alive", return_value=False),
        patch("subprocess.run", side_effect=dry_runner),
        patch_run_captured(dry_runner),
    ):
        _sweep_orphan_processes_for_dead_sessions(
            sessions_dir, state_file, config, write_gate=_wg(state_file, dry_run=True)
        )

    assert dry_calls == [], "dry_run=True must never reach taskkill for a detected orphan pid"
    assert state_file.read_bytes() == before_bytes
    assert event_counts_by_kind(state_file).get("orphan_processes_killed", 0) == 0, (
        "the orphan-kill event must not reach events.db under dry_run=True"
    )


def test_detect_and_handle_orphaned_workers_dry_run_true_writes_nothing(
    tmp_path: Path, monkeypatch
) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
    )

    def _seed(root: Path) -> Path:
        paths = runtime_paths(root, config.runtime.state_dir)
        state = load_state(paths.state_file)
        state["issues"]["207"] = {
            "status": "dispatched",
            "worker_pid": 99999,
            "worker_process_start_time": 1234567890.0,
            "dispatched_at": "2024-01-01T00:00:00Z",
        }
        state["prs"]["100"] = {
            "decision": "request_changes",
            "reviewed_head_sha": "abc123",
        }
        save_state(paths.state_file, state)
        pr_dir = paths.prs / "pr-100"
        pr_dir.mkdir(parents=True, exist_ok=True)
        (pr_dir / "review-decision.json").write_text(
            json.dumps({"decision": "request_changes", "reviewed_head_sha": "abc123"}),
            encoding="utf-8",
        )
        return paths.state_file

    class FakeGitHubForOrphan(FakeGitHub):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.issues.append(
                {
                    "number": 207,
                    "title": "Test issue",
                    "url": "https://example.test/issues/207",
                    "body": "",
                    "labels": [],
                    "state": "OPEN",
                }
            )

        def pr_list(self):
            return [
                {
                    "number": 100,
                    "headRefOid": "abc123",
                    "isCrossRepository": False,
                    "headRepository": {"owner": {"login": "test"}, "name": "repo"},
                    "headRefName": "agent/issue-207",
                }
            ]

    control_root = tmp_path / "control"
    control_state_file = _seed(control_root)
    control_sessions_dir = control_root / "sessions"
    control_sessions_dir.mkdir(parents=True, exist_ok=True)
    with host_probe(monkeypatch, alive=False):
        _detect_and_handle_orphaned_workers(
            control_sessions_dir,
            control_state_file,
            config,
            FakeGitHubForOrphan(),
            write_gate=_wg(control_state_file, dry_run=False),
        )
    control_state = load_state(control_state_file)
    assert control_state["issues"]["207"]["status"] == "rework_requested", (
        "positive control: dry_run=False must really apply the recovery reset"
    )
    control_counts = event_counts_by_kind(control_state_file)
    assert control_counts.get("orphaned_worker_recovered", 0) >= 1

    state_file = _seed(tmp_path)
    before_bytes = state_file.read_bytes()
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    save_calls: list[tuple[tuple, dict]] = []
    append_calls: list[tuple[tuple, dict]] = []
    with (
        host_probe(monkeypatch, alive=False),
        patch(
            "charlie_work.write_gate.save_state",
            lambda *a, **k: save_calls.append((a, k)) or {"BUG": "raw save_state was called"},
        ),
        patch(
            "charlie_work.write_gate.append_event",
            lambda *a, **k: append_calls.append((a, k)) or {"BUG": "raw append_event was called"},
        ),
    ):
        _detect_and_handle_orphaned_workers(
            sessions_dir,
            state_file,
            config,
            FakeGitHubForOrphan(),
            write_gate=_wg(state_file, dry_run=True),
        )

    assert save_calls == []
    assert append_calls == []
    assert state_file.read_bytes() == before_bytes
    assert event_counts_by_kind(state_file).get("orphaned_worker_recovered", 0) == 0


def test_classify_dead_sessions_worker_blocked_escalation_dry_run_true_writes_nothing(
    tmp_path: Path,
) -> None:
    def _build(root: Path) -> tuple[OrchestratorConfig, Any, Path, Path]:
        now = datetime.now(UTC)
        worktree_path = str(root / "worktree")
        db_path = root / "sessions.db"
        make_sessions_db(
            db_path,
            session_id="sess-1",
            working_directory=worktree_path,
            created_at=now.isoformat(),
            rows=[
                {
                    "role": "tool",
                    "content": (
                        'Tool blocked: {"decision": "block", "reason": "push-gate hook rejected"}'
                    ),
                    "created_at": now.isoformat(),
                }
            ],
        )
        config = OrchestratorConfig(
            auto_merge=AutoMergeConfig(
                required_checks=("Tests passed", "Lint & Format", "Pre-commit")
            ),
            devin=DevinConfig(
                dispatch_command=(sys.executable, "-c", "import sys; print('ok')"),
            ),
            worker=WorkerRoleConfig(harness="command"),
            post_mortem=PostMortemConfig(db_path=str(db_path)),
        )
        paths = runtime_paths(root, config.runtime.state_dir)
        paths.state_file.parent.mkdir(parents=True, exist_ok=True)
        save_state(paths.state_file, empty_state())
        fake_gh = FakeGitHub()
        fake_gh.issues = [
            {
                "number": 42,
                "title": "Fix search",
                "url": "https://example.test/issues/42",
                "body": "Search is broken",
                "labels": [{"name": config.labels.in_progress}],
            }
        ]
        fake_gh.prs = []

        sessions_dir = root / ".var" / "charlie-work" / "dispatches" / "sessions"
        sessions_dir.mkdir(parents=True, exist_ok=True)
        log_path = sessions_dir / "issue-42.log"
        log_path.write_text("some work then silence\n", encoding="utf-8")
        record = SessionRecord(
            issue_number=42,
            branch="agent/issue-42-x",
            worktree_path=worktree_path,
            prompt_path="/tmp/prompt.md",
            command=("devin", "--prompt-file", "/tmp/prompt.md"),
            pid=None,
            started_at=now.isoformat().replace("+00:00", "Z"),
            log_path=str(log_path),
            error=None,
        )
        (sessions_dir / "issue-42.json").write_text(json.dumps(record.to_dict()), encoding="utf-8")
        return config, fake_gh, sessions_dir, paths.state_file

    control_root = tmp_path / "control"
    config, control_gh, control_sessions_dir, control_state_file = _build(control_root)
    _classify_dead_sessions_and_update_throttle_state(
        control_sessions_dir,
        control_state_file,
        control_gh,
        config,
        write_gate=_wg(control_state_file, dry_run=False),
    )
    assert (42, config.labels.operator_queue) in control_gh.labels_added, (
        "positive control: dry_run=False must really escalate via write_gate.transition"
    )
    control_state = load_state(control_state_file)
    assert control_state["issues"]["42"]["status"] == "escalated"
    control_counts = event_counts_by_kind(control_state_file)
    assert control_counts.get("session_failed_escalated", 0) >= 1

    config, fake_gh, sessions_dir, state_file = _build(tmp_path)
    before_bytes = state_file.read_bytes()

    save_calls: list[tuple[tuple, dict]] = []
    append_calls: list[tuple[tuple, dict]] = []
    with (
        patch(
            "charlie_work.write_gate.save_state",
            lambda *a, **k: save_calls.append((a, k)) or {"BUG": "raw save_state was called"},
        ),
        patch(
            "charlie_work.write_gate.append_event",
            lambda *a, **k: append_calls.append((a, k)) or {"BUG": "raw append_event was called"},
        ),
    ):
        _classify_dead_sessions_and_update_throttle_state(
            sessions_dir,
            state_file,
            fake_gh,
            config,
            write_gate=_wg(state_file, dry_run=True),
        )

    assert not fake_gh.labels_added, "write_gate.transition must not touch GitHub under dry_run"
    assert not fake_gh.labels_removed
    assert save_calls == []
    assert append_calls == []
    assert state_file.read_bytes() == before_bytes
    assert event_counts_by_kind(state_file).get("session_failed_escalated", 0) == 0


def test_loop_dry_run_true_leaks_no_writes_through_the_three_1311_call_sites(
    tmp_path: Path,
) -> None:
    from charlie_work.workflow import (
        _classify_dead_sessions_and_update_throttle_state as real_classify,
    )
    from charlie_work.workflow import (
        _detect_and_handle_orphaned_workers as real_detect_orphaned,
    )
    from charlie_work.workflow import (
        _sweep_orphan_processes_for_dead_sessions as real_sweep_orphan,
    )

    def _build_app(root: Path, *, dry_run: bool) -> tuple[OrchestratorApp, Any]:
        config = OrchestratorConfig(
            auto_merge=AutoMergeConfig(
                required_checks=("Tests passed", "Lint & Format", "Pre-commit")
            ),
            devin=DevinConfig(
                dispatch_command=(sys.executable, "-c", "import sys; print('ok')"),
            ),
            worker=WorkerRoleConfig(harness="command"),
            deescalation=DeescalationConfig(enabled=False),
            worktree_reclamation=WorktreeReclamationConfig(enabled=False),
        )
        paths = runtime_paths(root, config.runtime.state_dir)
        paths.state_file.parent.mkdir(parents=True, exist_ok=True)
        save_state(paths.state_file, empty_state())
        fake_gh = FakeGitHub()
        app = OrchestratorApp(root, paths, config, fake_gh, dry_run=dry_run)

        sessions_dir = root / ".var" / "charlie-work" / "dispatches" / "sessions"
        sessions_dir.mkdir(parents=True, exist_ok=True)
        log_path = sessions_dir / "issue-42.log"
        log_path.write_text(
            "Some work done...\n"
            "Error: Reached overall message rate limit. Please try again later. "
            "Your limit will reset in 10 minutes.\n",
            encoding="utf-8",
        )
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
        (sessions_dir / "issue-42.json").write_text(json.dumps(record.to_dict()), encoding="utf-8")
        return app, paths

    control_root = tmp_path / "control"
    control_app, control_paths = _build_app(control_root, dry_run=False)
    frozen_now = datetime.now(UTC) + timedelta(hours=1)
    control_app.loop(limit=0, now=frozen_now)
    control_state = load_state(control_paths.state_file)
    assert control_state.get("throttled_until") is not None, (
        "positive control: dry_run=False must really set throttled_until"
    )

    app, paths = _build_app(tmp_path, dry_run=True)
    before_bytes = paths.state_file.read_bytes()

    with (
        patch(
            "charlie_work.workflow._classify_dead_sessions_and_update_throttle_state",
            wraps=real_classify,
        ) as mock_classify,
        patch(
            "charlie_work.workflow._sweep_orphan_processes_for_dead_sessions",
            wraps=real_sweep_orphan,
        ) as mock_sweep,
        patch(
            "charlie_work.workflow._detect_and_handle_orphaned_workers",
            wraps=real_detect_orphaned,
        ) as mock_detect,
        patch.object(app, "_maybe_reconcile_drift", lambda **_k: None),
        patch.object(app, "_maybe_reclaim_superseded_main_ci", lambda: None),
    ):
        app.loop(limit=0, now=frozen_now)

    for mock_fn, label in (
        (mock_classify, "_classify_dead_sessions_and_update_throttle_state"),
        (mock_sweep, "_sweep_orphan_processes_for_dead_sessions"),
        (mock_detect, "_detect_and_handle_orphaned_workers"),
    ):
        mock_fn.assert_called_once()
        gate = mock_fn.call_args.kwargs.get("write_gate")
        assert gate is app.write_gate, f"{label} must receive app.write_gate itself"
        assert gate is not None and gate.dry_run is True, (
            f"{label}'s write_gate must carry dry_run=True from the app"
        )

    assert paths.state_file.read_bytes() == before_bytes
    state = load_state(paths.state_file)
    assert state.get("throttled_until") is None, (
        "issue #1311: dry_run=True must not leak a real throttled_until write"
    )

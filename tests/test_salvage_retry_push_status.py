from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from _dead_session_fixtures import _write_flat_review_decision
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401
from _fakes_github import FakeGitHub
from _host_fixtures import host_probe
from _rework_dispatch_fixtures import _wg
from _worktree_fixtures import _clone_with_pushed_branch, _git, _reject_pushes

import charlie_work.worktree as worktree
from charlie_work import salvage_retry
from charlie_work.config import DevinConfig, OrchestratorConfig, WatchdogConfig, WorkerRoleConfig
from charlie_work.git_probes import PushStatus
from charlie_work.paths import runtime_paths
from charlie_work.salvage_retry import latest_retryable_failure, retry_failed_salvage_push
from charlie_work.state import append_event, load_state, save_state
from charlie_work.subprocess_runner import RunResult
from charlie_work.worktree import SalvagePushResult, salvage_push_stranded_commits

ISSUE = 3543
BRANCH = "agent/issue-3543-salvage-retry"
TIMEOUT_ERROR = "push_failed: command timed out after 60s"
READBACK_ERROR = "push_failed: command exited 128"


def _pushed_branch_with_stranded_commit(tmp_path: Path) -> tuple[Path, Path]:
    remote, repo = _clone_with_pushed_branch(tmp_path, BRANCH)
    _git(repo, "checkout", BRANCH)
    (repo / "stranded.txt").write_text("stranded work\n", encoding="utf-8")
    _git(repo, "add", "stranded.txt")
    _git(repo, "commit", "-m", "stranded worker commit")
    return remote, repo


def _fail_readbacks_after_push(monkeypatch: pytest.MonkeyPatch) -> None:
    real_run_captured = worktree.run_captured
    push_seen = False

    def record(argv, **kwargs):
        nonlocal push_seen
        if argv[:2] == ["git", "push"]:
            push_seen = True
        if push_seen and argv[:2] == ["git", "ls-remote"]:
            return RunResult(
                returncode=128,
                stdout="",
                stderr="fatal: Authentication failed for 'https://example.invalid/x.git/'",
                error="command exited 128",
            )
        return real_run_captured(argv, **kwargs)

    monkeypatch.setattr(worktree, "run_captured", record)


def _failure_payload(error: str, **extra: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "issue_number": ISSUE,
        "pr_number": None,
        "branch": BRANCH,
        "old_remote_sha": None,
        "commit_count": 1,
        "error": error,
    }
    payload.update(extra)
    return payload


def _write_failure_state(state_file: Path, payload: dict[str, object]) -> None:
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state = load_state(state_file)
    state["issues"][str(ISSUE)] = {
        "number": ISSUE,
        "status": "dispatched",
        "branch_name": BRANCH,
    }
    state = append_event(state, salvage_retry.SALVAGE_PUSH_FAILED, payload)
    save_state(state_file, state)


class _FakePush:
    def __init__(self, result: SalvagePushResult) -> None:
        self.result = result
        self.calls = 0

    def __call__(self) -> SalvagePushResult:
        self.calls += 1
        return self.result


def test_classification_is_every_status_but_rejected() -> None:
    classified = {status: salvage_retry.is_transient_push_status(status) for status in PushStatus}

    assert classified == {
        PushStatus.ADVERTISED: True,
        PushStatus.REJECTED: False,
        PushStatus.PUSH_TIMED_OUT: True,
        PushStatus.READBACK_FAILED: True,
        PushStatus.NOT_ADVERTISED: True,
    }


def test_failed_readback_after_an_accepted_push_is_marked_transient(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote, repo = _pushed_branch_with_stranded_commit(tmp_path)
    local_tip = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _fail_readbacks_after_push(monkeypatch)

    result = salvage_push_stranded_commits(repo, BRANCH, repo, base_ref="origin/main")

    assert result.error is not None
    assert result.error.startswith("push_failed:")
    assert result.push_transient is True
    assert _git(remote, "rev-parse", BRANCH).stdout.strip() == local_tip


def test_refused_push_is_marked_final(tmp_path: Path) -> None:
    remote, repo = _pushed_branch_with_stranded_commit(tmp_path)
    _reject_pushes(remote)

    result = salvage_push_stranded_commits(repo, BRANCH, repo, base_ref="origin/main")

    assert result.error == "push_failed: command exited 1"
    assert result.push_transient is False


def test_dry_run_and_skips_carry_no_classification(tmp_path: Path) -> None:
    _remote, repo = _pushed_branch_with_stranded_commit(tmp_path)

    dry_run = salvage_push_stranded_commits(
        repo, BRANCH, repo, base_ref="origin/main", dry_run=True
    )
    skipped = salvage_push_stranded_commits(repo, BRANCH, tmp_path / "missing")

    assert dry_run.pushed is True
    assert dry_run.push_transient is None
    assert skipped.skip_reason == "no_worktree"
    assert skipped.push_transient is None


def test_retry_reads_the_persisted_field(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    _write_failure_state(state_file, _failure_payload(READBACK_ERROR, push_transient=True))
    fake = _FakePush(SalvagePushResult(pushed=True, new_remote_sha="a" * 40, commit_count=1))

    outcome = retry_failed_salvage_push(state_file, ISSUE, BRANCH, limit=2, push=fake)

    assert outcome.attempted is True
    assert fake.calls == 1


def test_persisted_false_beats_timeout_text() -> None:
    payload = _failure_payload(TIMEOUT_ERROR, push_transient=False)
    state = {"events": [{"kind": salvage_retry.SALVAGE_PUSH_FAILED, "payload": payload}]}

    assert latest_retryable_failure(state, ISSUE, BRANCH) is None


def test_event_without_the_field_falls_back_to_text() -> None:
    timeout_payload = _failure_payload(TIMEOUT_ERROR)
    timeout_state = {
        "events": [{"kind": salvage_retry.SALVAGE_PUSH_FAILED, "payload": timeout_payload}]
    }
    refused_payload = _failure_payload("push_failed: command exited 1")
    refused_state = {
        "events": [{"kind": salvage_retry.SALVAGE_PUSH_FAILED, "payload": refused_payload}]
    }

    assert latest_retryable_failure(timeout_state, ISSUE, BRANCH) == timeout_payload
    assert latest_retryable_failure(refused_state, ISSUE, BRANCH) is None


def test_retry_records_the_field_and_defers_on_it(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    _write_failure_state(state_file, _failure_payload(TIMEOUT_ERROR))
    result = SalvagePushResult(
        pushed=False,
        error=READBACK_ERROR,
        commit_count=1,
        push_transient=True,
    )

    outcome = retry_failed_salvage_push(state_file, ISSUE, BRANCH, limit=2, push=_FakePush(result))

    assert outcome.defer is True
    failures = [
        event["payload"]
        for event in load_state(state_file)["events"]
        if event["kind"] == salvage_retry.SALVAGE_PUSH_FAILED
    ]
    assert failures[-1]["push_transient"] is True


def test_sweep_emitter_writes_the_field(tmp_path: Path, monkeypatch) -> None:
    import charlie_work.workflow as workflow_module

    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    state = load_state(paths.state_file)
    state["issues"]["1248"] = {
        "status": "dispatched",
        "worker_pid": 99999,
        "worker_process_start_time": 1234567890.0,
        "dispatched_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    }
    state["prs"]["500"] = {
        "decision": "request_changes",
        "reviewed_head_sha": "abc123",
    }
    save_state(paths.state_file, state)
    _write_flat_review_decision(paths, 500, "request_changes", "abc123")

    class FakeGitHubForSalvage(FakeGitHub):
        def pr_list(self):
            return [
                {
                    "number": 500,
                    "headRefOid": "abc123",
                    "isCrossRepository": False,
                    "headRepository": {"owner": {"login": "test"}, "name": "repo"},
                    "headRefName": "agent/issue-1248",
                }
            ]

    fake_gh = FakeGitHubForSalvage(repo_root=tmp_path)
    fake_gh.issues.append(
        {
            "number": 1248,
            "title": "Test issue",
            "url": "https://example.test/issues/1248",
            "body": "",
            "labels": [],
            "state": "OPEN",
        }
    )

    def fake_salvage(repo_root, branch, worktree_path, *, base_ref="", dry_run=False):
        return SalvagePushResult(
            pushed=False,
            error=READBACK_ERROR,
            old_remote_sha="abc123",
            commit_count=2,
            push_transient=True,
        )

    from charlie_work.workflow import _detect_and_handle_orphaned_workers

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    with (
        host_probe(monkeypatch, alive=False),
        patch.object(workflow_module, "salvage_push_stranded_commits", fake_salvage),
    ):
        _detect_and_handle_orphaned_workers(
            sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
        )

    salvage_events = [
        event
        for event in load_state(paths.state_file).get("events", [])
        if event.get("kind") == salvage_retry.SALVAGE_PUSH_FAILED
    ]
    assert len(salvage_events) == 1
    assert salvage_events[0]["payload"]["push_transient"] is True

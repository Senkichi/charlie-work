"""The claude-family launch honours the profile's Terminal-record declaration."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from _adapter_launch_fixtures import _fake_worktree

import charlie_work.process_utils as process_utils
from charlie_work import claude_code, worker_fate
from charlie_work.adapter_launch import checkout as launch_checkout
from charlie_work.adapter_launch import spawned as spawned_phase
from charlie_work.process_utils import worker_terminal_status_path
from charlie_work.worktree import WorktreeInfo

PID = 4343
ISSUE_NUMBER = 3456
BRANCH = "agent/issue-3456"
CLAUDE_FAMILY_KINDS = ["claude-code", "api", "opencode"]


class _FakeProcess:
    pid = PID
    returncode = 0

    def poll(self) -> int:
        return 0

    def wait(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a launch function must not block on the Worker")

    communicate = wait


@pytest.fixture
def launch_harness(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SimpleNamespace:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    sessions_dir = tmp_path / "sessions"
    worktree = _fake_worktree(tmp_path, BRANCH)
    review_checkout_path = tmp_path / "review-checkout"
    review_checkout_path.mkdir()
    process = _FakeProcess()
    watcher_calls: list[SimpleNamespace] = []

    def fake_create_worktree(*args: Any, **kwargs: Any) -> WorktreeInfo:
        return worktree

    def fake_create_review_checkout(*args: Any, **kwargs: Any) -> WorktreeInfo:
        return WorktreeInfo(path=review_checkout_path, branch="review", venv_junction=None)

    def record_watcher(process_arg: Any, path: Path, *, worktree_path: Path | None) -> None:
        watcher_calls.append(
            SimpleNamespace(process=process_arg, path=path, worktree_path=worktree_path)
        )

    monkeypatch.setattr(launch_checkout, "create_worktree", fake_create_worktree)
    monkeypatch.setattr(launch_checkout, "create_review_checkout", fake_create_review_checkout)
    monkeypatch.setattr(launch_checkout, "remove_worktree", lambda *args, **kwargs: None)
    monkeypatch.setattr(launch_checkout, "remove_review_checkout", lambda *args, **kwargs: None)
    monkeypatch.setattr(claude_code, "popen_worker", lambda *args, **kwargs: process)
    monkeypatch.setattr(process_utils, "get_process_start_time", lambda pid: 1.0)
    monkeypatch.setattr(spawned_phase, "start_terminal_status_watcher", record_watcher)
    return SimpleNamespace(
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        worktree_path=worktree.path,
        review_checkout_path=review_checkout_path,
        process=process,
        watcher_calls=watcher_calls,
    )


def _launch(
    harness: SimpleNamespace,
    adapter_kind: str,
    *,
    review: bool = False,
) -> claude_code.ClaudeWorkerRecord:
    kwargs: dict[str, Any] = {}
    if review:
        kwargs = {"review": True, "head_sha": "a" * 40}
    return claude_code.launch_claude_worker(
        ISSUE_NUMBER,
        BRANCH,
        "prompt",
        repo_root=harness.repo_root,
        sessions_dir=harness.sessions_dir,
        adapter_kind=adapter_kind,
        **kwargs,
    )


def _flip_profile(monkeypatch: pytest.MonkeyPatch, adapter_kind: str) -> None:
    original = worker_fate.profile_for
    profile = original(adapter_kind)
    assert profile is not None
    flipped = replace(profile, writes_terminal_record=False)
    monkeypatch.setattr(
        worker_fate,
        "profile_for",
        lambda kind: flipped if kind == adapter_kind else original(kind),
    )


def _sidecar_payload(harness: SimpleNamespace, adapter_kind: str) -> dict[str, Any]:
    suffix = claude_code._sidecar_suffix(adapter_kind)
    path = harness.sessions_dir / f"issue-{ISSUE_NUMBER}.{suffix}.json"
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("adapter_kind", CLAUDE_FAMILY_KINDS)
def test_launch_skips_watcher_when_profile_undeclares_terminal_record(
    monkeypatch: pytest.MonkeyPatch,
    launch_harness: SimpleNamespace,
    adapter_kind: str,
) -> None:
    _flip_profile(monkeypatch, adapter_kind)

    record = _launch(launch_harness, adapter_kind)

    assert launch_harness.watcher_calls == []
    assert record.error is None
    assert record.pid == PID
    assert _sidecar_payload(launch_harness, adapter_kind)["pid"] == PID


@pytest.mark.parametrize("adapter_kind", CLAUDE_FAMILY_KINDS)
def test_launch_starts_watcher_when_profile_lookup_raises(
    monkeypatch: pytest.MonkeyPatch,
    launch_harness: SimpleNamespace,
    adapter_kind: str,
) -> None:
    def raise_lookup(kind: str) -> Any:
        raise RuntimeError("profile registry unavailable")

    monkeypatch.setattr(worker_fate, "profile_for", raise_lookup)

    record = _launch(launch_harness, adapter_kind)

    assert record.error is None
    assert len(launch_harness.watcher_calls) == 1
    call = launch_harness.watcher_calls[0]
    assert call.process is launch_harness.process
    assert call.path == worker_terminal_status_path(
        launch_harness.sessions_dir,
        ISSUE_NUMBER,
        claude_code._sidecar_suffix(adapter_kind),
    )
    assert call.worktree_path == launch_harness.worktree_path


@pytest.mark.parametrize("adapter_kind", CLAUDE_FAMILY_KINDS)
def test_launch_starts_watcher_when_profile_declares_terminal_record(
    launch_harness: SimpleNamespace,
    adapter_kind: str,
) -> None:
    record = _launch(launch_harness, adapter_kind)

    assert record.error is None
    assert len(launch_harness.watcher_calls) == 1


def test_review_launch_skips_watcher_when_profile_undeclares_terminal_record(
    monkeypatch: pytest.MonkeyPatch,
    launch_harness: SimpleNamespace,
) -> None:
    _flip_profile(monkeypatch, "claude-code")

    record = _launch(launch_harness, "claude-code", review=True)

    assert launch_harness.watcher_calls == []
    assert record.error is None
    assert record.pid == PID

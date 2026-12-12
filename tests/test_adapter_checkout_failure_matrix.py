"""Checkout-failure matrix for the claude-code and devin-shell launch functions."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from _adapter_checkout_matrix_fixtures import (
    BRANCH,
    FIXED_UUID,
    MODEL,
    NUMBER,
    forbid_spawn,
    install_checkout,
    launch,
    pin_launch_identity,
    record_launch_events,
)

from charlie_work import claude_code, devin_shell
from charlie_work.worktree import (
    WORKTREE_UNSAFE_KINDS,
    LiveWorkerRedispatchError,
    ReworkBranchConflictError,
    WorktreeForeignWriterError,
    WorktreeProbeFailedError,
    WorktreeUnsafeError,
)

ADAPTERS = ("claude-code", "devin-shell")
MODES = ("worker", "reviewer")
UNSAFE_ROW_IDS = [f"unsafe_{kind}" for kind in sorted(WORKTREE_UNSAFE_KINDS)]
CHECKOUT_ROW_IDS = [
    "probe_failed",
    *UNSAFE_ROW_IDS,
    "rework_conflict",
    "foreign_live_writer",
    "foreign_checkout",
    "live_worker",
    "oserror",
    "subprocess_error",
    "value_error",
    "runtime_error",
]

SIDECAR_NAMES = {
    "claude-code": f"issue-{NUMBER}.claude.json",
    "devin-shell": f"issue-{NUMBER}.json",
}
EVENT_WRITE_ORDER = {
    "claude-code": ["emit", "write"],
    "devin-shell": ["write", "emit"],
}
MISSING_HEAD_SHA_ERROR = {
    "claude-code": (
        f"worktree creation failed: launch_claude_worker(review=True) requires head_sha "
        f"for PR #{NUMBER}"
    ),
    "devin-shell": (
        f"worktree creation failed: launch_devin_session(review=True) requires head_sha "
        f"for PR #{NUMBER}"
    ),
}
EXPECTED_COMMAND_TEMPLATES = {
    ("claude-code", "worker"): (
        "claude",
        "-p",
        "--permission-mode",
        "bypassPermissions",
        "--model",
        MODEL,
        "--tools",
        "Bash,Read,Edit,Write,Grep,Glob,Monitor,TaskStop",
        "--strict-mcp-config",
        "--mcp-config",
        '{"mcpServers":{}}',
    ),
    ("claude-code", "reviewer"): (
        "claude",
        "-p",
        "--permission-mode",
        "plan",
        "--model",
        MODEL,
        "--tools",
        "Bash,Read,Grep,Glob,Write",
        "--strict-mcp-config",
        "--mcp-config",
        '{"mcpServers":{}}',
        "--max-turns",
        "40",
    ),
    ("devin-shell", "worker"): (
        "devin",
        "{model_args}",
        "--prompt-file",
        "{prompt_path}",
        "--print",
        "--permission-mode",
        "dangerous",
        "--respect-workspace-trust",
        "false",
    ),
    ("devin-shell", "reviewer"): (
        "devin",
        "{model_args}",
        "--prompt-file",
        "{prompt_path}",
        "--print",
        "--respect-workspace-trust",
        "false",
    ),
}

FAILURE_CASES = [
    pytest.param(adapter, mode, row_id, id=f"{adapter}-{mode}-{row_id}")
    for adapter in ADAPTERS
    for mode in MODES
    for row_id in CHECKOUT_ROW_IDS
]


def _checkout_row(row_id: str, tmp_path: Path) -> tuple[BaseException, dict[str, Any]]:
    """Build one table-A exception and the record fields it must produce."""
    base: dict[str, Any] = {
        "failure_kind": None,
        "pid": None,
        "process_start_time": None,
        "inconclusive_probe_deferred_count": 0,
        "worktree_path": "",
    }
    if row_id == "probe_failed":
        exc: BaseException = WorktreeProbeFailedError("index.lock busy")
        return exc, {
            **base,
            "error": "worktree creation failed: index.lock busy",
            "failure_kind": "worktree_probe_failed",
        }
    if row_id.startswith("unsafe_"):
        kind = row_id.removeprefix("unsafe_")
        exc = WorktreeUnsafeError("dirty", kind=kind)
        return exc, {
            **base,
            "error": "worktree creation failed: dirty",
            "failure_kind": kind,
        }
    if row_id == "rework_conflict":
        exc = ReworkBranchConflictError(
            worktree_path=tmp_path / "wt",
            branch=BRANCH,
            base_ref="origin/main",
            conflicted_paths=("a.py",),
        )
        return exc, {
            **base,
            "error": f"worktree creation failed: {exc}",
            "failure_kind": "rework_branch_conflict",
        }
    if row_id == "foreign_live_writer":
        exc = WorktreeForeignWriterError(worktree_path=tmp_path / "wt", pid=11, session_id="s-1")
        return exc, {
            **base,
            "error": str(exc),
            "failure_kind": "worktree_foreign_writer",
            "pid": 11,
            "worktree_path": str(tmp_path / "wt"),
        }
    if row_id == "foreign_checkout":
        exc = WorktreeForeignWriterError(
            worktree_path=tmp_path / "wt",
            pid=None,
            session_id=None,
            detail="not adoptable",
        )
        return exc, {
            **base,
            "error": str(exc),
            "failure_kind": "worktree_foreign_writer",
            "worktree_path": str(tmp_path / "wt"),
        }
    if row_id == "live_worker":
        exc = LiveWorkerRedispatchError(
            issue_number=NUMBER,
            pid=12,
            process_start_time=3.5,
            probe_result="alive",
            inconclusive_probe_deferred_count=2,
        )
        return exc, {
            **base,
            "error": "alive",
            "failure_kind": "live_worker_redispatch_averted",
            "pid": 12,
            "process_start_time": 3.5,
            "inconclusive_probe_deferred_count": 2,
        }
    if row_id == "oserror":
        exc = OSError("disk gone")
        return exc, {**base, "error": "worktree creation failed: disk gone"}
    if row_id == "subprocess_error":
        exc = subprocess.SubprocessError("git timed out")
        return exc, {**base, "error": "worktree creation failed: git timed out"}
    if row_id == "value_error":
        exc = ValueError("bad base ref")
        return exc, {**base, "error": "worktree creation failed: bad base ref"}
    if row_id == "runtime_error":
        exc = RuntimeError("git failed")
        return exc, {**base, "error": "worktree creation failed: git failed"}
    raise AssertionError(f"unknown checkout row {row_id!r}")


def _log_path(adapter: str, mode: str, tmp_path: Path) -> str:
    sessions_dir = tmp_path / "sessions"
    if adapter == "claude-code":
        name = (
            f"issue-{NUMBER}-review.claude.log"
            if mode == "reviewer"
            else f"issue-{NUMBER}.claude.log"
        )
    else:
        name = f"issue-{NUMBER}.log"
    return str(sessions_dir / name)


def _expected_sidecar(
    adapter: str,
    mode: str,
    tmp_path: Path,
    row: dict[str, Any],
) -> dict[str, Any]:
    expected: dict[str, Any] = {
        "issue_number": NUMBER,
        "branch": BRANCH,
        "worktree_path": row["worktree_path"],
        "prompt_path": "" if adapter == "claude-code" else str(tmp_path / "prompt.md"),
        "command": list(EXPECTED_COMMAND_TEMPLATES[(adapter, mode)]),
        "pid": row["pid"],
        "started_at": "2026-01-02T03:04:05Z",
        "log_path": _log_path(adapter, mode, tmp_path),
        "error": row["error"],
        "failure_kind": row["failure_kind"],
        "process_start_time": row["process_start_time"],
        "reclaimed": None,
        "last_activity_at": None,
        "log_bytes": None,
        "attempt_ref": None,
        "attempt_ahead_of_main": None,
        "rate_limit_defer_until": None,
        "inconclusive_probe_deferred_count": row["inconclusive_probe_deferred_count"],
        "session_id": str(FIXED_UUID) if adapter == "claude-code" else None,
        "xdist_cap": None,
        "uv_no_sync": None,
    }
    if adapter == "claude-code":
        expected.update({"adapter_kind": "claude-code", "provider": "", "tool_released_at": None})
    return expected


def _expected_emit_kwargs(adapter: str, mode: str, sidecar: dict[str, Any]) -> dict[str, Any]:
    reviewer = mode == "reviewer"
    return {
        "role": mode,
        "harness": adapter,
        "model": MODEL,
        "issue_number": None if reviewer else NUMBER,
        "pr_number": NUMBER if reviewer else None,
        "error_class": "worktree",
        "error": sidecar["error"],
        "failure_kind": sidecar["failure_kind"],
    }


def _assert_one_sidecar_and_event(
    adapter: str,
    mode: str,
    tmp_path: Path,
    record: Any,
    row: dict[str, Any],
    calls: list[tuple],
) -> None:
    sessions_dir = tmp_path / "sessions"
    sidecar_name = SIDECAR_NAMES[adapter]
    assert [path.name for path in sessions_dir.iterdir()] == [sidecar_name]
    payload = json.loads((sessions_dir / sidecar_name).read_text(encoding="utf-8"))
    expected = _expected_sidecar(adapter, mode, tmp_path, row)
    assert payload == expected
    assert record.to_dict() == expected

    writes = [value for kind, value in calls if kind == "write"]
    emits = [value for kind, value in calls if kind == "emit"]
    assert writes == [sidecar_name]
    assert len(emits) == 1
    assert emits[0] == _expected_emit_kwargs(adapter, mode, expected)
    assert [kind for kind, _value in calls] == EVENT_WRITE_ORDER[adapter]


@pytest.mark.parametrize(("adapter", "mode", "row_id"), FAILURE_CASES)
def test_checkout_failure_maps_to_one_sidecar_and_one_event(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fake_host: Any,
    adapter: str,
    mode: str,
    row_id: str,
) -> None:
    pin_launch_identity(monkeypatch, fake_host)
    module = claude_code if adapter == "claude-code" else devin_shell
    exc, row = _checkout_row(row_id, tmp_path)
    removals = install_checkout(monkeypatch, module, raises=exc)
    calls = record_launch_events(monkeypatch)
    forbid_spawn(monkeypatch, module)

    record = launch(adapter, tmp_path, mode=mode)

    assert record.error == row["error"]
    _assert_one_sidecar_and_event(adapter, mode, tmp_path, record, row, calls)
    assert removals == []
    if adapter == "devin-shell" and mode == "worker":
        assert "{prompt_path}" in record.command


@pytest.mark.parametrize(
    "adapter",
    [pytest.param(adapter, id=adapter) for adapter in ADAPTERS],
)
def test_reviewer_launch_without_head_sha_fails_as_worktree_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fake_host: Any,
    adapter: str,
) -> None:
    pin_launch_identity(monkeypatch, fake_host)
    module = claude_code if adapter == "claude-code" else devin_shell
    removals = install_checkout(monkeypatch, module, raises=AssertionError("creator reached"))
    calls = record_launch_events(monkeypatch)
    forbid_spawn(monkeypatch, module)

    record = launch(adapter, tmp_path, mode="reviewer", head_sha="")

    row = {
        "error": MISSING_HEAD_SHA_ERROR[adapter],
        "failure_kind": None,
        "pid": None,
        "process_start_time": None,
        "inconclusive_probe_deferred_count": 0,
        "worktree_path": "",
    }
    assert record.error == row["error"]
    assert record.pid is None
    assert record.worktree_path == ""
    _assert_one_sidecar_and_event(adapter, "reviewer", tmp_path, record, row, calls)
    assert removals == []


@pytest.mark.parametrize(
    ("adapter", "mode"),
    [
        pytest.param(adapter, mode, id=f"{adapter}-{mode}")
        for adapter in ADAPTERS
        for mode in MODES
    ],
)
def test_checkout_type_error_propagates(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fake_host: Any,
    adapter: str,
    mode: str,
) -> None:
    pin_launch_identity(monkeypatch, fake_host)
    module = claude_code if adapter == "claude-code" else devin_shell
    removals = install_checkout(monkeypatch, module, raises=TypeError("boom"))
    calls = record_launch_events(monkeypatch)
    forbid_spawn(monkeypatch, module)

    with pytest.raises(TypeError, match="boom"):
        launch(adapter, tmp_path, mode=mode)

    assert calls == []
    assert removals == []
    assert not (tmp_path / "sessions" / SIDECAR_NAMES[adapter]).exists()

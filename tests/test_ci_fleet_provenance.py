from __future__ import annotations

import sys
from pathlib import Path

import pytest

from charlie_work.ci_fleet_anchor import (
    CiFleetProvenanceSnapshot,
    ci_fleet_provenance_payload,
    ci_fleet_provenance_snapshot,
)
from charlie_work.subprocess_runner import RunResult


def _ok(stdout: str = "") -> RunResult:
    return RunResult(returncode=0, stdout=stdout, stderr="")


def _fail(error: str = "git failed") -> RunResult:
    return RunResult(returncode=128, stdout="", stderr="fatal: not a git repo", error=error)


def _make_run_command(
    *,
    head: RunResult,
    branch: RunResult,
    status: RunResult,
) -> pytest.FixtureRequest:
    def _runner(command: list[str], *, cwd: Path, timeout_seconds: int) -> RunResult:
        if "rev-parse" in command and "--abbrev-ref" in command:
            return branch
        if "rev-parse" in command:
            return head
        if "status" in command:
            return status
        raise AssertionError(f"unexpected command: {command}")

    return _runner


def test_clean_sibling_records_head_branch_and_not_dirty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sibling = tmp_path / "ci_runners"
    (sibling / "src").mkdir(parents=True)
    monkeypatch.setattr(
        "charlie_work.ci_fleet_anchor.declared_ci_fleet_sibling_root", lambda: sibling
    )

    run_command = _make_run_command(
        head=_ok("abc123def\n"),
        branch=_ok("main\n"),
        status=_ok(""),
    )
    snapshot = ci_fleet_provenance_snapshot(run_command=run_command)

    assert snapshot.ci_fleet_file is not None
    assert snapshot.sibling_root == str(sibling)
    assert snapshot.sibling_head == "abc123def"
    assert snapshot.sibling_branch == "main"
    assert snapshot.sibling_dirty is False
    assert snapshot.error is None


def test_dirty_sibling_records_dirty_true(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sibling = tmp_path / "ci_runners"
    (sibling / "src").mkdir(parents=True)
    monkeypatch.setattr(
        "charlie_work.ci_fleet_anchor.declared_ci_fleet_sibling_root", lambda: sibling
    )

    run_command = _make_run_command(
        head=_ok("abc123def\n"),
        branch=_ok("main\n"),
        status=_ok(" M src/ci_fleet/runners.py\n"),
    )
    snapshot = ci_fleet_provenance_snapshot(run_command=run_command)

    assert snapshot.sibling_dirty is True
    assert snapshot.error is None


def test_abstention_when_no_declared_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "charlie_work.ci_fleet_anchor.declared_ci_fleet_sibling_root", lambda: None
    )
    snapshot = ci_fleet_provenance_snapshot(run_command=lambda *a, **k: _ok())

    assert snapshot.ci_fleet_file is not None
    assert snapshot.sibling_root is None
    assert snapshot.sibling_head is None
    assert snapshot.sibling_branch is None
    assert snapshot.sibling_dirty is None
    assert snapshot.error is None


def test_git_failure_records_error_and_never_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sibling = tmp_path / "ci_runners"
    (sibling / "src").mkdir(parents=True)
    monkeypatch.setattr(
        "charlie_work.ci_fleet_anchor.declared_ci_fleet_sibling_root", lambda: sibling
    )

    run_command = _make_run_command(
        head=_fail("index lock"),
        branch=_ok("main\n"),
        status=_fail("index lock"),
    )
    snapshot = ci_fleet_provenance_snapshot(run_command=run_command)

    assert snapshot.sibling_root == str(sibling)
    assert snapshot.sibling_head is None
    assert snapshot.sibling_branch == "main"
    assert snapshot.sibling_dirty is None
    assert snapshot.error is not None
    assert "rev-parse" in snapshot.error
    assert "status" in snapshot.error


def test_import_failure_returns_none_file_with_populated_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "ci_fleet", None)
    snapshot = ci_fleet_provenance_snapshot(run_command=lambda *a, **k: _ok())

    assert snapshot.ci_fleet_file is None
    assert snapshot.sibling_root is None
    assert snapshot.sibling_head is None
    assert snapshot.sibling_branch is None
    assert snapshot.sibling_dirty is None
    assert snapshot.error is not None
    assert "import ci_fleet raised" in snapshot.error
    assert "ModuleNotFoundError" in snapshot.error


def test_provenance_payload_contains_all_six_fields() -> None:
    snapshot = CiFleetProvenanceSnapshot(
        ci_fleet_file="/x/ci_fleet/__init__.py",
        sibling_root="/x/ci_runners",
        sibling_head="abc123",
        sibling_branch="main",
        sibling_dirty=False,
        error=None,
    )
    payload = ci_fleet_provenance_payload(snapshot)
    assert payload == {
        "ci_fleet_file": "/x/ci_fleet/__init__.py",
        "sibling_root": "/x/ci_runners",
        "sibling_head": "abc123",
        "sibling_branch": "main",
        "sibling_dirty": False,
        "error": None,
    }


def test_provenance_payload_preserves_error_and_none_fields() -> None:
    snapshot = CiFleetProvenanceSnapshot(
        ci_fleet_file=None,
        sibling_root=None,
        sibling_head=None,
        sibling_branch=None,
        sibling_dirty=None,
        error="import ci_fleet raised ModuleNotFoundError: halted",
    )
    payload = ci_fleet_provenance_payload(snapshot)
    assert payload["ci_fleet_file"] is None
    assert payload["sibling_dirty"] is None
    assert payload["error"] == "import ci_fleet raised ModuleNotFoundError: halted"


def test_snapshot_never_raises_on_run_command_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _crash(command: list[str], *, cwd: Path, timeout_seconds: int) -> RunResult:
        raise OSError("boom")

    sibling = tmp_path / "ci_runners"
    (sibling / "src").mkdir(parents=True)
    monkeypatch.setattr(
        "charlie_work.ci_fleet_anchor.declared_ci_fleet_sibling_root", lambda: sibling
    )

    snapshot = ci_fleet_provenance_snapshot(run_command=_crash)

    assert snapshot.ci_fleet_file is not None
    assert snapshot.sibling_root == str(sibling)
    assert snapshot.sibling_head is None
    assert snapshot.sibling_dirty is None
    assert snapshot.error is not None
    assert "OSError" in snapshot.error


def test_snapshot_is_frozen_dataclass() -> None:
    snapshot = CiFleetProvenanceSnapshot(
        ci_fleet_file=None,
        sibling_root=None,
        sibling_head=None,
        sibling_branch=None,
        sibling_dirty=None,
    )
    with pytest.raises(Exception):
        snapshot.ci_fleet_file = "x"  # type: ignore[misc]


def test_real_process_smoke_never_raises() -> None:
    snapshot = ci_fleet_provenance_snapshot()

    assert isinstance(snapshot, CiFleetProvenanceSnapshot)
    assert snapshot.ci_fleet_file is not None

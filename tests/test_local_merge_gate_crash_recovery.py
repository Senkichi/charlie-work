"""Issue #3844: full-pass recovery of the local merge gate's post-merge crash window."""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

import pytest

from charlie_work.local_lane import branch_head_sha, is_ancestor
from charlie_work.workflow import OrchestratorApp

from _local_gate_async_fixtures import (
    UNALLOCATABLE_PID,
    _adopt_and_approve,
    _events_of_kind,
    _init_repo,
    _git,
    _lane_app,
    _make_branch,
    _no_windows_child_enumeration,  # noqa: F401 -- registers the kill-stub autouse fixture
)
from _local_gate_journal import JournalEntry, SimulatedCrash
from _local_gate_pins_arrange import (
    _install_journal,
    _record,
    _set_record_fields,
    _write_result,
)


@pytest.fixture
def lane_repo() -> Path:
    return Path(tempfile.mkdtemp(prefix="cw-gate-crash-recovery-"))


def _arrange_approved_lane(lane_repo: Path) -> tuple[OrchestratorApp, str]:
    _init_repo(lane_repo)
    issues_dir = lane_repo / "docs" / "issues"
    branch = "agent/issue-7-x"
    head = _make_branch(lane_repo, branch, "a.py", "a = 1\n")
    app = _lane_app(lane_repo, issues_dir)
    _adopt_and_approve(app, issues_dir, 7, branch, head)
    app._flush_pass_tracker_writes()
    return app, branch


def _arm_crash_before_merged_save(
    monkeypatch: pytest.MonkeyPatch,
    journal: Any,
) -> None:
    real_merge_approved = OrchestratorApp._local_merge_approved
    armed = True

    def merge_approved_with_crash(self: OrchestratorApp) -> list[dict[str, Any]]:
        nonlocal armed
        if armed:
            armed = False
            # Save order on the green path: result write, suite-ok event,
            # terminal merged write. Crashing before the third save leaves the
            # git merge complete but the record approved.
            journal.crash_before(3)
        return real_merge_approved(self)

    monkeypatch.setattr(OrchestratorApp, "_local_merge_approved", merge_approved_with_crash)


def test_full_pass_recovers_record_merged_after_crash_before_merged_save(
    lane_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_host: Any,
) -> None:
    app, branch = _arrange_approved_lane(lane_repo)
    journal, _probe = _install_journal(monkeypatch, fake_host)

    launch_pass = app.loop()

    assert launch_pass.ok
    record = _record(app)
    assert record["local_suite_pid"] == UNALLOCATABLE_PID
    gate_head = str(record["local_suite_head"])
    _write_result(app, 7, head_sha=gate_head, ok=True, duration_seconds=0.1)
    journal.entries.append(JournalEntry(op="exit", detail={"pid": UNALLOCATABLE_PID}))
    _arm_crash_before_merged_save(monkeypatch, journal)

    with pytest.raises(SimulatedCrash):
        app.loop()

    record = _record(app)
    assert record["status"] == "approved"
    assert branch_head_sha(lane_repo, branch) is None
    main_tip_after_crash = branch_head_sha(lane_repo, "main")
    assert main_tip_after_crash is not None
    assert is_ancestor(lane_repo, gate_head, main_tip_after_crash)
    assert not _events_of_kind(app, "merge_succeeded")

    recovery_pass = app.loop()

    assert recovery_pass.ok
    record = _record(app)
    assert record["status"] == "merged"
    assert record["merged_sha"] == gate_head
    assert record["merge_method"] == "ff"
    main_tip_after_recovery = branch_head_sha(lane_repo, "main")
    assert main_tip_after_recovery is not None
    assert is_ancestor(lane_repo, gate_head, main_tip_after_recovery)
    new_parents = _git(
        lane_repo,
        "log",
        "--format=%P",
        f"{main_tip_after_crash}..{main_tip_after_recovery}",
    ).stdout.splitlines()
    assert new_parents
    assert all(len(parents.split()) == 1 for parents in new_parents)
    assert len(journal.launch.calls) == 1
    merge_events = _events_of_kind(app, "merge_succeeded")
    assert len(merge_events) == 1
    assert merge_events[0]["payload"]["pr_number"] == 7


def test_full_pass_missing_unmerged_branch_keeps_gate_error(
    lane_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_host: Any,
) -> None:
    app, branch = _arrange_approved_lane(lane_repo)
    journal, _probe = _install_journal(monkeypatch, fake_host)
    branch_head = branch_head_sha(lane_repo, branch)
    base_head = _git(lane_repo, "merge-base", branch, "main").stdout.strip()
    assert branch_head is not None
    assert base_head
    assert is_ancestor(lane_repo, base_head, branch_head)
    main_head = branch_head_sha(lane_repo, "main")
    assert main_head is not None
    assert not is_ancestor(lane_repo, branch_head, main_head)
    _set_record_fields(
        app,
        7,
        local_suite_passed_head=branch_head,
        local_suite_passed_base=base_head,
    )
    _git(lane_repo, "branch", "-D", branch)

    recovery_pass = app.loop()

    assert recovery_pass.ok
    merges = recovery_pass.data["local_lane"]["merges"]
    assert merges[0]["outcome"] == "error"
    assert merges[0]["detail"] == f"branch {branch!r} does not resolve"
    assert _record(app)["status"] == "approved"
    assert not journal.launch.calls
    assert not _events_of_kind(app, "merge_succeeded")

"""Ordered operation journal and scrubbing launch fake for local-merge-gate tests."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

import charlie_work.state as state_module
from charlie_work import local_suite_runner
from charlie_work.atomic_write import write_json_atomic
from charlie_work.host.fakes import FakeClock, FakeProcessProbe
from charlie_work.write_gate import WriteGate

from _local_gate_async_fixtures import UNALLOCATABLE_PID

GATE_KEY_PREFIXES = ("local_suite_", "local_gate_")


class SimulatedCrash(Exception):
    """A crash injected at a journaled gate operation boundary."""


@dataclass(frozen=True)
class JournalEntry:
    op: str
    pr_number: int | None = None
    changed: Mapping[str, Any] = field(default_factory=dict)
    status: str | None = None
    event_kinds: tuple[str, ...] = ()
    detail: Mapping[str, Any] = field(default_factory=dict)


class ScrubbingFakeLaunch:
    """A non-spawning ``launch_suite_gate`` double with the real launch's scrub."""

    def __init__(self, *, write_pid_file: bool = True) -> None:
        self._write_pid_file = write_pid_file
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self,
        worktree_path: Path,
        suite_argv: Sequence[str],
        *,
        paths: local_suite_runner.SuiteGatePaths,
        head_sha: str,
        base_sha: str | None,
        env: Mapping[str, str] | None = None,
    ) -> local_suite_runner.SuiteGateLaunch:
        self.calls.append(
            {"head_sha": head_sha, "base_sha": base_sha, "suite_argv": list(suite_argv)}
        )
        paths.gate_dir.mkdir(parents=True, exist_ok=True)
        for stale in (paths.result, paths.pid_file, paths.runner_stderr):
            stale.unlink(missing_ok=True)
        if self._write_pid_file:
            write_json_atomic(
                paths.pid_file,
                {
                    "pid": UNALLOCATABLE_PID,
                    "process_start_time": None,
                    "cwd": str(worktree_path),
                    "suite_argv": list(suite_argv),
                    "head_sha": head_sha or None,
                    "base_sha": base_sha or None,
                    "started_at": datetime.now(UTC)
                    .replace(microsecond=0)
                    .isoformat()
                    .replace("+00:00", "Z"),
                },
            )
        return local_suite_runner.SuiteGateLaunch(
            pid=UNALLOCATABLE_PID, process_start_time=None, paths=paths
        )


def install_fake_launch(
    monkeypatch: pytest.MonkeyPatch, *, write_pid_file: bool = True
) -> ScrubbingFakeLaunch:
    fake = ScrubbingFakeLaunch(write_pid_file=write_pid_file)
    monkeypatch.setattr(local_suite_runner, "launch_suite_gate", fake)
    return fake


@dataclass
class GateJournal:
    entries: list[JournalEntry]
    launch: ScrubbingFakeLaunch
    probe: Any
    clock: Any
    _crash_countdown: int | None = field(default=None, init=False, repr=False)

    def ops(self) -> list[str]:
        return [entry.op for entry in self.entries]

    def saves(self) -> list[JournalEntry]:
        return [entry for entry in self.entries if entry.op == "save"]

    def clear(self) -> None:
        self.entries.clear()

    def crash_before(self, n: int) -> None:
        if n < 1:
            raise ValueError("crash_before counts operations from 1")
        self._crash_countdown = n

    def _checkpoint(self, op: str) -> None:
        if self._crash_countdown is None or op not in {"save", "kill", "launch"}:
            return
        if self._crash_countdown == 1:
            self._crash_countdown = None
            raise SimulatedCrash(f"simulated crash before {op}")
        self._crash_countdown -= 1


def _record_gate_changes(
    before_record: Mapping[str, Any], after_record: Mapping[str, Any]
) -> dict[str, Any]:
    keys = {
        key
        for record in (before_record, after_record)
        for key in record
        if key.startswith(GATE_KEY_PREFIXES)
    }
    return {
        key: after_record.get(key)
        for key in sorted(keys)
        if before_record.get(key) != after_record.get(key)
    }


def _save_entry(before: dict[str, Any], after: dict[str, Any]) -> JournalEntry:
    before_prs = before.get("prs", {})
    after_prs = after.get("prs", {})
    changed_records: list[tuple[str, dict[str, Any], str | None]] = []
    for pr_key in sorted(set(before_prs) | set(after_prs)):
        before_record = before_prs.get(pr_key) or {}
        after_record = after_prs.get(pr_key) or {}
        changed = _record_gate_changes(before_record, after_record)
        status_changed = before_record.get("status") != after_record.get("status")
        if changed or status_changed:
            changed_records.append((pr_key, changed, after_record.get("status")))
    assert len(changed_records) <= 1, (
        f"one gate save changed multiple PR records: {[key for key, _, _ in changed_records]}"
    )

    pr_number: int | None = None
    changed: Mapping[str, Any] = {}
    status: str | None = None
    if changed_records:
        pr_key, changed, status = changed_records[0]
        pr_number = int(pr_key)

    before_events = before.get("events", [])
    after_events = after.get("events", [])
    event_kinds = tuple(event["kind"] for event in after_events[len(before_events) :])
    return JournalEntry(
        op="save",
        pr_number=pr_number,
        changed=changed,
        status=status,
        event_kinds=event_kinds,
    )


def install_gate_journal(
    monkeypatch: pytest.MonkeyPatch,
    fake_host: Callable[..., Any],
    *,
    probe: Any = None,
    clock: Any = None,
    write_pid_file: bool = True,
) -> GateJournal:
    if probe is None:
        probe = FakeProcessProbe({})
    if clock is None:
        clock = FakeClock(start=datetime.now(UTC))
    fake_host(probe=probe, clock=clock)

    launch = ScrubbingFakeLaunch(write_pid_file=write_pid_file)
    journal = GateJournal(entries=[], launch=launch, probe=probe, clock=clock)

    real_save_state = WriteGate.save_state
    real_read_log_tail = local_suite_runner.read_log_tail

    def save_state_with_journal(self: WriteGate, data: dict[str, Any]) -> dict[str, Any]:
        journal._checkpoint("save")
        before = state_module.load_state(self.state_path)
        journal.entries.append(_save_entry(before, data))
        return real_save_state(self, data)

    def kill_process_tree_with_journal(
        self: WriteGate, pid: int, expected_start_time: float | None = None
    ) -> list[int]:
        journal._checkpoint("kill")
        journal.entries.append(
            JournalEntry(
                op="kill", detail={"pid": pid, "expected_start_time": expected_start_time}
            )
        )
        return []

    def launch_with_journal(
        worktree_path: Path,
        suite_argv: Sequence[str],
        *,
        paths: local_suite_runner.SuiteGatePaths,
        head_sha: str,
        base_sha: str | None,
        env: Mapping[str, str] | None = None,
    ) -> local_suite_runner.SuiteGateLaunch:
        journal._checkpoint("launch")
        result = journal.launch(
            worktree_path,
            suite_argv,
            paths=paths,
            head_sha=head_sha,
            base_sha=base_sha,
            env=env,
        )
        journal.entries.append(
            JournalEntry(op="launch", detail={"head_sha": head_sha, "base_sha": base_sha})
        )
        return result

    def read_log_tail_with_journal(log_path: Path, limit: int = 4000) -> str:
        journal.entries.append(JournalEntry(op="log_tail"))
        return real_read_log_tail(log_path, limit)

    monkeypatch.setattr(WriteGate, "save_state", save_state_with_journal)
    monkeypatch.setattr(WriteGate, "kill_process_tree", kill_process_tree_with_journal)
    monkeypatch.setattr(local_suite_runner, "launch_suite_gate", launch_with_journal)
    monkeypatch.setattr(local_suite_runner, "read_log_tail", read_log_tail_with_journal)
    return journal


__all__ = [
    "GATE_KEY_PREFIXES",
    "GateJournal",
    "JournalEntry",
    "ScrubbingFakeLaunch",
    "SimulatedCrash",
    "install_fake_launch",
    "install_gate_journal",
]

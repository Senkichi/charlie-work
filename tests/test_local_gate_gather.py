"""Read-order tests for the claimed-record merge-gate gather step."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import charlie_work.local_gate_infra as local_gate_infra
import charlie_work.local_lane as local_lane
from charlie_work import local_suite_runner
from charlie_work.host.fakes import FakeClock, FakeProcessProbe
from charlie_work.local_gate.decide import (
    NOT_GATHERED,
    ClaimedFacts,
    RunnerFileFact,
    SuiteResultFact,
)
from charlie_work.local_gate.gather import gather_claimed, gather_reused
from charlie_work.local_gate.model import GateClaim, GateCounters, decode_gate

from _local_gate_async_fixtures import UNALLOCATABLE_PID

CLAIM_PID = 4243
RUNNER_PID = 4242
HEAD = "head"
TIMEOUT = 100


def _decoded_pid(stored_pid: Any) -> int | None:
    decoded = decode_gate({"local_suite_pid": stored_pid}).claim
    return decoded.pid if decoded is not None else None


def _claim(pid: int | None, started_at: str) -> GateClaim:
    return GateClaim(
        pid=pid,
        process_start_time=10.0,
        started_at=started_at,
        log="suite.log",
        gate_dir="gate-dir",
        head=HEAD,
        base_sha="base",
        argv=("python", "-m", "pytest"),
    )


def _gather_row(
    row: str,
    stored_pid: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[ClaimedFacts, list[Any], FakeProcessProbe, int | None, str]:
    now = datetime.now(UTC)
    started_at = (now - timedelta(seconds=TIMEOUT)).isoformat()
    runner_started_at = (now - timedelta(seconds=50)).isoformat()
    result_payload = {"ok": False, "head_sha": HEAD, "returncode": 1}
    result_values: list[dict[str, Any] | None] = [None, None]
    pid_meta: dict[str, Any] | None = None
    alive: dict[int, float | None] = {}
    base_now = "base"
    if row == "alive":
        alive[CLAIM_PID] = 10.0
    elif row == "dead-with-live-runner-file":
        alive[RUNNER_PID] = 11.0
        pid_meta = {
            "pid": RUNNER_PID,
            "head_sha": HEAD,
            "process_start_time": 11.0,
            "started_at": runner_started_at,
        }
    elif row == "dead-with-late-result":
        result_values = [None, result_payload]
    elif row == "head-matched-result":
        result_values = [result_payload]
    elif row == "drifted-result":
        result_values = [result_payload]
        base_now = "moved-base"

    paths = local_suite_runner.suite_gate_paths(tmp_path, 7)
    probe = FakeProcessProbe(alive)
    clock = FakeClock(now)
    log: list[Any] = []
    result_reads = 0

    def read_result() -> dict[str, Any] | None:
        nonlocal result_reads
        log.append("result")
        payload = result_values[result_reads] if result_reads < len(result_values) else None
        result_reads += 1
        return payload

    def read_gate_pid(paths_arg: local_suite_runner.SuiteGatePaths) -> dict[str, Any] | None:
        assert paths_arg == paths
        log.append("pid_file")
        return pid_meta

    real_iso_dt = local_lane._iso_dt

    def iso_dt(value: Any) -> Any:
        log.append("started_at")
        return real_iso_dt(value)

    def effective_timeout(dispatches_dir: Path, state_file: Path | None = None) -> int:
        assert dispatches_dir == tmp_path
        assert state_file == tmp_path / "state.json"
        log.append("timeout")
        return TIMEOUT

    def resolve_ref_sha(repo_root: Path, base_ref: str) -> str:
        assert repo_root == tmp_path / "repo"
        assert base_ref == "main"
        log.append("base")
        return base_now

    def read_log_tail(log_path: Path, limit: int = 4000) -> str:
        assert log_path == paths.log
        log.append("log_tail")
        return "tail"

    real_is_alive = probe.is_alive

    def is_alive(pid: int | None, start_time: float | None = None) -> bool:
        log.append(("probe", pid))
        return real_is_alive(pid, start_time)

    monkeypatch.setattr(local_suite_runner, "read_gate_pid", read_gate_pid)
    monkeypatch.setattr(local_suite_runner, "read_log_tail", read_log_tail)
    monkeypatch.setattr(local_lane, "_iso_dt", iso_dt)
    monkeypatch.setattr(local_lane, "resolve_ref_sha", resolve_ref_sha)
    monkeypatch.setattr(local_gate_infra, "effective_suite_timeout", effective_timeout)
    monkeypatch.setattr(probe, "is_alive", is_alive)

    decoded_pid = _decoded_pid(stored_pid)
    facts = gather_claimed(
        pr_number=7,
        claim=_claim(decoded_pid, started_at),
        counters=GateCounters(),
        live_head=HEAD,
        paths=paths,
        read_result=read_result,
        repo_root=tmp_path / "repo",
        base_ref="main",
        dispatches_dir=tmp_path,
        state_file=tmp_path / "state.json",
        probe=probe,
        clock=clock,
    )
    return facts, log, probe, decoded_pid, runner_started_at


@pytest.mark.parametrize(
    ("row", "stored_pid"),
    [
        ("stored-unallocatable", UNALLOCATABLE_PID),
        ("stored-true", True),
        ("stored-string", "abc"),
        ("stored-negative", -5),
        ("stored-float", 3.5),
        ("stored-zero", 0),
        ("alive", CLAIM_PID),
        ("dead-with-live-runner-file", CLAIM_PID),
        ("dead-with-late-result", CLAIM_PID),
        ("head-matched-result", CLAIM_PID),
        ("drifted-result", CLAIM_PID),
    ],
)
def test_gather_read_order(
    row: str,
    stored_pid: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    facts, log, probe, decoded_pid, runner_started_at = _gather_row(
        row, stored_pid, tmp_path, monkeypatch
    )

    if row == "head-matched-result":
        assert log == ["result", "base", "log_tail"]
        assert probe.calls == []
        assert isinstance(facts.result, SuiteResultFact)
        assert facts.alive is NOT_GATHERED
        assert facts.age_seconds is NOT_GATHERED
        assert facts.timeout_seconds is NOT_GATHERED
        assert facts.runner_file is NOT_GATHERED
        assert facts.result_reread is NOT_GATHERED
        assert facts.base_sha_now == "base"
        assert facts.log_tail == "tail"
        return

    if row == "drifted-result":
        assert log == ["result", "base"]
        assert probe.calls == []
        assert isinstance(facts.result, SuiteResultFact)
        assert facts.alive is NOT_GATHERED
        assert facts.runner_file is NOT_GATHERED
        assert facts.result_reread is NOT_GATHERED
        assert facts.base_sha_now == "moved-base"
        assert facts.log_tail is NOT_GATHERED
        return

    assert facts.result is None
    if row != "dead-with-late-result":
        assert facts.base_sha_now is NOT_GATHERED
        assert facts.log_tail is NOT_GATHERED
    if row == "alive":
        assert log == ["result", ("probe", CLAIM_PID), "started_at", "timeout"]
        assert probe.calls == [(CLAIM_PID, 10.0)]
        assert facts.alive is True
        assert facts.age_seconds == float(TIMEOUT)
        assert facts.timeout_seconds == TIMEOUT
        assert facts.runner_file is NOT_GATHERED
        assert facts.result_reread is NOT_GATHERED
        return

    expected_probe_calls = [] if decoded_pid is None else [(decoded_pid, 10.0)]
    if row == "dead-with-live-runner-file":
        assert log == [
            "result",
            ("probe", CLAIM_PID),
            "pid_file",
            ("probe", RUNNER_PID),
        ]
        assert probe.calls == [(CLAIM_PID, 10.0), (RUNNER_PID, 11.0)]
        assert facts.alive is False
        assert facts.age_seconds is NOT_GATHERED
        assert facts.timeout_seconds is NOT_GATHERED
        assert facts.runner_file == RunnerFileFact(
            pid=RUNNER_PID,
            head_sha=HEAD,
            process_start_time=11.0,
            started_at=runner_started_at,
            alive=True,
        )
        assert facts.result_reread is NOT_GATHERED
        return

    expected_log = ["result"]
    expected_log.extend(("probe", decoded_pid) for _ in expected_probe_calls)
    expected_log.extend(["pid_file", "result"])
    if row == "dead-with-late-result":
        expected_log.extend(["base", "log_tail"])
    assert log == expected_log
    assert probe.calls == expected_probe_calls
    if decoded_pid is None:
        assert facts.alive is NOT_GATHERED
    else:
        assert facts.alive is False
    assert facts.age_seconds is NOT_GATHERED
    assert facts.timeout_seconds is NOT_GATHERED
    assert facts.runner_file is None
    if row == "dead-with-late-result":
        assert isinstance(facts.result_reread, SuiteResultFact)
        assert facts.result_reread.payload["head_sha"] == HEAD
        assert facts.base_sha_now == "base"
        assert facts.log_tail == "tail"
    else:
        assert facts.result_reread is None


def _gather_reused_row(
    base_now: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[ClaimedFacts, list[str]]:
    paths = local_suite_runner.suite_gate_paths(tmp_path, 7)
    log: list[str] = []

    def resolve_ref_sha(repo_root: Path, base_ref: str) -> str:
        assert repo_root == tmp_path / "repo"
        assert base_ref == "main"
        log.append("base")
        return base_now

    def read_log_tail(log_path: Path, limit: int = 4000) -> str:
        assert log_path == paths.log
        log.append("log_tail")
        return "tail"

    monkeypatch.setattr(local_lane, "resolve_ref_sha", resolve_ref_sha)
    monkeypatch.setattr(local_suite_runner, "read_log_tail", read_log_tail)
    facts = gather_reused(
        pr_number=7,
        claim=_claim(None, "started-at"),
        counters=GateCounters(),
        result={"ok": True, "returncode": 0, "head_sha": HEAD},
        paths=paths,
        repo_root=tmp_path / "repo",
        base_ref="main",
    )
    return facts, log


def test_gather_reused_reads_base_then_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    facts, log = _gather_reused_row("base", tmp_path, monkeypatch)

    assert log == ["base", "log_tail"]
    assert facts.live_head == HEAD
    assert isinstance(facts.result, SuiteResultFact)
    assert facts.base_sha_now == "base"
    assert facts.log_tail == "tail"
    assert facts.alive is NOT_GATHERED
    assert facts.runner_file is NOT_GATHERED
    assert facts.result_reread is NOT_GATHERED


def test_gather_reused_does_not_read_tail_on_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    facts, log = _gather_reused_row("moved-base", tmp_path, monkeypatch)

    assert log == ["base"]
    assert facts.base_sha_now == "moved-base"
    assert facts.log_tail is NOT_GATHERED

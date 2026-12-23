from __future__ import annotations

import pytest

from charlie_work.supervise_loop import (
    CAP_CAUSE_NON_CONVERGENCE,
    CAP_CAUSE_RETIREMENT,
    EXIT_RESTART_REQUESTED,
    PREFLIGHT_REFUSAL_EXIT_CODE,
    SuperviseLoopResult,
    run_supervise_relaunch_loop,
)


class _ScriptedSpawn:
    def __init__(self, exit_codes: list[int]) -> None:
        self._exit_codes = list(exit_codes)
        self.launch_numbers: list[int] = []

    def __call__(self, launch_number: int) -> int:
        self.launch_numbers.append(launch_number)
        if not self._exit_codes:
            raise AssertionError(
                f"spawn called {len(self.launch_numbers)} times but only "
                f"{len(self.launch_numbers) - 1} exit codes were scripted"
            )
        return self._exit_codes.pop(0)


class _AlwaysRestarting:
    def __init__(self, ceiling: int = 50) -> None:
        self.ceiling = ceiling
        self.calls = 0

    def __call__(self, launch_number: int) -> int:
        self.calls += 1
        if self.calls > self.ceiling:
            raise AssertionError(
                f"spawn was called {self.calls} times without the loop stopping; "
                "the relaunch bound is not being enforced"
            )
        return EXIT_RESTART_REQUESTED


def test_normal_exit_does_not_relaunch() -> None:
    spawn = _ScriptedSpawn([0])

    result = run_supervise_relaunch_loop(spawn, max_relaunches=5, log=lambda _: None)

    assert result == SuperviseLoopResult(
        launches=1, relaunches=0, last_exit_code=0, cap_reached=False
    )
    assert spawn.launch_numbers == [1]


def test_failure_exit_does_not_relaunch() -> None:
    spawn = _ScriptedSpawn([1])

    result = run_supervise_relaunch_loop(spawn, max_relaunches=5, log=lambda _: None)

    assert result.launches == 1
    assert result.relaunches == 0
    assert result.last_exit_code == 1
    assert result.cap_reached is False


def test_exit_restart_requested_literal_is_pinned() -> None:
    assert EXIT_RESTART_REQUESTED == 3


def test_preflight_refusal_exit_code_does_not_relaunch() -> None:
    assert PREFLIGHT_REFUSAL_EXIT_CODE != EXIT_RESTART_REQUESTED

    spawn = _ScriptedSpawn([PREFLIGHT_REFUSAL_EXIT_CODE])

    result = run_supervise_relaunch_loop(spawn, max_relaunches=5, log=lambda _: None)

    assert result.launches == 1
    assert result.relaunches == 0
    assert result.last_exit_code == PREFLIGHT_REFUSAL_EXIT_CODE
    assert result.cap_reached is False
    assert spawn.launch_numbers == [1]


def test_restart_request_relaunches_until_a_normal_exit() -> None:
    spawn = _ScriptedSpawn([EXIT_RESTART_REQUESTED, EXIT_RESTART_REQUESTED, 0])

    result = run_supervise_relaunch_loop(spawn, max_relaunches=5, log=lambda _: None)

    assert result.launches == 3
    assert result.relaunches == 2
    assert result.last_exit_code == 0
    assert result.cap_reached is False
    assert spawn.launch_numbers == [1, 2, 3]


def test_always_restarting_supervisor_terminates_at_the_cap() -> None:
    spawn = _AlwaysRestarting()
    messages: list[str] = []
    cap_events: list[SuperviseLoopResult] = []

    result = run_supervise_relaunch_loop(
        spawn,
        max_relaunches=3,
        log=messages.append,
        on_cap_reached=cap_events.append,
    )

    assert result.launches == 4
    assert result.relaunches == 3
    assert result.cap_reached is True
    assert result.last_exit_code == EXIT_RESTART_REQUESTED
    assert spawn.calls == 4

    assert cap_events == [result]
    cap_lines = [line for line in messages if "cap reached" in line]
    assert len(cap_lines) == 1
    assert "3/3" in cap_lines[0]


def test_cap_of_zero_runs_once_and_refuses_to_relaunch() -> None:
    spawn = _AlwaysRestarting()
    cap_events: list[SuperviseLoopResult] = []

    result = run_supervise_relaunch_loop(
        spawn, max_relaunches=0, log=lambda _: None, on_cap_reached=cap_events.append
    )

    assert result.launches == 1
    assert result.relaunches == 0
    assert result.cap_reached is True
    assert len(cap_events) == 1


def test_negative_cap_is_rejected() -> None:
    with pytest.raises(ValueError, match="max_relaunches must be >= 0"):
        run_supervise_relaunch_loop(_AlwaysRestarting(), max_relaunches=-1)


def test_cap_event_is_not_emitted_on_a_normal_exit() -> None:
    cap_events: list[SuperviseLoopResult] = []

    run_supervise_relaunch_loop(
        _ScriptedSpawn([EXIT_RESTART_REQUESTED, 0]),
        max_relaunches=5,
        log=lambda _: None,
        on_cap_reached=cap_events.append,
    )

    assert cap_events == []


def test_restart_exit_code_is_distinct_from_the_ordinary_ones() -> None:
    assert EXIT_RESTART_REQUESTED not in (0, 1)


def test_pending_stop_request_wins_over_a_restart_request() -> None:
    spawn = _ScriptedSpawn([EXIT_RESTART_REQUESTED])
    messages: list[str] = []

    result = run_supervise_relaunch_loop(
        spawn,
        max_relaunches=5,
        log=messages.append,
        stop_requested=lambda: True,
    )

    assert result.launches == 1
    assert result.relaunches == 0
    assert result.last_exit_code == EXIT_RESTART_REQUESTED
    assert result.cap_reached is False
    assert result.stop_requested is True
    assert spawn.launch_numbers == [1]
    assert any("stop request" in line for line in messages)


def test_no_pending_stop_request_keeps_restart_semantics() -> None:
    spawn = _ScriptedSpawn([EXIT_RESTART_REQUESTED, 0])

    result = run_supervise_relaunch_loop(
        spawn,
        max_relaunches=5,
        log=lambda _: None,
        stop_requested=lambda: False,
    )

    assert result.launches == 2
    assert result.relaunches == 1
    assert result.stop_requested is False


def test_stop_request_is_not_consulted_on_a_normal_exit() -> None:
    calls: list[int] = []
    spawn = _ScriptedSpawn([0])

    result = run_supervise_relaunch_loop(
        spawn,
        max_relaunches=5,
        log=lambda _: None,
        stop_requested=lambda: calls.append(1) is None,
    )

    assert result.stop_requested is False
    assert calls == []


class _ClockedSpawn:
    def __init__(self, durations: list[float], ceiling: int = 50) -> None:
        self._durations = list(durations)
        self.ceiling = ceiling
        self.calls = 0
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def __call__(self, launch_number: int) -> int:
        self.calls += 1
        if self.calls > self.ceiling:
            raise AssertionError(
                f"spawn was called {self.calls} times without the loop stopping; "
                "the relaunch bound is not being enforced"
            )
        index = min(self.calls - 1, len(self._durations) - 1)
        self.now += self._durations[index]
        return EXIT_RESTART_REQUESTED


def _cap_line(messages: list[str]) -> str:
    lines = [line for line in messages if "cap reached" in line]
    assert len(lines) == 1, f"expected exactly one cap line, got {lines}"
    return lines[0]


def test_cap_after_sustained_children_reports_retirement_not_non_convergence() -> None:
    spawn = _ClockedSpawn([600.0])
    messages: list[str] = []
    cap_events: list[SuperviseLoopResult] = []

    result = run_supervise_relaunch_loop(
        spawn,
        max_relaunches=3,
        log=messages.append,
        on_cap_reached=cap_events.append,
        monotonic=spawn.monotonic,
        sustained_run_seconds=60.0,
    )

    assert result.cap_cause == CAP_CAUSE_RETIREMENT
    assert cap_events == [result]
    line = _cap_line(messages)
    assert "not a self-deploy fault" in line
    assert "not converging" not in line


def test_cap_after_only_fast_children_still_reports_non_convergence() -> None:
    spawn = _ClockedSpawn([0.5])
    messages: list[str] = []

    result = run_supervise_relaunch_loop(
        spawn,
        max_relaunches=3,
        log=messages.append,
        monotonic=spawn.monotonic,
        sustained_run_seconds=60.0,
    )

    assert result.cap_cause == CAP_CAUSE_NON_CONVERGENCE
    line = _cap_line(messages)
    assert "not converging" in line


def test_a_single_sustained_run_is_enough_to_rule_out_non_convergence() -> None:
    spawn = _ClockedSpawn([0.5, 0.5, 600.0, 0.5])
    messages: list[str] = []

    result = run_supervise_relaunch_loop(
        spawn,
        max_relaunches=3,
        log=messages.append,
        monotonic=spawn.monotonic,
        sustained_run_seconds=60.0,
    )

    assert result.cap_cause == CAP_CAUSE_RETIREMENT
    assert "not converging" not in _cap_line(messages)


def test_sustained_runs_do_not_reset_the_relaunch_bound() -> None:
    spawn = _ClockedSpawn([600.0])

    result = run_supervise_relaunch_loop(
        spawn,
        max_relaunches=3,
        log=lambda _: None,
        monotonic=spawn.monotonic,
        sustained_run_seconds=60.0,
    )

    assert result.cap_reached is True
    assert result.relaunches == 3
    assert result.launches == 4
    assert spawn.calls == 4


def test_cap_cause_is_absent_when_the_cap_was_not_reached() -> None:
    result = run_supervise_relaunch_loop(
        _ScriptedSpawn([EXIT_RESTART_REQUESTED, 0]),
        max_relaunches=5,
        log=lambda _: None,
    )

    assert result.cap_reached is False
    assert result.cap_cause is None

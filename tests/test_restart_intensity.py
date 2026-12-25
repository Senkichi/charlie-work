"""Decision-table tests for the Restart-intensity cap owner."""

from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from _src_ast import parsed

from charlie_work import restart_intensity
from charlie_work.config import WatchdogConfig
from charlie_work.dead_worker_sweep import decide_dead_sessions
from charlie_work.dispatch_selection import (
    _windowed_blocked_environment_at,
    _windowed_foreign_writer_reaps,
    _windowed_redispatch_at,
    _windowed_worker_death_at,
)
from charlie_work.no_op_checkpoint import _paired_death_count
from charlie_work.restart_intensity import (
    Cap,
    Exhausted,
    Moment,
    Remedy,
    RestartCaps,
    RestartHistory,
    judge_blocked_environment,
    judge_redispatch,
    judge_stall,
    over_cap,
    read_restart_history,
    restart_caps,
)
from charlie_work.worker_fate import persisted_failure

BEFORE = Moment.BEFORE_NEXT_ATTEMPT
AFTER = Moment.AFTER_THIS_ATTEMPT
WINDOW_MINUTES = 240


def _caps(cap: int = 3, *, reaps: int = 2) -> RestartCaps:
    return RestartCaps(
        max_auto_redispatch=cap,
        max_foreign_writer_reaps=reaps,
        window_minutes=WINDOW_MINUTES,
    )


def _stall_history(
    *,
    redispatch: int = 0,
    deaths: int = 0,
    blocked: int = 0,
    reaps: int = 0,
    throttle: bool = False,
) -> RestartHistory:
    return RestartHistory(
        redispatch_at=tuple(f"r{i}" for i in range(redispatch)),
        worker_death_at=tuple(f"d{i}" for i in range(deaths)),
        blocked_environment_at=tuple(f"b{i}" for i in range(blocked)),
        foreign_writer_reaps=tuple(f"w{i}" for i in range(reaps)),
        last_death_was_throttle=throttle,
    )


def test_restart_caps_copies_the_watchdog_knobs() -> None:
    watchdog = WatchdogConfig(
        max_auto_redispatch=5,
        max_foreign_writer_reaps=7,
        redispatch_window_minutes=90,
    )

    assert restart_caps(watchdog) == RestartCaps(
        max_auto_redispatch=5,
        max_foreign_writer_reaps=7,
        window_minutes=90,
    )


def test_over_cap_before_equals_after_with_one_more_attempt() -> None:
    for n in range(9):
        for cap in range(7):
            assert over_cap(n, cap, moment=BEFORE) == over_cap(n + 1, cap, moment=AFTER)


@pytest.mark.parametrize(
    ("count", "cap", "moment", "expected"),
    [
        (0, 0, BEFORE, True),
        (0, 0, AFTER, False),
        (1, 0, AFTER, True),
        (2, 3, BEFORE, False),
        (3, 3, BEFORE, True),
        (3, 3, AFTER, False),
        (4, 3, AFTER, True),
    ],
)
def test_over_cap_rows(count: int, cap: int, moment: Moment, expected: bool) -> None:
    assert over_cap(count, cap, moment=moment) is expected


@pytest.mark.parametrize(
    ("attempt_count", "cap", "moment", "failure_kind", "throttle_exempt", "expected"),
    [
        (3, 3, AFTER, None, False, None),
        (4, 3, AFTER, None, False, Exhausted(Cap.REDISPATCH, "mechanical", 4)),
        (2, 3, BEFORE, None, False, None),
        (3, 3, BEFORE, None, False, Exhausted(Cap.REDISPATCH, "mechanical", 3)),
        (0, 3, AFTER, "worker_blocked", False, Exhausted(Cap.DETERMINISTIC, "mechanical", 0)),
        (
            0,
            3,
            AFTER,
            "worktree_unsafe_local_commits",
            False,
            Exhausted(Cap.DETERMINISTIC, "judgment", 0),
        ),
        (4, 3, AFTER, "rate_limited", True, None),
        (4, 3, AFTER, "rate_limited", False, Exhausted(Cap.REDISPATCH, "mechanical", 4)),
        (0, 3, AFTER, "worker_blocked", True, Exhausted(Cap.DETERMINISTIC, "mechanical", 0)),
    ],
)
def test_judge_redispatch_rows(
    attempt_count: int,
    cap: int,
    moment: Moment,
    failure_kind: str | None,
    throttle_exempt: bool,
    expected: Exhausted | None,
) -> None:
    assert (
        judge_redispatch(
            attempt_count,
            _caps(cap),
            moment=moment,
            failure_kind=failure_kind,
            throttle_exempt=throttle_exempt,
        )
        == expected
    )


@pytest.mark.parametrize(
    ("blocked", "cap", "moment", "reaps", "max_reaps", "throttle", "expected"),
    [
        (2, 3, BEFORE, 0, 2, False, None),
        (3, 3, AFTER, 0, 2, False, None),
        (
            3,
            3,
            BEFORE,
            0,
            2,
            False,
            Exhausted(
                Cap.BLOCKED_ENVIRONMENT,
                "mechanical",
                3,
                Remedy.REAP_FOREIGN_WRITER,
            ),
        ),
        (
            4,
            3,
            AFTER,
            1,
            2,
            False,
            Exhausted(
                Cap.BLOCKED_ENVIRONMENT,
                "mechanical",
                4,
                Remedy.REAP_FOREIGN_WRITER,
            ),
        ),
        (
            4,
            3,
            AFTER,
            2,
            2,
            False,
            Exhausted(Cap.BLOCKED_ENVIRONMENT, "mechanical", 4, None),
        ),
        (
            4,
            3,
            AFTER,
            0,
            2,
            True,
            Exhausted(
                Cap.BLOCKED_ENVIRONMENT,
                "mechanical",
                4,
                Remedy.REAP_FOREIGN_WRITER,
            ),
        ),
    ],
)
def test_judge_blocked_environment_rows(
    blocked: int,
    cap: int,
    moment: Moment,
    reaps: int,
    max_reaps: int,
    throttle: bool,
    expected: Exhausted | None,
) -> None:
    history = _stall_history(blocked=blocked, reaps=reaps, throttle=throttle)

    assert (
        judge_blocked_environment(history, _caps(cap, reaps=max_reaps), moment=moment) == expected
    )


@pytest.mark.parametrize(
    (
        "redispatch",
        "deaths",
        "cap",
        "moment",
        "death_kind",
        "throttle",
        "expected",
    ),
    [
        (
            2,
            0,
            3,
            AFTER,
            "worker_blocked",
            False,
            Exhausted(Cap.DETERMINISTIC, "mechanical", 2),
        ),
        (
            2,
            0,
            3,
            AFTER,
            "worktree_unsafe_local_commits",
            False,
            Exhausted(Cap.DETERMINISTIC, "judgment", 2),
        ),
        (4, 0, 3, AFTER, None, True, None),
        (4, 0, 3, AFTER, "rate_limited", False, None),
        (2, 0, 3, BEFORE, None, False, None),
        (2, 0, 3, AFTER, None, False, None),
        (2, 2, 3, BEFORE, None, False, None),
        (3, 0, 3, BEFORE, None, False, Exhausted(Cap.NO_OP, "mechanical", 3)),
        (3, 0, 3, AFTER, None, False, None),
        (4, 0, 3, AFTER, None, False, Exhausted(Cap.NO_OP, "mechanical", 4)),
        (
            3,
            3,
            3,
            BEFORE,
            None,
            False,
            Exhausted(
                Cap.WORKER_DEATH_LOOP,
                "mechanical",
                3,
                Remedy.SALVAGE_STRANDED_COMMITS,
            ),
        ),
        (3, 3, 3, AFTER, None, False, None),
        (
            4,
            4,
            3,
            BEFORE,
            None,
            False,
            Exhausted(
                Cap.WORKER_DEATH_LOOP,
                "mechanical",
                4,
                Remedy.SALVAGE_STRANDED_COMMITS,
            ),
        ),
        (
            4,
            4,
            3,
            AFTER,
            None,
            False,
            Exhausted(
                Cap.WORKER_DEATH_LOOP,
                "mechanical",
                4,
                Remedy.SALVAGE_STRANDED_COMMITS,
            ),
        ),
        (
            0,
            0,
            0,
            BEFORE,
            None,
            False,
            Exhausted(
                Cap.WORKER_DEATH_LOOP,
                "mechanical",
                0,
                Remedy.SALVAGE_STRANDED_COMMITS,
            ),
        ),
        (1, 0, 0, AFTER, None, False, Exhausted(Cap.NO_OP, "mechanical", 1)),
    ],
)
def test_judge_stall_rows(
    redispatch: int,
    deaths: int,
    cap: int,
    moment: Moment,
    death_kind: str | None,
    throttle: bool,
    expected: Exhausted | None,
) -> None:
    history = _stall_history(redispatch=redispatch, deaths=deaths, throttle=throttle)

    assert judge_stall(history, _caps(cap), moment=moment, death_kind=death_kind) == expected


def test_judge_stall_precedence_per_moment() -> None:
    history = _stall_history(redispatch=8, deaths=4)

    assert judge_stall(history, _caps(3), moment=BEFORE) == Exhausted(
        Cap.WORKER_DEATH_LOOP,
        "mechanical",
        4,
        Remedy.SALVAGE_STRANDED_COMMITS,
    )
    assert judge_stall(history, _caps(3), moment=AFTER) == Exhausted(
        Cap.WORKER_DEATH_LOOP,
        "mechanical",
        4,
        Remedy.SALVAGE_STRANDED_COMMITS,
    )


def _restart_iso_z(stamp: datetime) -> str:
    return stamp.isoformat().replace("+00:00", "Z")


def _entry_with_counts(
    now: datetime,
    *,
    redispatch: int,
    deaths: int,
    blocked: int,
    reaps: int,
    checkpoint: bool,
    throttle: bool,
) -> dict[str, Any]:
    def stamps(count: int, offset: int) -> list[str]:
        return [_restart_iso_z(now - timedelta(minutes=offset + index)) for index in range(count)]

    entry: dict[str, Any] = {
        "redispatch_at": stamps(redispatch, 1),
        "worker_death_at": stamps(deaths, 2),
        "blocked_environment_at": stamps(blocked, 3),
        "foreign_writer_reaps": stamps(reaps, 4),
    }
    if checkpoint:
        entry["no_op_checkpoint_at"] = _restart_iso_z(now - timedelta(minutes=2, seconds=30))
    if throttle:
        entry["dead_worker_failure_kind"] = "rate_limited"
    return entry


def _generated_entries() -> list[dict[str, Any]]:
    now = datetime.now(UTC)
    entries = [
        _entry_with_counts(
            now,
            redispatch=redispatch,
            deaths=deaths,
            blocked=blocked,
            reaps=(redispatch + deaths + blocked) % 3,
            checkpoint=checkpoint,
            throttle=throttle,
        )
        for redispatch in range(5)
        for deaths in range(4)
        for blocked in range(4)
        for checkpoint in (False, True)
        for throttle in (False, True)
    ]
    inside = _restart_iso_z(now - timedelta(minutes=1))
    outside = _restart_iso_z(now - timedelta(minutes=241))
    entries.extend(
        [
            {},
            {
                "redispatch_at": "not-a-list",
                "worker_death_at": "not-a-list",
                "blocked_environment_at": "not-a-list",
                "foreign_writer_reaps": "not-a-list",
            },
            {
                "redispatch_at": [inside, outside, "unparseable", 17],
                "worker_death_at": [inside, outside, "unparseable", None],
                "blocked_environment_at": [inside, outside, "unparseable", 3.5],
                "foreign_writer_reaps": [inside, outside, "unparseable", object()],
                "dead_worker_failure_kind": "rate_limited",
            },
        ]
    )
    return entries


def test_read_restart_history_matches_the_window_readers() -> None:
    for entry in _generated_entries():
        history = read_restart_history(entry, window_minutes=WINDOW_MINUTES)

        assert history is not None
        assert history.redispatch_at == tuple(
            _windowed_redispatch_at(entry, window_minutes=WINDOW_MINUTES)
        )
        assert history.worker_death_at == tuple(
            _windowed_worker_death_at(entry, window_minutes=WINDOW_MINUTES)
        )
        assert history.blocked_environment_at == tuple(
            _windowed_blocked_environment_at(entry, window_minutes=WINDOW_MINUTES)
        )
        assert history.foreign_writer_reaps == tuple(
            _windowed_foreign_writer_reaps(entry, window_minutes=WINDOW_MINUTES)
        )
        assert history.last_death_was_throttle is persisted_failure(entry).is_throttle

    assert read_restart_history("not-a-dict", window_minutes=WINDOW_MINUTES) is None


def test_judges_at_before_match_todays_dispatch_precheck_expressions() -> None:
    def todays_dispatch_prechecks(entry: dict[str, Any], cap: int) -> Cap | None:
        blocked = _windowed_blocked_environment_at(entry, window_minutes=WINDOW_MINUTES)
        if len(blocked) >= cap:
            return Cap.BLOCKED_ENVIRONMENT
        if isinstance(entry, dict) and not persisted_failure(entry).is_throttle:
            prior_redispatch = _windowed_redispatch_at(entry, window_minutes=WINDOW_MINUTES)
            prior_deaths = _windowed_worker_death_at(entry, window_minutes=WINDOW_MINUTES)
            no_op_count = max(0, len(prior_redispatch) - len(prior_deaths))
            if (
                _paired_death_count(redispatch_at=prior_redispatch, worker_death_at=prior_deaths)
                >= cap
            ):
                return Cap.WORKER_DEATH_LOOP
            if no_op_count >= cap:
                return Cap.NO_OP
        return None

    for entry in _generated_entries():
        history = read_restart_history(entry, window_minutes=WINDOW_MINUTES)
        assert history is not None
        for cap in range(5):
            caps = _caps(cap)
            verdict = judge_blocked_environment(history, caps, moment=BEFORE)
            if verdict is None:
                verdict = judge_stall(history, caps, moment=BEFORE)
            actual = None if verdict is None else verdict.cap

            assert actual is todays_dispatch_prechecks(entry, cap)


def test_escalation_class_has_one_definition() -> None:
    assert decide_dead_sessions.escalation_class is restart_intensity.escalation_class


def test_sweep_modules_compare_no_restart_cap_inline() -> None:
    root = Path(__file__).resolve().parents[1]
    offenders: list[str] = []
    for relative in (
        "src/charlie_work/dead_worker_sweep/effects_rework.py",
        "src/charlie_work/dead_worker_sweep/decide_dead_sessions.py",
        "src/charlie_work/dead_worker_sweep/decide_redispatch.py",
    ):
        tree = parsed(root / relative)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Compare):
                continue
            if any(
                (isinstance(operand, ast.Name) and operand.id == "max_auto_redispatch")
                or (isinstance(operand, ast.Attribute) and operand.attr == "max_auto_redispatch")
                for operand in (node.left, *node.comparators)
            ):
                offenders.append(f"{relative}:{node.lineno}")
    assert offenders == []

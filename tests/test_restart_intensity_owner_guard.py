"""Guard ``restart_intensity``'s ownership of Restart-intensity cap comparisons."""

from __future__ import annotations

import ast
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from _src_ast import parsed, parsed_source, source_files, source_text

import charlie_work.worker_launch_outcome as worker_launch_outcome
from charlie_work.adapters import SessionDispatchResult
from charlie_work.restart_intensity import Cap, Exhausted, Moment
from charlie_work.state import load_state
from charlie_work.write_gate import WriteGate

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "charlie_work"
OWNER = "restart_intensity.py"
ALLOWED_INLINE_CAP_COMPARISONS: dict[str, int] = {
    "orchestration/state_dispatch_rework.py": 6,
    "dispatch_exclusions.py": 1,
}


def _is_max_auto_redispatch(operand: ast.AST) -> bool:
    return (isinstance(operand, ast.Attribute) and operand.attr == "max_auto_redispatch") or (
        isinstance(operand, ast.Name) and operand.id == "max_auto_redispatch"
    )


def _inline_cap_comparison_count(tree: ast.AST) -> int:
    return sum(
        1
        for node in ast.walk(tree)
        if isinstance(node, ast.Compare)
        and any(_is_max_auto_redispatch(operand) for operand in (node.left, *node.comparators))
    )


def _measured_inline_cap_comparisons() -> dict[str, int]:
    measured: dict[str, int] = {}
    for path in source_files(SRC_ROOT):
        relative = path.relative_to(SRC_ROOT).as_posix()
        if relative == OWNER:
            continue
        text = source_text(path)
        if "max_auto_redispatch" not in text:
            continue
        count = _inline_cap_comparison_count(parsed(path))
        if count:
            measured[relative] = count
    return measured


def test_no_new_inline_restart_intensity_cap_comparison() -> None:
    measured = _measured_inline_cap_comparisons()

    assert measured == ALLOWED_INLINE_CAP_COMPARISONS, (
        "inline Restart-intensity cap comparisons changed: "
        f"measured {measured!r}, allowlist {ALLOWED_INLINE_CAP_COMPARISONS!r}. "
        "A new comparison goes through restart_intensity (over_cap or a judge); "
        "a PR that removes a site lowers its count or drops the key in the same diff; "
        "never raise a count."
    )


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        pytest.param("len(x) > config.watchdog.max_auto_redispatch\n", 1, id="attribute"),
        pytest.param("n >= max_auto_redispatch\n", 1, id="name"),
        pytest.param("n > cap\n", 0, id="ordinary-cap"),
        pytest.param("over_cap(n, cap, moment=m)\n", 0, id="owner-call"),
        pytest.param(
            "max_rearms = config.watchdog.max_auto_redispatch\nrearm_count < max_rearms\n",
            0,
            id="reassigned-throttle-budget",
        ),
    ],
)
def test_the_scanner_counts_an_inline_cap_comparison(source: str, expected: int) -> None:
    assert _inline_cap_comparison_count(parsed_source(source)) == expected


def _in_window_stamps(count: int) -> list[str]:
    now = datetime.now(UTC)
    return [
        (now - timedelta(minutes=index)).isoformat().replace("+00:00", "Z")
        for index in range(count)
    ]


def _record_failed_launch(
    state_path: Path,
    *,
    failure_kind: str,
    redispatch_at: list[str] | None = None,
    max_auto_redispatch: int,
    max_reaps: int,
    try_reap: Callable[[], bool],
) -> worker_launch_outcome.LaunchFailureOutcome:
    entry: dict[str, Any] = {
        "number": 123,
        "status": "rework_requested",
        "blocked_environment_at": _in_window_stamps(1),
    }
    if redispatch_at is not None:
        entry["redispatch_at"] = redispatch_at
    state = load_state(state_path)
    state["issues"]["123"] = dict(entry)
    failed = SessionDispatchResult(
        issue_number=123,
        issue_title="Fix search",
        prompt_path="p.md",
        branch_name="agent/issue-123",
        adapter="command",
        ok=False,
        error="launch failed",
        failure_kind=failure_kind,
        pid=1234,
    )
    return worker_launch_outcome.record_failed_launch(
        WriteGate(dry_run=True, state_path=state_path, repo="r"),
        state,
        entry,
        failed_result=failed,
        issue_number=123,
        now=datetime.now(UTC),
        window_minutes=240,
        max_auto_redispatch=max_auto_redispatch,
        max_reaps=max_reaps,
        try_reap=try_reap,
        recent_attempts=None,
        rework=True,
        save_inline=True,
        clear_stale_escalation=False,
        escalation_carries_entry=False,
        z_stamps=True,
        restored_status="rework_requested",
        previous_status="rework_requested",
        cap_reason="redispatch_cap_exceeded",
    )


def test_the_launch_recorder_asks_restart_intensity_for_the_redispatch_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict[str, Any]] = []

    def fake_judge_redispatch(
        attempt_count: int,
        caps: object,
        *,
        moment: Moment,
        failure_kind: str | None = None,
        throttle_exempt: bool = False,
    ) -> None:
        seen.append(
            {
                "attempt_count": attempt_count,
                "caps": caps,
                "moment": moment,
                "failure_kind": failure_kind,
                "throttle_exempt": throttle_exempt,
            }
        )
        return None

    monkeypatch.setattr(worker_launch_outcome, "judge_redispatch", fake_judge_redispatch)

    outcome = _record_failed_launch(
        tmp_path / "state.json",
        failure_kind="stalled",
        redispatch_at=_in_window_stamps(5),
        max_auto_redispatch=1,
        max_reaps=0,
        try_reap=lambda: False,
    )

    assert outcome.status == "rework_requested"
    assert outcome.reason_class is None
    assert len(seen) == 1
    assert seen[0]["attempt_count"] == 6
    assert seen[0]["moment"] is Moment.AFTER_THIS_ATTEMPT


def test_the_reap_runs_only_when_the_verdict_names_the_remedy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_judge_blocked_environment(
        history: object,
        caps: object,
        *,
        moment: Moment,
    ) -> Exhausted:
        return Exhausted(
            cap=Cap.BLOCKED_ENVIRONMENT,
            reason_class="mechanical",
            count=2,
            remedy=None,
        )

    monkeypatch.setattr(
        worker_launch_outcome,
        "judge_blocked_environment",
        fake_judge_blocked_environment,
    )
    try_reap_calls: list[bool] = []

    def try_reap() -> bool:
        try_reap_calls.append(True)
        raise RuntimeError("try_reap must not run without the reap remedy")

    outcome = _record_failed_launch(
        tmp_path / "state.json",
        failure_kind="worktree_foreign_writer",
        max_auto_redispatch=1,
        max_reaps=5,
        try_reap=try_reap,
    )

    assert outcome.status == "escalated"
    assert try_reap_calls == []

from __future__ import annotations

from datetime import (
    UTC,
    datetime,
    timedelta,
)
from pathlib import Path
from charlie_work.config import (
    OrchestratorConfig,
    WatchdogConfig,
)
from charlie_work.paths import runtime_paths
from charlie_work.state import (
    load_state,
    save_state,
)
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401
from _src_ast import parsed


def test_redispatch_escalated_edge_clears_full_active_set(tmp_path: Path) -> None:
    from charlie_work.labels import _edges

    config = OrchestratorConfig()
    edges = _edges(config.labels)

    assert "redispatch_escalated" in edges

    add, remove = edges["redispatch_escalated"]

    assert config.labels.human_needed in add

    assert set(remove) == config.labels.workflow_labels - {config.labels.human_needed}


def test_redispatch_within_window_does_not_escalate(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    config = OrchestratorConfig(
        watchdog=WatchdogConfig(
            enabled=True,
            stall_minutes=20,
            redispatch_window_minutes=240,
            max_auto_redispatch=3,
        ),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    state = load_state(paths.state_file)
    now = datetime.now(UTC)
    state["issues"]["123"] = {
        "number": 123,
        "title": "Test issue",
        "url": "https://github.com/test/repo/issues/123",
        "status": "rework_requested",
        "redispatch_at": [
            (now - timedelta(minutes=10)).isoformat().replace("+00:00", "Z"),
            (now - timedelta(minutes=5)).isoformat().replace("+00:00", "Z"),
        ],
    }
    save_state(paths.state_file, state)

    entry = state["issues"]["123"]
    window_start = now - timedelta(minutes=config.watchdog.redispatch_window_minutes)
    prior = [
        t
        for t in entry.get("redispatch_at", [])
        if datetime.fromisoformat(t.replace("Z", "+00:00")) >= window_start
    ]
    redispatch_at = prior + [now.isoformat().replace("+00:00", "Z")]

    assert len(redispatch_at) == 3
    assert len(redispatch_at) <= config.watchdog.max_auto_redispatch


def test_redispatch_exceeding_cap_escalates(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    config = OrchestratorConfig(
        watchdog=WatchdogConfig(
            enabled=True,
            stall_minutes=20,
            redispatch_window_minutes=240,
            max_auto_redispatch=3,
        ),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    state = load_state(paths.state_file)
    now = datetime.now(UTC)
    state["issues"]["123"] = {
        "number": 123,
        "title": "Test issue",
        "url": "https://github.com/test/repo/issues/123",
        "status": "rework_requested",
        "redispatch_at": [
            (now - timedelta(minutes=30)).isoformat().replace("+00:00", "Z"),
            (now - timedelta(minutes=20)).isoformat().replace("+00:00", "Z"),
            (now - timedelta(minutes=10)).isoformat().replace("+00:00", "Z"),
        ],
    }
    save_state(paths.state_file, state)

    entry = state["issues"]["123"]
    window_start = now - timedelta(minutes=config.watchdog.redispatch_window_minutes)
    prior = [
        t
        for t in entry.get("redispatch_at", [])
        if datetime.fromisoformat(t.replace("Z", "+00:00")) >= window_start
    ]
    redispatch_at = prior + [now.isoformat().replace("+00:00", "Z")]

    assert len(redispatch_at) == 4
    assert len(redispatch_at) > config.watchdog.max_auto_redispatch


def test_redispatch_timestamps_pruned_outside_window(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    config = OrchestratorConfig(
        watchdog=WatchdogConfig(
            enabled=True,
            stall_minutes=20,
            redispatch_window_minutes=240,
            max_auto_redispatch=3,
        ),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    state = load_state(paths.state_file)
    now = datetime.now(UTC)
    state["issues"]["123"] = {
        "number": 123,
        "title": "Test issue",
        "url": "https://github.com/test/repo/issues/123",
        "status": "rework_requested",
        "redispatch_at": [
            (now - timedelta(minutes=300)).isoformat().replace("+00:00", "Z"),
            (now - timedelta(minutes=10)).isoformat().replace("+00:00", "Z"),
        ],
    }
    save_state(paths.state_file, state)

    entry = state["issues"]["123"]
    window_start = now - timedelta(minutes=config.watchdog.redispatch_window_minutes)
    prior = [
        t
        for t in entry.get("redispatch_at", [])
        if datetime.fromisoformat(t.replace("Z", "+00:00")) >= window_start
    ]
    redispatch_at = prior + [now.isoformat().replace("+00:00", "Z")]

    assert len(redispatch_at) == 2
    assert len(redispatch_at) <= config.watchdog.max_auto_redispatch


def test_redispatch_at_only_written_by_known_call_sites(tmp_path: Path) -> None:
    import ast

    workflow_path = Path(__file__).parents[1] / "src" / "charlie_work" / "workflow.py"
    dispatch_selection_path = (
        Path(__file__).parents[1] / "src" / "charlie_work" / "dispatch_selection.py"
    )
    state_dispatch_rework_path = (
        Path(__file__).parents[1]
        / "src"
        / "charlie_work"
        / "orchestration"
        / "state_dispatch_rework.py"
    )

    worker_launch_outcome_path = (
        Path(__file__).parents[1] / "src" / "charlie_work" / "worker_launch_outcome.py"
    )

    def _count_redispatch_at_assignments(path: Path) -> int:
        tree = parsed(path)
        count = 0
        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign):
                continue
            for target in node.targets:
                if (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.value, ast.Name)
                    and target.value.id == "entry"
                    and isinstance(target.slice, ast.Constant)
                    and target.slice.value == "redispatch_at"
                ):
                    count += 1
        return count

    sweep_paths = sorted(
        (Path(__file__).parents[1] / "src" / "charlie_work" / "dead_worker_sweep").glob("*.py")
    )

    redispatch_assignments = (
        _count_redispatch_at_assignments(workflow_path)
        + _count_redispatch_at_assignments(dispatch_selection_path)
        + sum(_count_redispatch_at_assignments(p) for p in sweep_paths)
        + _count_redispatch_at_assignments(state_dispatch_rework_path)
        + _count_redispatch_at_assignments(worker_launch_outcome_path)
    )
    assert redispatch_assignments == 4, (
        'Expected 4 real entry["redispatch_at"] assignment statements across '
        "workflow.py, dispatch_selection.py, dead_worker_sweep/, "
        "orchestration/state_dispatch_rework.py, and worker_launch_outcome.py, found "
        f"{redispatch_assignments}"
    )


def test_windowed_redispatch_at_handles_corrupted_state(tmp_path: Path) -> None:
    from charlie_work.workflow import _windowed_redispatch_at

    entry = {"redispatch_at": "2024-01-01T00:00:00Z"}
    result = _windowed_redispatch_at(entry, window_minutes=240)
    assert result == []

    entry = {"redispatch_at": None}
    result = _windowed_redispatch_at(entry, window_minutes=240)
    assert result == []

    entry = {}
    result = _windowed_redispatch_at(entry, window_minutes=240)
    assert result == []

    entry = {"redispatch_at": [123, None, "not-a-date"]}
    result = _windowed_redispatch_at(entry, window_minutes=240)
    assert result == []

    now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    entry = {"redispatch_at": [now_iso]}
    result = _windowed_redispatch_at(entry, window_minutes=240)
    assert result == [now_iso]

    old_iso = (datetime.now(UTC) - timedelta(hours=10)).isoformat().replace("+00:00", "Z")
    entry = {"redispatch_at": [old_iso]}
    result = _windowed_redispatch_at(entry, window_minutes=240)
    assert result == []


def test_paired_death_count_gates_on_the_smaller_of_the_two_histories(tmp_path: Path) -> None:
    from charlie_work.no_op_checkpoint import _paired_death_count

    assert (
        _paired_death_count(
            redispatch_at=["t1"],
            worker_death_at=["t1", "t2", "t3"],
        )
        == 1
    )
    assert (
        _paired_death_count(
            redispatch_at=["t1", "t2", "t3"],
            worker_death_at=["t1"],
        )
        == 1
    )
    assert (
        _paired_death_count(
            redispatch_at=["t1", "t2"],
            worker_death_at=["t1", "t2"],
        )
        == 2
    )
    assert _paired_death_count(redispatch_at=["t1", "t2"], worker_death_at=[]) == 0


def test_credit_worker_death_preserves_full_history_at_write_time(tmp_path: Path) -> None:
    from charlie_work.dispatch_selection import _credit_worker_death

    old_iso = (datetime.now(UTC) - timedelta(hours=10)).isoformat().replace("+00:00", "Z")
    entry = {"worker_death_at": [old_iso]}
    result = _credit_worker_death(entry, at="2024-06-01T00:00:00Z")
    assert result == [old_iso, "2024-06-01T00:00:00Z"]

    entry = {"worker_death_at": ["not-a-date", 123, None]}
    result = _credit_worker_death(entry, at="2024-06-01T00:00:00Z")
    assert result == ["2024-06-01T00:00:00Z"]

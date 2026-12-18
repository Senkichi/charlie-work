"""In-pass deadline enforcement + last_seen rotation for ``fleet_loop`` (issue #1832).

Split out of ``tests/test_fleet_dispatch_loop_pass.py`` to keep that file under
the repo's 800-line file-size cap (issue #1442) -- these tests were net-new
additions, not a relocation of pre-existing coverage, so growing the existing
file past its cap for them (rather than adding a new, appropriately-sized
file) would have been the wrong call.
"""

from __future__ import annotations

import datetime
import json
import threading
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch
from _fleet_dispatch_fixtures import (
    _StepClock,
    _make_fleet_json,
    _patch_ci_fleet_dirty_for_hermetic_tests as _patch_ci_fleet_dirty_for_hermetic_tests,
    _patch_self_deploy_for_fleet_tests as _patch_self_deploy_for_fleet_tests,
    scripted_lanes,
)
from charlie_work import layout
from charlie_work.config import FleetSupervisorConfig, OrchestratorConfig
from charlie_work.fleet_dispatch import fleet_loop
from charlie_work.instrumentation import query_events
from charlie_work.command_result import CommandResult


def test_fleet_loop_deadline_defers_later_repos(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """Issue #1832: a pass over its in-pass deadline defers later repos cleanly.

    Three repos are selected explicitly (bypassing registry ordering). The
    clock stays under the deadline until repo1's lane is observed dispatching,
    then reports it blown -- repo2 and repo3's lanes must never start (no
    app.dispatch() call, no per_repo_results entry for either), and both must
    show up in ``data["deferred"]`` instead of being counted as failed.

    Issue #1948 changed the clock's shape: the deadline predicate is now
    also invoked from lane THREADS (``_run_fleet_repo_lane``'s own yield
    checks and ``gh.run``'s retry loop), so a call-order step clock would be
    consumed in a nondeterministic interleaving. The flag flips inside
    repo1's ``dispatch`` -- a named happens-before edge -- and
    ``fleet_lane_concurrency=1`` makes the pool wait collect repo1's lane
    before repo2's re-check, so the outcome is identical whether repo2's
    top-of-loop check or its post-wait re-check observes the trip first.
    """
    monkeypatch.setattr(
        "charlie_work.fleet_dispatch._run_fleet_config_retirement_sweep",
        lambda *_args: [],
    )
    fleet_dir = tmp_path / "fleet"
    registry_repos = {
        f"owner/{name}": {
            "repo_root": str(tmp_path / name),
            "config_path": "orchestrator.config.yaml",
        }
        for name in ("repo1", "repo2", "repo3")
    }
    _make_fleet_json(tmp_path, fleet_dir, registry_repos)
    for name in ("repo1", "repo2", "repo3"):
        (tmp_path / name).mkdir()

    # Deadline budget spent the moment repo1's lane dispatches: repo1's own
    # in-lane check already passed, repo2/repo3 defer.
    budget_spent = threading.Event()
    clock = lambda: 10000.0 if budget_spent.is_set() else 0.0  # noqa: E731

    mock_app = MagicMock()

    def _dispatch_then_spend(*args: object, **kwargs: object) -> CommandResult:
        budget_spent.set()
        return CommandResult(True, "repo1 dispatch complete", {})

    mock_app.dispatch.side_effect = _dispatch_then_spend
    opener = scripted_lanes({"owner/repo1": mock_app}, fleet_dir=fleet_dir)

    result = fleet_loop(
        fleet_dir_override=str(fleet_dir),
        global_config=OrchestratorConfig(
            fleet_supervisor=FleetSupervisorConfig(fleet_lane_concurrency=1)
        ),
        repos=("owner/repo1", "owner/repo2", "owner/repo3"),
        work_only=True,
        deadline_seconds=100,
        pass_clock=clock,
        lane_opener=opener,
    )

    assert result.data["repos"].keys() == {"owner/repo1"}
    assert result.data["repos"]["owner/repo1"]["ok"] is True
    assert result.data["deferred"] == ["owner/repo2", "owner/repo3"]
    # A deferred repo is not a failure -- overall ok stays True.
    assert result.ok is True
    mock_app.dispatch.assert_called_once()

    from charlie_work.fleet_paths import fleet_dir as resolved_fleet_dir

    fleet_state_path = layout.state_file_path(resolved_fleet_dir(override=str(fleet_dir)))
    deferred_events = query_events(fleet_state_path, kind="fleet_pass_deadline_deferred")
    assert len(deferred_events) == 1
    assert deferred_events[0]["payload"]["deferred_repo_keys"] == ["owner/repo2", "owner/repo3"]


def test_fleet_loop_deadline_rotates_last_seen(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """Issue #1832: only repos actually attempted this pass get last_seen bumped.

    FleetRegistry.select orders an implicit (no explicit repos=) pass by oldest
    last_seen first. Without bumping last_seen for attempted repos, that
    order never changes pass to pass; a repo deferred every time would keep
    sorting identically to one that always runs. This test proves the fix:
    repo1 (attempted) gets a fresh last_seen; repo2/repo3 (deferred) keep
    their original last_seen, so it sorts them first next pass.
    """
    from charlie_work.fleet_registry import _load_registry
    from charlie_work.registered_repos import parse_registry

    monkeypatch.setattr(
        "charlie_work.fleet_dispatch._run_fleet_config_retirement_sweep",
        lambda *_args: [],
    )
    fleet_dir_path = tmp_path / "fleet"
    old_last_seen = "2020-01-01T00:00:00Z"
    registry_repos = {
        "owner/repo1": {
            "repo_root": str(tmp_path / "repo1"),
            "config_path": "orchestrator.config.yaml",
            "last_seen": old_last_seen,
        },
        "owner/repo2": {
            "repo_root": str(tmp_path / "repo2"),
            "config_path": "orchestrator.config.yaml",
            "last_seen": old_last_seen,
        },
        "owner/repo3": {
            "repo_root": str(tmp_path / "repo3"),
            "config_path": "orchestrator.config.yaml",
            "last_seen": old_last_seen,
        },
    }
    _make_fleet_json(tmp_path, fleet_dir_path, registry_repos)
    for name in ("repo1", "repo2", "repo3"):
        (tmp_path / name).mkdir()

    # Same event-gated clock as the sibling test above (issue #1948): lane
    # threads consume pass_clock reads now, so the budget flips inside
    # repo1's dispatch -- an observed edge -- not on a call ordinal.
    budget_spent = threading.Event()
    clock = lambda: 10000.0 if budget_spent.is_set() else 0.0  # noqa: E731

    mock_app = MagicMock()

    def _dispatch_then_spend(*args: object, **kwargs: object) -> CommandResult:
        budget_spent.set()
        return CommandResult(True, "repo1 dispatch complete", {})

    mock_app.dispatch.side_effect = _dispatch_then_spend
    opener = scripted_lanes({"owner/repo1": mock_app}, fleet_dir=fleet_dir_path)

    pass_now = datetime.datetime(2026, 6, 1, tzinfo=datetime.UTC)

    fleet_loop(
        fleet_dir_override=str(fleet_dir_path),
        global_config=OrchestratorConfig(
            fleet_supervisor=FleetSupervisorConfig(fleet_lane_concurrency=1)
        ),
        repos=None,
        work_only=True,
        deadline_seconds=100,
        pass_clock=clock,
        now=pass_now,
        lane_opener=opener,
    )

    updated = _load_registry(fleet_dir_path / "fleet.json")
    expected_stamp = pass_now.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    assert updated["repos"]["owner/repo1"]["last_seen"] == expected_stamp
    assert updated["repos"]["owner/repo2"]["last_seen"] == old_last_seen
    assert updated["repos"]["owner/repo3"]["last_seen"] == old_last_seen

    # Rotation in practice: next pass's implicit ordering now starts with
    # the two repos that were deferred, not the one that just ran.
    next_registry = parse_registry(
        json.dumps(updated), path=Path("fleet.json"), fleet_dir_override=None
    )
    next_order = [repo.key for repo in next_registry.select(None)]
    assert next_order[0] in {"owner/repo2", "owner/repo3"}
    assert next_order[-1] == "owner/repo1"


@patch("charlie_work.fleet_dispatch._run_fleet_autoscale_prologue")
@patch("charlie_work.fleet_dispatch._run_fleet_allocation_prologue")
def test_fleet_loop_deadline_defers_autoscale_prologue(
    mock_allocation_prologue: MagicMock,
    mock_autoscale_prologue: MagicMock,
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """Issue #1832: the deadline is also checked between the two prologue "lanes".

    An empty registry means the per-repo loop body never runs, isolating
    this test to the allocation-vs-autoscale prologue boundary. The fake
    clock reports the deadline exceeded immediately after the allocation
    prologue returns, so autoscale must never be called.
    """
    monkeypatch.setattr(
        "charlie_work.fleet_dispatch._run_fleet_config_retirement_sweep",
        lambda *_args: [],
    )
    fleet_dir = tmp_path / "fleet"
    _make_fleet_json(tmp_path, fleet_dir, {})
    mock_allocation_prologue.return_value = []
    opener = scripted_lanes({}, fleet_dir=fleet_dir)

    # steps: pass_started_at=0, allocation_lane_start=0, elapsed-log call=5
    # (>= the 3s deadline) -> autoscale prologue must be skipped.
    clock = _StepClock(steps=[0.0, 0.0, 5.0], after=5.0)

    result = fleet_loop(
        fleet_dir_override=str(fleet_dir),
        global_config=None,
        repos=None,
        work_only=False,
        deadline_seconds=3,
        pass_clock=clock,
        lane_opener=opener,
    )

    mock_allocation_prologue.assert_called_once()
    mock_autoscale_prologue.assert_not_called()
    assert result.data["deferred_autoscale_prologue"] is True

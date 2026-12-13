"""Gate-episode boundaries for the local merge gate's relaunch counters."""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

import pytest

from charlie_work.atomic_write import write_json_atomic
from charlie_work.local_gate.model import CLEARED_CLAIM
from charlie_work.local_lane import branch_head_sha
from charlie_work.state import load_state, load_state_locked, save_state, state_lock
from charlie_work.workflow import OrchestratorApp

from _local_gate_async_fixtures import (
    _seed_approved,
    _commit_file,
    _events_of_kind,
    _gate_paths,
    _git,
    _init_repo,
    _lane_app,
    _make_branch,
    _no_windows_child_enumeration,  # noqa: F401 -- registers the kill-stub autouse fixture
    _seed_dead_claim,
)
from _local_gate_journal import ScrubbingFakeLaunch, install_fake_launch
from charlie_work.orchestration.local_merge_gate import LOCAL_SUITE_GATE_MAX_RESYNCS

BRANCH = "agent/issue-7-x"


@pytest.fixture
def lane_repo() -> Path:
    return Path(tempfile.mkdtemp(prefix="cw-gate-episodes-"))


@pytest.fixture
def fake_launch(monkeypatch: pytest.MonkeyPatch) -> ScrubbingFakeLaunch:
    return install_fake_launch(monkeypatch)


def _approved_lane(lane_repo: Path) -> tuple[OrchestratorApp, str]:
    _init_repo(lane_repo)
    issues_dir = lane_repo / "docs" / "issues"
    app = _lane_app(lane_repo, issues_dir)
    head = _make_branch(lane_repo, BRANCH, "a.py", "a = 1\n")
    _seed_approved(app, issues_dir, 7, BRANCH, head)
    return app, head


def _record(app: OrchestratorApp, number: int = 7) -> dict[str, Any]:
    return load_state_locked(app.paths.state_file)["prs"][str(number)]


def _set_record_fields(app: OrchestratorApp, number: int, **fields: Any) -> None:
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"][str(number)].update(fields)
        save_state(app.paths.state_file, state)


def _counters(record: dict[str, Any]) -> tuple[int, int, int]:
    return (
        int(record.get("local_suite_resync_count") or 0),
        int(record.get("local_suite_orphan_count") or 0),
        int(record.get("local_suite_infra_relaunch_count") or 0),
    )


def _launched_counters(app: OrchestratorApp) -> tuple[int, int, int]:
    payload = _events_of_kind(app, "local_suite_launched")[-1]["payload"]
    return (
        int(payload["resync_count"]),
        int(payload["orphan_count"]),
        int(payload["infra_relaunch_count"]),
    )


def _seed_counters(app: OrchestratorApp, *, resync: int, orphan: int, infra: int) -> None:
    _set_record_fields(
        app,
        7,
        local_suite_resync_count=resync,
        local_suite_orphan_count=orphan,
        local_suite_infra_relaunch_count=infra,
    )


def _write_result_for_claim(app: OrchestratorApp, *, ok: bool, returncode: int) -> None:
    record = _record(app)
    write_json_atomic(
        _gate_paths(app, 7).result,
        {
            "ok": ok,
            "returncode": returncode,
            "head_sha": record["local_suite_head"],
            "base_sha": record["local_suite_base_sha"],
            "suite_argv": list(record["local_suite_argv"]),
        },
    )


def _defer_green_pairing(app: OrchestratorApp, lane_repo: Path) -> None:
    _write_result_for_claim(app, ok=True, returncode=0)
    dirt = lane_repo / "a.py"
    dirt.write_text("operator wip\n", encoding="utf-8")
    entry = app._local_merge_approved()[0]
    dirt.unlink()
    assert entry["outcome"] == "deferred"


def _move_base(lane_repo: Path, cycle: int) -> None:
    _commit_file(lane_repo, f"base-move-{cycle}.py", "x = 1\n", f"base move {cycle}")


def _sync_base_into_branch(lane_repo: Path) -> None:
    _git(lane_repo, "checkout", BRANCH)
    _git(lane_repo, "merge", "--no-ff", "main", "-m", "merge: sync main")
    _git(lane_repo, "checkout", "main")


def test_stale_pairing_below_bound_relaunches_as_resync(
    lane_repo: Path, fake_launch: ScrubbingFakeLaunch
) -> None:
    app, _head = _approved_lane(lane_repo)
    _seed_counters(app, resync=0, orphan=2, infra=1)
    _set_record_fields(
        app,
        7,
        local_suite_passed_head="0" * 40,
        local_suite_passed_base=branch_head_sha(lane_repo, "main"),
    )

    entry = app._local_merge_approved()[0]

    assert entry["outcome"] == "suite_launched"
    assert entry["reason"] == "resync"
    assert len(fake_launch.calls) == 1
    assert _launched_counters(app) == (1, 2, 1)
    assert _counters(_record(app)) == (1, 2, 1)


def test_stale_pairing_at_bound_escalates(
    lane_repo: Path, fake_launch: ScrubbingFakeLaunch
) -> None:
    app, _head = _approved_lane(lane_repo)
    _seed_counters(app, resync=LOCAL_SUITE_GATE_MAX_RESYNCS, orphan=2, infra=1)
    _set_record_fields(
        app,
        7,
        local_suite_passed_head="0" * 40,
        local_suite_passed_base=branch_head_sha(lane_repo, "main"),
    )

    entry = app._local_merge_approved()[0]

    detail = (
        f"base or head moved after a green merge-gate run and the resync bound "
        f"({LOCAL_SUITE_GATE_MAX_RESYNCS}) is spent for pr-7; "
        "cannot converge on a tested pairing"
    )
    assert entry["outcome"] == "error"
    assert entry["detail"] == detail
    assert fake_launch.calls == []
    record = _record(app)
    assert record["local_suite_passed_head"] is None
    assert record["local_suite_passed_base"] is None
    assert record["status"] == "escalated"
    assert record["escalation_reason"] == "local_merge_error"


def test_repeated_stale_pairing_escalates_at_resync_bound(
    lane_repo: Path, fake_launch: ScrubbingFakeLaunch
) -> None:
    app, _head = _approved_lane(lane_repo)
    first = app._local_merge_approved()[0]
    assert first["outcome"] == "suite_launched"
    assert first["reason"] == "new"

    # The per-resync increment is pinned by the below-bound row above; seed
    # the early part of the episode, then let the counter climb through the
    # final two real resync cycles instead of replaying every cycle's git
    # arrange on the Windows CI host.
    _seed_counters(app, resync=LOCAL_SUITE_GATE_MAX_RESYNCS - 2, orphan=0, infra=0)
    for cycle in (1, 2):
        _defer_green_pairing(app, lane_repo)
        _move_base(lane_repo, cycle)
        entry = app._local_merge_approved()[0]
        assert entry["outcome"] == "suite_launched"
        assert entry["reason"] == "resync"
        assert _counters(_record(app))[0] == LOCAL_SUITE_GATE_MAX_RESYNCS - 2 + cycle

    _defer_green_pairing(app, lane_repo)
    _move_base(lane_repo, 3)
    entry = app._local_merge_approved()[0]

    assert entry["outcome"] == "error"
    assert entry["detail"] == (
        f"base or head moved after a green merge-gate run and the resync bound "
        f"({LOCAL_SUITE_GATE_MAX_RESYNCS}) is spent for pr-7; "
        "cannot converge on a tested pairing"
    )
    assert len(fake_launch.calls) == 3
    assert _record(app)["escalation_reason"] == "local_merge_error"


def test_counters_reset_on_merge(lane_repo: Path, fake_launch: ScrubbingFakeLaunch) -> None:
    app, _head = _approved_lane(lane_repo)
    _seed_counters(app, resync=1, orphan=2, infra=1)
    assert app._local_merge_approved()[0]["outcome"] == "suite_launched"
    _write_result_for_claim(app, ok=True, returncode=0)

    entry = app._local_merge_approved()[0]

    assert entry["outcome"] in ("merged", "already_merged")
    assert _record(app)["status"] == "merged"
    assert _counters(_record(app)) == (0, 0, 0)


def test_counters_reset_on_landed(lane_repo: Path, fake_launch: ScrubbingFakeLaunch) -> None:
    app, _head = _approved_lane(lane_repo)
    _seed_counters(app, resync=1, orphan=2, infra=1)
    _commit_file(lane_repo, "a.py", "a = 1\n", "feat: same content landed directly")
    _sync_base_into_branch(lane_repo)

    entry = app._local_merge_approved()[0]

    assert entry["outcome"] in ("merged", "already_merged")
    assert fake_launch.calls == []
    assert _record(app)["status"] == "merged"
    assert _counters(_record(app)) == (0, 0, 0)


def test_counters_reset_on_rework(lane_repo: Path, fake_launch: ScrubbingFakeLaunch) -> None:
    app, _head = _approved_lane(lane_repo)
    _seed_counters(app, resync=1, orphan=2, infra=1)
    assert app._local_merge_approved()[0]["outcome"] == "suite_launched"
    _write_result_for_claim(app, ok=False, returncode=3)
    _gate_paths(app, 7).log.write_text("=== 1 failed, 2 passed in 0.1s ===\n", encoding="utf-8")

    entry = app._local_merge_approved()[0]

    assert entry["outcome"] == "suite_failed"
    assert entry["routed_to"] == "rework"
    assert _record(app)["status"] == "rework_requested"
    assert _counters(_record(app)) == (0, 0, 0)


def test_new_launch_after_crash_keeps_counters(
    lane_repo: Path, fake_launch: ScrubbingFakeLaunch
) -> None:
    app, head = _approved_lane(lane_repo)
    _seed_dead_claim(
        app, lane_repo, 7, head, resync_count=1, orphan_count=1, infra_relaunch_count=0
    )
    _set_record_fields(app, 7, **dict(CLEARED_CLAIM))

    entry = app._local_merge_approved()[0]

    assert entry["outcome"] == "suite_launched"
    assert entry["reason"] == "new"
    assert len(fake_launch.calls) == 1
    assert _launched_counters(app) == (1, 1, 0)
    assert _counters(_record(app)) == (1, 1, 0)


def test_new_launch_after_gate_abort_carries_counters(
    lane_repo: Path, fake_launch: ScrubbingFakeLaunch
) -> None:
    app, head = _approved_lane(lane_repo)
    _seed_dead_claim(
        app, lane_repo, 7, head, resync_count=1, orphan_count=1, infra_relaunch_count=1
    )
    _set_record_fields(app, 7, status="reviewing")

    aborted = app._local_merge_approved()[0]

    assert aborted["outcome"] == "gate_aborted"
    assert _counters(_record(app)) == (1, 1, 1)
    verdict = app.record_local_review(
        7, "approved", reviewed_head=head, verdict_provenance="fresh_llm_review"
    )
    assert verdict.ok, verdict.message

    entry = app._local_merge_approved()[0]

    assert entry["outcome"] == "suite_launched"
    assert entry["reason"] == "new"
    assert _launched_counters(app) == (1, 1, 1)
    assert _counters(_record(app)) == (1, 1, 1)

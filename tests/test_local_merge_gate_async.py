from __future__ import annotations

import subprocess
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from charlie_work import local_suite_runner, quiesce
from charlie_work.atomic_write import write_json_atomic
from charlie_work.host.fakes import FakeProcessProbe
from charlie_work.host_load import pytest_tree_load
from charlie_work.local_lane import (
    SUITE_TIMEOUT_SECONDS,
    branch_head_sha,
    is_ancestor,
)
from charlie_work.process_utils import is_pid_alive, kill_process_tree
from charlie_work.state import load_state, load_state_locked, save_state, state_lock
from charlie_work.workflow import OrchestratorApp

from _local_gate_async_fixtures import (  # noqa: E402
    FAIL_SUITE,
    SLEEP_SUITE,
    _seed_approved,
    _approved_sleep_gate,  # noqa: F401 -- registers the scaffold fixture (#2642)
    _commit_file,
    _event_kinds,
    _events_of_kind,
    _gate_identity,
    _gate_paths,
    _init_repo,
    _kill_claimed_gate,
    _lane_app,
    _lane_config,
    _make_branch,
    _no_windows_child_enumeration,  # noqa: F401 -- registers the kill-stub autouse fixture
    _seed_dead_claim,
    _wait_for_result,
    _wait_pid_dead,
)
from _local_gate_journal import install_fake_launch

from charlie_work.orchestration.local_merge_gate import (  # noqa: E402
    LOCAL_SUITE_GATE_MAX_ORPHANS,
    LOCAL_SUITE_GATE_MAX_RESYNCS,
)


@pytest.fixture
def lane_repo() -> Path:
    return Path(tempfile.mkdtemp(prefix="cw-gate-async-"))


def _wait_for_pid_file(app: OrchestratorApp, pr_number: int, timeout_seconds: float = 30) -> dict:
    paths = _gate_paths(app, pr_number)
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        meta = local_suite_runner.read_gate_pid(paths)
        if meta is not None:
            return meta
        time.sleep(0.05)
    raise AssertionError(f"suite pid file for pr-{pr_number} never appeared")


def _kill_any_claimed_gates(app: OrchestratorApp, *pr_numbers: int) -> None:
    state = load_state_locked(app.paths.state_file)
    for pr_number in pr_numbers:
        record = state["prs"].get(str(pr_number), {})
        pid = record.get("local_suite_pid")
        if isinstance(pid, int) and pid > 0:
            kill_process_tree(pid, record.get("local_suite_process_start_time"))


def _strip_claim_fields(app: OrchestratorApp, pr_number: int) -> None:
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        record = state["prs"][str(pr_number)]
        for field in (
            "local_suite_pid",
            "local_suite_process_start_time",
            "local_suite_started_at",
            "local_suite_log",
            "local_suite_gate_dir",
            "local_suite_head",
            "local_suite_base_sha",
            "local_suite_argv",
            "local_suite_resync_count",
            "local_suite_orphan_count",
        ):
            record.pop(field, None)
        save_state(app.paths.state_file, state)


def _backdate_gate_start(app: OrchestratorApp, pr_number: int) -> None:
    stale = (
        (datetime.now(UTC) - timedelta(seconds=SUITE_TIMEOUT_SECONDS + 60))
        .isoformat()
        .replace("+00:00", "Z")
    )
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"][str(pr_number)]["local_suite_started_at"] = stale
        save_state(app.paths.state_file, state)


def test_approved_record_launches_suite_and_pass_returns_immediately(
    approved_sleep_gate: OrchestratorApp,
    lane_repo: Path,
) -> None:
    app = approved_sleep_gate

    t0 = time.monotonic()
    results = app._local_merge_approved()
    elapsed = time.monotonic() - t0

    assert elapsed < 60, f"gate pass blocked for {elapsed:.1f}s on a 600s suite"
    assert results[0]["outcome"] == "suite_launched"
    state = load_state_locked(app.paths.state_file)
    record = state["prs"]["7"]
    pid = int(record["local_suite_pid"])
    assert is_pid_alive(pid)
    assert record["local_suite_started_at"]
    assert record["local_suite_log"].endswith("suite.log")
    assert record["local_suite_head"] == branch_head_sha(lane_repo, "agent/issue-7-x")
    launched = _events_of_kind(app, "local_suite_launched")
    assert len(launched) == 1
    assert launched[0]["payload"]["pid"] == pid
    assert is_pid_alive(pid)


def test_gate_suite_runs_with_the_reserved_slot_env(lane_repo: Path) -> None:
    _init_repo(lane_repo)
    issues_dir = lane_repo / "docs" / "issues"
    head = _make_branch(lane_repo, "agent/issue-7-x", "a.py", "a = 1\n")
    out = lane_repo / "gate-env.txt"
    suite = (
        "python -c \"import os,pathlib; pathlib.Path(r'" + str(out) + "').write_text("
        "os.environ.get('CHARLIE_TEST_SLOT_ROLE','')+'|'+os.environ.get('PYTEST_PLUGINS',''))\""
    )
    config = _lane_config(lane_repo, issues_dir, dispatch={"test_command": suite})
    app = _lane_app(lane_repo, issues_dir, config=config)
    _seed_approved(app, issues_dir, 7, "agent/issue-7-x", head)
    app._local_merge_approved()
    try:
        _wait_for_pid_file(app, 7)
        deadline = time.monotonic() + 30
        while (not out.exists() or not out.stat().st_size) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert out.read_text(encoding="utf-8").startswith("gate|test_slot_plugin")
    finally:
        _kill_claimed_gate(app, 7)


def test_green_result_advances_base_on_next_pass(lane_repo: Path) -> None:
    _init_repo(lane_repo)
    issues_dir = lane_repo / "docs" / "issues"
    head = _make_branch(lane_repo, "agent/issue-7-x", "a.py", "a = 1\n")
    app = _lane_app(lane_repo, issues_dir)
    _seed_approved(app, issues_dir, 7, "agent/issue-7-x", head)

    results = app._local_merge_approved()
    assert results[0]["outcome"] == "suite_launched"

    result = _wait_for_result(app, 7)
    assert result["ok"] is True

    results = app._local_merge_approved()

    assert results[0]["outcome"] in ("merged", "already_merged")
    assert is_ancestor(lane_repo, head, branch_head_sha(lane_repo, "main"))
    state = load_state_locked(app.paths.state_file)
    record = state["prs"]["7"]
    assert record["status"] == "merged"
    assert record.get("local_suite_pid") is None
    assert state["issues"]["7"]["status"] == "closed"
    kinds = _event_kinds(app)
    assert "local_suite_launched" in kinds
    assert "local_suite_ok" in kinds
    assert "local_suite_result" in kinds
    assert "merge_succeeded" in kinds


def test_red_result_routes_to_rework(lane_repo: Path) -> None:
    _init_repo(lane_repo)
    issues_dir = lane_repo / "docs" / "issues"
    head = _make_branch(lane_repo, "agent/issue-7-x", "a.py", "a = 1\n")
    config = _lane_config(lane_repo, issues_dir, dispatch={"test_command": FAIL_SUITE})
    app = _lane_app(lane_repo, issues_dir, config=config)
    _seed_approved(app, issues_dir, 7, "agent/issue-7-x", head)

    results = app._local_merge_approved()
    assert results[0]["outcome"] == "suite_launched"
    result = _wait_for_result(app, 7)
    assert result["ok"] is False
    assert result["returncode"] == 3

    results = app._local_merge_approved()

    assert results[0]["outcome"] == "suite_failed"
    assert results[0]["routed_to"] == "rework"
    state = load_state_locked(app.paths.state_file)
    assert state["prs"]["7"]["status"] == "rework_requested"
    assert state["prs"]["7"].get("local_suite_pid") is None
    assert state["issues"]["7"]["status"] == "rework_requested"
    assert not is_ancestor(lane_repo, head, branch_head_sha(lane_repo, "main"))
    kinds = _event_kinds(app)
    assert "local_suite_failed" in kinds
    assert "local_suite_result" in kinds


def test_second_approved_record_deferred_while_gate_in_flight(lane_repo: Path) -> None:
    _init_repo(lane_repo)
    issues_dir = lane_repo / "docs" / "issues"
    head7 = _make_branch(lane_repo, "agent/issue-7-x", "a.py", "a = 1\n")
    head8 = _make_branch(lane_repo, "agent/issue-8-y", "b.py", "b = 1\n")
    config = _lane_config(lane_repo, issues_dir, dispatch={"test_command": SLEEP_SUITE})
    app = _lane_app(lane_repo, issues_dir, config=config)
    _seed_approved(app, issues_dir, 7, "agent/issue-7-x", head7)
    _seed_approved(app, issues_dir, 8, "agent/issue-8-y", head8)

    results = app._local_merge_approved()

    try:
        by_issue = {r["issue"]: r for r in results}
        assert by_issue[7]["outcome"] == "suite_launched"
        assert by_issue[8]["outcome"] == "deferred"
        deferred = _events_of_kind(app, "local_merge_deferred")
        assert deferred
        assert deferred[-1]["payload"]["issue_number"] == 8
        assert "in flight" in deferred[-1]["payload"]["detail"]
        state = load_state_locked(app.paths.state_file)
        assert state["prs"]["8"]["status"] == "approved"
        assert state["prs"]["8"].get("local_suite_pid") is None
    finally:
        _kill_claimed_gate(app, 7)


def test_unclaimed_lower_record_defers_while_higher_gate_claimed(lane_repo: Path) -> None:
    _init_repo(lane_repo)
    issues_dir = lane_repo / "docs" / "issues"
    head7 = _make_branch(lane_repo, "agent/issue-7-x", "a.py", "a = 1\n")
    head9 = _make_branch(lane_repo, "agent/issue-9-z", "c.py", "c = 1\n")
    config = _lane_config(lane_repo, issues_dir, dispatch={"test_command": SLEEP_SUITE})
    app = _lane_app(lane_repo, issues_dir, config=config)
    _seed_approved(app, issues_dir, 9, "agent/issue-9-z", head9)
    first = app._local_merge_approved()
    assert first[0]["outcome"] == "suite_launched"
    pid9 = int(load_state_locked(app.paths.state_file)["prs"]["9"]["local_suite_pid"])
    _seed_approved(app, issues_dir, 7, "agent/issue-7-x", head7)

    results = app._local_merge_approved()

    try:
        by_issue = {r["issue"]: r for r in results}
        assert by_issue[7]["outcome"] == "deferred"
        assert by_issue[9]["outcome"] == "suite_running"
        deferred = _events_of_kind(app, "local_merge_deferred")
        assert deferred
        assert deferred[-1]["payload"]["issue_number"] == 7
        assert "in flight" in deferred[-1]["payload"]["detail"]
        state = load_state_locked(app.paths.state_file)
        assert state["prs"]["7"]["status"] == "approved"
        assert state["prs"]["7"].get("local_suite_pid") is None
        assert int(state["prs"]["9"]["local_suite_pid"]) == pid9
        assert is_pid_alive(pid9)
        assert len(_events_of_kind(app, "local_suite_launched")) == 1
    finally:
        _kill_any_claimed_gates(app, 7, 9)


def test_unclaimed_lower_record_defers_while_higher_runner_adopted(lane_repo: Path) -> None:
    _init_repo(lane_repo)
    issues_dir = lane_repo / "docs" / "issues"
    head7 = _make_branch(lane_repo, "agent/issue-7-x", "a.py", "a = 1\n")
    head9 = _make_branch(lane_repo, "agent/issue-9-z", "c.py", "c = 1\n")
    config = _lane_config(lane_repo, issues_dir, dispatch={"test_command": SLEEP_SUITE})
    app = _lane_app(lane_repo, issues_dir, config=config)
    _seed_approved(app, issues_dir, 9, "agent/issue-9-z", head9)
    app._local_merge_approved()
    meta = _wait_for_pid_file(app, 9)
    pid9 = int(meta["pid"])
    _strip_claim_fields(app, 9)
    _seed_approved(app, issues_dir, 7, "agent/issue-7-x", head7)

    results = app._local_merge_approved()

    try:
        by_issue = {r["issue"]: r for r in results}
        assert by_issue[7]["outcome"] == "deferred"
        assert by_issue[9]["outcome"] == "suite_running"
        assert by_issue[9]["adopted"] is True
        state = load_state_locked(app.paths.state_file)
        assert int(state["prs"]["9"]["local_suite_pid"]) == pid9
        assert state["prs"]["7"].get("local_suite_pid") is None
        assert len(_events_of_kind(app, "local_suite_launched")) == 1
        assert is_pid_alive(pid9)
    finally:
        kill_process_tree(pid9)
        _kill_any_claimed_gates(app, 7, 9)


def test_restart_mid_suite_resumes_no_double_launch(lane_repo: Path) -> None:
    _init_repo(lane_repo)
    issues_dir = lane_repo / "docs" / "issues"
    head = _make_branch(lane_repo, "agent/issue-7-x", "a.py", "a = 1\n")
    config = _lane_config(lane_repo, issues_dir, dispatch={"test_command": SLEEP_SUITE})
    app = _lane_app(lane_repo, issues_dir, config=config)
    _seed_approved(app, issues_dir, 7, "agent/issue-7-x", head)

    app._local_merge_approved()
    pid = int(load_state_locked(app.paths.state_file)["prs"]["7"]["local_suite_pid"])

    try:
        restarted = _lane_app(lane_repo, issues_dir, config=config)
        results = restarted._local_merge_approved()

        assert results[0]["outcome"] == "suite_running"
        state = load_state_locked(app.paths.state_file)
        assert int(state["prs"]["7"]["local_suite_pid"]) == pid
        assert is_pid_alive(pid)
        assert len(_events_of_kind(app, "local_suite_launched")) == 1
    finally:
        _kill_claimed_gate(app, 7)


def test_lost_claim_adopts_live_runner_via_pid_file(lane_repo: Path) -> None:
    _init_repo(lane_repo)
    issues_dir = lane_repo / "docs" / "issues"
    head = _make_branch(lane_repo, "agent/issue-7-x", "a.py", "a = 1\n")
    config = _lane_config(lane_repo, issues_dir, dispatch={"test_command": SLEEP_SUITE})
    app = _lane_app(lane_repo, issues_dir, config=config)
    _seed_approved(app, issues_dir, 7, "agent/issue-7-x", head)

    app._local_merge_approved()
    meta = _wait_for_pid_file(app, 7)
    pid = int(meta["pid"])
    _strip_claim_fields(app, 7)

    try:
        results = app._local_merge_approved()

        assert results[0]["outcome"] == "suite_running"
        record = load_state_locked(app.paths.state_file)["prs"]["7"]
        assert int(record["local_suite_pid"]) == pid
        assert record["local_suite_head"] == meta["head_sha"]
        assert len(_events_of_kind(app, "local_suite_launched")) == 1
        assert is_pid_alive(pid)
    finally:
        kill_process_tree(pid)


def test_base_moved_during_suite_resyncs_and_relaunches(lane_repo: Path) -> None:
    _init_repo(lane_repo)
    issues_dir = lane_repo / "docs" / "issues"
    head = _make_branch(lane_repo, "agent/issue-7-x", "a.py", "a = 1\n")
    app = _lane_app(lane_repo, issues_dir)
    _seed_approved(app, issues_dir, 7, "agent/issue-7-x", head)

    app._local_merge_approved()
    first = _wait_for_result(app, 7)
    assert first["ok"] is True
    _commit_file(lane_repo, "base_new.py", "n = 1\n", "base moved during suite")
    moved_base = branch_head_sha(lane_repo, "main")

    results = app._local_merge_approved()

    assert results[0]["outcome"] == "suite_launched"
    record = load_state_locked(app.paths.state_file)["prs"]["7"]
    assert record["local_suite_base_sha"] == moved_base
    assert record["local_suite_resync_count"] == 1
    assert not is_ancestor(lane_repo, head, branch_head_sha(lane_repo, "main"))

    second = _wait_for_result(app, 7)
    assert second["ok"] is True
    results = app._local_merge_approved()
    assert results[0]["outcome"] in ("merged", "already_merged")
    assert is_ancestor(lane_repo, head, branch_head_sha(lane_repo, "main"))


def test_timeout_kills_tree_and_relaunches_without_rework(lane_repo: Path) -> None:
    _init_repo(lane_repo)
    issues_dir = lane_repo / "docs" / "issues"
    head = _make_branch(lane_repo, "agent/issue-7-x", "a.py", "a = 1\n")
    config = _lane_config(lane_repo, issues_dir, dispatch={"test_command": SLEEP_SUITE})
    app = _lane_app(lane_repo, issues_dir, config=config)
    _seed_approved(app, issues_dir, 7, "agent/issue-7-x", head)

    app._local_merge_approved()
    identity = _gate_identity(app, 7)
    pid = identity[0]
    _backdate_gate_start(app, 7)

    try:
        results = app._local_merge_approved()

        assert results[0]["outcome"] == "suite_launched"
        _wait_pid_dead(pid)
        state = load_state_locked(app.paths.state_file)
        assert state["prs"]["7"]["status"] == "approved"
        assert state["prs"]["7"]["local_suite_infra_relaunch_count"] == 1
        assert _gate_identity(app, 7) != identity
        assert "local_suite_failed" not in _event_kinds(app)
        assert "local_suite_infra_relaunched" in _event_kinds(app)
    finally:
        _kill_claimed_gate(app, 7)


def test_dead_pid_missing_result_relaunches_bounded_then_escalates(
    lane_repo: Path, monkeypatch: pytest.MonkeyPatch, fake_host
) -> None:
    fake = install_fake_launch(monkeypatch)
    fake_host(probe=FakeProcessProbe({}))
    _init_repo(lane_repo)
    issues_dir = lane_repo / "docs" / "issues"
    head = _make_branch(lane_repo, "agent/issue-7-x", "a.py", "a = 1\n")
    app = _lane_app(lane_repo, issues_dir)
    _seed_approved(app, issues_dir, 7, "agent/issue-7-x", head)

    assert app._local_merge_approved()[0]["outcome"] == "suite_launched"
    assert len(fake.calls) == 1

    _seed_dead_claim(app, lane_repo, 7, head, orphan_count=LOCAL_SUITE_GATE_MAX_ORPHANS - 1)

    results = app._local_merge_approved()
    assert results[0]["outcome"] == "suite_launched"
    assert results[0]["reason"] == "orphaned_gate"
    record = load_state_locked(app.paths.state_file)["prs"]["7"]
    assert record["local_suite_orphan_count"] == LOCAL_SUITE_GATE_MAX_ORPHANS
    assert record["status"] == "approved"
    assert len(fake.calls) == 2

    results = app._local_merge_approved()

    assert results[0]["outcome"] == "error"
    record = load_state_locked(app.paths.state_file)["prs"]["7"]
    assert record["status"] == "escalated"
    assert record["escalation_reason"] == "local_merge_error"
    assert "local_merge_failed" in _event_kinds(app)
    assert len(fake.calls) == 2


def test_malformed_result_file_is_never_green(
    lane_repo: Path, monkeypatch: pytest.MonkeyPatch, fake_host
) -> None:
    fake = install_fake_launch(monkeypatch)
    fake_host(probe=FakeProcessProbe({}))
    _init_repo(lane_repo)
    issues_dir = lane_repo / "docs" / "issues"
    head = _make_branch(lane_repo, "agent/issue-7-x", "a.py", "a = 1\n")
    app = _lane_app(lane_repo, issues_dir)
    _seed_approved(app, issues_dir, 7, "agent/issue-7-x", head)
    paths = _gate_paths(app, 7)
    paths.gate_dir.mkdir(parents=True, exist_ok=True)
    paths.result.write_text("{not json", encoding="utf-8")
    _seed_dead_claim(app, lane_repo, 7, head)

    results = app._local_merge_approved()

    assert results[0]["outcome"] == "suite_launched"
    record = load_state_locked(app.paths.state_file)["prs"]["7"]
    assert record["status"] == "approved"
    assert record["local_suite_orphan_count"] == 1
    assert not is_ancestor(lane_repo, head, branch_head_sha(lane_repo, "main"))
    assert not paths.result.exists()
    assert len(fake.calls) == 1


def test_result_for_wrong_head_is_not_accepted(
    lane_repo: Path, monkeypatch: pytest.MonkeyPatch, fake_host
) -> None:
    fake = install_fake_launch(monkeypatch)
    fake_host(probe=FakeProcessProbe({}))
    _init_repo(lane_repo)
    issues_dir = lane_repo / "docs" / "issues"
    head = _make_branch(lane_repo, "agent/issue-7-x", "a.py", "a = 1\n")
    app = _lane_app(lane_repo, issues_dir)
    _seed_approved(app, issues_dir, 7, "agent/issue-7-x", head)
    paths = _gate_paths(app, 7)
    paths.gate_dir.mkdir(parents=True, exist_ok=True)
    paths.result.write_text(
        '{"ok": true, "returncode": 0, "head_sha": "deadbeef", "argv": []}',
        encoding="utf-8",
    )
    _seed_dead_claim(app, lane_repo, 7, head)

    results = app._local_merge_approved()

    assert results[0]["outcome"] == "suite_launched"
    assert results[0]["reason"] == "orphaned_gate"
    assert not is_ancestor(lane_repo, head, branch_head_sha(lane_repo, "main"))
    assert len(fake.calls) == 1


def test_resync_bound_escalates_when_base_never_settles(
    lane_repo: Path, monkeypatch: pytest.MonkeyPatch, fake_host
) -> None:
    fake = install_fake_launch(monkeypatch)
    fake_host(probe=FakeProcessProbe({}))
    _init_repo(lane_repo)
    issues_dir = lane_repo / "docs" / "issues"
    head = _make_branch(lane_repo, "agent/issue-7-x", "a.py", "a = 1\n")
    app = _lane_app(lane_repo, issues_dir)
    _seed_approved(app, issues_dir, 7, "agent/issue-7-x", head)

    assert app._local_merge_approved()[0]["outcome"] == "suite_launched"
    assert len(fake.calls) == 1
    _seed_dead_claim(app, lane_repo, 7, head, resync_count=LOCAL_SUITE_GATE_MAX_RESYNCS - 1)

    for resync in range(LOCAL_SUITE_GATE_MAX_RESYNCS, LOCAL_SUITE_GATE_MAX_RESYNCS + 2):
        record = load_state_locked(app.paths.state_file)["prs"]["7"]
        write_json_atomic(
            _gate_paths(app, 7).result,
            {
                "ok": True,
                "returncode": 0,
                "head_sha": record["local_suite_head"],
                "base_sha": record["local_suite_base_sha"],
                "ended_at": datetime.now(UTC).isoformat(),
            },
        )
        _commit_file(lane_repo, f"move{resync}.py", "m = 1\n", f"base move {resync}")
        results = app._local_merge_approved()
        if resync > LOCAL_SUITE_GATE_MAX_RESYNCS:
            break
        assert results[0]["outcome"] == "suite_launched"
        assert results[0]["reason"] == "resync"
        record = load_state_locked(app.paths.state_file)["prs"]["7"]
        assert record["local_suite_resync_count"] == LOCAL_SUITE_GATE_MAX_RESYNCS
        assert len(fake.calls) == 2

    assert results[0]["outcome"] == "error"
    record = load_state_locked(app.paths.state_file)["prs"]["7"]
    assert record["status"] == "escalated"
    assert record["escalation_reason"] == "local_merge_error"
    assert len(fake.calls) == 2


def test_gate_aborted_when_record_leaves_approved(lane_repo: Path) -> None:
    _init_repo(lane_repo)
    issues_dir = lane_repo / "docs" / "issues"
    head = _make_branch(lane_repo, "agent/issue-7-x", "a.py", "a = 1\n")
    config = _lane_config(lane_repo, issues_dir, dispatch={"test_command": SLEEP_SUITE})
    app = _lane_app(lane_repo, issues_dir, config=config)
    _seed_approved(app, issues_dir, 7, "agent/issue-7-x", head)

    app._local_merge_approved()
    pid = int(load_state_locked(app.paths.state_file)["prs"]["7"]["local_suite_pid"])
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["7"]["status"] = "escalated"
        save_state(app.paths.state_file, state)

    app._local_merge_approved()

    _wait_pid_dead(pid)
    record = load_state_locked(app.paths.state_file)["prs"]["7"]
    assert record.get("local_suite_pid") is None


def test_gate_runner_tree_is_host_load_attributable(lane_repo: Path) -> None:
    _init_repo(lane_repo)
    issues_dir = lane_repo / "docs" / "issues"
    config = _lane_config(lane_repo, issues_dir)
    app = _lane_app(lane_repo, issues_dir, config=config)
    paths = _gate_paths(app, 7)
    suite_argv = ["uv", "run", "--extra", "dev", "pytest", "-q", "--tb=short"]
    argv = local_suite_runner.gate_runner_argv(
        lane_repo / ".var" / "charlie-work" / "worktrees" / "agent-issue-7-x",
        suite_argv,
        paths=paths,
        head_sha="a" * 40,
        base_sha="b" * 40,
    )
    cmdline = subprocess.list2cmdline(argv)
    procs = [
        quiesce.ProcessInfo(pid=2000, ppid=1, name="python", command_line=cmdline),
        quiesce.ProcessInfo(
            pid=2001,
            ppid=2000,
            name="pytest",
            command_line="uv run --extra dev pytest -q --tb=short",
        ),
    ]

    load = pytest_tree_load(procs, self_pid=999999, scope_paths=[app.paths.dispatches.parent])

    assert load.pytest_tree_count == 1
    assert load.pytest_process_count == 2


def test_suite_log_captures_output_under_dispatch_dir(lane_repo: Path) -> None:
    _init_repo(lane_repo)
    issues_dir = lane_repo / "docs" / "issues"
    head = _make_branch(lane_repo, "agent/issue-7-x", "a.py", "a = 1\n")
    config = _lane_config(
        lane_repo,
        issues_dir,
        dispatch={"test_command": "python -c \"print('marker-stdout')\""},
    )
    app = _lane_app(lane_repo, issues_dir, config=config)
    _seed_approved(app, issues_dir, 7, "agent/issue-7-x", head)

    app._local_merge_approved()
    _wait_for_result(app, 7)

    paths = _gate_paths(app, 7)
    assert paths.log.is_file()
    assert paths.gate_dir.is_relative_to(app.paths.dispatches)
    assert "marker-stdout" in paths.log.read_text(encoding="utf-8", errors="surrogateescape")


def test_ff_deferral_keeps_green_pairing_and_retries_merge_only(lane_repo: Path) -> None:
    _init_repo(lane_repo)
    issues_dir = lane_repo / "docs" / "issues"
    head = _make_branch(lane_repo, "agent/issue-7-x", "a.py", "a = 1\n")
    app = _lane_app(lane_repo, issues_dir)
    _seed_approved(app, issues_dir, 7, "agent/issue-7-x", head)

    app._local_merge_approved()
    assert _wait_for_result(app, 7)["ok"] is True
    dirt = lane_repo / "a.py"
    dirt.write_text("operator wip\n", encoding="utf-8")

    results = app._local_merge_approved()
    assert results[0]["outcome"] == "deferred"
    launches_before = len(_events_of_kind(app, "local_suite_launched"))

    results = app._local_merge_approved()
    assert results[0]["outcome"] == "deferred"
    assert len(_events_of_kind(app, "local_suite_launched")) == launches_before

    dirt.unlink()
    results = app._local_merge_approved()

    assert results[0]["outcome"] in ("merged", "already_merged")
    assert len(_events_of_kind(app, "local_suite_launched")) == launches_before
    assert is_ancestor(lane_repo, head, branch_head_sha(lane_repo, "main"))
    record = load_state_locked(app.paths.state_file)["prs"]["7"]
    assert record["status"] == "merged"
    assert record.get("local_suite_passed_head") is None
    assert record.get("local_suite_passed_base") is None


def test_ff_deferral_then_base_moves_relaunches_suite(lane_repo: Path) -> None:
    _init_repo(lane_repo)
    issues_dir = lane_repo / "docs" / "issues"
    head = _make_branch(lane_repo, "agent/issue-7-x", "a.py", "a = 1\n")
    app = _lane_app(lane_repo, issues_dir)
    _seed_approved(app, issues_dir, 7, "agent/issue-7-x", head)

    app._local_merge_approved()
    assert _wait_for_result(app, 7)["ok"] is True
    dirt = lane_repo / "a.py"
    dirt.write_text("operator wip\n", encoding="utf-8")
    assert app._local_merge_approved()[0]["outcome"] == "deferred"
    dirt.unlink()
    _commit_file(lane_repo, "base_new.py", "n = 1\n", "base moved after deferral")

    try:
        results = app._local_merge_approved()

        assert results[0]["outcome"] == "suite_launched"
        record = load_state_locked(app.paths.state_file)["prs"]["7"]
        assert record.get("local_suite_passed_head") is None
        assert not is_ancestor(lane_repo, head, branch_head_sha(lane_repo, "main"))
    finally:
        _kill_claimed_gate(app, 7)

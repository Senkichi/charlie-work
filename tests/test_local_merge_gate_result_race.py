"""A result that lands between the gate's result read and its liveness
probe must be resolved, not treated as an orphan.

The runner writes ``suite-result.json`` and then exits
(``local_suite_runner`` module docstring, step 3).
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

import pytest

from charlie_work.host.fakes import FakeProcessProbe
from charlie_work.local_suite_runner import SuiteGateLaunch
from charlie_work.state import load_state_locked

from _local_gate_async_fixtures import (  # noqa: E402
    FAIL_SUITE,
    UNALLOCATABLE_PID,
    _adopt_and_approve,
    _event_kinds,
    _gate_paths,
    _init_repo,
    _lane_app,
    _lane_config,
    _make_branch,
    _no_windows_child_enumeration,  # noqa: F401 -- registers the kill-stub autouse fixture
    _seed_dead_claim,
)


@pytest.fixture
def lane_repo() -> Path:
    return Path(tempfile.mkdtemp(prefix="cw-gate-race-"))


class _RunnerExitsDuringProbe(FakeProcessProbe):
    """The runner writes its red result, then exits, just as the gate probes it."""

    def __init__(self, paths: Any, head: str) -> None:
        super().__init__({})
        self._paths = paths
        self._head = head

    def is_alive(self, pid: int | None, start_time: float | None = None) -> bool:
        if not self.calls:
            self._paths.log.write_text("=== 1 failed, 2 passed in 0.1s ===\n", encoding="utf-8")
            self._paths.result.write_text(
                json.dumps(
                    {
                        "ok": False,
                        "returncode": 3,
                        "head_sha": self._head,
                        "ended_at": "2026-12-11T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
        return super().is_alive(pid, start_time)


def test_result_written_as_runner_exits_is_not_orphaned(
    lane_repo: Path, monkeypatch: pytest.MonkeyPatch, fake_host: Any
) -> None:
    launches: list[str] = []

    def _fake_launch(worktree_path, suite_argv, *, paths, head_sha, base_sha, env=None):
        launches.append(head_sha)
        for stale in (paths.result, paths.pid_file, paths.runner_stderr):
            stale.unlink(missing_ok=True)
        return SuiteGateLaunch(pid=UNALLOCATABLE_PID, process_start_time=None, paths=paths)

    monkeypatch.setattr("charlie_work.local_suite_runner.launch_suite_gate", _fake_launch)
    _init_repo(lane_repo)
    issues_dir = lane_repo / "docs" / "issues"
    head = _make_branch(lane_repo, "agent/issue-7-x", "a.py", "a = 1\n")
    config = _lane_config(lane_repo, issues_dir, dispatch={"test_command": FAIL_SUITE})
    app = _lane_app(lane_repo, issues_dir, config=config)
    _adopt_and_approve(app, issues_dir, 7, "agent/issue-7-x", head)
    _seed_dead_claim(app, lane_repo, 7, head)
    paths = _gate_paths(app, 7)
    paths.gate_dir.mkdir(parents=True, exist_ok=True)
    fake_host(probe=_RunnerExitsDuringProbe(paths, head))

    results = app._local_merge_approved()

    record = load_state_locked(app.paths.state_file)["prs"]["7"]
    assert not launches, "the finished suite was scrubbed and relaunched as an orphan"
    assert int(record.get("local_suite_orphan_count") or 0) == 0
    assert "local_suite_result" in _event_kinds(app)
    assert results[0]["outcome"] == "suite_failed"

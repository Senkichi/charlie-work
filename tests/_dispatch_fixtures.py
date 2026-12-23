from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from _fakes_github import FakeGitHub
from charlie_work.config import OrchestratorConfig
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, record_non_empty_dispatch, save_state
from charlie_work.workflow import OrchestratorApp


@pytest.fixture(autouse=True)
def _stub_real_activity_probe_for_stalled_tests(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    if request.node.get_closest_marker("real_activity_probe_live") is not None:
        return

    from datetime import datetime, timedelta, UTC
    from charlie_work.post_mortem import ActivitySource, RealActivityProbe

    def _stale_probe(*_args: object, **_kwargs: object) -> RealActivityProbe:
        now = datetime.now(UTC)
        timestamp = now - timedelta(minutes=30)
        return RealActivityProbe(
            sources=(
                ActivitySource(
                    name="devin_per_pid_log",
                    timestamp=timestamp,
                    staleness_seconds=(now - timestamp).total_seconds(),
                    error=None,
                ),
            )
        )

    monkeypatch.setattr("charlie_work.worker.real_activity_probe_for", _stale_probe)


def _requests(count: int, tmp_path: Path) -> list:
    from charlie_work.adapters import SessionRequest

    prompt_path = tmp_path / "prompt.md"
    prompt_path.write_text("prompt", encoding="utf-8")
    return [
        SessionRequest(
            issue_number=i,
            issue_title=f"Test {i}",
            prompt_path=prompt_path,
            branch_name=f"agent/issue-{i}",
        )
        for i in range(1, count + 1)
    ]


def _seed_backdated_dispatch_event(state_path: Path, ts: str, issue_numbers: list[int]) -> None:
    data = load_state(state_path)
    data = record_non_empty_dispatch(data, ts, issue_numbers)
    save_state(state_path, data)


def _fail_if_launched(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    launched: list[Any] = []

    def fake_launch(*args: Any, **kwargs: Any) -> Any:
        launched.append((args, kwargs))
        raise AssertionError("launch_claude_worker must not be called on red CI")

    monkeypatch.setattr("charlie_work.workflow.launch_claude_worker", fake_launch)
    return launched


def _make_stalled_sidecar(
    sessions_dir: Path, issue_number: int, *, log_text: str
) -> tuple[Path, Path]:
    from datetime import UTC, datetime, timedelta
    import os as _os

    log_file = sessions_dir / f"issue-{issue_number}.log"
    log_file.write_text(log_text, encoding="utf-8")
    old_time = datetime.now(UTC) - timedelta(minutes=25)
    timestamp = old_time.timestamp()
    _os.utime(log_file, (timestamp, timestamp))

    sidecar = sessions_dir / f"issue-{issue_number}.json"
    sidecar.write_text(
        json.dumps(
            {
                "issue_number": issue_number,
                "branch": f"agent/issue-{issue_number}",
                "worktree_path": "/fake/path",
                "prompt_path": "/fake/prompt",
                "command": ["devin", "--print"],
                "pid": 99999,
                "started_at": datetime.now(UTC).isoformat(),
                "log_path": str(log_file),
                "error": None,
                "process_start_time": 1234567890.0,
            }
        ),
        encoding="utf-8",
    )
    return sidecar, log_file


def _cross_repo_issue_body() -> str:
    return (
        "But **#953's code does not live in this repo.** The fix belongs in "
        "`src/ci_fleet/suite_coverage.py`, not `src/charlie_work/suite_coverage.py` "
        "here. The worker, handed an isolated checkout of a repo that does not "
        "contain the file it was asked to change, went to the sibling repo's "
        "**shared main checkout** and worked there."
    )


def _write_fleet_registry(fleet_dir: Path, repos: dict[str, dict[str, str]]) -> None:
    fleet_dir.mkdir(parents=True, exist_ok=True)
    (fleet_dir / "fleet.json").write_text(
        json.dumps({"version": 1, "repos": repos}), encoding="utf-8"
    )


def _write_sibling_repo_file(sibling_root: Path, relative_path: str) -> None:
    target = sibling_root / relative_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("# fixture file\n", encoding="utf-8")


def _reconcile_pass_app(
    tmp_path: Path,
    *,
    interval_minutes: int = 30,
    enabled: bool = True,
    gh: Any = None,
) -> OrchestratorApp:
    from charlie_work.config import ReconcilePassConfig

    config = OrchestratorConfig(
        reconcile_pass=ReconcilePassConfig(enabled=enabled, interval_minutes=interval_minutes)
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.state_file.parent.mkdir(parents=True, exist_ok=True)
    if gh is None:
        gh = FakeGitHub()
        gh.issues = []
        gh.prs = []
    return OrchestratorApp(tmp_path, paths, config, gh)


def _main_ci_reclaim_app(
    tmp_path: Path,
    *,
    enabled: bool = True,
    workflow_filename: str = "ci.yml",
    gh: Any = None,
) -> OrchestratorApp:
    from charlie_work.config import MainCiReclaimConfig

    config = OrchestratorConfig(
        main_ci_reclaim=MainCiReclaimConfig(enabled=enabled, workflow_filename=workflow_filename)
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.state_file.parent.mkdir(parents=True, exist_ok=True)
    return OrchestratorApp(tmp_path, paths, config, gh if gh is not None else FakeGitHub())

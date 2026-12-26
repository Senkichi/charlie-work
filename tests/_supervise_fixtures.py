from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

import pytest

from charlie_work.config import OrchestratorConfig, SupervisorConfig
from charlie_work.paths import resolved_layout
from charlie_work.subprocess_runner import RunResult
from charlie_work.command_result import CommandResult


class _FakePaths:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.prs = root / "prs"
        self.state_file = root / "state.json"


class FakeApp:
    def __init__(
        self,
        tmp_path: Path,
        results: list[CommandResult],
        *,
        supervisor_cfg: SupervisorConfig | None = None,
    ) -> None:
        cfg_supervisor = supervisor_cfg if supervisor_cfg is not None else SupervisorConfig()
        self.config = OrchestratorConfig(supervisor=cfg_supervisor)
        self.paths = _FakePaths(tmp_path / ".var" / "charlie-work")
        self.paths.root.mkdir(parents=True, exist_ok=True)
        self._sessions_dir = tmp_path / "sessions"
        self._sessions_dir.mkdir(parents=True, exist_ok=True)
        self.layout = replace(
            resolved_layout(self.config, tmp_path), sessions_dir=self._sessions_dir
        )
        self._results = list(results)
        self._call_count = 0
        self.ensure_labels_calls = 0

    def _resolve(self, path_str: str) -> Path:
        return self._sessions_dir

    def ensure_labels(self) -> CommandResult:
        self.ensure_labels_calls += 1
        return CommandResult(True, "labels ensured", {"labels": [], "missing": []})

    def loop(self, limit: Any = None, *, merge: Any = None) -> CommandResult:
        if self._call_count < len(self._results):
            result = self._results[self._call_count]
        else:
            result = _drained_result()
        self._call_count += 1
        return result


def _drained_result() -> CommandResult:
    return CommandResult(
        True,
        "loop complete",
        {
            "dispatch": {"selected_count": 0},
            "dispatch_rework": {"selected_count": 0},
            "merges": [],
            "reviews": [],
            "errors": [],
            "open_tracked_prs": 0,
            "skipped_reviews": 0,
        },
    )


def _active_result(
    *,
    dispatched: int = 0,
    rework: int = 0,
    merged: int = 0,
    merge_failed: int = 0,
    open_prs: int = 0,
    warnings: list[str] | None = None,
) -> CommandResult:
    merges = [{"pr": i, "merged": True} for i in range(merged)]
    merges += [{"pr": 1000 + i, "merged": False} for i in range(merge_failed)]
    return CommandResult(
        True,
        "loop complete",
        {
            "dispatch": {"selected_count": dispatched},
            "dispatch_rework": {"selected_count": rework},
            "merges": merges,
            "reviews": [],
            "errors": [],
            "warnings": warnings if warnings is not None else [],
            "open_tracked_prs": open_prs,
            "skipped_reviews": 0,
        },
    )


def _make_fake_runner(
    responses: list[RunResult],
) -> tuple[Callable[..., RunResult], list[tuple[list[str], Path, int]]]:
    calls: list[tuple[list[str], Path, int]] = []

    def runner(command: list[str], *, cwd: Path, timeout_seconds: int) -> RunResult:
        calls.append((command, cwd, timeout_seconds))
        return responses.pop(0)

    return runner, calls


@pytest.fixture
def no_fleet_live_sessions(monkeypatch: Any) -> None:
    monkeypatch.setattr(
        "charlie_work.fleet_registry.count_fleet_live_sessions",
        lambda _fleet_dir_override: (0, []),
    )

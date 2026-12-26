"""Pin every per-repo Lane-open disposition of a real fleet pass (issue #3472)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from _fleet_dispatch_fixtures import (  # noqa: F401  (autouse hermeticity)
    _patch_ci_fleet_dirty_for_hermetic_tests,
    _patch_self_deploy_for_fleet_tests,
)
from _local_lane_fixtures import _init_repo
import charlie_work.fleet_dispatch as fleet_dispatch
import charlie_work.paths as paths_module
from charlie_work import layout
from charlie_work.fleet_dispatch import fleet_loop
from charlie_work.instrumentation import query_events
from charlie_work.supervise import try_acquire_supervisor_lock
from charlie_work.workflow import OrchestratorApp

KEY = "owner/row"
REGISTRY_SEEN = "2026-01-01T00:00:00Z"

ROWS = (
    "stale_missing",
    "stale_rootless",
    "config_error",
    "runtime_paths_error",
    "retired_quiescent",
    "retired_live",
    "lock_held",
    "client_error",
    "app_error",
    "opened",
)
ERROR_ROWS = frozenset({"config_error", "runtime_paths_error", "client_error", "app_error"})
PRELOADED_ROWS = frozenset(
    {
        "runtime_paths_error",
        "retired_quiescent",
        "retired_live",
        "lock_held",
        "client_error",
        "app_error",
        "opened",
    }
)
NO_LAST_SEEN_BUMP_ROWS = frozenset({"stale_missing", "stale_rootless"})
RETIRED_TRUE_ROWS = frozenset({"retired_quiescent", "retired_live"})
RETIRED_FALSE_ROWS = frozenset({"lock_held", "client_error", "app_error", "opened"})


def _now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _config_text(row_id: str) -> str:
    if row_id == "config_error":
        return "local_issues: [unclosed"
    text = (
        "local_issues:\n"
        "  enabled: true\n"
        "  issues_dir: docs/issues\n"
        "post_mortem:\n"
        "  enabled: false\n"
    )
    if row_id in RETIRED_TRUE_ROWS:
        text += "fleet:\n  retired: true\n"
    return text


def _write_live_worker_sidecar(state_dir: Path, repo: Path) -> None:
    sessions_dir = state_dir / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    log_path = sessions_dir / "issue-1.log"
    log_path.write_text("worker log\n", encoding="utf-8")
    prompt_path = repo / "prompt.md"
    sidecar = {
        "issue_number": 1,
        "branch": "agent/issue-1",
        "worktree_path": str(repo / "worktrees" / "issue-1"),
        "prompt_path": str(prompt_path),
        "command": ["devin", "--prompt-file", str(prompt_path)],
        "pid": 424242,
        "started_at": _now_iso(),
        "log_path": str(log_path),
    }
    (sessions_dir / "issue-1.json").write_text(json.dumps(sidecar), encoding="utf-8")


def _install_report_observer(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    observed: list[list[str]] = []
    real_compute = fleet_dispatch.compute_api_worker_fleet_report

    def recording_compute_api_worker_fleet_report(
        *,
        fleet_dir_override: str | None = None,
        preloaded_configs: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> Any:
        observed.append(sorted(preloaded_configs or {}))
        return real_compute(
            fleet_dir_override=fleet_dir_override,
            preloaded_configs=preloaded_configs,
            now=now,
        )

    monkeypatch.setattr(
        "charlie_work.fleet_dispatch.compute_api_worker_fleet_report",
        recording_compute_api_worker_fleet_report,
    )
    return observed


def _prepare_runtime_paths_error(monkeypatch: pytest.MonkeyPatch, state_dir: Path) -> None:
    real_warn = paths_module._warn_if_phantom_state_dir
    resolved_state_dir = state_dir.resolve()

    def fail_on_state_dir(candidate: Path) -> None:
        if candidate == resolved_state_dir:
            raise OSError("state root unusable")
        real_warn(candidate)

    monkeypatch.setattr("charlie_work.paths._warn_if_phantom_state_dir", fail_on_state_dir)


def _prepare_app_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def raise_app_boom(self: OrchestratorApp, *args: Any, **kwargs: Any) -> None:
        raise RuntimeError("app boom")

    monkeypatch.setattr(OrchestratorApp, "__init__", raise_app_boom)


@pytest.mark.parametrize("row_id", ROWS, ids=ROWS)
def test_lane_open_disposition(
    row_id: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fleet_dir = tmp_path / "fleet"
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(fleet_dir))
    fleet_dir.mkdir()

    repo = tmp_path / "repo"
    _init_repo(repo)
    if row_id != "client_error":
        (repo / "docs" / "issues").mkdir(parents=True)
    state_dir = repo / ".var" / "charlie-work"
    state_dir.mkdir(parents=True, exist_ok=True)
    config_path = repo / "orchestrator.config.yaml"
    config_path.write_text(_config_text(row_id), encoding="utf-8")

    entry: dict[str, Any] = {
        "repo_root": str(repo),
        "name_with_owner": KEY,
        "config_path": str(config_path),
        "state_dir": str(state_dir),
        "first_seen": REGISTRY_SEEN,
        "last_seen": REGISTRY_SEEN,
    }
    if row_id == "stale_missing":
        entry["repo_root"] = str(tmp_path / "missing-repo")
    elif row_id == "stale_rootless":
        del entry["repo_root"]

    fleet_json_path = fleet_dir / "fleet.json"
    fleet_json_path.write_text(
        json.dumps({"version": 1, "repos": {KEY: entry}}),
        encoding="utf-8",
    )

    observed_preloaded = _install_report_observer(monkeypatch)
    if row_id == "runtime_paths_error":
        _prepare_runtime_paths_error(monkeypatch, state_dir)
    elif row_id == "retired_live":
        _write_live_worker_sidecar(state_dir, repo)
        monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: True)
    elif row_id == "app_error":
        _prepare_app_error(monkeypatch)

    held_lock = None
    if row_id == "lock_held":
        held_lock = try_acquire_supervisor_lock(layout.supervisor_lock_path(state_dir))
        assert held_lock is not None
    try:
        result = fleet_loop(
            fleet_dir_override=str(fleet_dir),
            global_config=None,
            work_only=False,
            dry_run=False,
            limit=1,
        )
    finally:
        if held_lock is not None:
            held_lock.release()

    data = result.data
    repos = data["repos"]
    row = repos.get(KEY)

    assert result.ok is (row_id not in ERROR_ROWS)

    if row_id in {"stale_missing", "stale_rootless"}:
        assert row is not None
        assert row["stale"] is True
        assert row["pass_skipped"] is True
        assert data["stale"] == [KEY]
    elif row_id == "config_error":
        assert row is not None
        assert row["errored"] is True
        assert row["message"].startswith("fleet pass error: ParserError")
    elif row_id == "runtime_paths_error":
        assert row is not None
        assert row["errored"] is True
        assert row["message"] == "fleet pass error: OSError: state root unusable"
    elif row_id == "retired_quiescent":
        assert KEY not in repos
        assert data["retired"] == [KEY]
        assert data["retired_quiescent"] == [KEY]
    elif row_id == "retired_live":
        assert row is not None
        assert row["retired"] is True
        assert row["wind_down"] is True
        assert data["retired"] == [KEY]
        assert data["retired_quiescent"] == []
    elif row_id == "lock_held":
        assert row is not None
        assert row["pass_skipped"] is True
        assert row["reason"] == "supervisor_lock_held"
    elif row_id == "client_error":
        assert row is not None
        assert row["errored"] is True
        assert "GitHubError: local_issues.issues_dir" in row["message"]
    elif row_id == "app_error":
        assert row is not None
        assert row["errored"] is True
        assert row["message"] == "fleet pass error: RuntimeError: app boom"
    elif row_id == "opened":
        assert row is not None
        assert "intake" in row
        assert "errored" not in row

    if row_id in ERROR_ROWS:
        assert row is not None
        message = row["message"]
        assert message.startswith("fleet pass error: ")
        error_text = message.removeprefix("fleet pass error: ")
        assert data["digest"]["events"] == [
            {"repo_key": KEY, "type": "error", "error": error_text}
        ]
        config_errors = query_events(
            layout.state_file_path(state_dir), kind="fleet_pass_config_error"
        )
        assert len(config_errors) == 1
        assert config_errors[0]["payload"] == {"repo_key": KEY, "error": error_text}
    elif row_id == "lock_held":
        assert data["digest"]["events"] == [
            {"repo_key": KEY, "type": "skipped", "reason": "supervisor_lock_held"}
        ]
    else:
        assert data["digest"]["events"] == []

    registry_after = json.loads(fleet_json_path.read_text(encoding="utf-8"))
    entry_after = registry_after["repos"][KEY]
    if row_id in NO_LAST_SEEN_BUMP_ROWS:
        assert entry_after["last_seen"] == REGISTRY_SEEN
    else:
        assert entry_after["last_seen"] != REGISTRY_SEEN

    if row_id in RETIRED_TRUE_ROWS:
        assert entry_after["retired"] is True
    elif row_id in RETIRED_FALSE_ROWS:
        assert entry_after["retired"] is False
    else:
        assert "retired" not in entry_after

    expected_preloaded = [KEY] if row_id in PRELOADED_ROWS else []
    assert observed_preloaded == [expected_preloaded]

    reacquired = try_acquire_supervisor_lock(layout.supervisor_lock_path(state_dir))
    assert reacquired is not None
    reacquired.release()
    assert query_events(fleet_dir / "state.json", kind="github_budget_pass") == []

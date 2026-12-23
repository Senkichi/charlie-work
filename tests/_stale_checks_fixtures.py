from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from charlie_work.config import AutoMergeConfig, OrchestratorConfig, ReviewConfig
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state, state_lock
from charlie_work.workflow import OrchestratorApp

from _fakes_github import FakeGitHubWithMissingRequiredAndRuns

_STALE_HEAD = "abc123abc123"


def _stale_checks_config(
    *,
    ci_run_never_created_grace_minutes: int = 5,
    stale_checks_grace_minutes: int = 15,
    stale_checks_max_retriggers: int = 3,
) -> OrchestratorConfig:
    auto_merge = AutoMergeConfig(
        required_checks=("Tests passed", "Lint & Format", "Pre-commit"),
        enabled=True,
        ci_run_never_created_grace_minutes=ci_run_never_created_grace_minutes,
    )
    review = ReviewConfig(
        stale_checks_grace_minutes=stale_checks_grace_minutes,
        stale_checks_max_retriggers=stale_checks_max_retriggers,
    )
    return OrchestratorConfig(auto_merge=auto_merge, review=review)


def _events(state: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    return [e for e in state.get("events", []) if e.get("kind") == kind]


def _stale_updated_at() -> str:
    return (datetime.now(UTC) - timedelta(minutes=10)).isoformat().replace("+00:00", "Z")


def _app_with_conflict_and_missing_checks(
    tmp_path: Path,
    *,
    runs: list[dict[str, Any]] | None = None,
    issue_status: str = "dispatched",
    head_sha: str = _STALE_HEAD,
    mergeable: str = "MERGEABLE",
    **config_kwargs: Any,
) -> OrchestratorApp:
    config = _stale_checks_config(**config_kwargs)
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithMissingRequiredAndRuns(runs=[] if runs is None else runs)
    fake_gh.prs[0]["headRefOid"] = head_sha
    fake_gh.prs[0]["updatedAt"] = _stale_updated_at()
    fake_gh.prs[0]["mergeable"] = mergeable
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["issues"]["123"] = {"number": 123, "status": issue_status}
        save_state(app.paths.state_file, state)
    return app

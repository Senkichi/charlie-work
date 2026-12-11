"""One ``mop-up --fix`` is one sighting of a not-alive Worker: the verify
round must not advance its inconclusive-probe deferral counter again."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from _reconcile_fixtures import FakeGitHub, _issue, _pr
from charlie_work.config import OrchestratorConfig, WatchdogConfig
from charlie_work.devin_shell import SessionRecord
from charlie_work.devin_shell import _sidecar_path as devin_sidecar_path
from charlie_work.paths import resolved_layout, runtime_paths
from charlie_work.post_mortem import ActivitySource, RealActivityProbe
from charlie_work.workflow import OrchestratorApp


def test_mop_up_fix_advances_inconclusive_probe_counter_at_most_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = OrchestratorConfig(watchdog=WatchdogConfig(max_inconclusive_probe_deferrals=5))
    # Unrelated drift (a MERGED PR whose issue is still in-progress) so the
    # fixing pass runs its verify round.
    gh = FakeGitHub(
        prs=[_pr(456, "MERGED", head_ref="agent/issue-123-x")],
        issues=[_issue(123, [config.labels.in_progress])],
    )
    sessions_dir = resolved_layout(config, tmp_path).sessions_dir
    sessions_dir.mkdir(parents=True, exist_ok=True)
    log_path = sessions_dir / "issue-42.log"
    log_path.write_text("Session log\n", encoding="utf-8")
    sidecar_path = devin_sidecar_path(sessions_dir, 42)
    record = SessionRecord(
        issue_number=42,
        branch="agent/issue-42-x",
        worktree_path="/tmp/worktree",
        prompt_path="/tmp/prompt.md",
        command=("devin", "--prompt-file", "/tmp/prompt.md"),
        pid=99999,
        started_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        log_path=str(log_path),
        error=None,
    )
    sidecar_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")

    def _inconclusive_probe(*_args: object, **_kwargs: object) -> RealActivityProbe:
        return RealActivityProbe(
            sources=(
                ActivitySource(
                    name="sessions.db",
                    timestamp=None,
                    staleness_seconds=None,
                    error="no session found matching working_directory",
                ),
            )
        )

    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: False)
    monkeypatch.setattr("charlie_work.worker.real_activity_probe_for", _inconclusive_probe)

    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, gh)
    result = app.reconcile(fix=True)
    assert result.data.get("drift_before", 0) > 0, result.message

    assert sidecar_path.exists(), "an inconclusive probe must defer, not reap"
    count = json.loads(sidecar_path.read_text(encoding="utf-8")).get(
        "inconclusive_probe_deferred_count"
    )
    # One command is one sighting: max_inconclusive_probe_deferrals counts
    # deferrals, so a second scan in the same command halves the grace.
    assert count == 1, count

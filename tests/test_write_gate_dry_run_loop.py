from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from _fakes_github import FakeGitHub
from charlie_work.config import (
    DeescalationConfig,
    DevinConfig,
    MainCiReclaimConfig,
    OrchestratorConfig,
    ReconcilePassConfig,
    WorkerRoleConfig,
    WorktreeReclamationConfig,
)
from charlie_work.devin_shell import SessionRecord
from charlie_work.instrumentation import event_counts_by_kind
from charlie_work.paths import runtime_paths
from charlie_work.state import empty_state, load_state, save_state
from charlie_work.workflow import OrchestratorApp


def _build_app(root: Path, *, dry_run: bool) -> tuple[OrchestratorApp, Any]:
    config = OrchestratorConfig(
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "import sys; print('ok')")),
        deescalation=DeescalationConfig(enabled=False),
        worktree_reclamation=WorktreeReclamationConfig(enabled=False),
        main_ci_reclaim=MainCiReclaimConfig(enabled=False),
        reconcile_pass=ReconcilePassConfig(enabled=False),
        worker=WorkerRoleConfig(harness="command"),
    )
    paths = runtime_paths(root, config.runtime.state_dir)
    paths.state_file.parent.mkdir(parents=True, exist_ok=True)
    save_state(paths.state_file, empty_state())

    fake_gh = FakeGitHub()
    fake_gh.issues = []
    fake_gh.prs = []

    app = OrchestratorApp(root, paths, config, fake_gh, dry_run=dry_run)

    sessions_dir = root / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    log_path = sessions_dir / "issue-42.log"
    log_path.write_text(
        "Some work done...\n"
        "Error: Reached overall message rate limit. Please try again later. "
        "Your limit will reset in 10 minutes.\n",
        encoding="utf-8",
    )
    record = SessionRecord(
        issue_number=42,
        branch="agent/issue-42-x",
        worktree_path=str(root / "worktree-42"),
        prompt_path=str(root / "prompt-42.md"),
        command=("devin", "--prompt-file", "prompt-42.md"),
        pid=None,
        started_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        log_path=str(log_path),
        error=None,
    )
    (sessions_dir / "issue-42.json").write_text(json.dumps(record.to_dict()), encoding="utf-8")
    return app, paths


def test_loop_body_dry_run_true_produces_zero_state_mutations_and_zero_events(
    tmp_path: Path,
) -> None:
    frozen_now = datetime.now(UTC) + timedelta(hours=1)

    control_app, control_paths = _build_app(tmp_path / "control", dry_run=False)
    control_events_before = sum(event_counts_by_kind(control_paths.state_file).values())
    control_app._loop_body(limit=0, merge=False, now=frozen_now)
    control_state = load_state(control_paths.state_file)
    assert control_state.get("throttled_until") is not None, (
        "positive control: dry_run=False must really set throttled_until"
    )
    control_events_after = sum(event_counts_by_kind(control_paths.state_file).values())
    assert control_events_after > control_events_before, (
        "positive control: dry_run=False must really add events.db rows -- "
        "the events.db assertion below must be decisive, not vacuously "
        "true regardless of what the pass does"
    )

    app, paths = _build_app(tmp_path / "dry", dry_run=True)
    before_bytes = paths.state_file.read_bytes()
    events_before = sum(event_counts_by_kind(paths.state_file).values())

    app._loop_body(limit=0, merge=False, now=frozen_now)

    assert paths.state_file.read_bytes() == before_bytes, (
        "issue #1264 (W6 PR4): a full dry_run=True loop pass must leave "
        "state.json byte-identical to a pass that never ran"
    )
    state = load_state(paths.state_file)
    assert state.get("throttled_until") is None, (
        "dry_run=True must not leak a real throttled_until write through "
        "the full loop-body entry point"
    )
    events_after = sum(event_counts_by_kind(paths.state_file).values())
    assert events_after == events_before, (
        "issue #1264 (W6 PR4), binding decision C1.2: a full dry_run=True "
        "loop pass must emit zero events -- 'no event at all under "
        f"dry-run' -- but events.db row count moved from {events_before} "
        f"to {events_after}"
    )


def test_loop_wrapper_telemetry_is_the_only_delta_under_dry_run_true(
    tmp_path: Path,
) -> None:
    frozen_now = datetime.now(UTC) + timedelta(hours=1)
    app, paths = _build_app(tmp_path / "dry", dry_run=True)
    before_bytes = paths.state_file.read_bytes()
    events_before = event_counts_by_kind(paths.state_file)

    app.loop(limit=0, now=frozen_now)

    assert paths.state_file.read_bytes() == before_bytes, (
        "the loop_started/loop_completed telemetry writes only to "
        "events.db, never to state.json -- state.json must stay "
        "byte-identical even through the full .loop() wrapper"
    )
    events_after = event_counts_by_kind(paths.state_file)
    all_kinds = set(events_before) | set(events_after)
    delta = {
        kind: events_after.get(kind, 0) - events_before.get(kind, 0)
        for kind in all_kinds
        if events_after.get(kind, 0) != events_before.get(kind, 0)
    }
    assert delta == {"loop_started": 1, "loop_completed": 1}, (
        "the ONLY events.db delta a dry_run=True .loop() pass may produce "
        "is the wrapper's own pass-level telemetry -- any other kind "
        "appearing here is a leak the keystone test above did not catch "
        "because it calls _loop_body() directly"
    )

<!-- Held issue draft. Waits on: REC-Q5, REC-D1. Not filed. File with labels bug and automated-ready once decided, then delete this file. -->

# Read-only and dry-run Reconcile kill launch-stalled Workers and stamp, rewrite and unlink Worker Sidecars

## Decision needed

The safety outcome is fixed: a Reconcile run without `--fix`, or under `--dry-run`, must send no signal to any process and must not write, stamp or unlink any Sidecar. The open choice is what such a run still reports about Workers.

- **Option (a), recommended:** the read-only and dry-run detection round skips the Worker host-effect blocks entirely. The report then no longer contains the Worker-derived drift kinds `session_failed_relabeled` (reason `launch_stalled_no_open_pr`), `dead_worker_failure_kind`, `provider_throttle_detected` and `session_unpublished_work_salvaged`. One existing test assertion changes (see Tests).
- **Option (b):** add a pure-read prediction path (classify without stamping, no probe-counter persist, no kill, no reap) so that `charlie mop-up` and `charlie --dry-run mop-up --fix` still preview those repairs. This is a larger change and is not described below.

Second, smaller choice: under option (a) a dry-run periodic Repo pass also stops reporting launch stalls. The recommendation is to accept that.

The Change section below implements option (a).

---

`charlie mop-up` without `--fix` is documented as strictly read-only (the `--fix` help in `cli.py` says "Without this flag reconcile is strictly read-only.", `docs/RUNBOOK.md` says `charlie mop-up # read-only: reports every drift item, mutates nothing`, and `reconcile()` says "Read-only unless fix is passed."). Today it, and `charlie --dry-run mop-up` with or without `--fix`, kills the process tree of any live Worker stalled at the shim marker, records a `launch_stalled` failure stamp for it and unlinks its Sidecar. For a not-alive Worker it rewrites the Sidecar (inconclusive-probe counter, `last_activity_at`, `log_bytes`), classifies and stamps the failure, and unlinks the Sidecar. No label is written in any of these cases.

Operationally: an operator asking for a report, or a dry run, can abort a running Worker and destroy the Sidecar evidence the Supervisor's dead-Worker sweep needs. The read-only and dry-run paths hold no `supervisor.lock`, so they can also race the Supervisor's own stalled and dead-Worker lanes. The periodic Reconcile inside a dry-run Repo pass reaches the same launch-stall kill.

## Evidence

- `cli.py`: the `mop-up` handler calls `app.reconcile(fix=args.fix)`.
- `orchestration/misc_reconcile.py::reconcile` takes `supervisor.lock` only `if fix and not dry_run`, then calls `_reconcile_locked`.
- `orchestration/misc_reconcile.py::_reconcile_locked` calls `detect_drift(..., repo_root=self.repo_root, skip_dead_session_sweep=...)` on the detection round unconditionally. Only `apply_drift_fixes` sits behind the `if fix and not dry_run and drift` gate.
- `reconcile.py::detect_drift` has no `fix` or `dry_run` parameter. Under `if repo_root is not None` and `sessions_dir.is_dir()`, for every Worker with `w.error is None and w.is_alive()` whose log passes `_log_is_stalled_at_shim`, it calls `profile.record_failure(..., fallback_kind="launch_stalled")`, `kill_process_tree(w.pid, w.process_start_time)` (imported directly from `process_utils`, no write gate) and `w.reap_sidecar(...)`.
- In the same loop, for a not-alive Worker with `not skip_dead_session_sweep` (the CLI path leaves it False), `is_worker_confirmed_dead(..., persist_inconclusive_probe_counter=True)` rewrites the Sidecar through `worker.py::update_worker_log_stat`, then `classify_and_record`, `profile.record_failure` and `w.reap_sidecar` run.
- `orchestration/state_pr_capability_lanes.py` (the periodic caller) calls `self._reconcile_locked(fix=True, skip_dead_session_sweep=True, dry_run=self.dry_run)`. `skip_dead_session_sweep` skips only the confirmed-dead block, so a dry-run Repo pass still reaches the launch-stall kill.
- Reproduced: the test below fails in all six parametrizations. In the launch-stall cases `kill_process_tree` is called once with `(99999, 1700000000.0)`; in the dead-Worker cases the Sidecar is unlinked.

## Cause

`detect_drift` mixes pure detection with Worker host effects (signal, failure stamp, Sidecar write, Sidecar unlink), and its only caller-side gate, `fix and not dry_run`, wraps `apply_drift_fixes` and nothing else. Nothing tells `detect_drift` whether the caller wants host effects, so every caller gets them.

## Change

- `src/charlie_work/reconcile.py::detect_drift`: add a keyword-only parameter `host_effects: bool = True`, placed directly after `skip_dead_session_sweep`. The default stays True so every direct caller and test keeps today's behaviour.
- In the Worker loop inside `detect_drift`, keep the live-Worker tracking (`if w.is_alive(): live_session_issue_numbers.add(...)`) unconditional. Gate the launch-stall block with `if host_effects and w.error is None and w.is_alive():` and the confirmed-dead block with `if host_effects and not skip_dead_session_sweep and w.error is None and is_worker_confirmed_dead(...)`. With `host_effects=False` no `real_activity_probe_for`, `record_failure`, `kill_process_tree`, `is_worker_confirmed_dead`, `classify_and_record` or `reap_sidecar` call happens for any Worker.
- Extend the `detect_drift` docstring with one paragraph for `host_effects`: when False, the Worker loop only records live Workers, and no process is signalled and no Sidecar is written or unlinked; read-only and dry-run Reconcile pass False.
- `src/charlie_work/orchestration/misc_reconcile.py::_reconcile_locked`: on the detection-round `detect_drift` call only, pass `host_effects=fix and not dry_run`. Pass exactly that expression, not plain `fix`: a periodic non-dry-run Repo pass (fix=True, dry_run=False) must keep the unattended launch-stall kill. Leave the verify-round call unchanged.
- Do not change `orchestration/state_pr_capability_lanes.py`; it inherits the gate through `_reconcile_locked`.
- Must NOT change: drift kind strings, `DriftItem` fields, event kinds, Sidecar field names (`inconclusive_probe_deferred_count`, `last_activity_at`, `log_bytes`), label strings (read from `LabelConfig`), the `reconcile()` and `_reconcile_locked` signatures, and the `supervisor.lock` acquisition rule in `reconcile()`. Do not remove or weaken the `fix and not dry_run and drift` gate around `apply_drift_fixes`. Any write path that stays reachable keeps using the shared atomic-write helpers, and events keep going through `append_event` with `state_path`.

## Tests

Add `tests/test_reconcile_readonly_host_effects.py`. It fails today (all six cases) and must pass after the fix.

```python
"""Read-only and dry-run Reconcile must not signal any Worker process and
must not write, stamp or unlink any Worker Sidecar."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from _api_budget_fixtures import api_worker_config, write_api_sidecar
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401
from _reconcile_fixtures import FakeGitHub, _issue
from _sessions_db_fixtures import make_sessions_db
from charlie_work.config import OrchestratorConfig, PostMortemConfig
from charlie_work.devin_shell import SessionRecord
from charlie_work.devin_shell import _sidecar_path as devin_sidecar_path
from charlie_work.paths import resolved_layout, runtime_paths
from charlie_work.workflow import OrchestratorApp


@pytest.mark.parametrize(
    ("fix", "dry_run"),
    [(False, False), (False, True), (True, True)],
    ids=["mop-up", "dry-run-mop-up", "dry-run-mop-up-fix"],
)
def test_read_only_reconcile_never_kills_or_reaps_launch_stalled_worker(
    tmp_path: Path, fix: bool, dry_run: bool
) -> None:
    worktree_path = "/tmp/worktree-55"
    now = datetime.now(UTC)
    db_path = tmp_path / "sessions.db"
    make_sessions_db(
        db_path,
        session_id="sess-55",
        working_directory=worktree_path,
        created_at=now.isoformat(),
        rows=[
            {
                "role": "assistant",
                "content": "still working",
                "created_at": (now - timedelta(minutes=20)).isoformat(),
            }
        ],
    )
    config = OrchestratorConfig(post_mortem=PostMortemConfig(db_path=str(db_path)))
    gh = FakeGitHub(prs=[], issues=[_issue(55, [config.labels.in_progress])])

    sessions_dir = resolved_layout(config, tmp_path).sessions_dir
    sessions_dir.mkdir(parents=True, exist_ok=True)
    log_path = sessions_dir / "issue-55.log"
    log_path.write_text("[shim] .devin infra materialized\n", encoding="utf-8")
    old_time = now - timedelta(minutes=20)
    os.utime(log_path, (old_time.timestamp(), old_time.timestamp()))
    sidecar_path = devin_sidecar_path(sessions_dir, 55)
    record = SessionRecord(
        issue_number=55,
        branch="agent/issue-55",
        worktree_path=worktree_path,
        prompt_path="/tmp/prompt-55.md",
        command=("devin", "prompt.md"),
        pid=99999,
        started_at="2026-07-09T00:00:00Z",
        log_path=str(log_path),
        error=None,
        process_start_time=1700000000.0,
    )
    sidecar_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")
    sidecar_before = sidecar_path.read_text(encoding="utf-8")

    kill_calls: list[tuple[int, float | None]] = []

    def fake_kill(pid: int, expected_start_time: float | None = None) -> list[int]:
        kill_calls.append((pid, expected_start_time))
        return [pid]

    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, gh, dry_run=dry_run)
    with (
        patch("charlie_work.worker_fate.is_alive", return_value=True),
        patch("charlie_work.reconcile.kill_process_tree", fake_kill, create=True),
        patch("charlie_work.process_utils.kill_process_tree", fake_kill),
    ):
        app.reconcile(fix=fix)

    # cli.py --fix help: "Without this flag reconcile is strictly read-only";
    # a dry-run app must not mutate the host either.
    assert kill_calls == [], "read-only Reconcile killed a Worker process tree"
    assert sidecar_path.exists(), "read-only Reconcile reaped the Sidecar"
    assert sidecar_path.read_text(encoding="utf-8") == sidecar_before
    assert gh.labels_added == [] and gh.labels_removed == []


@pytest.mark.parametrize(
    ("fix", "dry_run"),
    [(False, False), (False, True), (True, True)],
    ids=["mop-up", "dry-run-mop-up", "dry-run-mop-up-fix"],
)
def test_read_only_reconcile_leaves_dead_worker_sidecar_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fix: bool, dry_run: bool
) -> None:
    config = OrchestratorConfig(
        api_worker=api_worker_config(),
        post_mortem=PostMortemConfig(enabled=False),
    )
    gh = FakeGitHub(prs=[], issues=[_issue(4805, [config.labels.in_progress])])
    sessions_dir = resolved_layout(config, tmp_path).sessions_dir
    sessions_dir.mkdir(parents=True, exist_ok=True)
    sidecar = write_api_sidecar(sessions_dir, 4805, provider="example", pid=99996)
    (sessions_dir / "issue-4805.claude.log").write_text(
        "Error: 401 Unauthorized. Invalid API key.\n", encoding="utf-8"
    )
    before = sidecar.read_text(encoding="utf-8")
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: False)

    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, gh, dry_run=dry_run)
    app.reconcile(fix=fix)

    assert sidecar.exists(), "read-only Reconcile reaped a dead Worker's Sidecar"
    assert json.loads(sidecar.read_text(encoding="utf-8")) == json.loads(before)
```

Existing test that pins the old behaviour:

- `tests/test_reconcile_drift_salvage.py::test_reconcile_dry_run_never_reaches_salvage_push_branch` drives `reconcile(fix=True)` on a dry-run app and asserts a `session_unpublished_work_salvaged` item is present ("fixture must produce salvage drift for this test to be non-vacuous"). That item comes from the dead-Worker block, which no longer runs under dry run. Keep the test and keep every assertion. Its subject is the dry-run gate around `apply_drift_fixes`, so make detection still produce the salvage item: just before `paths = runtime_paths(repo_root, config.runtime.state_dir)`, monkeypatch `charlie_work.orchestration.misc_reconcile.detect_drift` with a wrapper that sets `kwargs["host_effects"] = True` and calls the real `charlie_work.reconcile.detect_drift`. Add `from typing import Any` if you annotate the wrapper with `Any`, and a short comment explaining why the wrapper exists. Do not delete or skip the test.
- Direct `detect_drift` tests (for example `tests/test_reconcile_drift_sessions.py::test_detect_drift_launch_stalled_calls_kill_process_tree` and `tests/test_charlie_work_reconcile.py::test_detect_drift_api_dead_session_provider_auth`) stay green because the default remains True. Do not change them.

The change above, with the wrapper in the salvage test, was tried in a scratch copy: the new tests and the existing reconcile, drift, Aviator and capability tests pass.

## Out of scope

- A pure-read prediction path for Worker drift (option (b)).
- Any change to the verify-round `detect_drift` call in `_reconcile_locked`, or to the inconclusive-probe counter accounting of `charlie mop-up --fix`.
- The requeue-cap state-lock reentry in `detect_aviator_stale_blocked`.
- Moving the Worker host effects out of `detect_drift` into a separate stage, or any wider split of detection from repair.
- Routing `kill_process_tree` through the write gate.

Background: docs/design/2026-12-11-deepening-reconcile-readonly.md (proposed design, not yet merged).

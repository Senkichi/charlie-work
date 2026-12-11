"""The ``issue_active_label_no_open_pr`` backstop in ``reconcile.detect_drift``
skips an issue whose Worker Sidecar still exists, alive or not.

The dead-worker sweep owns the disposition of a Worker that is no longer
alive (failure classification, Restart intensity, Park or Salvage, Sidecar
reap). While that Worker's Sidecar is still on disk, Reconcile's label-keyed
backstop must not return the issue to Ready behind the sweep's back. Once the
Sidecar is gone, the backstop fires as before.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from _reconcile_fixtures import FakeGitHub, _issue, _pr
from charlie_work.config import OrchestratorConfig
from charlie_work.devin_shell import SessionRecord
from charlie_work.devin_shell import _sidecar_path as devin_sidecar_path
from charlie_work.paths import resolved_layout
from charlie_work.reconcile import detect_drift
from charlie_work.state import empty_state

_ISSUE = 42

# The two ways a dead Worker's Sidecar survives Reconcile's own Worker sweep:
# the periodic Repo pass call (dead-session block skipped) and read-only or
# dry-run Reconcile (no host effects at all).
_SWEEP_MODES = pytest.mark.parametrize(
    ("skip_dead_session_sweep", "host_effects"),
    [(True, True), (False, False)],
    ids=["periodic-repo-pass", "read-only"],
)


def _write_dead_devin_sidecar(config: OrchestratorConfig, repo_root: Path) -> Path:
    sessions_dir = resolved_layout(config, repo_root).sessions_dir
    sessions_dir.mkdir(parents=True, exist_ok=True)
    log_path = sessions_dir / f"issue-{_ISSUE}.log"
    log_path.write_text("Worker died...\n", encoding="utf-8")
    record = SessionRecord(
        issue_number=_ISSUE,
        branch=f"agent/issue-{_ISSUE}-x",
        worktree_path="/tmp/worktree",
        prompt_path="/tmp/prompt.md",
        command=("devin", "--prompt-file", "/tmp/prompt.md"),
        pid=None,
        started_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        log_path=str(log_path),
        error=None,
    )
    sidecar = devin_sidecar_path(sessions_dir, _ISSUE)
    sidecar.write_text(json.dumps(record.to_dict()), encoding="utf-8")
    return sidecar


def _backstop_items(drift: list) -> list:
    return [d for d in drift if d.kind == "issue_active_label_no_open_pr"]


@_SWEEP_MODES
def test_backstop_skips_issue_while_dead_worker_sidecar_exists(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    skip_dead_session_sweep: bool,
    host_effects: bool,
) -> None:
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_a, **_k: False)
    config = OrchestratorConfig()
    gh = FakeGitHub(prs=[], issues=[_issue(_ISSUE, [config.labels.in_progress])])
    sidecar = _write_dead_devin_sidecar(config, tmp_path)

    drift = detect_drift(
        gh,
        empty_state(),
        config,
        repo_root=tmp_path,
        skip_dead_session_sweep=skip_dead_session_sweep,
        host_effects=host_effects,
    )

    assert sidecar.exists(), "the Sidecar must survive this sweep mode"
    assert _backstop_items(drift) == [], (
        "issue_active_label_no_open_pr returned the issue to Ready while the "
        "dead Worker's Sidecar still exists"
    )
    assert gh.labels_added == [] and gh.labels_removed == []


@_SWEEP_MODES
def test_backstop_fires_once_the_sidecar_is_reaped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    skip_dead_session_sweep: bool,
    host_effects: bool,
) -> None:
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_a, **_k: False)
    config = OrchestratorConfig()
    gh = FakeGitHub(prs=[], issues=[_issue(_ISSUE, [config.labels.in_progress])])
    sidecar = _write_dead_devin_sidecar(config, tmp_path)

    first = detect_drift(
        gh,
        empty_state(),
        config,
        repo_root=tmp_path,
        skip_dead_session_sweep=skip_dead_session_sweep,
        host_effects=host_effects,
    )
    assert _backstop_items(first) == []

    # The dead-worker sweep reaps the Sidecar; the next round sees no Sidecar.
    sidecar.unlink()
    second = detect_drift(
        gh,
        empty_state(),
        config,
        repo_root=tmp_path,
        skip_dead_session_sweep=skip_dead_session_sweep,
        host_effects=host_effects,
    )

    items = _backstop_items(second)
    assert len(items) == 1
    assert items[0].issue_number == _ISSUE
    assert items[0].remove_labels == (config.labels.in_progress,)
    assert items[0].add_labels == (config.labels.ready,)


@_SWEEP_MODES
def test_open_pr_arm_is_unchanged_by_a_dead_worker_sidecar(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    skip_dead_session_sweep: bool,
    host_effects: bool,
) -> None:
    """Only the no-open-PR backstop respects Sidecars; the open-PR self-heal
    (``issue_active_label_with_open_pr``) still fires for a dead Worker."""
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_a, **_k: False)
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(501, "OPEN", head_ref=f"agent/issue-{_ISSUE}-x")],
        issues=[_issue(_ISSUE, [config.labels.in_progress])],
    )
    _write_dead_devin_sidecar(config, tmp_path)

    drift = detect_drift(
        gh,
        empty_state(),
        config,
        repo_root=tmp_path,
        skip_dead_session_sweep=skip_dead_session_sweep,
        host_effects=host_effects,
    )

    open_pr_items = [d for d in drift if d.kind == "issue_active_label_with_open_pr"]
    assert [(d.issue_number, d.pr_number) for d in open_pr_items] == [(_ISSUE, 501)]
    assert _backstop_items(drift) == []

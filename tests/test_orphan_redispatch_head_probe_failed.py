"""A failed remote head probe is not head progress for the orphan redispatch cap.

``remote_branch_head_sha`` answers ``None`` both when the branch is absent on
origin and when ``git ls-remote`` failed. Before this fix the sweep
fingerprinted both as ``none:<local>``, and ``decide_redispatch_cap`` read the
changed fingerprint as head progress, so one failed ``ls-remote`` between two
passes reset the orphan redispatch history and kept the cap from tripping.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from charlie_work import worktree
from charlie_work.dead_worker_sweep import apply_requests_pre
from charlie_work.dead_worker_sweep.decide_redispatch import decide_redispatch_cap
from charlie_work.dead_worker_sweep.model import ProbeRemoteBranch

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
STAMP = "2026-12-11T12:00:00Z"
REMOTE = "a" * 40
LOCAL = "b" * 40


def _recent(minutes: int) -> str:
    return (NOW - timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")


def _entry_at_cap() -> dict[str, Any]:
    """Three counted dead dispatches with an unchanged head; the next one trips a cap of 3."""
    return {
        "dispatched_at": "2026-12-11T11:50:00Z",
        "worker_pid": 4242,
        "orphan_redispatch_head_sha": f"{REMOTE}:{LOCAL}",
        "orphan_redispatch_counted_dispatch": "2026-12-11T11:00:00Z:4141",
        "orphan_redispatch_at": [_recent(90), _recent(60), _recent(30)],
    }


def _decide(entry: dict[str, Any], head_details: dict[str, Any]) -> Any:
    return decide_redispatch_cap(
        entry,
        head_details=head_details,
        window_minutes=240,
        max_auto_redispatch=3,
        stamp=STAMP,
        now=NOW,
    )


def test_redispatch_cap_remote_probe_failed_keeps_history() -> None:
    verdict = _decide(
        _entry_at_cap(),
        {"remote_head_sha": None, "remote_head_probe_failed": True, "local_head_sha": LOCAL},
    )

    assert verdict.current_head == f"{REMOTE}:{LOCAL}"
    assert verdict.redispatch_count == 4
    assert verdict.orphan_redispatch_at[-1] == STAMP
    assert verdict.exceeded is True


def test_redispatch_cap_remote_probe_failed_local_move_is_progress() -> None:
    moved_local = "c" * 40
    verdict = _decide(
        _entry_at_cap(),
        {"remote_head_sha": None, "remote_head_probe_failed": True, "local_head_sha": moved_local},
    )

    assert verdict.current_head == f"{REMOTE}:{moved_local}"
    assert verdict.orphan_redispatch_at == (STAMP,)
    assert verdict.exceeded is False


def test_redispatch_cap_remote_branch_absent_still_counts_as_change() -> None:
    """A confirmed-absent remote branch (probe answered) keeps today's reading."""
    verdict = _decide(
        _entry_at_cap(),
        {"remote_head_sha": None, "remote_head_probe_failed": False, "local_head_sha": LOCAL},
    )

    assert verdict.current_head == f"none:{LOCAL}"
    assert verdict.orphan_redispatch_at == (STAMP,)
    assert verdict.exceeded is False


def test_redispatch_cap_remote_absent_to_present_is_progress() -> None:
    entry = _entry_at_cap()
    entry["orphan_redispatch_head_sha"] = f"none:{LOCAL}"
    verdict = _decide(
        entry,
        {"remote_head_sha": REMOTE, "remote_head_probe_failed": False, "local_head_sha": LOCAL},
    )

    assert verdict.current_head == f"{REMOTE}:{LOCAL}"
    assert verdict.orphan_redispatch_at == (STAMP,)
    assert verdict.exceeded is False


def test_redispatch_cap_remote_probe_failed_first_observation_seeds() -> None:
    entry = _entry_at_cap()
    del entry["orphan_redispatch_head_sha"]
    verdict = _decide(
        entry,
        {"remote_head_sha": None, "remote_head_probe_failed": True, "local_head_sha": LOCAL},
    )

    assert verdict.current_head == f"none:{LOCAL}"
    assert verdict.orphan_redispatch_at == (STAMP,)


def _ctx(head: str | None) -> SimpleNamespace:
    ports = SimpleNamespace(
        remote_branch_ahead_count=lambda repo_root, branch, base_ref: (None, None),
        remote_branch_head_sha=lambda repo_root, branch: head,
    )
    config = SimpleNamespace(dispatch=SimpleNamespace(base_ref=""))
    return SimpleNamespace(ports=ports, repo_root=Path("/repo"), config=config)


@pytest.mark.parametrize(
    ("exists", "expected_failed"),
    [(None, True), (False, False)],
    ids=["exists_probe_failed", "exists_probe_absent"],
)
def test_probe_remote_branch_head_none_reads_existence(
    monkeypatch: pytest.MonkeyPatch, exists: bool | None, expected_failed: bool
) -> None:
    calls: list[tuple[Path, str]] = []

    def _exists(repo_root: Path, branch: str) -> bool | None:
        calls.append((repo_root, branch))
        return exists

    monkeypatch.setattr(worktree, "_remote_branch_exists", _exists)
    probe = apply_requests_pre.probe_remote_branch(_ctx(None), ProbeRemoteBranch(7, "agent/7"))

    assert probe.head_sha is None
    assert getattr(probe, "head_probe_failed", None) is expected_failed
    assert calls == [(Path("/repo"), "agent/7")]


def test_probe_remote_branch_head_present_skips_existence(monkeypatch: pytest.MonkeyPatch) -> None:
    def _exists(repo_root: Path, branch: str) -> bool | None:
        raise AssertionError("existence probe must not run when the head answered")

    monkeypatch.setattr(worktree, "_remote_branch_exists", _exists)
    probe = apply_requests_pre.probe_remote_branch(_ctx(REMOTE), ProbeRemoteBranch(7, "agent/7"))

    assert probe.head_sha == REMOTE
    assert getattr(probe, "head_probe_failed", None) is False

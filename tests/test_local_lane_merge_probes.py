"""Subprocess-shape regression pins for the local merge primitive."""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

import charlie_work.local_lane as local_lane_module
from _local_lane_fixtures import _init_repo, _make_branch
from charlie_work.local_lane import merge_branch_into_base


@pytest.fixture
def repo() -> Path:
    root = Path(tempfile.mkdtemp(prefix="cw-lane-merge-probes-"))
    yield root


def test_merge_branch_into_base_batches_tip_and_ancestry_probes(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_repo(repo)
    head = _make_branch(repo, "agent/issue-7-x", "a.py", "a = 1\n")
    real_run_captured = local_lane_module.run_captured
    probe_commands = []

    def recording_run_captured(command, **kwargs):
        if command[:2] in (["git", "rev-parse"], ["git", "merge-base"], ["git", "rev-list"]):
            probe_commands.append(command)
        return real_run_captured(command, **kwargs)

    monkeypatch.setattr(local_lane_module, "run_captured", recording_run_captured)

    outcome = merge_branch_into_base(repo, "main", "agent/issue-7-x", worktrees_dir=repo / "wt")

    assert len(probe_commands) == 2
    assert [command[1] for command in probe_commands] == ["rev-parse", "rev-list"]
    assert outcome.status == "merged"
    assert outcome.fast_forward is True
    assert outcome.merged_sha == head

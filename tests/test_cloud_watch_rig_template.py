"""The cloud watcher's rig materializes as a per-process template copy (ledger #3827)."""

from __future__ import annotations

from pathlib import Path

import pytest

import _git_templates
from _cloud_watch_rig import BRANCH, Rig, git


@pytest.mark.skipif(
    not _git_templates.reuse_enabled(),
    reason="CI_FLEET_TEST_REUSE=off forces the fresh path; there is no template to pin",
)
def test_rig_repos_materialize_as_template_copies(tmp_path: Path) -> None:
    """A rig after the first copies the template instead of re-spawning the arrangement."""
    first_root = tmp_path / "one"
    first_root.mkdir()
    Rig(first_root)

    registry = _git_templates._REGISTRY
    assert registry.lookup("cloud-watch-rig") is not None, (
        "the first rig did not leave a cloud-watch-rig template registered; "
        "every test re-spawns the git arrangement (~7 children on Windows)"
    )
    keys_before = set(registry._templates)
    copies_before = registry.materialized["cloud-watch-rig"]

    second_root = tmp_path / "two"
    second_root.mkdir()
    second = Rig(second_root)

    assert registry.materialized["cloud-watch-rig"] == copies_before + 1
    assert set(registry._templates) == keys_before, (
        "a second template build means the copy path missed"
    )

    # The copy is functional: the worktree's origin remote resolves to the copy's own
    # origin.git (the url rewrite landed), and the seeded main plus the dispatched
    # branch checkout survived the copy.
    remote = git(second.worktree, "ls-remote", "origin")
    assert "refs/heads/main" in remote
    assert git(second.worktree, "rev-parse", "--abbrev-ref", "HEAD") == BRANCH
    assert (second.worktree / "README.md").read_text(encoding="utf-8") == "seed\n"
